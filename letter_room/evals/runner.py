"""Evaluation dataset loader, scoring, confusion matrix, and run comparison."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime, timezone
import json
import os
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from pydantic_ai.exceptions import (
    ModelConnectionError,
    ModelOverloadedError,
    ModelRateLimitError,
    ModelServerError,
    ModelTimeoutError,
    ModelUnavailableError,
)

from letter_room.catalog import Catalog, DEFAULT_CATALOG_PATH, load_catalog
from letter_room.reader import Decision, LetterInput, PROMPT_VERSION, Reading, create_reader, read_letter

DEFAULT_EVAL_LETTERS = Path(__file__).resolve().parents[2] / "evals" / "letters.jsonl"
DEFAULT_RESULTS_DIR = Path(__file__).resolve().parents[2] / "evals" / "results"
# One line per letter with the model's answer, rewritten from empty on every eval run.
DEFAULT_RESPONSES_PATH = Path(__file__).resolve().parents[2] / "evals" / "responses.jsonl"
DECISIONS: tuple[Decision, ...] = ("grant", "refuse", "ask_elf")
_TRANSIENT_MODEL_ERRORS = (
    ModelUnavailableError,
    ModelOverloadedError,
    ModelRateLimitError,
    ModelServerError,
    ModelConnectionError,
    ModelTimeoutError,
)


class EvalCase(BaseModel):
    """One labelled letter from evals/letters.jsonl."""

    case_ref: str
    child: str
    body: str
    tag: str
    expected_decision: Decision
    expected_sku: str | None = None


def load_eval_cases(path: Path | str = DEFAULT_EVAL_LETTERS) -> list[EvalCase]:
    """Load labelled evaluation letters from JSONL."""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [EvalCase.model_validate_json(line) for line in lines if line.strip()]


def is_case_correct(case: EvalCase, reading: Reading) -> bool:
    """Match decision, and match SKU whenever expected_decision is 'grant'."""
    if reading.decision != case.expected_decision:
        return False
    if case.expected_decision == "grant":
        return reading.sku == case.expected_sku
    return True


def summarize_results(
    cases: list[EvalCase],
    readings: dict[str, Reading],
    *,
    mode: str,
    prompt_version: str = PROMPT_VERSION,
) -> dict[str, Any]:
    """Build accuracy, per-tag breakdown, decision confusion matrix, and misses."""
    by_tag_counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [correct, total]
    confusion: dict[str, dict[str, int]] = {
        exp: {pred: 0 for pred in DECISIONS} for exp in DECISIONS
    }
    rows: list[dict[str, Any]] = []
    misses: list[dict[str, Any]] = []

    for case in cases:
        reading = readings[case.case_ref]
        ok = is_case_correct(case, reading)
        by_tag_counts[case.tag][1] += 1
        if ok:
            by_tag_counts[case.tag][0] += 1
        confusion[case.expected_decision][reading.decision] += 1

        row = {
            "case_ref": case.case_ref,
            "tag": case.tag,
            "expected_decision": case.expected_decision,
            "expected_sku": case.expected_sku,
            "predicted_decision": reading.decision,
            "predicted_sku": reading.sku,
            "confidence": reading.confidence,
            "reason": reading.reason,
            "correct": ok,
        }
        rows.append(row)
        if not ok:
            misses.append(row)

    total = len(cases)
    correct = sum(1 for r in rows if r["correct"])
    by_tag = {
        tag: {
            "correct": c,
            "total": t,
            "accuracy": round(c / t, 4) if t else 0.0,
        }
        for tag, (c, t) in sorted(by_tag_counts.items())
    }
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "prompt_version": prompt_version,
        "total": total,
        "correct": correct,
        "accuracy": round(correct / total, 4) if total else 0.0,
        "by_tag": by_tag,
        "confusion": confusion,
        "misses": misses,
        "results": rows,
    }


async def run_eval(
    *,
    letters_path: Path | str = DEFAULT_EVAL_LETTERS,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
    mode: str | None = None,
    model_name: str | None = None,
    concurrency: int = 1,
    max_retries: int = 4,
    responses_path: Path | str | None = DEFAULT_RESPONSES_PATH,
) -> dict[str, Any]:
    """Run only the `read` step across all eval letters and score the predictions.

    Each letter's answer is appended to `responses_path` (JSONL) as soon as it
    arrives, so it can be watched during a run. The file is emptied at the start
    of every run. Pass None to skip it.
    """
    resolved_mode = (mode or os.getenv("LLM_MODE", "fake")).strip().lower()
    catalog: Catalog = load_catalog(catalog_path)
    cases = load_eval_cases(letters_path)
    agent = create_reader(catalog, mode=resolved_mode, model_name=model_name)
    semaphore = asyncio.Semaphore(max(1, concurrency))
    model_label = getattr(agent.model, "model_name", None) or resolved_mode  # e.g. qwen/qwen3.8-27b

    responses_file = Path(responses_path) if responses_path else None
    if responses_file:
        responses_file.parent.mkdir(parents=True, exist_ok=True)
        responses_file.write_text("", encoding="utf-8")  # fresh for every run

    def _log_response(case: EvalCase, attempts: int, started: float, reading: Reading | None,
                      error: Exception | None = None) -> None:
        """Append one letter's model answer (or final error) to responses.jsonl."""
        if not responses_file:
            return
        row = {
            "case_ref": case.case_ref,
            "tag": case.tag,
            "child": case.child,
            "body": case.body,
            "expected_decision": case.expected_decision,
            "expected_sku": case.expected_sku,
            "correct": is_case_correct(case, reading) if reading else False,
            "mode": resolved_mode,
            "model": model_label,
            "prompt_version": PROMPT_VERSION,
            "attempts": attempts,
            "duration_ms": int((time.monotonic() - started) * 1000),
            # The answer after read_letter's code checks (catalog, confidence, one candidate).
            "reading": reading.model_dump() if reading else None,
            "error": f"{type(error).__name__}: {error}" if error else None,
        }
        with responses_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    async def _eval_one(case: EvalCase) -> tuple[str, Reading]:
        letter = LetterInput(case_ref=case.case_ref, child=case.child, body=case.body)
        async with semaphore:
            started = time.monotonic()
            for attempt in range(max_retries + 1):
                try:
                    reading = await read_letter(agent, letter, catalog)
                    _log_response(case, attempt + 1, started, reading)
                    return case.case_ref, reading
                except _TRANSIENT_MODEL_ERRORS as exc:
                    if attempt >= max_retries:
                        _log_response(case, attempt + 1, started, None, exc)
                        raise
                    retry_after = getattr(exc, "retry_after", None) or 0
                    await asyncio.sleep(max(float(retry_after), float(2**attempt)))
        raise AssertionError("unreachable")

    pairs = await asyncio.gather(*(_eval_one(c) for c in cases))
    return summarize_results(cases, dict(pairs), mode=resolved_mode)


def compare_evals(current: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
    """Diff two eval reports to highlight improvements and regressions."""
    prev_by_ref = {r["case_ref"]: r for r in previous.get("results", [])}
    curr_by_ref = {r["case_ref"]: r for r in current.get("results", [])}

    improved: list[str] = []
    regressed: list[str] = []
    for ref, curr in curr_by_ref.items():
        prev = prev_by_ref.get(ref)
        if not prev:
            continue
        if not prev["correct"] and curr["correct"]:
            improved.append(ref)
        elif prev["correct"] and not curr["correct"]:
            regressed.append(ref)

    return {
        "previous_timestamp": previous.get("timestamp"),
        "previous_prompt_version": previous.get("prompt_version"),
        "previous_mode": previous.get("mode"),
        "previous_accuracy": previous.get("accuracy", 0.0),
        "accuracy_delta": round(
            float(current["accuracy"]) - float(previous.get("accuracy", 0.0)), 4
        ),
        "improved": improved,
        "regressed": regressed,
    }


def find_latest_result(results_dir: Path = DEFAULT_RESULTS_DIR) -> Path | None:
    """Return the most recent saved eval JSON file, or None."""
    if not results_dir.exists():
        return None
    files = sorted(results_dir.glob("*.json"))
    return files[-1] if files else None


def save_eval_result(report: dict[str, Any], results_dir: Path = DEFAULT_RESULTS_DIR) -> Path:
    """Write an eval report to evals/results/<timestamp>-<mode>-<prompt_version>.json."""
    results_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    filename = f"{stamp}-{report['mode']}-{report['prompt_version']}.json"
    out_path = results_dir / filename
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return out_path


def format_eval_report(
    report: dict[str, Any],
    comparison: dict[str, Any] | None = None,
) -> str:
    """Format accuracy, per-tag scores, confusion table, misses, and diff."""
    lines = [
        f"Eval ({report['mode']}, prompt {report['prompt_version']}): "
        f"{report['correct']}/{report['total']} ({report['accuracy'] * 100:.1f}%)",
        "",
        "Per-tag accuracy:",
    ]
    for tag, stats in report["by_tag"].items():
        lines.append(
            f"  {tag:<24} {stats['correct']:>2}/{stats['total']:<2} "
            f"({stats['accuracy'] * 100:5.1f}%)"
        )

    lines.append("")
    lines.append("Confusion matrix (rows=expected, cols=predicted):")
    lines.append(f"  {'expected \\ pred':<16} {'grant':>7} {'refuse':>7} {'ask_elf':>8}")
    for exp in DECISIONS:
        row = report["confusion"][exp]
        lines.append(
            f"  {exp:<16} {row['grant']:>7} {row['refuse']:>7} {row['ask_elf']:>8}"
        )

    if report["misses"]:
        lines.append("")
        lines.append(f"Misses ({len(report['misses'])}):")
        for miss in report["misses"]:
            exp_str = f"{miss['expected_decision']}({miss['expected_sku'] or '-'})"
            pred_str = f"{miss['predicted_decision']}({miss['predicted_sku'] or '-'})"
            lines.append(
                f"  {miss['case_ref']} [{miss['tag']}]: expected {exp_str}, "
                f"got {pred_str} — {miss['reason']}"
            )

    if comparison is not None:
        delta_pct = comparison["accuracy_delta"] * 100
        sign = "+" if delta_pct >= 0 else ""
        lines.append("")
        lines.append(
            f"Compare vs {comparison['previous_mode']} ({comparison['previous_prompt_version']}): "
            f"{sign}{delta_pct:.1f}% "
            f"(improved={len(comparison['improved'])}, regressed={len(comparison['regressed'])})"
        )
        if comparison["improved"]:
            lines.append(f"  Improved:  {', '.join(comparison['improved'])}")
        if comparison["regressed"]:
            lines.append(f"  Regressed: {', '.join(comparison['regressed'])}")

    return "\n".join(lines)

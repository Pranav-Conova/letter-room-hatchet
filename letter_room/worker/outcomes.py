"""Idempotent outcomes.jsonl writer read by digest.py."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Literal

_OUTCOME_LOCK = threading.Lock()


def clear_outcomes(logs_dir: Path) -> None:
    """Reset outcomes.jsonl before a fresh pack run."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    with _OUTCOME_LOCK:
        (logs_dir / "outcomes.jsonl").write_text("", encoding="utf-8")


def record_outcome(logs_dir: Path, case_ref: str, outcome: Literal["booked", "refused"]) -> None:
    """Append {case_ref, outcome} once per case_ref to outcomes.jsonl.

    Safe across task retries: if case_ref already has an outcome recorded,
    no duplicate or conflicting line is written.
    """
    logs_dir.mkdir(parents=True, exist_ok=True)
    path = logs_dir / "outcomes.jsonl"
    with _OUTCOME_LOCK:
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                if json.loads(line).get("case_ref") == case_ref:
                    return
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"case_ref": case_ref, "outcome": outcome}) + "\n")

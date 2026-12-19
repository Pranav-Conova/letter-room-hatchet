"""Run the 36-letter reading evaluation and optionally compare with the previous run.

Examples:
    .venv/Scripts/python scripts/run_eval.py
    .venv/Scripts/python scripts/run_eval.py --mode groq --compare last
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

from letter_room.catalog import DEFAULT_CATALOG_PATH
from letter_room.evals import (
    DEFAULT_EVAL_LETTERS,
    DEFAULT_RESPONSES_PATH,
    DEFAULT_RESULTS_DIR,
    compare_evals,
    find_latest_result,
    format_eval_report,
    run_eval,
    save_eval_result,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Score the Letter Room reader on evals/letters.jsonl")
    ap.add_argument("--letters", type=Path, default=DEFAULT_EVAL_LETTERS)
    ap.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH)
    ap.add_argument("--mode", default=os.getenv("LLM_MODE", "fake"), choices=["fake", "groq"])
    ap.add_argument("--model", default=None, help="Override GROQ_MODEL (e.g. qwen/qwen3.8-27b)")
    ap.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR)
    ap.add_argument("--compare", help="Pass 'last' or a path to an earlier results JSON")
    ap.add_argument("--concurrency", type=int, default=1,
                    help="letters read at the same time (default 1; raise carefully on Groq's free tier)")
    ap.add_argument("--responses", type=Path, default=DEFAULT_RESPONSES_PATH,
                    help="JSONL file with each letter's model answer; emptied at the start of every run")
    ap.add_argument("--no-save", action="store_true")
    args = ap.parse_args(argv)

    previous_report = None
    if args.compare:
        prev_path = (
            find_latest_result(args.results_dir)
            if args.compare == "last"
            else Path(args.compare)
        )
        if prev_path and prev_path.exists():
            previous_report = json.loads(prev_path.read_text(encoding="utf-8"))

    report = asyncio.run(
        run_eval(
            letters_path=args.letters,
            catalog_path=args.catalog,
            mode=args.mode,
            model_name=args.model,
            concurrency=args.concurrency,
            responses_path=args.responses,
        )
    )
    comparison = compare_evals(report, previous_report) if previous_report else None
    print(format_eval_report(report, comparison))

    if not args.no_save:
        saved = save_eval_result(report, args.results_dir)
        print(f"\nSaved results to {saved}")
    print(f"Model answers per letter: {args.responses}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

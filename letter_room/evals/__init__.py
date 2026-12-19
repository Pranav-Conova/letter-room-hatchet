"""Evaluation runner and scoring helpers for The Letter Room."""

from .runner import (
    DEFAULT_EVAL_LETTERS,
    DEFAULT_RESPONSES_PATH,
    DEFAULT_RESULTS_DIR,
    EvalCase,
    compare_evals,
    find_latest_result,
    format_eval_report,
    is_case_correct,
    load_eval_cases,
    run_eval,
    save_eval_result,
    summarize_results,
)

__all__ = [
    "DEFAULT_EVAL_LETTERS",
    "DEFAULT_RESPONSES_PATH",
    "DEFAULT_RESULTS_DIR",
    "EvalCase",
    "compare_evals",
    "find_latest_result",
    "format_eval_report",
    "is_case_correct",
    "load_eval_cases",
    "run_eval",
    "save_eval_result",
    "summarize_results",
]

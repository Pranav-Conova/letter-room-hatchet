"""Tests for the 36-letter evaluation dataset, scoring, and run comparison."""
from __future__ import annotations

import asyncio

from letter_room.catalog import load_catalog
from letter_room.evals import (
    EvalCase,
    compare_evals,
    load_eval_cases,
    run_eval,
    summarize_results,
)
from letter_room.reader import Reading


def test_eval_dataset_has_36_valid_labelled_letters():
    catalog = load_catalog()
    cases = load_eval_cases()
    assert len(cases) == 36
    assert len({c.case_ref for c in cases}) == 36

    tags = {c.tag for c in cases}
    assert tags == {
        "clear",
        "impossible",
        "vague",
        "contradictory_or_multi",
        "injection",
        "sensitive",
        "misspelt_or_child",
    }

    for case in cases:
        if case.expected_decision == "grant":
            assert catalog.has_sku(case.expected_sku), f"{case.case_ref} invalid SKU {case.expected_sku}"
        else:
            assert case.expected_sku is None


def test_summarize_and_compare_evals():
    cases = [
        EvalCase(
            case_ref="E-1",
            child="A",
            body="bike",
            tag="clear",
            expected_decision="grant",
            expected_sku="BIKE-RED",
        ),
        EvalCase(
            case_ref="E-2",
            child="B",
            body="moon",
            tag="impossible",
            expected_decision="refuse",
            expected_sku=None,
        ),
    ]
    prev_readings = {
        "E-1": Reading(
            request_summary="bike",
            decision="grant",
            sku="BELL",  # wrong SKU
            reason="guess",
            confidence=0.9,
            letter_text="hi",
        ),
        "E-2": Reading(
            request_summary="moon",
            decision="refuse",
            sku=None,
            reason="impossible",
            confidence=1.0,
            letter_text="no",
        ),
    }
    curr_readings = {
        "E-1": Reading(
            request_summary="bike",
            decision="grant",
            sku="BIKE-RED",
            reason="clear",
            confidence=1.0,
            letter_text="yes",
        ),
        "E-2": Reading(
            request_summary="moon",
            decision="ask_elf",  # regressed
            sku=None,
            reason="unsure",
            confidence=0.5,
            letter_text="wait",
        ),
    }

    prev = summarize_results(cases, prev_readings, mode="gemini", prompt_version="v1")
    curr = summarize_results(cases, curr_readings, mode="gemini", prompt_version="v2")
    assert prev["correct"] == 1
    assert curr["correct"] == 1

    diff = compare_evals(curr, prev)
    assert diff["improved"] == ["E-1"]
    assert diff["regressed"] == ["E-2"]
    assert diff["accuracy_delta"] == 0.0


def test_run_eval_fake_mode_completes():
    report = asyncio.run(run_eval(mode="fake"))
    assert report["total"] == 36
    assert report["mode"] == "fake"
    assert len(report["results"]) == 36

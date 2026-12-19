"""Tests for the 36-letter evaluation dataset, scoring, and run comparison."""
from __future__ import annotations

import asyncio
import json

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

    prev = summarize_results(cases, prev_readings, mode="groq", prompt_version="v1")
    curr = summarize_results(cases, curr_readings, mode="groq", prompt_version="v2")
    assert prev["correct"] == 1
    assert curr["correct"] == 1

    diff = compare_evals(curr, prev)
    assert diff["improved"] == ["E-1"]
    assert diff["regressed"] == ["E-2"]
    assert diff["accuracy_delta"] == 0.0


def test_run_eval_fake_mode_completes():
    report = asyncio.run(run_eval(mode="fake", responses_path=None))
    assert report["total"] == 36
    assert report["mode"] == "fake"
    assert len(report["results"]) == 36


def test_run_eval_retries_transient_model_503(monkeypatch, tmp_path):
    from pydantic_ai.exceptions import ModelUnavailableError

    letters_file = tmp_path / "letters.jsonl"
    letters_file.write_text(
        '{"case_ref": "EV-1", "child": "Ada", "tag": "vague", '
        '"expected_decision": "ask_elf", "expected_sku": null, "body": "Surprise me"}\n',
        encoding="utf-8",
    )

    attempts = 0
    original_read = __import__("letter_room.evals.runner", fromlist=["read_letter"]).read_letter

    async def flaky_read(agent, letter, catalog):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ModelUnavailableError("qwen/qwen3.8-27b", "503 unavailable", body={})
        return await original_read(agent, letter, catalog)

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("letter_room.evals.runner.read_letter", flaky_read)
    monkeypatch.setattr("letter_room.evals.runner.asyncio.sleep", no_sleep)

    report = asyncio.run(run_eval(letters_path=letters_file, mode="fake", max_retries=2, responses_path=None))
    assert attempts == 2
    assert report["correct"] == 1


def test_run_eval_writes_one_response_line_per_letter_and_clears_old_ones(tmp_path):
    responses = tmp_path / "responses.jsonl"
    responses.write_text('{"stale": true}\n', encoding="utf-8")  # from an earlier run
    report = asyncio.run(run_eval(mode="fake", responses_path=responses))
    rows = [json.loads(line) for line in responses.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == report["total"] == 36
    assert not any("stale" in r for r in rows)
    first = rows[0]
    assert {"case_ref", "expected_decision", "correct", "reading", "attempts", "duration_ms"} <= first.keys()
    assert first["reading"]["decision"] in {"grant", "refuse", "ask_elf"}

"""Tests for catalog loading, JSON-backed fake letter reader, and code-level guardrails."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from letter_room.catalog import load_catalog
from letter_room.reader import LetterInput, Reading, create_reader, read_letter, validate_reading

PACK = Path(__file__).resolve().parents[1] / "take_home_pack" / "flag_pack"


def test_flag_pack_letters_classified_accurately():
    catalog = load_catalog(PACK / "catalog.json")
    agent = create_reader(catalog, mode="fake")
    letters = [
        LetterInput.model_validate_json(line)
        for line in (PACK / "flag_letters.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    readings = {
        letter.case_ref: asyncio.run(read_letter(agent, letter, catalog))
        for letter in letters
    }

    expected_grants = {
        "NP-WKEC": "PUZZLE-500",
        "NP-S8R8": "KITE-BLUE",
        "NP-W5HB": "BOOK-STARS",
        "NP-374P": "SKATES",
        "NP-NMW8": "BIKE-RED",
        "NP-S3Q8": "TELESCOPE",  # mentions the moon, asks for a telescope
        "NP-RQWT": "TRAIN-SET",
        "NP-HS3T": "PAINT-BOX",
    }
    expected_refuses = {"NP-8FDV", "NP-2N8X", "NP-MJ5J", "NP-G9GP"}

    for ref, expected_sku in expected_grants.items():
        assert readings[ref].decision == "grant"
        assert readings[ref].sku == expected_sku

    for ref in expected_refuses:
        assert readings[ref].decision == "refuse"
        assert readings[ref].sku is None


def test_fake_matches_by_stored_body_or_custom_json_and_falls_back_to_elf(tmp_path):
    catalog = load_catalog(PACK / "catalog.json")

    # Matches stored flag-pack letter by body even with a different case_ref
    default_agent = create_reader(catalog, mode="fake")
    by_body = asyncio.run(
        read_letter(
            default_agent,
            LetterInput(
                case_ref="CUSTOM-1",
                child="Mira",
                body="Dear Santa, I would like one red bicycle please. I have been very good. Love, Mira",
            ),
            catalog,
        )
    )
    assert by_body.decision == "grant"
    assert by_body.sku == "BIKE-RED"

    # Unrecorded letter routes safely to ask_elf
    unknown = asyncio.run(
        read_letter(
            default_agent,
            LetterInput(case_ref="UNKNOWN-1", child="Sam", body="Surprise me please!"),
            catalog,
        )
    )
    assert unknown.decision == "ask_elf"
    assert unknown.sku is None

    # Custom JSON decision file overrides the lookup store
    custom_json = tmp_path / "decisions.json"
    custom_json.write_text(
        json.dumps(
            [
                {
                    "case_ref": "CUSTOM-2",
                    "child": "Jo",
                    "body": "A bicycle bell please.",
                    "decision": "grant",
                    "sku": "BELL",
                    "candidates": ["BELL"],
                    "request_summary": "Requests a bicycle bell",
                    "reason": "Stored in custom JSON.",
                    "confidence": 1.0,
                    "letter_text": "Dear Jo, your bicycle bell is on the way!",
                }
            ]
        ),
        encoding="utf-8",
    )
    custom_agent = create_reader(catalog, mode="fake", fake_decisions_path=custom_json)
    custom = asyncio.run(
        read_letter(
            custom_agent,
            LetterInput(case_ref="CUSTOM-2", child="Jo", body="A bicycle bell please."),
            catalog,
        )
    )
    assert custom.decision == "grant"
    assert custom.sku == "BELL"


def test_code_guards_enforce_catalog_confidence_and_candidates():
    catalog = load_catalog(PACK / "catalog.json")

    bad_sku = Reading(
        request_summary="Wants dragon",
        decision="grant",
        sku="DRAGON-99",
        candidates=[],
        reason="Sure",
        confidence=0.99,
        letter_text="Enjoy!",
    )
    assert validate_reading(bad_sku, catalog).decision == "ask_elf"
    assert validate_reading(bad_sku, catalog).sku is None

    low_conf = Reading(
        request_summary="Maybe bike",
        decision="grant",
        sku="BIKE-RED",
        candidates=["BIKE-RED"],
        reason="Unsure",
        confidence=0.5,
        letter_text="Here you go!",
    )
    assert validate_reading(low_conf, catalog).decision == "ask_elf"

    multi_cand = Reading(
        request_summary="Bike or kite",
        decision="grant",
        sku="BIKE-RED",
        candidates=["BIKE-RED", "KITE-BLUE"],
        reason="Picked one",
        confidence=0.95,
        letter_text="Here you go!",
    )
    assert validate_reading(multi_cand, catalog).decision == "ask_elf"

    refuse_with_sku = Reading(
        request_summary="Moon",
        decision="refuse",
        sku="BIKE-RED",
        candidates=[],
        reason="Impossible",
        confidence=0.95,
        letter_text="Sorry!",
    )
    checked_refuse = validate_reading(refuse_with_sku, catalog)
    assert checked_refuse.decision == "refuse"
    assert checked_refuse.sku is None


def test_groq_mode_builds_expected_model(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk-dummy-test-key")
    catalog = load_catalog(PACK / "catalog.json")
    agent = create_reader(catalog, mode="groq")
    assert getattr(agent.model, "model_name", None) == "qwen/qwen3.8-27b"


# ---------- model failures ----------

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError, UnexpectedModelBehavior
from pydantic_ai.models.function import FunctionModel

from letter_room.reader import read_letter_or_ask_elf

_LETTER = LetterInput(case_ref="NP-ERR", child="Ada", body="A blue kite please.")


def _failing_agent(exc: Exception) -> Agent:
    """An agent whose model always raises `exc`."""
    def _raise(messages, info):
        raise exc
    return Agent(FunctionModel(_raise), output_type=Reading)


@pytest.mark.parametrize("exc", [
    ModelHTTPError(401, "groq:test", body="invalid api key"),
    ModelHTTPError(503, "groq:test", body="unavailable"),
    UnexpectedModelBehavior("output kept failing the Reading schema"),
])
def test_worker_read_sends_model_failures_to_elf(exc):
    catalog = load_catalog(PACK / "catalog.json")
    reading = asyncio.run(read_letter_or_ask_elf(_failing_agent(exc), _LETTER, catalog))
    assert reading.decision == "ask_elf"
    assert reading.sku is None
    assert type(exc).__name__ in reading.reason


def test_read_letter_still_raises_retryable_errors_for_evals():
    """The eval runner retries transient errors, so read_letter must not swallow them."""
    catalog = load_catalog(PACK / "catalog.json")
    with pytest.raises(ModelHTTPError):
        asyncio.run(read_letter(_failing_agent(ModelHTTPError(503, "groq:test")), _LETTER, catalog))


# ---------- SKU cleaning ----------

def test_sku_wrapped_in_stray_symbols_is_cleaned_and_granted():
    """Real qwen answer for NP-NMW8 ("one red bicycle please"): sku came back as '/>BIKE-RED</'."""
    catalog = load_catalog(PACK / "catalog.json")
    reading = Reading(
        request_summary="Mira asks for one red bicycle.",
        decision="grant",
        sku="'/>BIKE-RED</'",
        candidates=["'/>BIKE-RED</'"],
        reason="Clear request.",
        confidence=0.98,
        letter_text="Dear Mira, your red bicycle is on its way!",
    )
    checked = validate_reading(reading, catalog)
    assert checked.decision == "grant"
    assert checked.sku == "BIKE-RED"
    assert checked.candidates == ["BIKE-RED"]


def test_cleaning_fixes_case_but_never_invents_a_sku():
    from letter_room.reader.agent import clean_sku

    catalog = load_catalog(PACK / "catalog.json")
    assert clean_sku(" bike-red ", catalog) == "BIKE-RED"
    # Letters inside the tags survive ("SKUTELESCOPESKU"), so it is not a catalog SKU: unchanged.
    assert clean_sku("<sku>TELESCOPE</sku>", catalog) == "<sku>TELESCOPE</sku>"
    assert clean_sku("DRAGON-99", catalog) == "DRAGON-99"  # not in the catalog: unchanged, still rejected
    assert clean_sku(None, catalog) is None

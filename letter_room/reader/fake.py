"""JSON-backed FunctionModel for keyless runs (`LLM_MODE=fake`)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from letter_room.reader.models import Reading

DEFAULT_FAKE_DECISIONS_PATH = Path(__file__).with_name("fake_decisions.json")

_CASE_REF_RE = re.compile(r"<case_ref>(.*?)</case_ref>", re.DOTALL)
_CHILD_RE = re.compile(r"<child>(.*?)</child>", re.DOTALL)
_BODY_RE = re.compile(r"<untrusted_letter>(.*?)</untrusted_letter>", re.DOTALL)


def load_fake_decisions(path: Path | str | None = None) -> tuple[dict[str, Reading], dict[str, Reading]]:
    """Load stored letter -> Reading mappings indexed by case_ref and body text."""
    resolved = Path(
        path or os.getenv("LETTER_ROOM_FAKE_DECISIONS") or DEFAULT_FAKE_DECISIONS_PATH
    )
    rows = json.loads(resolved.read_text(encoding="utf-8"))
    by_case_ref: dict[str, Reading] = {}
    by_body: dict[str, Reading] = {}
    for row in rows:
        reading = Reading.model_validate(row)
        if row.get("case_ref"):
            by_case_ref[str(row["case_ref"]).strip()] = reading
        if row.get("body"):
            by_body[str(row["body"]).strip()] = reading
    return by_case_ref, by_body


def _extract_letter_fields(messages: list[ModelMessage]) -> tuple[str, str, str]:
    """Pull case_ref, child, and body from the latest user prompt."""
    prompt_text = ""
    for msg in reversed(messages):
        if isinstance(msg, ModelRequest):
            for part in reversed(msg.parts):
                if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                    prompt_text = part.content
                    break
            if prompt_text:
                break

    ref_match = _CASE_REF_RE.search(prompt_text)
    child_match = _CHILD_RE.search(prompt_text)
    body_match = _BODY_RE.search(prompt_text)
    case_ref = ref_match.group(1).strip() if ref_match else ""
    child = child_match.group(1).strip() if child_match else "friend"
    body = body_match.group(1).strip() if body_match else prompt_text.strip()
    return case_ref, child, body


def lookup_fake_reading(
    case_ref: str,
    child: str,
    body: str,
    by_case_ref: dict[str, Reading],
    by_body: dict[str, Reading],
) -> Reading:
    """Return the stored Reading for a letter, or ask an Elf when unrecorded."""
    if case_ref in by_case_ref:
        return by_case_ref[case_ref]
    body_key = body.strip()
    if body_key in by_body:
        return by_body[body_key]
    return Reading(
        request_summary="Unrecorded letter in fake decision store",
        decision="ask_elf",
        sku=None,
        candidates=[],
        reason="No stored decision found in fake_decisions.json; routing to Elf.",
        confidence=0.0,
        letter_text=(
            f"Dear {child}, one of our elves is reading your letter carefully "
            "and will write back to you soon."
        ),
    )


def build_fake_model(decisions_path: Path | str | None = None) -> FunctionModel:
    """Wrap stored JSON letter decisions in a Pydantic AI FunctionModel."""
    by_case_ref, by_body = load_fake_decisions(decisions_path)

    def _run(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        case_ref, child, body = _extract_letter_fields(messages)
        reading = lookup_fake_reading(case_ref, child, body, by_case_ref, by_body)
        if info.output_tools:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=info.output_tools[0].name,
                        args=reading.model_dump(),
                    )
                ]
            )
        return ModelResponse(parts=[TextPart(reading.model_dump_json())])

    return FunctionModel(_run, model_name="fake-letter-reader")

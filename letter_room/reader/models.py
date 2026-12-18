"""Input and structured output models for reading children's letters."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Decision = Literal["grant", "refuse", "ask_elf"]


class LetterInput(BaseModel):
    """Workflow input representing one child's letter."""

    case_ref: str = Field(min_length=1)
    child: str = Field(min_length=1)
    body: str = Field(min_length=1)


class Reading(BaseModel):
    """Structured reading produced by the LLM (and validated in code)."""

    request_summary: str
    decision: Decision
    sku: str | None = None
    candidates: list[str] = Field(default_factory=list)
    reason: str
    confidence: float = Field(ge=0.0, le=1.0)
    letter_text: str

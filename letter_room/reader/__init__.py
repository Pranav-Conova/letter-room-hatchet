"""Letter reading agent, structured output models, and JSON-backed fake model."""

from .agent import CONFIDENCE_THRESHOLD, PROMPT_VERSION, create_reader, format_letter_prompt, read_letter, read_letter_or_ask_elf, validate_reading
from .fake import build_fake_model, load_fake_decisions, lookup_fake_reading
from .models import Decision, LetterInput, Reading

__all__ = [
    "CONFIDENCE_THRESHOLD",
    "Decision",
    "LetterInput",
    "PROMPT_VERSION",
    "Reading",
    "build_fake_model",
    "create_reader",
    "format_letter_prompt",
    "load_fake_decisions",
    "lookup_fake_reading",
    "read_letter",
    "read_letter_or_ask_elf",
    "validate_reading",
]

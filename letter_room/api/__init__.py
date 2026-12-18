"""FastAPI API package for The Elf's Desk."""

from .app import CreateLetterRequest, DecisionRequest, create_app

__all__ = ["CreateLetterRequest", "DecisionRequest", "create_app"]

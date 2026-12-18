"""Hatchet v2 client factory for worker and pack runner."""
from __future__ import annotations

import os
from pathlib import Path

from hatchet_sdk import Hatchet

DEFAULT_TOKEN_FILE = Path(__file__).resolve().parents[2] / ".hatchet" / "hatchet.token"


def _load_token_from_file() -> None:
    """Populate HATCHET_CLIENT_TOKEN from a local token file when unset."""
    if os.getenv("HATCHET_CLIENT_TOKEN"):
        return
    token_path = Path(os.getenv("HATCHET_CLIENT_TOKEN_FILE") or DEFAULT_TOKEN_FILE)
    if not token_path.exists():
        return
    token = token_path.read_text(encoding="utf-8").strip()
    if token:
        os.environ["HATCHET_CLIENT_TOKEN"] = token
        os.environ.setdefault("HATCHET_CLIENT_TLS_STRATEGY", "none")


def create_hatchet(*, embedded: bool = False) -> Hatchet:
    """Create a Hatchet client from env/token-file or embedded mode."""
    use_embedded = embedded or os.getenv("HATCHET_EMBEDDED", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if use_embedded:
        return Hatchet.from_embedded()
    _load_token_from_file()
    return Hatchet()

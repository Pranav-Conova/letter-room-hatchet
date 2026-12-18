"""Hatchet v2 client factory for worker and pack runner."""
from __future__ import annotations

import os

from hatchet_sdk import Hatchet


def create_hatchet(*, embedded: bool = False) -> Hatchet:
    """Create a Hatchet client from HATCHET_CLIENT_TOKEN or embedded mode."""
    use_embedded = embedded or os.getenv("HATCHET_EMBEDDED", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if use_embedded:
        return Hatchet.from_embedded()
    return Hatchet()

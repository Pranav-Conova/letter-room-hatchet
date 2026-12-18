"""Catalog loader and SKU validation helpers."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CATALOG_PATH = (
    Path(__file__).resolve().parents[1] / "take_home_pack" / "flag_pack" / "catalog.json"
)


@dataclass(frozen=True)
class CatalogItem:
    """One toy entry from catalog.json."""

    sku: str
    name: str
    stock: int


@dataclass(frozen=True)
class Catalog:
    """In-memory view of the toy catalog for prompting and validation."""

    pack_id: str
    items: tuple[CatalogItem, ...]
    by_sku: dict[str, CatalogItem]

    def has_sku(self, sku: str | None) -> bool:
        """Return True when sku exists in this catalog."""
        return bool(sku and sku in self.by_sku)

    def get(self, sku: str) -> CatalogItem | None:
        """Return the CatalogItem for sku, or None if missing."""
        return self.by_sku.get(sku)

    def prompt_summary(self) -> str:
        """Format all catalog SKUs and names for the LLM instructions."""
        return "\n".join(f"- {item.sku}: {item.name}" for item in self.items)


def load_catalog(path: Path | str | None = None) -> Catalog:
    """Load catalog.json from path, LETTER_ROOM_CATALOG, or the flag pack default."""
    resolved = Path(path or os.getenv("LETTER_ROOM_CATALOG") or DEFAULT_CATALOG_PATH)
    raw = json.loads(resolved.read_text(encoding="utf-8"))
    items = tuple(
        CatalogItem(sku=row["sku"], name=row["name"], stock=int(row["stock"]))
        for row in raw["items"]
    )
    return Catalog(
        pack_id=raw["pack_id"],
        items=items,
        by_sku={item.sku: item for item in items},
    )

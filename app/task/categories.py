"""Category table for the CATEGORIZE state (config/categories.yaml)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

DEFAULT_CATEGORIES_PATH = Path(__file__).resolve().parents[2] / "config" / "categories.yaml"
_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
FALLBACK_ID = "other"


class CategoryConfigError(ValueError):
    """config/categories.yaml is missing or malformed."""


@dataclass(frozen=True)
class Category:
    id: str
    label: str


@dataclass(frozen=True)
class Categories:
    items: tuple[Category, ...]

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(c.id for c in self.items)

    def __contains__(self, category_id: object) -> bool:
        return category_id in self.ids

    def label(self, category_id: str) -> str:
        for c in self.items:
            if c.id == category_id:
                return c.label
        raise KeyError(category_id)


def load_categories(path: Path | None = None, lang: str = "ja") -> Categories:
    path = path or DEFAULT_CATEGORIES_PATH
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise CategoryConfigError(f"cannot read {path.name}") from e
    raw = data.get("categories") if isinstance(data, dict) else None
    if not isinstance(raw, list) or not raw:
        raise CategoryConfigError("categories must be a non-empty list")
    items: list[Category] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise CategoryConfigError("each category must be a mapping")
        cid = entry.get("id")
        if not isinstance(cid, str) or not _ID_RE.match(cid):
            raise CategoryConfigError("category id must match [a-z][a-z0-9_]*")
        labels = entry.get("labels") or {}
        if not isinstance(labels, dict):
            raise CategoryConfigError(f"labels of {cid} must be a mapping")
        label = labels.get(lang, entry.get("label"))
        if not isinstance(label, str) or not label.strip():
            raise CategoryConfigError(f"category {cid} has no label")
        items.append(Category(id=cid, label=label.strip()))
    ids = [c.id for c in items]
    if len(set(ids)) != len(ids):
        raise CategoryConfigError("duplicate category id")
    if FALLBACK_ID not in ids:
        raise CategoryConfigError(f"a '{FALLBACK_ID}' category is required")
    return Categories(items=tuple(items))

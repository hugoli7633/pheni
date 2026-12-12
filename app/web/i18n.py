"""UI text, one YAML file per language under app/web/locales/.

ja.yaml is the complete base; another language file only needs the keys it
translates, the rest falls back to Japanese.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

LOCALES_DIR = Path(__file__).resolve().parent / "locales"
BASE_LANG = "ja"


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _read(lang: str) -> dict[str, Any] | None:
    path = LOCALES_DIR / f"{lang}.yaml"
    if not path.is_file():
        return None
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"locale file {path.name} must be a mapping")
    return data


def load_locale(lang: str = BASE_LANG) -> dict[str, Any]:
    base = _read(BASE_LANG)
    if base is None:
        raise FileNotFoundError("app/web/locales/ja.yaml is missing")
    if lang == BASE_LANG:
        return base
    over = _read(lang)
    return base if over is None else _merge(base, over)

"""UI text, one YAML file per language under app/web/locales/.

ja.yaml is the base. Every supported language (app.config.SUPPORTED_LANGS)
has a complete file with exactly the same keys and placeholders (enforced by
tests/unit/test_web_static.py); merging over ja.yaml is only a safety net.
"""

from __future__ import annotations

from collections.abc import Sequence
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


def negotiate_lang(header: str | None, supported: Sequence[str], default: str) -> str:
    """Pick a supported language from an Accept-Language header.

    Only the primary subtag counts ("zh-TW" -> "zh", "ja-JP" -> "ja"). The
    highest q wins; ties go to the earlier entry. Anything unclear -> default.
    """
    if not header or len(header) > 512:
        return default
    best: tuple[float, int, str] | None = None
    for pos, part in enumerate(header.split(",")):
        fields = part.strip().split(";")
        primary = fields[0].strip().split("-", 1)[0].lower()
        if primary not in supported:
            continue
        q = 1.0
        for param in fields[1:]:
            key, _, value = param.strip().partition("=")
            if key.strip().lower() == "q":
                try:
                    q = float(value)
                except ValueError:
                    q = 0.0
        if not 0.0 < q <= 1.0:
            continue
        cand = (-q, pos, primary)
        if best is None or cand < best:
            best = cand
    return best[2] if best else default

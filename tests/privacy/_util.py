"""Shared helpers for privacy tests (PROTECTED)."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_DIR = REPO_ROOT / "app"

# How a log line starts: "2026-12-22 14:05:09,123", or a Japan-time hour with
# nothing finer, "2026-12-22T14:00+09:00". No other field may stand there.
LOG_TIME_RE = r"(?:\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}|\d{4}-\d\d-\d\dT\d\d:00\+09:00)"


def app_python_files() -> Iterator[Path]:
    yield from sorted(APP_DIR.rglob("*.py"))


def rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            mods.add(node.module)
    return mods


def string_literals(path: Path) -> Iterator[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value


def deep_strings(obj: object, _seen: set[int] | None = None, _depth: int = 0) -> Iterator[str]:
    """Every str/bytes reachable from obj through attributes and containers."""
    seen = _seen if _seen is not None else set()
    if id(obj) in seen or _depth > 12:
        return
    seen.add(id(obj))
    if isinstance(obj, str):
        yield obj
        return
    if isinstance(obj, bytes | bytearray):
        yield bytes(obj).decode("latin-1")
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from deep_strings(k, seen, _depth + 1)
            yield from deep_strings(v, seen, _depth + 1)
        return
    if isinstance(obj, list | tuple | set | frozenset):
        for v in obj:
            yield from deep_strings(v, seen, _depth + 1)
        return
    if callable(obj) and not hasattr(obj, "__dict__"):
        return
    attrs: dict[str, object] = {}
    if hasattr(obj, "__dict__"):
        attrs.update(vars(obj))
    for cls in type(obj).__mro__:
        for slot in getattr(cls, "__slots__", ()):
            if hasattr(obj, slot):
                attrs[slot] = getattr(obj, slot)
    for v in attrs.values():
        if isinstance(v, type) or callable(v) and not hasattr(v, "__dict__"):
            continue
        yield from deep_strings(v, seen, _depth + 1)

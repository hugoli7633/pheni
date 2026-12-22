"""The README layout blocks must stay identical.

README.zh.md keeps the English layout block verbatim; this guard makes sure
the two files do not drift apart. When the layout changes on purpose, update
both READMEs together.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _read(name: str) -> str:
    return (REPO_ROOT / name).read_text(encoding="utf-8")


def _layout_block(text: str) -> str:
    """The fenced block right after the Layout / 目录结构 heading."""
    match = re.search(r"^## (?:Layout|目录结构)\n+```\n(.*?)```", text, re.DOTALL | re.MULTILINE)
    assert match is not None, "layout block not found"
    return match.group(1)


def test_readme_layout_blocks_match():
    """The zh file keeps the English layout block verbatim; they must not drift."""
    assert _layout_block(_read("README.md")) == _layout_block(_read("README.zh.md"))

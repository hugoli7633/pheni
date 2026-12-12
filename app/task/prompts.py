"""System prompts for the LLM-using states, loaded from prompts/ (public).

Lookup order for a state ``s`` in language ``lang``:

1. ``prompts/<lang>/<s>.md``
2. ``prompts/<s>.md`` (the default, written in Japanese)

A leading HTML comment (``<!-- ... -->``) is a note for human readers and is
stripped before the prompt is sent. Prompts are code-owned: member text is
never substituted into them (see :mod:`app.llm.messages`). The only template
variable is ``{{categories}}``, filled from config/categories.yaml.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.config import LANG_RE

DEFAULT_PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
PROMPT_NAMES = ("clarify", "categorize", "anonymize")

_HEADER = re.compile(r"\A\s*<!--.*?-->\s*", re.DOTALL)


class PromptNotFound(LookupError):
    pass


class PromptLoader:
    def __init__(self, root: Path | None = None, lang: str = "ja") -> None:
        if not LANG_RE.match(lang):
            raise ValueError("invalid language tag")
        self._root = root or DEFAULT_PROMPTS_DIR
        self._lang = lang
        self._cache: dict[str, str] = {}

    @property
    def lang(self) -> str:
        return self._lang

    def path_for(self, name: str) -> Path:
        if name not in PROMPT_NAMES:
            raise PromptNotFound(name)
        for candidate in (self._root / self._lang / f"{name}.md", self._root / f"{name}.md"):
            if candidate.is_file():
                return candidate
        raise PromptNotFound(name)

    def load(self, name: str) -> str:
        if name not in self._cache:
            text = self.path_for(name).read_text(encoding="utf-8")
            text = _HEADER.sub("", text, count=1).strip()
            if not text:
                raise PromptNotFound(name)
            self._cache[name] = text
        return self._cache[name]

    def preload(self) -> None:
        """Fail fast at startup if any prompt is missing."""
        for name in PROMPT_NAMES:
            self.load(name)

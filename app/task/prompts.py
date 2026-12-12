"""System prompts for the LLM-using states, loaded from prompts/ (public).

One prompt per state and language:

* Japanese (``ja``, the base language): ``prompts/ja/<s>.md`` if present,
  else ``prompts/<s>.md``.
* any other language ``lang``: ``prompts/<lang>/<s>.md`` only. There is no
  fallback to Japanese, so a member who picked Chinese never gets a Japanese
  prompt (and so a Japanese summary) by accident; :meth:`PromptLoader.preload`
  fails at startup instead.

Each (language, state) file is read once and cached for the process.

A leading HTML comment (``<!-- ... -->``) is a note for human readers and is
stripped before the prompt is sent. Prompts are code-owned: member text is
never substituted into them (see :mod:`app.llm.messages`). The only template
variable is ``{{categories}}``, filled from config/categories.yaml.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from app.config import LANG_RE

DEFAULT_PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
PROMPT_NAMES = ("clarify", "categorize", "anonymize")
BASE_PROMPT_LANG = "ja"  # prompts/<s>.md is written in this language

_HEADER = re.compile(r"\A\s*<!--.*?-->\s*", re.DOTALL)


class PromptNotFound(LookupError):
    pass


class PromptLoader:
    """Per-language prompt files, each read once and cached.

    ``lang`` is the default used when :meth:`load` is called without one.
    """

    def __init__(self, root: Path | None = None, lang: str = BASE_PROMPT_LANG) -> None:
        self._root = root or DEFAULT_PROMPTS_DIR
        self._lang = self._check_lang(lang)
        self._cache: dict[tuple[str, str], str] = {}

    @staticmethod
    def _check_lang(lang: str) -> str:
        if not LANG_RE.match(lang):
            raise ValueError("invalid language tag")
        return lang

    @property
    def lang(self) -> str:
        return self._lang

    def path_for(self, name: str, lang: str | None = None) -> Path:
        lang = self._check_lang(lang or self._lang)
        if name not in PROMPT_NAMES:
            raise PromptNotFound(name)
        candidates = [self._root / lang / f"{name}.md"]
        if lang == BASE_PROMPT_LANG:
            candidates.append(self._root / f"{name}.md")
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        raise PromptNotFound(f"{lang}/{name}")

    def load(self, name: str, lang: str | None = None) -> str:
        lang = lang or self._lang
        key = (lang, name)
        if key not in self._cache:
            text = self.path_for(name, lang).read_text(encoding="utf-8")
            text = _HEADER.sub("", text, count=1).strip()
            if not text:
                raise PromptNotFound(f"{lang}/{name}")
            self._cache[key] = text
        return self._cache[key]

    def preload(self, langs: Iterable[str] | None = None) -> None:
        """Fail fast at startup if any prompt of any given language is missing."""
        for lang in langs if langs is not None else (self._lang,):
            for name in PROMPT_NAMES:
                self.load(name, lang)

"""Never show a follow-up question that repeats an earlier one word for word.

The clarify prompt asks the model to rephrase when it must ask the same
thing again; this is the cheap code-side guard behind it. If the new
question equals an earlier one after :func:`normalize`, a short localized
lead-in is put in front, so the conversation never looks like a stuck loop.
Pure functions on in-memory text; nothing is logged.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable

# Conversation language -> lead-in (app.config.SUPPORTED_LANGS).
LEAD_INS: dict[str, str] = {
    "ja": "念のため、もう一度うかがいます。",
    "zh": "想再确认一下：",
}


def normalize(text: str) -> str:
    """NFKC, case-folded, without spaces, punctuation and symbols."""
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] not in "PZSC")


def _core(text: str) -> str:
    """The question without a lead-in this module added earlier."""
    text = text.strip()
    for lead in LEAD_INS.values():
        if text.startswith(lead):
            return text[len(lead) :].strip()
    return text


def is_repeat(question: str, previous: Iterable[str]) -> bool:
    key = normalize(_core(question))
    return bool(key) and any(normalize(_core(p)) == key for p in previous)


def avoid_verbatim_repeat(question: str, previous: Iterable[str], lang: str) -> str:
    """``question``, with a lead-in when it repeats one in ``previous``."""
    if not is_repeat(question, previous):
        return question
    return LEAD_INS.get(lang, LEAD_INS["ja"]) + _core(question)

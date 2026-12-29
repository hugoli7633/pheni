"""Per-session budget: turns, cumulative LLM tokens, duration.

When it is used up the guarded LLM (:mod:`app.guard.llm`) refuses further calls
for that session: the task engine gives the member's text back and ends the
session, except on the confirm page, where the summary can still be submitted.

Token counts come from the LLM server's ``usage`` when it reports one, else
from :func:`estimate_tokens`, which over-counts on purpose.
"""

from __future__ import annotations

import contextvars
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from app.guard.limits import BudgetLimits


def estimate_tokens(text: str) -> int:
    """Conservative: 1 token per non-ASCII char (ja/zh), 1 per 3 ASCII chars."""
    ascii_chars = sum(1 for c in text if c < "\x80")
    return (len(text) - ascii_chars) + math.ceil(ascii_chars / 3)


def estimate_messages(messages: Iterable[Mapping[str, str]]) -> int:
    return sum(estimate_tokens(m.get("content", "")) + 4 for m in messages)


def estimate_output(value: object) -> int:
    if value is None:
        return 0
    try:
        dump = value.model_dump()  # type: ignore[attr-defined]
    except AttributeError:
        dump = value
    return estimate_tokens(json.dumps(dump, ensure_ascii=False, default=str))


@dataclass(repr=False)
class SessionBudget:
    limits: BudgetLimits
    started_at: float
    turns: int = 0
    tokens: int = 0

    def add_turn(self) -> None:
        self.turns += 1

    def add_tokens(self, n: int) -> None:
        self.tokens += max(0, n)

    def exhausted_reason(self, now: float) -> str | None:
        if self.turns > self.limits.max_turns:
            return "BUDGET_TURNS"
        if self.tokens >= self.limits.max_tokens:
            return "BUDGET_TOKENS"
        if now - self.started_at >= self.limits.max_minutes * 60:
            return "BUDGET_DURATION"
        return None

    def __repr__(self) -> str:
        return "SessionBudget(<redacted>)"


# The budget of the session whose request is being handled (set by the lease).
current_budget: contextvars.ContextVar[SessionBudget | None] = contextvars.ContextVar(
    "pheni_current_budget", default=None
)

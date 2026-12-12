"""Hook point for the Guard harness (PROJECT_SPEC.md section 3, P2).

Every state-changing route calls ``await guard.check(request, action)``
before it reaches the task engine. P1 ships :class:`AllowAll`; P2 replaces it
with the real guard (access code, IP-hash + session rate limits, budgets,
concurrency, circuit breaker, off-topic counter) by passing ``guard=`` to
:func:`app.web.main.create_app`.

Rules for implementations: read the client IP only to hash it in memory
(:mod:`app.guard.ip_hash`), never log request bodies, and return a
:class:`GuardDecision` instead of raising.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from fastapi import Request

# What the member is trying to do; lets the guard budget per action.
Action = Literal["start", "lang", "message", "static_form", "confirm", "ticket", "abandon"]


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    # Error code shown to the member via the locale file (errors.<code>);
    # also the only thing logged.
    error_code: str | None = None
    status_code: int = 429


ALLOW = GuardDecision(allowed=True)


class Guard(Protocol):
    async def check(self, request: Request, action: Action) -> GuardDecision: ...


class AllowAll:
    """P1 placeholder: lets everything through."""

    async def check(self, request: Request, action: Action) -> GuardDecision:
        return ALLOW

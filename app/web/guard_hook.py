"""Hook point for the Guard harness (PROJECT_SPEC.md section 3).

Every state-changing route calls ``await guard.check(request, action)``
before it reaches the task engine, and ``GET /`` calls it with ``"view"``.
:class:`AllowAll` lets everything through (tests, P1); the real guard is
:class:`app.guard.GuardChain`, passed as ``guard=`` to
:func:`app.web.main.create_app` (``python -m app`` does this).

A guard may also offer the optional :class:`GuardHarness` methods; the web
layer uses them when present (LLM wrapping, session wipe, /status).

Rules for implementations: read the client IP only to hash it in memory
(:mod:`app.guard.ip_hash`), never log request bodies, and return a
:class:`GuardDecision` instead of raising.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from fastapi import Request

# What the member is trying to do; lets the guard budget per action.
# "view" is GET /; "access" is POST /access (the member's access code).
Action = Literal["view", "start", "lang", "access", "message", "confirm", "ticket", "abandon"]

# Special pages a rejection can ask for instead of the current view.
# "access_code": the access-code entry page (shown with the error, if any).
# "daily_limit": the per-IP-hash daily session quota is used up.
# "unavailable": the model cannot be used, so intake is paused.
GuardView = Literal["busy", "maintenance", "access_code", "daily_limit", "unavailable"]

# Overall service state shown on GET /status (no counts: nothing that could
# help de-anonymise a member).
ServiceStatus = Literal["ok", "busy", "degraded", "maintenance"]


_NONCHARACTERS = frozenset("\ufffe\uffff")


def normalize_newlines(text: str) -> str:
    """CRLF / CR -> LF. Browsers post a textarea's line breaks as CRLF but
    count each as one character for ``maxlength``; so do we."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def is_unsendable(ch: str) -> bool:
    """Control characters (other than tab / newline), lone surrogates, U+FFFE/FFFF.

    Private-use and not-yet-assigned code points are allowed: IMEs and new
    emoji use them, and they are not a sign of a binary paste."""
    if ch in "\t\n\r":
        return False
    return unicodedata.category(ch) in ("Cc", "Cs") or ch in _NONCHARACTERS


def clean_draft(text: str) -> str:
    """The member's text to give back, without the characters that can't be sent."""
    return "".join(ch for ch in normalize_newlines(text) if not is_unsendable(ch))


class Lease(Protocol):
    """Held by the web layer around the task engine call of one request."""

    async def acquire(self) -> bool:
        """False: waited too long for an LLM slot (show the busy page)."""
        ...

    def release(self) -> None:
        """Idempotent; also frees a slot that was reserved but never acquired."""
        ...


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    # Error code shown to the member via the locale file (errors.<code>);
    # also the only thing logged.
    error_code: str | None = None
    status_code: int = 429
    # Rejections: render this special page instead of the current view.
    view: GuardView | None = None
    # Rejections: end and wipe the member's session (e.g. off-topic limit).
    end_session: bool = False
    # Rejections: give the member back what they typed (e.g. too long).
    keep_draft: bool = False
    # Allowed requests: notice code (errors.<code>) shown with the page.
    notice_code: str | None = None
    # POST /access allowed: identifies the access code that was used (the random
    # salt of its hash; the same for every member, says nothing about the code).
    admission: bytes | None = field(default=None, repr=False)
    # Allowed requests: hold this around the engine call (LLM slot + budget).
    lease: Any = None  # Lease | None


ALLOW = GuardDecision(allowed=True)


class Guard(Protocol):
    async def check(self, request: Request, action: Action) -> GuardDecision: ...


@runtime_checkable
class GuardHarness(Protocol):
    """Optional extras of a full guard."""

    def wrap_llm(self, llm: Any) -> Any: ...

    def bind_sessions(self, is_live: Any, flow_of: Any = None) -> None: ...

    def forget_session(self, sid: str) -> None: ...

    def prune(self) -> None: ...

    def status(self) -> ServiceStatus: ...


class AllowAll:
    """Lets everything through (tests; P1 behaviour)."""

    async def check(self, request: Request, action: Action) -> GuardDecision:
        return ALLOW

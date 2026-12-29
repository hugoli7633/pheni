"""In-memory conversation store (privacy constraint 2).

Raw conversation text lives only here, in process memory. Nothing in this
module touches the filesystem, a database or a serializer; the privacy tests
check both the imports and the runtime behaviour. A session is wiped when it
ends, when it has been idle longer than ``idle_ttl_s``, when it is older than
``max_age_s``, and when the process shuts down.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol


class SessionNotFound(KeyError):
    """Unknown, ended or expired session."""


@dataclass(frozen=True)
class Message:
    role: str
    text: str = field(repr=False)


class Attachment(Protocol):
    """Per-session state owned by another module (e.g. the task state machine).

    It lives inside the session so that every path that wipes the session
    (end, idle timeout, max age, shutdown) wipes it too.
    """

    def wipe(self) -> None: ...


@dataclass
class Session:
    id: str = field(repr=False)
    created_at: float
    last_active: float
    messages: list[Message] = field(default_factory=list, repr=False)
    attachment: Attachment | None = field(default=None, repr=False)
    # Passed the members' access code (app.guard.access_code). Memory only;
    # says nothing about who the member is.
    admitted: bool = False
    # Which code that was (GuardDecision.admission), or None if not known.
    admission: bytes | None = field(default=None, repr=False)
    # Issued after a finished conversation; nothing has been started in it yet.
    follow_up: bool = False

    def wipe(self) -> None:
        self.admitted = False
        self.admission = None
        self.follow_up = False
        self.messages.clear()
        if self.attachment is not None:
            self.attachment.wipe()
            self.attachment = None


class InMemorySessionStore:
    def __init__(
        self,
        idle_ttl_s: float = 600.0,
        max_age_s: float = 1800.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._idle_ttl_s = idle_ttl_s
        self._max_age_s = max_age_s
        self._clock = clock
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._sessions)

    def __repr__(self) -> str:
        return f"InMemorySessionStore(sessions={len(self._sessions)})"

    def _expired(self, s: Session, now: float) -> bool:
        return now - s.last_active > self._idle_ttl_s or now - s.created_at > self._max_age_s

    def _drop(self, sid: str) -> None:
        s = self._sessions.pop(sid, None)
        if s is not None:
            s.wipe()

    def _live(self, sid: str) -> Session:
        now = self._clock()
        s = self._sessions.get(sid)
        if s is None:
            raise SessionNotFound("session")
        if self._expired(s, now):
            self._drop(sid)
            raise SessionNotFound("session")
        return s

    def create(self) -> str:
        now = self._clock()
        sid = secrets.token_urlsafe(24)
        with self._lock:
            self._sessions[sid] = Session(id=sid, created_at=now, last_active=now)
        return sid

    def append(self, sid: str, role: str, text: str) -> None:
        with self._lock:
            s = self._live(sid)
            s.messages.append(Message(role=role, text=text))
            s.last_active = self._clock()

    def drop_last(self, sid: str) -> None:
        """Take back the last :meth:`append` (the message was not accepted)."""
        with self._lock:
            messages = self._live(sid).messages
            if messages:
                messages.pop()

    def touch(self, sid: str) -> None:
        """Mark the session active (raises SessionNotFound if it expired)."""
        with self._lock:
            self._live(sid).last_active = self._clock()

    def attach(self, sid: str, obj: Attachment) -> None:
        """Bind per-session state; it is wiped together with the session."""
        with self._lock:
            s = self._live(sid)
            if s.attachment is not None and s.attachment is not obj:
                s.attachment.wipe()
            s.attachment = obj

    def attachment(self, sid: str) -> Attachment | None:
        with self._lock:
            return self._live(sid).attachment

    def admit(self, sid: str, admission: bytes | None = None, *, follow_up: bool = False) -> None:
        """Mark the session as having passed the access code."""
        with self._lock:
            s = self._live(sid)
            s.admitted = True
            s.admission = admission
            s.follow_up = follow_up

    def admission(self, sid: str) -> bytes | None:
        """Which code admitted the session; None if none or not live."""
        with self._lock:
            try:
                s = self._live(sid)
            except SessionNotFound:
                return None
            return s.admission if s.admitted else None

    def is_follow_up(self, sid: str) -> bool:
        with self._lock:
            try:
                return self._live(sid).follow_up
            except SessionNotFound:
                return False

    def is_admitted(self, sid: str) -> bool:
        """False for an unknown, ended or expired session."""
        with self._lock:
            try:
                return self._live(sid).admitted
            except SessionNotFound:
                return False

    def messages(self, sid: str) -> tuple[Message, ...]:
        with self._lock:
            return tuple(self._live(sid).messages)

    def end(self, sid: str) -> bool:
        with self._lock:
            existed = sid in self._sessions
            self._drop(sid)
            return existed

    def sweep(self) -> int:
        """Wipe every expired session; return how many were removed."""
        now = self._clock()
        with self._lock:
            dead = [sid for sid, s in self._sessions.items() if self._expired(s, now)]
            for sid in dead:
                self._drop(sid)
        return len(dead)

    def wipe_all(self) -> None:
        with self._lock:
            for sid in list(self._sessions):
                self._drop(sid)

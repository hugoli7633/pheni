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


class SessionNotFound(KeyError):
    """Unknown, ended or expired session."""


@dataclass(frozen=True)
class Message:
    role: str
    text: str = field(repr=False)


@dataclass
class Session:
    id: str = field(repr=False)
    created_at: float
    last_active: float
    messages: list[Message] = field(default_factory=list, repr=False)

    def wipe(self) -> None:
        self.messages.clear()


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

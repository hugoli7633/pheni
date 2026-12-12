"""IP hashing with a daily-rotating, memory-only salt (privacy constraint 1).

The raw IP is used once, as HMAC input, and never stored. The salt is random,
lives only in this process, and is replaced when the UTC date changes, so
hashes from different days cannot be linked and nothing survives a restart.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Callable
from datetime import UTC, date, datetime


def _utc_now() -> datetime:
    return datetime.now(UTC)


class DailySaltIpHasher:
    __slots__ = ("_clock", "_day", "_salt")

    def __init__(self, clock: Callable[[], datetime] = _utc_now) -> None:
        self._clock = clock
        self._day: date | None = None
        self._salt = b""

    def _rotate_if_needed(self) -> None:
        today = self._clock().astimezone(UTC).date()
        if today != self._day:
            self._salt = secrets.token_bytes(32)
            self._day = today

    @property
    def day(self) -> date:
        self._rotate_if_needed()
        assert self._day is not None
        return self._day

    def hash_ip(self, ip: str) -> str:
        self._rotate_if_needed()
        return hmac.new(self._salt, ip.encode("utf-8"), hashlib.sha256).hexdigest()

    def __repr__(self) -> str:  # never expose the salt
        return "DailySaltIpHasher(<redacted>)"


class DailyIpSessionQuota:
    """Sessions started per IP hash per day. Counters reset with the salt."""

    def __init__(self, hasher: DailySaltIpHasher, limit_per_day: int) -> None:
        self._hasher = hasher
        self._limit = limit_per_day
        self._day: date | None = None
        self._counts: dict[str, int] = {}

    def try_start(self, ip: str) -> bool:
        return self.try_start_hashed(self._hasher.hash_ip(ip))

    def try_start_hashed(self, key: str) -> bool:
        """Like :meth:`try_start` for a key already hashed with this hasher
        (the guard hashes the client address once per request)."""
        if self._hasher.day != self._day:
            self._counts = {}
            self._day = self._hasher.day
        used = self._counts.get(key, 0)
        if used >= self._limit:
            return False
        self._counts[key] = used + 1
        return True

    @property
    def limit(self) -> int:
        return self._limit

    def __repr__(self) -> str:
        return f"DailyIpSessionQuota(limit={self._limit}, keys={len(self._counts)})"

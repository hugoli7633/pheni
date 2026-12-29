"""Circuit breaker around the LLM client.

closed ──(N consecutive failures, or rolling p95 latency > limit)──> open
open ──(cool-down elapsed)──> half-open: one probe
half-open ──probe ok──> closed;  probe fails──> open (new cool-down)

The probe is the client's cheap ``health()`` request when it has one (GET
/models on :class:`app.llm.LLMClient`); otherwise the next real call is the
probe. While open, the guarded LLM refuses calls at once and no new opinion or
feedback can be started (:class:`app.guard.chain.ControlLayer`). With no new
conversations there may be no call that could be the probe, so the app also
calls :meth:`CircuitBreaker.recover` regularly in the background.

Logs only event names, durations and error codes.
"""

from __future__ import annotations

import logging
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable
from enum import StrEnum

from app.guard.limits import BreakerLimits
from app.logs import log_event

logger = logging.getLogger("app.guard")


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


def p95(samples: list[float]) -> float:
    ordered = sorted(samples)
    rank = max(1, math.ceil(0.95 * len(ordered)))
    return ordered[rank - 1]


class CircuitBreaker:
    def __init__(
        self, limits: BreakerLimits, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.limits = limits
        self._clock = clock
        self.state = BreakerState.CLOSED
        self._failures = 0
        self._latencies: deque[float] = deque(maxlen=max(1, limits.latency_window))
        self._opened_at = 0.0
        self._probing = False

    # -- state changes

    def _open(self, code: str) -> None:
        self.state = BreakerState.OPEN
        self._opened_at = self._clock()
        self._probing = False
        log_event(logger, "guard.breaker_opened", error_code=code, level=logging.WARNING)

    def _close(self) -> None:
        self.state = BreakerState.CLOSED
        self._failures = 0
        self._latencies.clear()
        self._probing = False
        log_event(logger, "guard.breaker_closed")

    # -- recording

    def record_success(self, duration_s: float) -> None:
        if self.state != BreakerState.CLOSED:
            self._close()
        self._failures = 0
        self._record_latency(duration_s)

    def record_failure(self, duration_s: float) -> None:
        if self.state == BreakerState.HALF_OPEN:
            self._open("BREAKER_PROBE_FAILED")
            return
        if self.state == BreakerState.OPEN:
            return
        self._failures += 1
        if self._failures >= self.limits.consecutive_failures:
            self._open("BREAKER_FAILURES")
            return
        self._record_latency(duration_s)

    def _record_latency(self, duration_s: float) -> None:
        if self.state != BreakerState.CLOSED:
            return
        self._latencies.append(duration_s)
        if (
            len(self._latencies) >= max(1, self.limits.latency_min_samples)
            and p95(list(self._latencies)) > self.limits.p95_latency_seconds
        ):
            self._open("BREAKER_LATENCY")

    # -- admission

    @property
    def is_open(self) -> bool:
        """Open or half-open (for the status page)."""
        return self.state != BreakerState.CLOSED

    @property
    def refusing(self) -> bool:
        """Would a new conversation run into a refusal? (Half-open without a
        ``health()`` probe: no, its first call is the probe.)"""
        return self.state == BreakerState.OPEN or self._probing

    def _cooled_down(self) -> bool:
        return self._clock() - self._opened_at >= self.limits.cooldown_seconds

    async def recover(self, health: Callable[[], Awaitable[bool]] | None) -> None:
        """Probe an open breaker once its cool-down is over; else do nothing.
        Needs no member traffic."""
        if self.state != BreakerState.OPEN or self._probing or not self._cooled_down():
            return
        if health is None:
            self.state = BreakerState.HALF_OPEN
            log_event(logger, "guard.breaker_half_open")
            return
        await self.allow(health)

    async def allow(self, health: Callable[[], Awaitable[bool]] | None) -> bool:
        """May a call go to the LLM now? Runs the half-open probe when due."""
        if self.state == BreakerState.CLOSED:
            return True
        if self._probing:
            return False
        if self.state == BreakerState.OPEN:
            if not self._cooled_down():
                return False
            self.state = BreakerState.HALF_OPEN
            log_event(logger, "guard.breaker_half_open")
        # HALF_OPEN: exactly one probe at a time.
        if health is None:
            self._probing = True  # the caller's real call is the probe
            return True
        self._probing = True
        t0 = time.perf_counter()
        try:
            ok = await health()
        except Exception:  # noqa: BLE001
            ok = False
        except BaseException:  # cancelled: do not stay "probing" for ever
            self._open("BREAKER_PROBE_FAILED")
            raise
        ms = (time.perf_counter() - t0) * 1000
        log_event(
            logger,
            "guard.breaker_probe",
            duration_ms=ms,
            error_code=None if ok else "BREAKER_PROBE_FAILED",
        )
        if ok:
            self._close()
            return True
        self._open("BREAKER_PROBE_FAILED")
        return False

    def __repr__(self) -> str:
        return f"CircuitBreaker(state={self.state})"

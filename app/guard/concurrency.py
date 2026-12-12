"""Global LLM concurrency: at most ``parallel`` requests in the LLM, ``queue``
more waiting; beyond that the member gets the busy page immediately.

A request reserves a place synchronously in the guard chain
(:meth:`LLMGate.reserve`), so "queue full" is known before any work starts,
then waits for a slot around the task engine call (:meth:`Ticket.acquire`).
Holds counts only; nothing about who is waiting.
"""

from __future__ import annotations

import asyncio


class LLMGate:
    def __init__(self, parallel: int, queue_size: int, wait_timeout_s: float = 60.0) -> None:
        self.parallel = max(1, parallel)
        self.queue_size = max(0, queue_size)
        self.wait_timeout_s = wait_timeout_s
        self._sem = asyncio.Semaphore(self.parallel)
        self._reserved = 0  # running + queued

    @property
    def capacity(self) -> int:
        return self.parallel + self.queue_size

    def reserve(self) -> Ticket | None:
        """A place in the LLM line, or None when running + queued is full."""
        if self._reserved >= self.capacity:
            return None
        self._reserved += 1
        return Ticket(self)

    @property
    def busy(self) -> bool:
        """Someone is queued (every slot is taken)."""
        return self._reserved > self.parallel

    def _unreserve(self) -> None:
        self._reserved = max(0, self._reserved - 1)

    def __repr__(self) -> str:
        return f"LLMGate(parallel={self.parallel}, queue={self.queue_size})"


class Ticket:
    __slots__ = ("_acquired", "_done", "_gate")

    def __init__(self, gate: LLMGate) -> None:
        self._gate = gate
        self._acquired = False
        self._done = False

    async def acquire(self) -> bool:
        if self._done:
            return False
        try:
            await asyncio.wait_for(self._gate._sem.acquire(), timeout=self._gate.wait_timeout_s)
        except TimeoutError:
            self.release()
            return False
        self._acquired = True
        return True

    def release(self) -> None:
        if self._done:
            return
        self._done = True
        if self._acquired:
            self._gate._sem.release()
        self._gate._unreserve()

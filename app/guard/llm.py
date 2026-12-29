"""The task engine's LLM, as seen through the Guard.

:class:`GuardedLLM` implements :class:`app.task.JsonLLM` around the real
client and, for every call:

1. refuses (``LLM_BUDGET_EXHAUSTED``) when the current session's budget is
   spent (:mod:`app.guard.budget`),
2. refuses (``LLM_CIRCUIT_OPEN``) while the circuit breaker is open,
3. otherwise calls the client and records success / failure, latency and
   tokens.

A refusal is an ordinary :class:`LLMResult` without a value, so the engine
treats it like any failed call: nothing is accepted without the model. Never raises more
than the inner client does.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from typing import Any

from pydantic import BaseModel

from app.guard.breaker import CircuitBreaker
from app.guard.budget import current_budget, estimate_messages, estimate_output
from app.llm.client import LLMErrorCode, LLMResult
from app.logs import log_event

logger = logging.getLogger("app.guard")


class GuardedLLM:
    def __init__(
        self,
        inner: Any,
        breaker: CircuitBreaker,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.inner = inner
        self.breaker = breaker
        self._clock = clock

    def _refuse[T: BaseModel](self, code: LLMErrorCode) -> LLMResult[T]:
        log_event(logger, "guard.llm_refused", error_code=code.value)
        return LLMResult(value=None, error_code=code, attempts=0, duration_ms=0.0)

    async def complete_json[T: BaseModel](
        self,
        messages: Sequence[dict[str, str]],
        schema: type[T],
        *,
        schema_name: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResult[T]:
        budget = current_budget.get()
        if budget is not None and budget.exhausted_reason(self._clock()) is not None:
            return self._refuse(LLMErrorCode.BUDGET_EXHAUSTED)
        if not await self.breaker.allow(getattr(self.inner, "health", None)):
            return self._refuse(LLMErrorCode.CIRCUIT_OPEN)

        t0 = time.perf_counter()
        try:
            result: LLMResult[T] = await self.inner.complete_json(
                messages,
                schema,
                schema_name=schema_name,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        except Exception:
            self.breaker.record_failure(time.perf_counter() - t0)
            if budget is not None:
                budget.add_tokens(estimate_messages(messages))
            raise
        elapsed = time.perf_counter() - t0
        if result.ok:
            self.breaker.record_success(elapsed)
        else:
            self.breaker.record_failure(elapsed)
        if budget is not None:
            usage = getattr(result, "usage_tokens", None)
            if isinstance(usage, int) and usage > 0:
                budget.add_tokens(usage)
            else:
                attempts = max(1, result.attempts)
                budget.add_tokens(
                    estimate_messages(messages) * attempts + estimate_output(result.value)
                )
        return result

    async def health(self) -> bool:
        health = getattr(self.inner, "health", None)
        return bool(await health()) if health is not None else True

    def __repr__(self) -> str:
        return f"GuardedLLM({self.breaker!r})"

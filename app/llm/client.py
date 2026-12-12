"""OpenAI-compatible chat completion client with JSON-schema-validated output.

* Endpoint, model and API key come from :class:`app.config.LLMSettings`.
* Every call has a hard per-attempt timeout and bounded retries with backoff.
* Output must parse as JSON and validate against a pydantic model.
* Failures never raise to the caller: they return an :class:`LLMResult` with
  ``degraded=True`` and an error code, so the caller can fall back to the
  static form (degrade rather than go down).
* Only the configured origin is reachable (see :mod:`app.llm.egress`); env
  proxies are ignored and redirects are not followed.
* Nothing about the prompt or the completion is logged: only event names,
  durations and error codes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from app.config import LLMSettings
from app.llm.egress import AllowlistTransport, EgressPolicyError, validate_llm_base_url
from app.logs import log_event

logger = logging.getLogger("app.llm")


class LLMErrorCode(StrEnum):
    TIMEOUT = "LLM_TIMEOUT"
    CONNECT = "LLM_CONNECT"
    RATE_LIMITED = "LLM_RATE_LIMITED"
    HTTP_4XX = "LLM_HTTP_4XX"
    HTTP_5XX = "LLM_HTTP_5XX"
    BAD_RESPONSE = "LLM_BAD_RESPONSE"
    INVALID_JSON = "LLM_INVALID_JSON"
    SCHEMA_MISMATCH = "LLM_SCHEMA_MISMATCH"
    EGRESS_DENIED = "LLM_EGRESS_DENIED"
    # Refusals by the Guard (app/guard/llm.py); the client never returns these.
    CIRCUIT_OPEN = "LLM_CIRCUIT_OPEN"
    BUDGET_EXHAUSTED = "LLM_BUDGET_EXHAUSTED"


_RETRYABLE = {
    LLMErrorCode.TIMEOUT,
    LLMErrorCode.CONNECT,
    LLMErrorCode.RATE_LIMITED,
    LLMErrorCode.HTTP_5XX,
    LLMErrorCode.BAD_RESPONSE,
    LLMErrorCode.INVALID_JSON,
    LLMErrorCode.SCHEMA_MISMATCH,
}


@dataclass(frozen=True)
class LLMResult[T: BaseModel]:
    value: T | None
    error_code: LLMErrorCode | None
    attempts: int
    duration_ms: float
    # Total tokens of the successful attempt as reported by the server's
    # "usage" field (None when the server does not report it).
    usage_tokens: int | None = None

    @property
    def ok(self) -> bool:
        return self.value is not None

    @property
    def degraded(self) -> bool:
        """True when the caller must use the non-LLM fallback path."""
        return self.value is None


class _AttemptError(Exception):
    def __init__(self, code: LLMErrorCode) -> None:
        super().__init__(code.value)
        self.code = code


_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)


def _strip_fence(text: str) -> str:
    m = _FENCE.match(text)
    return m.group(1) if m else text.strip()


def _usage_tokens(body: Any) -> int | None:
    """``usage.total_tokens`` of an OpenAI-compatible response, if sane."""
    try:
        total = body["usage"]["total_tokens"]
    except (KeyError, TypeError):
        return None
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        return None
    return total


class LLMClient:
    def __init__(
        self,
        settings: LLMSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        backoff_base_s: float = 0.5,
    ) -> None:
        base = validate_llm_base_url(settings.base_url, allow_remote=settings.allow_remote)
        self._settings = settings
        self._sleep = sleep
        self._backoff_base_s = backoff_base_s
        headers = {"Accept": "application/json"}
        if settings.api_key:
            headers["Authorization"] = f"Bearer {settings.api_key}"
        inner = transport or httpx.AsyncHTTPTransport(retries=0)
        self._transport = AllowlistTransport(inner, base)
        self._http = httpx.AsyncClient(
            base_url=str(base).rstrip("/") + "/",
            transport=self._transport,
            headers=headers,
            timeout=httpx.Timeout(settings.timeout_s),
            follow_redirects=False,
            trust_env=False,  # never pick up HTTP(S)_PROXY from the environment
        )

    @property
    def http(self) -> httpx.AsyncClient:
        return self._http

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> LLMClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def _response_format(self, schema: type[BaseModel], name: str) -> dict[str, Any] | None:
        mode = self._settings.response_format
        if mode == "json_schema":
            return {
                "type": "json_schema",
                "json_schema": {"name": name, "schema": schema.model_json_schema(), "strict": True},
            }
        if mode == "json_object":
            return {"type": "json_object"}
        return None

    async def _attempt[T: BaseModel](
        self, payload: dict[str, Any], schema: type[T]
    ) -> tuple[T, int | None]:
        try:
            resp = await asyncio.wait_for(
                self._http.post("chat/completions", json=payload),
                timeout=self._settings.timeout_s,
            )
        except EgressPolicyError as e:
            raise _AttemptError(LLMErrorCode.EGRESS_DENIED) from e
        except (TimeoutError, httpx.TimeoutException) as e:
            raise _AttemptError(LLMErrorCode.TIMEOUT) from e
        except httpx.TransportError as e:
            raise _AttemptError(LLMErrorCode.CONNECT) from e

        if resp.status_code == 429:
            raise _AttemptError(LLMErrorCode.RATE_LIMITED)
        if resp.status_code >= 500:
            raise _AttemptError(LLMErrorCode.HTTP_5XX)
        if resp.status_code >= 300:
            raise _AttemptError(LLMErrorCode.HTTP_4XX)

        try:
            body = resp.json()
            content = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise _AttemptError(LLMErrorCode.BAD_RESPONSE) from e
        usage = _usage_tokens(body)
        if not isinstance(content, str):
            raise _AttemptError(LLMErrorCode.BAD_RESPONSE)

        try:
            data = json.loads(_strip_fence(content))
        except ValueError as e:
            raise _AttemptError(LLMErrorCode.INVALID_JSON) from e
        try:
            return schema.model_validate(data), usage
        except ValidationError as e:
            raise _AttemptError(LLMErrorCode.SCHEMA_MISMATCH) from e

    async def complete_json[T: BaseModel](
        self,
        messages: Sequence[dict[str, str]],
        schema: type[T],
        *,
        schema_name: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResult[T]:
        """One chat completion whose content must validate as ``schema``."""
        payload: dict[str, Any] = {
            "model": self._settings.model,
            "messages": list(messages),
            "temperature": temperature,
            "stream": False,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        fmt = self._response_format(schema, schema_name or schema.__name__)
        if fmt is not None:
            payload["response_format"] = fmt

        start = time.perf_counter()
        total = 1 + max(0, self._settings.max_retries)
        code: LLMErrorCode | None = None
        attempt = 0
        for attempt in range(1, total + 1):  # noqa: B007 - used after the loop
            t0 = time.perf_counter()
            try:
                value, usage = await self._attempt(payload, schema)
            except _AttemptError as e:
                code = e.code
                log_event(
                    logger,
                    "llm.attempt_failed",
                    duration_ms=(time.perf_counter() - t0) * 1000,
                    error_code=code.value,
                    level=logging.WARNING,
                )
                if code not in _RETRYABLE or attempt == total:
                    break
                await self._sleep(self._backoff_base_s * (2 ** (attempt - 1)))
                continue
            ms = (time.perf_counter() - start) * 1000
            log_event(logger, "llm.completion_ok", duration_ms=ms)
            return LLMResult(
                value=value,
                error_code=None,
                attempts=attempt,
                duration_ms=ms,
                usage_tokens=usage,
            )

        ms = (time.perf_counter() - start) * 1000
        log_event(
            logger,
            "llm.degraded",
            duration_ms=ms,
            error_code=code.value if code else None,
            level=logging.WARNING,
        )
        return LLMResult(value=None, error_code=code, attempts=attempt, duration_ms=ms)

    async def health(self) -> bool:
        """Cheap liveness probe (GET /models) for the circuit breaker (P2)."""
        try:
            resp = await asyncio.wait_for(
                self._http.get("models"), timeout=min(5.0, self._settings.timeout_s)
            )
        except (EgressPolicyError, TimeoutError, httpx.HTTPError):
            return False
        return resp.status_code == 200

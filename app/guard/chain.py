"""The Guard harness: an ordered chain of layers in front of the task engine.

Each request passes the layers in this order; the first rejection wins::

    0. ControlLayer          global switches (maintenance / read-only / pause);
                             circuit breaker open: no new opinion / feedback
    1. AccessCodeLayer       shared member code (app.guard.access_code); only
                             when a code source is configured
    2. IpSessionQuotaLayer   new opinion / feedback sessions per client-address
                             hash per day (app.guard.ip_rate); only when a
                             client-address resolver is configured
    3. SessionRateLayer      token bucket: 1 message / 3 s per session
    4. InputLayer            length, line count, binary / control characters
    5. BudgetLayer           counts turns (never rejects)
    6. OffTopicLayer         rule-based redirect; N strikes end the session
    7. ConcurrencyLayer      reserve an LLM slot; queue full -> busy page

The circuit breaker and the budget's token / duration limits are enforced
where the LLM is actually called (:class:`app.guard.llm.GuardedLLM`), so a
conversation under way gets its text back from the task engine instead of a
rejection here.

To add a layer, implement :class:`Layer` and insert it into
:func:`default_layers` at its slot; nothing else changes. A layer gets a
:class:`GuardContext` (action, form, per-session state, clock) and returns a
:class:`GuardDecision` to reject, or ``None`` to pass the request on.

Privacy: all state is in memory, keyed by the session id the session store
already holds; nothing is written to disk (control.json and access_code.json are only read) and
logs carry only event names and error codes.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from fastapi import Request

from app.guard.access_code import (
    AccessCodeConfigError,
    AccessCodeFileError,
    AccessCodeLayer,
    AccessCodeSource,
    StaticAccessCode,
)
from app.guard.breaker import BreakerState, CircuitBreaker
from app.guard.budget import SessionBudget, current_budget
from app.guard.concurrency import LLMGate, Ticket
from app.guard.control import ControlFlags, ControlSource, StaticControl
from app.guard.ip_hash import DailyIpSessionQuota, DailySaltIpHasher
from app.guard.ip_rate import (
    ENV_TRUSTED_PROXIES,
    ClientAddressResolver,
    IpSessionQuotaLayer,
)
from app.guard.limits import GuardLimits, load_limits
from app.guard.llm import GuardedLLM
from app.guard.offtopic import is_off_topic
from app.logs import log_event
from app.web.guard_hook import (
    ALLOW,
    Action,
    GuardDecision,
    ServiceStatus,
    is_unsendable,
    normalize_newlines,
)
from app.web.security import SESSION_COOKIE

logger = logging.getLogger("app.guard")

# Actions that belong to an existing session.
_SESSION_ACTIONS = frozenset({"message", "confirm", "ticket", "abandon"})
# Free-text fields checked by the input layer, and those limited to
# max_message_chars.
_TEXT_FIELDS = ("text", "note", "ticket")
_MESSAGE_FIELDS = ("text", "note")


class Clock(Protocol):
    def __call__(self) -> float: ...


@dataclass(repr=False)
class GuardSessionState:
    """Per-session guard state (memory only, wiped with the session)."""

    budget: SessionBudget
    bucket_tokens: float = 1.0
    bucket_at: float = 0.0
    off_topic_strikes: int = 0

    def __repr__(self) -> str:
        return "GuardSessionState(<redacted>)"


@dataclass(repr=False)
class GuardContext:
    request: Request | None
    action: Action
    form: Mapping[str, Any]
    now: float
    flags: ControlFlags
    sid: str | None = None
    # The session cookie as sent, for every action (``sid`` is only set for
    # actions that belong to a session). Used by the access-code layer.
    cookie_sid: str | None = None
    # HMAC of the client address with the daily salt (app.guard.ip_hash), or
    # None. The address itself never enters the context.
    client_hash: str | None = None
    state: GuardSessionState | None = None
    ticket: Ticket | None = None
    notice_code: str | None = None
    # POST /access, right code: which entry it matched (AccessCodeLayer).
    admission: bytes | None = None
    # The session's flow ("opinion" / "feedback" / "status"), if known.
    flow_of: Callable[[str], str | None] | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def value(self, name: str) -> str:
        value = self.form.get(name)
        return value if isinstance(value, str) else ""

    @property
    def uses_llm(self) -> bool:
        """May this request reach the LLM?"""
        if self.action == "message":
            return True
        return self.action == "confirm" and self.value("action") == "revise"

    def __repr__(self) -> str:
        return f"GuardContext(action={self.action})"


class Layer(Protocol):
    name: str

    async def check(self, ctx: GuardContext) -> GuardDecision | None: ...


def reject(code: str, status: int = 429, **kw: Any) -> GuardDecision:
    return GuardDecision(allowed=False, error_code=code, status_code=status, **kw)


# ---------------------------------------------------------------- layers


class ControlLayer:
    """Maintenance: everything but abandon. Read-only: only ticket lookups.
    Pause: no new opinion / feedback sessions (status lookups still work).

    The same while the circuit breaker is open: nothing can be anonymised then,
    so nothing new is accepted."""

    name = "control"

    def __init__(self, breaker: CircuitBreaker) -> None:
        self.breaker = breaker

    async def check(self, ctx: GuardContext) -> GuardDecision | None:
        flags, action = ctx.flags, ctx.action
        if flags.maintenance:
            if action == "abandon":
                return None
            return reject("GUARD_MAINTENANCE", 503, view="maintenance", keep_draft=True)
        new_session = action == "start" and ctx.value("entry") != "status"
        if flags.read_only:
            if action in ("view", "lang", "access", "ticket", "abandon"):
                ctx.notice_code = "GUARD_READ_ONLY"
                return None
            if action == "start" and not new_session:
                return None
            return reject("GUARD_READ_ONLY", 503, keep_draft=True)
        if flags.pause_new_sessions:
            if new_session:
                return reject("GUARD_PAUSED", 503)
            if action in ("view", "lang", "access"):
                ctx.notice_code = "GUARD_PAUSED"
        if new_session and self.breaker.refusing:
            return reject("GUARD_LLM_UNAVAILABLE", 503, view="unavailable")
        return None


class SessionRateLayer:
    """Token bucket per session: capacity 1, one token per interval.

    For requests that may reach the LLM, and for ticket lookups (a member may
    try again in the same session)."""

    name = "session_rate"

    def __init__(self, interval_s: float) -> None:
        self.interval_s = interval_s

    async def check(self, ctx: GuardContext) -> GuardDecision | None:
        st = ctx.state
        limited = ctx.uses_llm or ctx.action == "ticket"
        if st is None or not limited or self.interval_s <= 0:
            return None
        st.bucket_tokens = min(1.0, st.bucket_tokens + (ctx.now - st.bucket_at) / self.interval_s)
        st.bucket_at = ctx.now
        if st.bucket_tokens < 1.0:
            return reject("GUARD_RATE_SESSION", 429, keep_draft=True)
        st.bucket_tokens -= 1.0
        return None


def has_binary(text: str) -> bool:
    """Any character :func:`app.web.guard_hook.is_unsendable` rejects."""
    return any(is_unsendable(ch) for ch in text)


class InputLayer:
    name = "input"

    def __init__(self, max_chars: int, max_lines: int) -> None:
        self.max_chars = max_chars
        self.max_lines = max_lines

    async def check(self, ctx: GuardContext) -> GuardDecision | None:
        for name in _TEXT_FIELDS:
            value = normalize_newlines(ctx.value(name))
            if not value:
                continue
            if has_binary(value):
                return reject("GUARD_INPUT_BINARY", 400, keep_draft=True)
            if name in _MESSAGE_FIELDS:
                if len(value) > self.max_chars:
                    return reject("GUARD_INPUT_TOO_LONG", 400, keep_draft=True)
                if value.count("\n") + 1 > self.max_lines:
                    return reject("GUARD_INPUT_PASTE", 400, keep_draft=True)
        return None


class BudgetLayer:
    """Counts member turns. The LLM wrapper enforces the budget."""

    name = "budget"

    async def check(self, ctx: GuardContext) -> GuardDecision | None:
        if ctx.state is not None and ctx.action == "message":
            ctx.state.budget.add_turn()
            if ctx.state.budget.exhausted_reason(ctx.now) is not None:
                log_event(logger, "guard.budget_exhausted")
        return None


class OffTopicLayer:
    """Rule-based off-topic redirect. Each hit is a strike; the reply code
    tells the member how far they are from the end:

    * ``GUARD_OFF_TOPIC``       not answered here; back to the open question
    * ``GUARD_OFF_TOPIC_LAST``  the same, plus: one more ends the session
    * ``GUARD_OFF_TOPIC_END``   the session is ended and wiped

    Until the end the member's text is given back, so a wrong hit costs a
    rewording, not the text.

    Only this layer counts strikes. An off-topic judgement by the LLM
    (``ClarifyOutput.off_topic``) only shows a notice, so a model false
    positive can never end a session."""

    name = "off_topic"

    def __init__(self, max_strikes: int) -> None:
        self.max_strikes = max_strikes

    async def check(self, ctx: GuardContext) -> GuardDecision | None:
        st = ctx.state
        if st is None or ctx.action != "message":
            return None
        flow = ctx.flow_of(ctx.sid) if ctx.flow_of and ctx.sid else None
        if not is_off_topic(ctx.value("text"), flow=flow):
            return None
        st.off_topic_strikes += 1
        if self.max_strikes and st.off_topic_strikes >= self.max_strikes:
            return reject("GUARD_OFF_TOPIC_END", 200, end_session=True)
        if self.max_strikes and st.off_topic_strikes == self.max_strikes - 1:
            return reject("GUARD_OFF_TOPIC_LAST", 200, keep_draft=True)
        return reject("GUARD_OFF_TOPIC", 200, keep_draft=True)


class ConcurrencyLayer:
    """Reserve a place in the LLM line; full line -> busy page at once."""

    name = "concurrency"

    def __init__(self, gate: LLMGate, breaker: CircuitBreaker) -> None:
        self.gate = gate
        self.breaker = breaker

    async def check(self, ctx: GuardContext) -> GuardDecision | None:
        if not ctx.uses_llm or ctx.state is None:
            return None
        if self.breaker.state == BreakerState.OPEN:
            return None  # the call will be refused at once, no slot needed
        ticket = self.gate.reserve()
        if ticket is None:
            return reject("GUARD_BUSY", 503, view="busy", keep_draft=True)
        ctx.ticket = ticket
        return None


# ---------------------------------------------------------------- lease


class GuardLease:
    """Held around the engine call: waits for the LLM slot, exposes the budget."""

    def __init__(self, ticket: Ticket | None, budget: SessionBudget | None) -> None:
        self._ticket = ticket
        self._budget = budget
        self._token: Any = None

    async def acquire(self) -> bool:
        if self._ticket is not None and not await self._ticket.acquire():
            log_event(logger, "guard.queue_timeout", error_code="GUARD_BUSY")
            return False
        self._token = current_budget.set(self._budget)
        return True

    def release(self) -> None:
        if self._token is not None:
            try:
                current_budget.reset(self._token)
            except ValueError:  # different context; harmless
                current_budget.set(None)
            self._token = None
        if self._ticket is not None:
            self._ticket.release()


# ---------------------------------------------------------------- chain


def default_layers(chain: GuardChain) -> list[Layer]:
    lim = chain.limits
    layers: list[Layer] = [ControlLayer(chain.breaker)]
    if chain.access is not None:
        # SLOT 1 — access code.
        layers.append(
            AccessCodeLayer(
                chain.access,
                is_admitted=chain.is_admitted,
                max_failures_per_minute=lim.access_code.max_failures_per_minute,
                max_failures_per_ip_per_minute=lim.access_code.max_failures_per_ip_per_minute,
                ip_day=(lambda: chain.ip_hasher.day) if chain.client_ip is not None else None,
                clock=chain.clock,
            )
        )
    if chain.ip_quota is not None:
        # SLOT 2 — per-IP-hash daily session quota.
        layers.append(IpSessionQuotaLayer(chain.ip_quota))
    return [
        *layers,
        SessionRateLayer(lim.rate.per_session_seconds_between_messages),
        InputLayer(lim.input.max_message_chars, lim.input.max_message_lines),
        BudgetLayer(),
        OffTopicLayer(lim.off_topic.max_strikes),
        ConcurrencyLayer(chain.gate, chain.breaker),
    ]


class GuardChain:
    """The real :class:`app.web.guard_hook.Guard` (plus the GuardHarness extras)."""

    def __init__(
        self,
        limits: GuardLimits | None = None,
        *,
        control: ControlSource | StaticControl | None = None,
        clock: Clock = time.monotonic,
        layers: Callable[[GuardChain], Sequence[Layer]] = default_layers,
        access: AccessCodeSource | StaticAccessCode | None = None,
        client_ip: ClientAddressResolver | None = None,
        ip_hasher: DailySaltIpHasher | None = None,
    ) -> None:
        self.limits = limits or GuardLimits()
        # None: no client-address hashing, no per-IP quota (tests, P1).
        self.client_ip = client_ip
        self.ip_hasher = ip_hasher or DailySaltIpHasher()
        per_day = self.limits.rate.sessions_per_ip_hash_per_day
        self.ip_quota: DailyIpSessionQuota | None = (
            DailyIpSessionQuota(self.ip_hasher, per_day)
            if client_ip is not None and per_day > 0
            else None
        )
        # None: no access-code layer (tests, dev mode without a code).
        self.access = access
        self.control = control or StaticControl()
        self.clock = clock
        c = self.limits.concurrency
        self.gate = LLMGate(c.llm_parallel, c.queue_size, c.queue_wait_seconds)
        self.breaker = CircuitBreaker(self.limits.circuit_breaker, clock=clock)
        self._llm: GuardedLLM | None = None
        self._sessions: dict[str, GuardSessionState] = {}
        self._is_live: Callable[[str], bool] | None = None
        self._flow_of: Callable[[str], str | None] | None = None
        self._is_admitted: Callable[[str], bool] | None = None
        self.layers: list[Layer] = list(layers(self))

    @property
    def max_message_chars(self) -> int:
        return self.limits.input.max_message_chars

    # -- GuardHarness extras

    def wrap_llm(self, llm: Any) -> GuardedLLM:
        self._llm = GuardedLLM(llm, self.breaker, clock=self.clock)
        return self._llm

    def llm_paused(self) -> bool:
        """The circuit breaker keeps new conversations out right now."""
        return self.breaker.refusing

    async def recover_llm(self) -> None:
        """Regularly called by the web app: lets an open breaker close again
        once the model is back, also when nobody is using the service."""
        if self._llm is not None:
            await self.breaker.recover(getattr(self._llm.inner, "health", None))

    def bind_sessions(
        self,
        is_live: Callable[[str], bool],
        flow_of: Callable[[str], str | None] | None = None,
    ) -> None:
        self._is_live = is_live
        self._flow_of = flow_of

    def bind_admission(self, is_admitted: Callable[[str], bool]) -> None:
        """Where the access-code layer asks whether a session cookie was
        admitted (the in-memory session store; :mod:`app.web.main` binds it)."""
        self._is_admitted = is_admitted

    def is_admitted(self, sid: str) -> bool:
        return self._is_admitted is not None and self._is_admitted(sid)

    def may_renew(self, admission: bytes) -> bool:
        """See :meth:`app.guard.access_code.AccessCodeLayer.may_renew`."""
        return any(
            isinstance(layer, AccessCodeLayer) and layer.may_renew(admission)
            for layer in self.layers
        )

    def forget_session(self, sid: str) -> None:
        self._sessions.pop(sid, None)

    def prune(self) -> None:
        if self._is_live is None:
            return
        for sid in [s for s in self._sessions if not self._is_live(s)]:
            self._sessions.pop(sid, None)

    def status(self) -> ServiceStatus:
        flags = self.control.flags()
        if flags.maintenance or flags.read_only:
            return "maintenance"
        if self.breaker.is_open:
            return "degraded"
        if self.gate.busy or flags.pause_new_sessions:
            return "busy"
        return "ok"

    # -- per-session state

    def _state_for(self, sid: str | None, now: float) -> GuardSessionState | None:
        if not sid:
            return None
        if self._is_live is not None and not self._is_live(sid):
            self._sessions.pop(sid, None)
            return None  # unknown / expired cookie: keep no state for it
        st = self._sessions.get(sid)
        if st is None:
            st = GuardSessionState(
                budget=SessionBudget(self.limits.session_budget, started_at=now),
                bucket_at=now,
            )
            self._sessions[sid] = st
        return st

    # -- the hook

    async def check(self, request: Request, action: Action) -> GuardDecision:
        form: Mapping[str, Any] = {}
        if request.method == "POST":
            form = await request.form()  # already parsed (and size-capped) by the web layer
        return await self.check_parts(
            action,
            form,
            request.cookies.get(SESSION_COOKIE),
            request,
            client_hash=self._client_hash(request),
        )

    def _client_hash(self, request: Request) -> str | None:
        """Hash of the client address; the address is dropped right here."""
        if self.client_ip is None:
            return None
        key = self.client_ip.from_request(request)
        return self.ip_hasher.hash_ip(key) if key is not None else None

    async def check_parts(
        self,
        action: Action,
        form: Mapping[str, Any],
        sid: str | None,
        request: Request | None = None,
        *,
        client_hash: str | None = None,
    ) -> GuardDecision:
        now = self.clock()
        ctx = GuardContext(
            request=request,
            action=action,
            form=form,
            now=now,
            flags=self.control.flags(),
            sid=sid if action in _SESSION_ACTIONS else None,
            cookie_sid=sid,
            client_hash=client_hash,
            flow_of=self._flow_of,
        )
        ctx.state = self._state_for(ctx.sid, now)
        for layer in self.layers:
            decision = await layer.check(ctx)
            if decision is not None and not decision.allowed:
                if ctx.ticket is not None:
                    ctx.ticket.release()
                log_event(logger, f"guard.rejected.{layer.name}", error_code=decision.error_code)
                return decision
        if (
            ctx.ticket is None
            and ctx.state is None
            and ctx.notice_code is None
            and ctx.admission is None
        ):
            return ALLOW
        lease = (
            GuardLease(ctx.ticket, ctx.state.budget if ctx.state else None)
            if ctx.ticket is not None or ctx.state is not None
            else None
        )
        return GuardDecision(
            allowed=True, notice_code=ctx.notice_code, lease=lease, admission=ctx.admission
        )

    def __repr__(self) -> str:
        return f"GuardChain(layers={[layer.name for layer in self.layers]})"


def build_access(settings: Any, limits: GuardLimits) -> AccessCodeSource | None:
    """The access-code source, or None (layer disabled).

    Production refuses to start without a valid access_code.json
    (:class:`AccessCodeConfigError`).
    Dev mode (PHENI_DEV_FAKE_STORAGE=1) without one disables the layer and
    logs ``guard.access_code_disabled``."""
    storage = getattr(settings, "storage", None)
    if storage is None:
        log_event(logger, "guard.access_code_disabled", level=logging.WARNING)
        return None
    source = AccessCodeSource(storage.data_dir, reread_s=limits.access_code.reread_seconds)
    try:
        source.load_strict()
    except AccessCodeFileError as e:
        if getattr(storage, "dev_fake", False):
            log_event(logger, "guard.access_code_disabled", level=logging.WARNING)
            return None
        raise AccessCodeConfigError(
            f"no usable access code in PHENI_DATA_DIR ({e.code}): run "
            "`python -m app.guard.access_code --data-dir DIR set`, or PHENI_DEV_FAKE_STORAGE=1 "
            "for local development"
        ) from None
    return source


def build_guard(settings: Any, *, limits: GuardLimits | None = None) -> GuardChain:
    """The production guard: limits from config/limits.yaml + env, control.json
    and access_code.json in PHENI_DATA_DIR."""
    limits = limits or load_limits()
    storage = getattr(settings, "storage", None)
    control: ControlSource | StaticControl
    if storage is not None:
        control = ControlSource(storage.data_dir, reread_s=limits.control.reread_seconds)
    else:
        control = StaticControl()
    return GuardChain(
        limits,
        control=control,
        access=build_access(settings, limits),
        client_ip=build_client_ip(),
    )


def build_client_ip(env: Mapping[str, str] | None = None) -> ClientAddressResolver:
    """Trusted proxies from PHENI_TRUSTED_PROXIES (comma-separated IPs / CIDRs),
    default loopback: Caddy on the same machine (deploy/caddy/Caddyfile)."""
    env = os.environ if env is None else env
    spec = (env.get(ENV_TRUSTED_PROXIES) or "").strip()
    return ClientAddressResolver(spec) if spec else ClientAddressResolver()

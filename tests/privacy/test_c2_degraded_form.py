"""Constraint 2: the degraded static form keeps the member's input in memory
only and wipes it like any session.

The degrade is driven through the real Guard (:class:`app.guard.GuardChain`)
both ways it happens in production: an open circuit breaker and an exhausted
session budget. The member then writes the raw text and the summary into the
static form, and the session ends by confirming, abandoning or idling out.
Real age storage runs in a sandboxed data dir and every write is recorded:

* nothing written outside the data dir, and no file (or file renamed /
  deleted along the way) holds member text or the summary in plaintext;
* once the session ends, neither the session store, the guard, nor a stray
  reference to the old session object holds any of it.
"""

from __future__ import annotations

import pytest

from app.guard.limits import BudgetLimits

from ._flows import (
    NEEDLES,
    STATIC_RAW,
    STATIC_SUMMARY,
    FakeClock,
    FakeLLM,
    expect_view,
    files_under,
    leaked,
    settings_for,
    ticket_of,
)
from ._guard import WriteRecorder, content_in, guarded_app, sandbox, sid_of  # noqa: F401
from .test_c3_chat_endpoints import identity  # noqa: F401 - fixture

IDLE_TTL = 60
FORM_NEEDLES = ("pvmark-static", "pvsum-static", STATIC_RAW, STATIC_SUMMARY)


def _open_breaker(b, guard, llm) -> None:  # type: ignore[no-untyped-def]
    """Trip the breaker with failing LLM calls, then make the LLM healthy:
    a static form after this can only come from the open breaker."""
    for _ in range(guard.limits.circuit_breaker.consecutive_failures):
        b.start("opinion")
        b.post("/message", {"text": "pvmark-trip 残業が多い"})
        expect_view(b, "static_form")
        b.post("/abandon")
    assert guard.breaker.is_open
    llm.fail = set()


@pytest.mark.parametrize("end", ["confirm", "abandon", "idle_timeout"])
@pytest.mark.parametrize("cause", ["breaker_open", "budget_exhausted"])
def test_degraded_form_no_persistence(
    sandbox,  # noqa: F811
    identity,  # noqa: F811
    monkeypatch,
    cause,
    end,
):
    watch = WriteRecorder(monkeypatch)
    data_dir = sandbox / "data"
    clock = FakeClock()
    settings = settings_for(data_dir, PHENI_SESSION_IDLE_TTL_S=str(IDLE_TTL))
    limit_kw = {}
    if cause == "budget_exhausted":
        limit_kw["session_budget"] = BudgetLimits(max_turns=0)
    llm = FakeLLM(fail=["clarify"] if cause == "breaker_open" else [])
    tickets: list[str] = []

    with guarded_app(data_dir, llm, clock=clock, settings=settings, **limit_kw) as (b, guard):
        store = b.app.state.sessions
        if cause == "breaker_open":
            _open_breaker(b, guard, llm)
        calls = len(llm.names)

        b.start("opinion")
        sid = sid_of(b)
        b.post("/message", {"text": STATIC_RAW})
        expect_view(b, "static_form")
        assert len(llm.names) == calls, "degraded by the guard, so the LLM was not called"
        b.post("/form", {"summary": STATIC_SUMMARY, "category": "hours"})
        expect_view(b, "confirm_summary")
        assert STATIC_SUMMARY in b.last
        held = store._sessions[sid]  # a stray reference elsewhere in the process
        # Positive control: while the session lives, the input is in memory.
        assert STATIC_SUMMARY in content_in(FORM_NEEDLES, held)

        if end == "confirm":
            b.post("/confirm", {"action": "confirm"})
            expect_view(b, "ticket_issued")
            tickets.append(ticket_of(b.last))
        elif end == "abandon":
            b.post("/abandon")
            expect_view(b, "ended")
        else:
            clock.t += IDLE_TTL + 1
            b.get("/")
            expect_view(b, "choose_entry")
            guard.prune()

        # Memory: wiped with the session.
        assert sid not in guard._sessions
        found = content_in(FORM_NEEDLES, store, guard, held)
        assert found == [], f"degraded form input kept after {end}: {found}"

    # Disk: only inside the data dir, never plaintext.
    needles = (*NEEDLES, *FORM_NEEDLES, *tickets)
    root = sandbox.resolve()
    data = data_dir.resolve()
    for path in watch.written:
        p = path if path.is_absolute() else sandbox / "cwd" / path
        assert p.resolve().is_relative_to(data), f"write outside the data dir: {path}"
    for path in files_under(root):
        found = leaked(path.read_bytes(), needles)
        assert not found, f"plaintext {found} in {path}"
    for path, blob in watch.transient:
        found = leaked(blob, needles)
        assert not found, f"plaintext {found} in transient {path}"
    if end == "confirm":
        assert any(files_under(data)), "positive control: the confirmed summary was stored"

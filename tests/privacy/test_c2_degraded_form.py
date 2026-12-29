"""Constraint 2: when the model cannot be used, what the member typed goes
back to them in that one response and is kept nowhere.

Driven through the real Guard (:class:`app.guard.GuardChain`) both ways it
happens in production: an open circuit breaker and an exhausted session
budget. The conversation then ends by confirming (TRANSITION: only an app that
still has the hand-written form can), abandoning or idling out. Real storage
runs in a sandboxed data dir and every write is recorded:

* nothing is written outside the data dir, and nothing the member typed is on
  disk (also not in a file renamed / deleted along the way);
* once the session ends, neither the session store, the guard, nor a stray
  reference to the old session object holds any of it.

While the breaker is open no new opinion or feedback can be started; ticket
lookups go on.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.guard.limits import BudgetLimits

from ._disk import DiskWatch, assert_disk_is_clean, identity, saved_items  # noqa: F401
from ._flows import (
    HANDWRITTEN,
    JA_QUESTION,
    JA_RAW1,
    NEEDLES,
    STATIC_FORM_APP,
    STATIC_RAW,
    STATIC_SUMMARY,
    Browser,
    FakeClock,
    FakeLLM,
    expect_text_given_back,
    expect_view,
    settings_for,
    ticket_of,
)
from ._guard import content_in, guarded_app, sandbox, sid_of  # noqa: F401

IDLE_TTL = 60
FORM_NEEDLES = ("pvmark-static", "pvsum-static", STATIC_RAW, STATIC_SUMMARY)
LLM_CALLS = {"clarify", "categorize", "anonymize"}


def _open_breaker(app, guard, llm) -> None:  # type: ignore[no-untyped-def]
    """Trip the breaker with other members' failing LLM calls, then make the
    LLM healthy: from here on only the open breaker is in the way."""
    llm.fail = set(LLM_CALLS)
    for _ in range(guard.limits.circuit_breaker.consecutive_failures):
        other = Browser(TestClient(app, base_url="https://testserver"))
        other.start("opinion")
        other.post("/message", {"text": "pvmark-trip 残業が多い"})
        expect_view(other, "static_form" if STATIC_FORM_APP else "unavailable")
        other.get("/")
        other.post("/abandon")
    assert guard.breaker.is_open
    llm.fail = set()


@pytest.mark.parametrize("end", ["confirm", "abandon", "idle_timeout"])
@pytest.mark.parametrize("cause", ["breaker_open", "budget_exhausted"])
def test_typed_text_is_not_kept_without_a_model(
    sandbox,  # noqa: F811
    identity,  # noqa: F811
    monkeypatch,
    cause,
    end,
):
    watch = DiskWatch(monkeypatch)
    data_dir = sandbox / "data"
    clock = FakeClock()
    settings = settings_for(data_dir, PHENI_SESSION_IDLE_TTL_S=str(IDLE_TTL))
    limit_kw = {}
    if cause == "budget_exhausted":
        limit_kw["session_budget"] = BudgetLimits(max_turns=1)
    llm = FakeLLM()
    tickets: list[str] = []

    with guarded_app(data_dir, llm, clock=clock, settings=settings, **limit_kw) as (b, guard):
        store = b.app.state.sessions
        # A conversation under way, one follow-up question asked.
        b.start("opinion")
        sid = sid_of(b)
        b.post("/message", {"text": JA_RAW1})
        expect_view(b, "answer_question")
        held = store._sessions[sid]  # a stray reference elsewhere in the process
        if cause == "breaker_open":
            _open_breaker(b.app, guard, llm)
        calls = len(llm.names)

        r = b.post("/message", {"text": STATIC_RAW})
        assert len(llm.names) == calls, "refused by the guard, so the LLM was not called"
        if STATIC_FORM_APP:  # TRANSITION
            expect_view(b, "static_form")
            b.post("/form", {"summary": STATIC_SUMMARY, "category": "hours"})
            expect_view(b, "confirm_summary")
            assert STATIC_SUMMARY in b.last
            # Positive control: while the session lives, the input is in memory.
            assert STATIC_SUMMARY in content_in(FORM_NEEDLES, held)
        else:
            expect_text_given_back(b, r, STATIC_RAW)
            assert content_in(FORM_NEEDLES, store, guard, held, b.app.state.engine) == []

        if end == "confirm":
            r = b.post("/confirm", {"action": "confirm"})
            if STATIC_FORM_APP:  # TRANSITION
                expect_view(b, "ticket_issued")
                tickets.append(ticket_of(b.last))
            else:  # there is nothing a model wrote, so nothing to confirm
                assert b.view() != "ticket_issued"
                b.get("/")
                b.post("/abandon")
        elif end == "abandon":
            b.post("/abandon")
        else:
            clock.t += IDLE_TTL + 1
            b.get("/")
            expect_view(b, "choose_entry")
            guard.prune()

        # Memory: wiped with the session.
        assert sid not in guard._sessions and sid not in store._sessions
        kept = (*FORM_NEEDLES, JA_RAW1, JA_QUESTION)
        found = content_in(kept, store, guard, held)
        assert found == [], f"input kept after {end}: {found}"

    assert_disk_is_clean(
        sandbox, identity, confirmed=HANDWRITTEN, needles=(*NEEDLES, *tickets), watch=watch
    )
    items = saved_items(data_dir, identity, HANDWRITTEN)
    assert [i["ticket"] for i in items] == tickets


def test_no_new_conversation_while_the_breaker_is_open(sandbox, identity):  # noqa: F811
    data_dir = sandbox / "data"
    llm = FakeLLM()
    with guarded_app(data_dir, llm, settings=settings_for(data_dir)) as (b, guard):
        _open_breaker(b.app, guard, llm)
        calls = len(llm.names)
        for entry in ("opinion", "feedback"):
            b.c.cookies.clear()
            r = b.start(entry)
            if STATIC_FORM_APP:  # TRANSITION: starts, then degrades to the form
                b.post("/message", {"text": STATIC_RAW})
                expect_view(b, "static_form")
            else:
                assert r.status_code == 503
                expect_view(b, "unavailable")
                assert len(b.app.state.sessions) == 0
        assert len(llm.names) == calls
        # Ticket lookups need no model.
        b.c.cookies.clear()
        b.start("status")
        expect_view(b, "ask_ticket")
        b.post("/ticket", {"ticket": "ZZZZ-ZZZZ-ZZZZ"})
        expect_view(b, "status_result")
    assert_disk_is_clean(sandbox, identity, confirmed=(), needles=NEEDLES)

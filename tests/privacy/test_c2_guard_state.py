"""Constraint 2: Guard state is memory only and is wiped with the session;
the busy / rate-limit pages give the member's draft back only in that one
response and never store it.

The real web app runs with :class:`app.guard.GuardChain` wired in and with
in-memory (dev fake) storage, so a correct run writes nothing at all: every
attempt to open a file for writing, open a database or make a temp file is
recorded and must not happen.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.guard.limits import ConcurrencyLimits, RateLimits

from ._flows import (
    CSRF_RE,
    JA_RAW1,
    JA_RAW2,
    JA_SUMMARY,
    NEEDLES,
    Browser,
    FakeClock,
    FakeLLM,
    expect_view,
    files_under,
    opinion_flow_ja,
    settings_for,
)
from ._guard import (  # noqa: F401 - sandbox is a fixture
    OFF_TOPIC,
    WriteRecorder,
    content_in,
    guarded_app,
    sandbox,
    sid_of,
)

IDLE_TTL = 60
MAX_AGE = 600


@pytest.fixture
def no_writes(sandbox, monkeypatch):  # noqa: F811
    watch = WriteRecorder(monkeypatch)
    yield sandbox
    assert watch.written == [], f"guarded app wrote to disk: {watch.written}"
    assert watch.transient == []
    assert files_under(sandbox) == [], f"files left behind: {files_under(sandbox)}"


def _settings(data_dir: Path):  # type: ignore[no-untyped-def]
    return settings_for(
        data_dir,
        PHENI_DEV_FAKE_STORAGE="1",
        PHENI_SESSION_IDLE_TTL_S=str(IDLE_TTL),
        PHENI_SESSION_MAX_AGE_S=str(MAX_AGE),
    )


# ---------------------------------------------------------------- C2: guard state


END_PATHS = [
    "confirm",
    "abandon_route",
    "abandon_button",
    "off_topic_end",
    "replaced_by_new_start",
    "idle_timeout_prune",
    "max_age_prune",
]


def _end(b: Browser, path: str, clock: FakeClock, guard) -> None:  # type: ignore[no-untyped-def]
    if path == "confirm":
        b.post("/message", {"text": JA_RAW2})
        expect_view(b, "confirm_summary")
        b.post("/confirm", {"action": "confirm"})
        expect_view(b, "ticket_issued")
    elif path == "abandon_route":
        b.post("/abandon")
        expect_view(b, "ended")
    elif path == "abandon_button":
        b.post("/message", {"text": JA_RAW2})
        b.post("/confirm", {"action": "abandon"})
        expect_view(b, "ended")
    elif path == "off_topic_end":
        for _ in range(2):  # the session already has one strike
            b.post("/message", {"text": OFF_TOPIC["ja"]})
        expect_view(b, "ended")
    elif path == "replaced_by_new_start":
        # A start page still open in another tab: its start token is not
        # bound to a session, and starting replaces the live session.
        other = TestClient(b.app, base_url="https://testserver")
        token = CSRF_RE.search(other.get("/").text)
        assert token
        b.post("/start", {"entry": "opinion", "csrf": token.group(1)})
        expect_view(b, "describe")
    elif path == "idle_timeout_prune":
        clock.t += IDLE_TTL + 1
        guard.prune()  # what the background sweeper does
    elif path == "max_age_prune":
        for _ in range(MAX_AGE // (IDLE_TTL // 2)):  # stays active, never idle
            clock.t += IDLE_TTL // 2
            b.get("/")
        clock.t += 1
        guard.prune()
    else:  # pragma: no cover
        raise AssertionError(path)


@pytest.mark.parametrize("path", END_PATHS)
def test_guard_state_memory_only_and_wiped_with_session(no_writes, path):
    clock = FakeClock()
    data_dir = no_writes / "data"
    with guarded_app(data_dir, FakeLLM(), clock=clock, settings=_settings(data_dir)) as (
        b,
        guard,
    ):
        # A full guarded flow first: it must write nothing and leave no state.
        opinion_flow_ja(b)
        assert guard._sessions == {}

        b.start("opinion")
        sid = sid_of(b)
        b.post("/message", {"text": OFF_TOPIC["ja"]})  # one strike, kept in guard state
        b.post("/message", {"text": JA_RAW1})
        expect_view(b, "answer_question")
        assert sid in guard._sessions, "positive control: the guard keeps state per session"
        held = guard._sessions[sid]
        # While the session lives the guard holds no content at all.
        assert content_in(NEEDLES, guard) == [], content_in(NEEDLES, guard)

        _end(b, path, clock, guard)

        assert sid not in guard._sessions, f"guard state kept after {path}"
        assert not b.app.state.sessions._sessions.get(sid)
        assert content_in(NEEDLES, guard, held) == []
        if path != "replaced_by_new_start":
            assert guard._sessions == {}


def test_guard_keeps_no_state_for_unknown_or_dead_session(no_writes):
    clock = FakeClock()
    data_dir = no_writes / "data"
    with guarded_app(data_dir, FakeLLM(), clock=clock, settings=_settings(data_dir)) as (
        b,
        guard,
    ):
        b.start("opinion")
        b.c.cookies.set("pheni_sid", "no-such-session")
        b.post("/message", {"text": JA_RAW1, "csrf": "0" * 64})
        assert guard._sessions == {}


# ---------------------------------------------------------------- C2: busy page draft


DRAFT_CASES = ["queue_full", "queue_wait_timeout", "session_rate"]


@pytest.mark.parametrize("case", DRAFT_CASES)
def test_busy_and_rate_pages_echo_draft_only_in_that_response(no_writes, case):
    clock = FakeClock()
    guard_clock = FakeClock()
    data_dir = no_writes / "data"
    limit_kw: dict = {}
    if case == "queue_full":
        limit_kw["concurrency"] = ConcurrencyLimits(llm_parallel=1, queue_size=0)
    elif case == "queue_wait_timeout":
        limit_kw["concurrency"] = ConcurrencyLimits(
            llm_parallel=1, queue_size=1, queue_wait_seconds=0.05
        )
    else:
        limit_kw["rate"] = RateLimits(per_session_seconds_between_messages=3)
    with guarded_app(
        data_dir,
        FakeLLM(),
        clock=clock,
        guard_clock=guard_clock,
        settings=_settings(data_dir),
        **limit_kw,
    ) as (b, guard):
        store = b.app.state.sessions
        engine = b.app.state.engine
        b.start("opinion")
        sid = sid_of(b)
        b.post("/message", {"text": JA_RAW1})
        expect_view(b, "answer_question")
        held_session = store._sessions[sid]
        # Positive control: an accepted message is in memory where we look.
        assert JA_RAW1 in content_in(NEEDLES, store)

        held = None
        if case == "queue_full":
            held = guard.gate.reserve()
            assert held is not None
        elif case == "queue_wait_timeout":
            held = guard.gate.reserve()
            assert held is not None

            async def hold() -> None:
                assert await held.acquire()

            b.c.portal.call(hold)  # type: ignore[union-attr]

        jar_before = dict(b.c.cookies.items())
        r = b.post("/message", {"text": JA_RAW2})
        if case == "session_rate":
            assert r.status_code == 429
        else:
            assert r.status_code == 503 and b.view() == "busy"
        # Given back to the member to copy, in this response only.
        assert JA_RAW2 in r.text
        assert JA_RAW2 not in "".join(f"{k}: {v}" for k, v in r.headers.items())
        # Not stored client side either (in any encoding): a rejection sets no cookie.
        assert r.headers.get_list("set-cookie") == []
        assert dict(b.c.cookies.items()) == jar_before

        if held is not None:
            if case == "queue_wait_timeout":
                b.c.portal.call(held.release)  # type: ignore[union-attr]
            else:
                held.release()

        # Never stored: not in the session, the engine, the guard, nor the
        # next page the member sees.
        found = content_in((JA_RAW2, "pvmark-ja-raw2"), store, held_session, engine, guard)
        assert found == [], f"draft kept in memory: {found}"
        r = b.get("/")
        assert r.status_code == 200
        assert "pvmark-ja-raw2" not in r.text
        r = b.get("/", headers={"hx-request": "true"})
        assert "pvmark-ja-raw2" not in r.text
        assert JA_SUMMARY not in r.text  # nothing was processed either

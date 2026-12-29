"""Constraint 2: no conversation content outlives the session.

* The ticket index (SQLite, on disk) holds only a ticket hash, a status code
  and a date: no content columns, no raw ticket id, no time of day.
* Every way a session ends (submit, abandon, replaced, idle timeout, max age,
  background sweep, shutdown) wipes member text and the summary from every
  object the store, the Session and the TaskState still reference.
"""

from __future__ import annotations

import re
import sqlite3
import time
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.storage.tickets import VALID_STATUSES, TicketIndex

from ._disk import Identity, identity, saved_items  # noqa: F401 - fixture
from ._flows import (
    CSRF_RE,
    FB_SUMMARY,
    FEEDBACK_QUEUE_DIR,
    HANDWRITTEN,
    JA_NOTE,
    JA_RAW1,
    JA_RAW2,
    JA_SUMMARY2,
    NEEDLES,
    STATIC_FORM_APP,
    ZH_SUMMARY2,
    Browser,
    FakeClock,
    FakeLLM,
    degraded_flow,
    expect_text_given_back,
    expect_view,
    feedback_flow,
    files_under,
    leaked,
    opinion_flow_ja,
    opinion_flow_zh,
    queued_feedback,
    running_app,
    settings_for,
    status_lookup,
)
from ._util import deep_strings

TICKET_DB = "tickets.sqlite3"
INDEX_COLUMNS = {"ticket_hash", "status", "updated_at"}


# ---------------------------------------------------------------- ticket index


def _ticket_forms(ticket: str) -> list[str]:
    bare = ticket.replace("-", "")
    return [ticket, bare, ticket.lower(), bare.lower()]


def test_ticket_index_has_no_content_columns(tmp_path, identity: Identity):  # noqa: F811
    data_dir = tmp_path / "data"
    tickets: list[str] = []
    with running_app(data_dir, FakeLLM()) as b:
        tickets.append(opinion_flow_ja(b))
        tickets.append(opinion_flow_zh(b))
        # Changed 2026-12-16 (owner decision): feedback is published as a
        # public GitHub issue and gets no ticket, so it adds no index row.
        feedback_flow(b, "zh")
        for t in tickets:
            status_lookup(b, t)
            assert "受付済み" in b.last
        status_lookup(b, "ZZZZ-ZZZZ-ZZZZ")
    with running_app(data_dir, FakeLLM(fail=["clarify"])) as b:
        tickets += degraded_flow(b)

    # The representative's offline tool later updates a status.
    index = TicketIndex(data_dir / TICKET_DB)
    index.set_status(tickets[0], "discussing")
    index.close()

    db = data_dir / TICKET_DB
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        objects = conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall()
        tables = {name for kind, name, _ in objects if kind == "table"}
        assert tables == {"tickets"}, f"unexpected tables: {tables}"
        others = [
            (kind, name)
            for kind, name, _ in objects
            if kind != "table" and not name.startswith("sqlite_autoindex_")
        ]
        assert others == [], f"unexpected views / triggers / indexes: {others}"
        columns = [row[1] for row in conn.execute("PRAGMA table_info(tickets)")]
        assert set(columns) == INDEX_COLUMNS and len(columns) == len(INDEX_COLUMNS), columns
        rows = conn.execute("SELECT ticket_hash, status, updated_at FROM tickets").fetchall()
    finally:
        conn.close()

    assert len(rows) == len(tickets)
    hashes = [r[0] for r in rows]
    assert len(set(hashes)) == len(tickets)
    for ticket_hash, status, updated_at in rows:
        assert re.fullmatch(r"[0-9a-f]{64}", ticket_hash), "ticket_hash is not a hash"
        assert status in VALID_STATUSES
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", updated_at), f"not date-only: {updated_at!r}"
        date.fromisoformat(updated_at)
    assert sorted(r[1] for r in rows) == sorted(["discussing"] + ["received"] * (len(tickets) - 1))
    assert len(tickets) == (3 if STATIC_FORM_APP else 2)

    # Raw bytes of the database (and any journal next to it): no ticket id in
    # any typed form, no conversation content.
    needles = (*NEEDLES, *(f for t in tickets for f in _ticket_forms(t)))
    db_files = [p for p in files_under(data_dir) if p.name.startswith(TICKET_DB)]
    assert db in db_files
    for p in db_files:
        found = leaked(p.read_bytes(), needles)
        assert not found, f"{p.name} contains {found}"

    # Nothing else lives in the data dir, except the public-feedback queue
    # (changed 2026-12-16): {"lang", "text"} items, no ticket, no content
    # other than the confirmed feedback summary.
    for p in files_under(data_dir):
        assert (
            p == db
            or p.parent == data_dir / "outbox"
            or (p.parent == data_dir / FEEDBACK_QUEUE_DIR and p.suffix == ".json")
        ), p
    # Every outbox file is a checked item: one per ticket, confirmed text only.
    confirmed = (JA_SUMMARY2, ZH_SUMMARY2, *HANDWRITTEN)
    items = saved_items(data_dir, identity, confirmed)
    assert sorted(i["ticket"] for i in items) == sorted(tickets)
    assert queued_feedback(data_dir) == [{"lang": "zh", "text": FB_SUMMARY}]


# ---------------------------------------------------------------- session wipe


def _sid(b: Browser) -> str:
    sid = b.c.cookies.get("pheni_sid")
    assert sid
    return sid


def _reach_confirm(b: Browser) -> None:
    b.start("opinion")
    b.post("/message", {"text": JA_RAW1})
    expect_view(b, "answer_question")
    b.post("/message", {"text": JA_RAW2})
    b.post("/confirm", {"action": "revise", "note": JA_NOTE})
    expect_view(b, "confirm_summary")


def _content_in(*objs: object) -> list[str]:
    found: set[str] = set()
    for obj in objs:
        for s in deep_strings(obj):
            found.update(leaked(s, NEEDLES))
    return sorted(found)


END_PATHS = [
    "confirm",
    "abandon_button",
    "abandon_route",
    "abandon_mid_intake",
    "replaced_by_new_start",
    "llm_failure",
    "idle_timeout",
    "max_age",
    "background_sweep",
    "shutdown",
]


@pytest.mark.parametrize("path", END_PATHS)
def test_state_machine_end_wipes_session(tmp_path, identity, path):  # noqa: F811
    clock = FakeClock()
    settings = settings_for(
        tmp_path / "data",
        PHENI_SESSION_IDLE_TTL_S="60",
        PHENI_SESSION_MAX_AGE_S="100",
        PHENI_SESSION_SWEEP_INTERVAL_S="0.01",
    )
    llm = FakeLLM()
    cm = running_app(tmp_path / "data", llm, clock=clock, settings=settings)
    b = cm.__enter__()
    exited = False
    try:
        app = b.app
        store = app.state.sessions
        if path == "abandon_mid_intake":
            b.start("opinion")
            b.post("/message", {"text": JA_RAW1})
            expect_view(b, "answer_question")
        elif path == "llm_failure":
            # The model fails on the second message of a live conversation.
            b.start("opinion")
            b.post("/message", {"text": JA_RAW1})
            expect_view(b, "answer_question")
            llm.fail = {"clarify", "categorize", "anonymize"}
            r = b.post("/message", {"text": JA_RAW2})
            if STATIC_FORM_APP:  # TRANSITION
                expect_view(b, "static_form")
                b.post("/form", {"summary": "要約 pvsum-wipe", "category": "hours"})
                expect_view(b, "confirm_summary")
            else:
                expect_text_given_back(b, r, JA_RAW2)
                # Not kept: neither in the session nor anywhere behind it.
                for text in deep_strings((store, app.state.engine)):
                    assert not leaked(text, (JA_RAW2, "pvmark-ja-raw2"))
        else:
            _reach_confirm(b)

        # References someone might still hold after the session ends.
        session = store._sessions[_sid(b)]
        task_state = session.attachment
        assert task_state is not None
        # Positive control: content is there before the end.
        assert _content_in(session), "expected member text in the live session"
        if path != "abandon_mid_intake" and (path != "llm_failure" or STATIC_FORM_APP):
            assert _content_in(task_state), "expected the summary in the live TaskState"

        if path == "confirm" or (path == "llm_failure" and STATIC_FORM_APP):
            b.post("/confirm", {"action": "confirm"})
            expect_view(b, "ticket_issued")
        elif path == "abandon_button":
            b.post("/confirm", {"action": "abandon"})
            expect_view(b, "ended")
        elif path in ("abandon_route", "abandon_mid_intake", "llm_failure"):
            b.post("/abandon")
            expect_view(b, "ended")
        elif path == "replaced_by_new_start":
            # A start page still open in another tab: its start token is not
            # bound to a session, and starting replaces the live session.
            other = TestClient(app, base_url="https://testserver")
            token = CSRF_RE.search(other.get("/").text)
            assert token
            b.post("/start", {"entry": "status", "csrf": token.group(1)})
            expect_view(b, "ask_ticket")
            store_sid = _sid(b)
            assert store._sessions[store_sid] is not session
        elif path == "idle_timeout":
            clock.t += 61
            b.get("/")
            expect_view(b, "choose_entry")
        elif path == "max_age":
            for _ in range(2):  # stay active, but grow old
                clock.t += 50
                b.post("/confirm", {"action": "revise"})
                expect_view(b, "confirm_summary")
            clock.t += 5
            b.get("/")
            expect_view(b, "choose_entry")
        elif path == "background_sweep":
            clock.t += 61
            deadline = time.monotonic() + 5
            while len(store) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert len(store) == 0, "the app's background sweeper did not remove the session"
        elif path == "shutdown":
            cm.__exit__(None, None, None)
            exited = True
        else:  # pragma: no cover
            raise AssertionError(path)

        if path != "replaced_by_new_start":
            assert len(store) == 0
        assert session not in store._sessions.values()
        leftovers = _content_in(store, session, task_state, app.state.engine, app.state.storage)
        assert leftovers == [], f"{path}: content still reachable after the session ended"
        assert session.messages == []
        assert session.attachment is None
        assert task_state.summary is None and task_state.question is None
    finally:
        if not exited:
            cm.__exit__(None, None, None)

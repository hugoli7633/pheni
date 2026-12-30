"""Constraint 3 (and 1): Guard rejections log no content.

Every rejection path of the Guard harness (input too long / pasted / binary,
per-session rate, off-topic redirect and session end, busy, maintenance,
read-only, paused, malformed control.json) is driven through the real web
app with :class:`app.guard.GuardChain` wired in, while every log record and
the process's stdout/stderr are captured. No member text, ticket id, client
IP or session id may appear in the emitted lines (which must also have only
event / duration_ms / error_code), in the raw records before the privacy
filter, or on stdout / stderr.
"""

from __future__ import annotations

import json

import pytest

from app.guard.limits import ConcurrencyLimits, RateLimits

from ._flows import (
    JA_RAW1,
    JA_RAW2,
    NEEDLES,
    ZH_RAW1,
    ZH_RAW2,
    FakeLLM,
    expect_view,
    leaked,
    opinion_flow_ja,
    opinion_flow_zh,
    status_lookup,
)
from ._guard import BINARY, OFF_TOPIC, guarded_app, set_control, sid_of
from .test_c3_chat_endpoints import (  # noqa: F401 - fixtures
    HEADERS,
    IPV4,
    IPV6,
    LINE_RE,
    logs,
    real_storage,
)

CTL_MARK = "pvmark-ctl"
# Malformed control.json carrying content-like text and an IP: the guard must
# log only the parse error code.
MALFORMED_CONTROL = [
    "{" + CTL_MARK,
    json.dumps({"maintenance": f"{CTL_MARK} {IPV4}"}),
    json.dumps({f"{CTL_MARK}-{IPV4}": True}),
    json.dumps([CTL_MARK]),
]


@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_guard_rejections_log_no_content(tmp_path, real_storage, logs, capfd, lang):  # noqa: F811
    stream, raw = logs
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    addr = (IPV4, 4242)
    raw1, raw2 = (JA_RAW1, JA_RAW2) if lang == "ja" else (ZH_RAW1, ZH_RAW2)
    flow = opinion_flow_ja if lang == "ja" else opinion_flow_zh
    sids: list[str] = []
    tickets: list[str] = []

    with guarded_app(
        data_dir,
        FakeLLM(),
        client_addr=addr,
        concurrency=ConcurrencyLimits(llm_parallel=1, queue_size=0),
    ) as (b, guard):
        tickets.append(flow(b))

        # Input layer: too long, pasted (too many lines), binary.
        b.start("opinion", lang)
        sids.append(sid_of(b))
        r = b.post("/message", {"text": raw1 + "あ" * 900}, headers=HEADERS)
        assert r.status_code == 400
        r = b.post("/message", {"text": "pvmark-paste" + "\na" * 70}, headers=HEADERS)
        assert r.status_code == 400
        r = b.post("/message", {"text": BINARY}, headers=HEADERS)
        assert r.status_code == 400
        r = b.post("/confirm", {"action": "revise", "note": raw2 + "x" * 900}, headers=HEADERS)
        assert r.status_code == 400

        # Concurrency: queue full -> busy page.
        held = guard.gate.reserve()
        assert held is not None
        r = b.post("/message", {"text": raw2}, headers=HEADERS)
        assert r.status_code == 503 and b.view() == "busy"
        held.release()

        # Off-topic: two redirects, the third ends the session.
        b.get("/")
        for _ in range(3):
            b.post("/message", {"text": OFF_TOPIC[lang]}, headers=HEADERS)
        expect_view(b, "ended")

        # Global switches, with a live session.
        b.start("opinion", lang)
        sids.append(sid_of(b))
        set_control(data_dir, json.dumps({"maintenance": True}))
        assert b.c.get("/", headers=HEADERS).status_code == 503
        r = b.post("/message", {"text": raw1}, headers=HEADERS)
        assert r.status_code == 503 and b.view() == "maintenance"
        set_control(data_dir, json.dumps({"read_only": True}))
        b.get("/")
        r = b.post("/message", {"text": raw1}, headers=HEADERS)
        assert r.status_code == 503
        b.c.cookies.clear()
        status_lookup(b, tickets[0], lang)  # still allowed in read-only
        set_control(data_dir, json.dumps({"pause_new_sessions": True}))
        b.c.cookies.clear()
        b.get("/")
        r = b.post("/start", {"entry": "opinion", "lang": lang}, headers=HEADERS)
        assert r.status_code == 503

        # Malformed control.json: normal mode, only the error code logged.
        for content in MALFORMED_CONTROL:
            set_control(data_dir, content)
            b.c.cookies.clear()
            b.start("opinion", lang)
            sids.append(sid_of(b))
            b.post("/message", {"text": raw1}, headers=HEADERS)
            expect_view(b, "answer_question")
        (data_dir / "control.json").unlink()

    # Per-session rate limit (needs a non-zero interval).
    with guarded_app(
        data_dir,
        FakeLLM(),
        client_addr=addr,
        rate=RateLimits(per_session_seconds_between_messages=3),
    ) as (b, _):
        b.start("opinion", lang)
        sids.append(sid_of(b))
        b.post("/message", {"text": raw1}, headers=HEADERS)
        expect_view(b, "answer_question")
        r = b.post("/message", {"text": raw2}, headers=HEADERS)
        assert r.status_code == 429

    out = stream.getvalue()
    captured = capfd.readouterr()
    needles = (*NEEDLES, *tickets, *sids, CTL_MARK, IPV4, IPV6, "beef")

    # Positive controls: every rejection path ran and was logged as a code.
    for expected in (
        "event=guard.rejected.input error_code=GUARD_INPUT_TOO_LONG",
        "event=guard.rejected.input error_code=GUARD_INPUT_PASTE",
        "event=guard.rejected.input error_code=GUARD_INPUT_BINARY",
        "event=guard.rejected.concurrency error_code=GUARD_BUSY",
        "event=guard.rejected.off_topic error_code=GUARD_OFF_TOPIC",
        "event=guard.rejected.off_topic error_code=GUARD_OFF_TOPIC_END",
        "event=guard.rejected.control error_code=GUARD_MAINTENANCE",
        "event=guard.rejected.control error_code=GUARD_READ_ONLY",
        "event=guard.rejected.control error_code=GUARD_PAUSED",
        "event=guard.rejected.session_rate error_code=GUARD_RATE_SESSION",
        "event=guard.control_malformed error_code=CONTROL_",
        "event=web.guard_rejected error_code=GUARD_",
    ):
        assert expected in out, f"expected {expected!r} in the log"
    assert len(sids) == len(set(sids)) >= 6

    # 1. Emitted lines: only the three fields, no content.
    assert not leaked(out, needles), f"leaked into logs: {leaked(out, needles)}"
    for line in out.splitlines():
        assert LINE_RE.match(line), f"log line has more than event/duration/error: {line!r}"

    # 2. Raw records, before the filter.
    assert raw.records
    for name, msg, structured, text in raw.records:
        found = leaked(text, needles)
        assert not found, f"{name} handed {found} to logging (event {msg!r})"
        if name == "app" or name.startswith("app."):
            assert structured, f"{name} logged without log_event: {msg!r}"

    # 3. stdout / stderr.
    for name, text in (("stdout", captured.out), ("stderr", captured.err)):
        assert not leaked(text, needles), f"leaked to {name}: {leaked(text, needles)}"

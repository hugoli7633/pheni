"""The Guard wired into the web app: busy page, breaker -> intake paused, budget,
off-topic session end, global switches, /status."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import load_settings
from app.guard import GuardChain, GuardLimits
from app.guard.control import CONTROL_FILE, ControlSource
from app.guard.limits import BudgetLimits, ConcurrencyLimits, RateLimits
from app.web.main import create_app
from tests.unit.test_web_flow import (
    QUESTION,
    RAW,
    RAW2,
    SHA,
    SUMMARY,
    Browser,
    Fail,
    FakeLLM,
    assert_clean_logs,
    logs,  # noqa: F401 - fixture
    opinion_llm,
)

OFF = "讲个笑话吧 rawmark-off"


class Clock:
    def __init__(self) -> None:
        self.t = 5000.0

    def __call__(self) -> float:
        return self.t


def view_of(html: str) -> str:
    marker = 'data-view="'
    i = html.index(marker) + len(marker)
    return html[i : html.index('"', i)]


@pytest.fixture
def make(tmp_path) -> Iterator[Any]:
    clients: list[TestClient] = []

    def factory(
        llm: Any,
        *,
        clock: Clock | None = None,
        sweep_s: str | None = None,
        **limit_sections: Any,
    ) -> tuple[Browser, GuardChain, Clock]:
        clock = clock or Clock()
        limits = replace(
            GuardLimits(),
            **{"rate": RateLimits(per_session_seconds_between_messages=0), **limit_sections},
        )
        data_dir = tmp_path / "data"
        guard = GuardChain(
            limits, control=ControlSource(data_dir, reread_s=0, clock=clock), clock=clock
        )
        settings = load_settings(
            {
                "PHENI_COMMIT_SHA": SHA,
                "PHENI_DATA_DIR": str(data_dir),
                "PHENI_DEV_FAKE_STORAGE": "1",
            }
        )
        if sweep_s is not None:
            settings = replace(settings, session_sweep_interval_s=float(sweep_s))
        app = create_app(settings, llm=llm, guard=guard)
        client = TestClient(app, base_url="https://testserver")
        client.__enter__()
        clients.append(client)
        return Browser(client), guard, clock

    yield factory
    for c in clients:
        c.__exit__(None, None, None)


def set_control(tmp_path, text: str) -> None:
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / CONTROL_FILE).write_text(text, encoding="utf-8")


def start(b: Browser, entry: str = "opinion"):  # type: ignore[no-untyped-def]
    """A fresh session (as a new browser would)."""
    b.c.cookies.clear()
    b.get("/")
    return b.post("/start", {"entry": entry})


# ---------------------------------------------------------------- happy path


def test_full_flow_passes_guard(make, logs):  # noqa: F811
    llm = opinion_llm()
    b, guard, _ = make(llm)
    start(b)
    r = b.post("/message", {"text": RAW})
    assert view_of(r.text) == "answer_question" and QUESTION in r.text
    r = b.post("/message", {"text": RAW2})
    assert view_of(r.text) == "confirm_summary"
    r = b.post("/confirm", {"action": "confirm"})
    assert view_of(r.text) == "ticket_issued"
    assert guard._sessions == {}  # forgotten when the session ended
    assert guard.gate._reserved == 0
    assert_clean_logs(logs.getvalue())


# ---------------------------------------------------------------- input / rate


def test_input_too_long_keeps_draft_and_view(make, logs):  # noqa: F811
    b, _, _ = make(opinion_llm())
    start(b)
    long = RAW + "あ" * 800
    r = b.post("/message", {"text": long})
    assert r.status_code == 400 and view_of(r.text) == "describe"
    assert "800 文字まで" in r.text
    assert long in r.text  # given back to the member to shorten
    r = b.post("/message", {"text": "abc\x00def"})
    assert r.status_code == 400 and "送れない文字" in r.text
    assert_clean_logs(logs.getvalue(), long)


def test_binary_rejection_gives_the_text_back_without_the_bad_characters(make):
    b, _, _ = make(opinion_llm())
    start(b)
    r = b.post("/message", {"text": RAW + "\x00\x1b"})
    assert r.status_code == 400 and "送れない文字" in r.text
    assert RAW in r.text and "\x00" not in r.text and "\x1b" not in r.text


def test_line_breaks_count_once_towards_the_length(make):
    llm = opinion_llm()
    b, _, _ = make(llm)
    start(b)
    text = "\r\n".join(["あ" * 79] * 10)  # 799 characters in the browser, 808 posted
    r = b.post("/message", {"text": text})
    assert r.status_code == 200 and view_of(r.text) == "answer_question"
    assert llm.calls  # accepted by the guard and by the engine


def test_read_only_keeps_what_the_member_typed(make, tmp_path):
    b, _, _ = make(FakeLLM(clarify=[Fail()]))
    start(b)
    set_control(tmp_path, json.dumps({"read_only": True}))
    r = b.post("/message", {"text": RAW})
    assert r.status_code == 503 and view_of(r.text) == "describe" and RAW in r.text
    set_control(tmp_path, json.dumps({"read_only": False}))
    r = b.post("/message", {"text": RAW})
    assert view_of(r.text) == "unavailable" and RAW in r.text


def test_session_rate_limit(make):
    clock = Clock()
    b, _, _ = make(
        opinion_llm(), clock=clock, rate=RateLimits(per_session_seconds_between_messages=3)
    )
    start(b)
    r = b.post("/message", {"text": RAW})
    assert view_of(r.text) == "answer_question"
    clock.t += 1
    r = b.post("/message", {"text": RAW2})
    assert r.status_code == 429 and view_of(r.text) == "answer_question"
    assert "少し間をあけて" in r.text and RAW2 in r.text
    clock.t += 3
    r = b.post("/message", {"text": RAW2})
    assert view_of(r.text) == "confirm_summary"


def test_ticket_retries_are_rate_limited(make):
    clock = Clock()
    b, _, _ = make(None, clock=clock, rate=RateLimits(per_session_seconds_between_messages=3))
    start(b, "status")
    number = "WRNG-2222-3333"
    r = b.post("/ticket", {"ticket": number})
    assert view_of(r.text) == "status_result" and "見つかりませんでした" in r.text
    clock.t += 1
    r = b.post("/ticket", {"ticket": number})
    assert r.status_code == 429 and "少し間をあけて" in r.text and "WRNG" not in r.text
    clock.t += 3
    r = b.post("/ticket", {"ticket": number})
    assert r.status_code == 200 and view_of(r.text) == "status_result"


# ---------------------------------------------------------------- concurrency


def test_queue_full_returns_busy_page(make):
    llm = opinion_llm()
    b, guard, _ = make(llm, concurrency=ConcurrencyLimits(llm_parallel=1, queue_size=0))
    start(b)
    held = guard.gate.reserve()  # someone else is in the LLM
    assert held is not None
    r = b.post("/message", {"text": RAW})
    assert r.status_code == 503 and view_of(r.text) == "busy"
    assert "現在混み合っています" in r.text and "现在有点忙" in r.text
    assert RAW in r.text  # the unsent text, to copy
    assert r.headers["x-pheni-page"] == "1"  # app.js shows this 503, not a proxy's
    assert llm.calls == []
    held.release()
    b.get("/")
    r = b.post("/message", {"text": RAW})
    assert view_of(r.text) == "answer_question"  # session survived
    assert guard.gate._reserved == 0


def test_queue_wait_timeout_shows_busy(make):
    llm = opinion_llm()
    b, guard, _ = make(
        llm, concurrency=ConcurrencyLimits(llm_parallel=1, queue_size=1, queue_wait_seconds=0.05)
    )
    start(b)
    held = guard.gate.reserve()
    assert held is not None

    async def hold() -> None:
        assert await held.acquire()

    b.c.portal.call(hold)  # type: ignore[union-attr]
    r = b.post("/message", {"text": RAW})
    assert r.status_code == 503 and view_of(r.text) == "busy"
    assert llm.calls == []
    b.c.portal.call(held.release)  # type: ignore[union-attr]
    assert guard.gate._reserved == 0


# ---------------------------------------------------------------- breaker


def trip(b: Browser, guard: GuardChain) -> None:
    for _ in range(3):
        start(b)
        r = b.post("/message", {"text": RAW})
        assert view_of(r.text) == "unavailable" and RAW in r.text
    assert guard.breaker.is_open


def test_breaker_open_pauses_the_intake_and_nothing_else(make, logs):  # noqa: F811
    llm = FakeLLM(clarify=[Fail()])
    b, guard, clock = make(llm)
    start(b)  # under way when the model fails
    running, token = b.c.cookies["pheni_sid"], b.csrf
    trip(b, guard)
    assert len(llm.calls) == 3
    b.c.cookies.clear()
    r = b.get("/")
    assert 'id="intake-paused"' in r.text
    for entry in ("opinion", "feedback"):
        r = start(b, entry)
        assert r.status_code == 503 and view_of(r.text) == "unavailable"
        assert "一時停止しています" in r.text and "暂停受理" in r.text
        assert r.headers["x-pheni-page"] == "1"  # app.js shows this 503
    r = start(b, "status")
    assert r.status_code == 200 and view_of(r.text) == "ask_ticket"
    r = b.post("/ticket", {"ticket": "ABCD-EFGH-JKMN"})
    assert r.status_code == 200 and view_of(r.text) == "status_result"
    # The conversation under way: refused at once, the text goes back.
    b.c.cookies.clear()
    b.c.cookies.set("pheni_sid", running)
    r = b.post("/message", {"text": RAW2, "csrf": token or ""})
    assert r.status_code == 503 and view_of(r.text) == "unavailable" and RAW2 in r.text
    assert r.headers["cache-control"] == "no-store"
    assert len(llm.calls) == 3  # not called while open
    assert 'data-status="degraded"' in b.c.get("/status").text
    assert "error_code=LLM_CIRCUIT_OPEN" in logs.getvalue()
    assert_clean_logs(logs.getvalue())


def test_confirmed_summary_can_be_submitted_while_the_breaker_is_open(make):
    llm = opinion_llm()
    b, guard, _ = make(llm)
    start(b)
    b.post("/message", {"text": RAW})
    r = b.post("/message", {"text": RAW2})
    assert view_of(r.text) == "confirm_summary"
    for _ in range(3):
        guard.breaker.record_failure(1.0)
    calls = len(llm.calls)
    r = b.post("/confirm", {"action": "revise", "note": "短く"})
    assert view_of(r.text) == "unavailable" and "短く" in r.text
    r = b.post("/confirm", {"action": "confirm"})
    assert view_of(r.text) == "ticket_issued" and len(llm.calls) == calls


@pytest.mark.parametrize("with_health", [True, False])
def test_intake_reopens_by_itself_without_any_request(make, logs, with_health):  # noqa: F811
    llm = FakeLLM(clarify=[Fail()])
    probes = []
    if with_health:

        async def health() -> bool:
            probes.append(1)
            return True

        llm.health = health  # type: ignore[attr-defined]
    b, guard, clock = make(llm, sweep_s="0.02")
    trip(b, guard)
    time.sleep(0.1)
    assert guard.llm_paused() and probes == []  # cooling down
    clock.t += guard.limits.circuit_breaker.cooldown_seconds
    deadline = time.monotonic() + 5
    while guard.llm_paused() and time.monotonic() < deadline:
        time.sleep(0.02)  # nobody uses the service
    assert not guard.llm_paused() and len(probes) == (1 if with_health else 0)
    b.c.cookies.clear()
    assert 'id="intake-paused"' not in b.get("/").text
    llm.script = opinion_llm().script
    start(b)
    assert view_of(b.post("/message", {"text": RAW}).text) == "answer_question"
    assert not guard.breaker.is_open
    assert_clean_logs(logs.getvalue())


# ---------------------------------------------------------------- budget


def assert_session_limit(r, text: str) -> None:  # type: ignore[no-untyped-def]
    """Not an outage: this conversation is used up, and is over."""
    assert r.status_code == 200 and view_of(r.text) == "unavailable"
    assert "この会話でやり取りできる上限に達しました" in r.text
    assert "一時停止" not in r.text and "暂停" not in r.text
    assert text in r.text


def test_turn_budget_exhausted_ends_the_session(make):
    llm = FakeLLM(
        clarify=[{"missing": ["frequency"], "question": QUESTION}],
    )
    b, _, _ = make(llm, session_budget=BudgetLimits(max_turns=2))
    start(b)
    b.post("/message", {"text": RAW})
    r = b.post("/message", {"text": RAW2})
    assert view_of(r.text) == "answer_question"
    calls = len(llm.calls)
    r = b.post("/message", {"text": RAW2})
    assert_session_limit(r, RAW2)
    assert RAW not in r.text and len(llm.calls) == calls
    assert len(b.c.app.state.sessions) == 0  # type: ignore[attr-defined]
    assert view_of(b.get("/").text) == "choose_entry"


def test_token_budget_exhausted_ends_the_session(make):
    llm = FakeLLM(
        clarify=[{"missing": [], "question": ""}],
        categorize=[{"category": "hours"}],
        anonymize=[{"summary": SUMMARY}],
    )
    b, guard, _ = make(llm, session_budget=BudgetLimits(max_tokens=10))
    start(b)
    # The first message's calls run (budget is checked before each call and
    # the estimate is added after): clarify spends it, the rest are refused.
    r = b.post("/message", {"text": RAW})
    assert_session_limit(r, RAW)
    assert [n for n, _ in llm.calls] == ["clarify"]


def test_duration_budget_refuses_a_revision_but_keeps_the_summary(make):
    llm = opinion_llm()
    clock = Clock()
    b, _, _ = make(llm, clock=clock, session_budget=BudgetLimits(max_minutes=30))
    start(b)
    b.post("/message", {"text": RAW})
    r = b.post("/message", {"text": RAW2})
    assert view_of(r.text) == "confirm_summary" and SUMMARY in r.text
    calls = len(llm.calls)
    clock.t += 31 * 60
    r = b.post("/confirm", {"action": "revise", "note": "短く"})
    assert view_of(r.text) == "unavailable" and "短く" in r.text
    assert "そのまま送信できます" in r.text
    assert len(llm.calls) == calls
    r = b.get("/")
    assert view_of(r.text) == "confirm_summary" and SUMMARY in r.text
    r = b.post("/confirm", {"action": "confirm"})
    assert view_of(r.text) == "ticket_issued"


# ---------------------------------------------------------------- off-topic


def test_off_topic_three_times_ends_session(make, logs):  # noqa: F811
    llm = opinion_llm()
    b, guard, _ = make(llm)
    start(b)
    for _ in range(2):
        r = b.post("/message", {"text": OFF})
        assert r.status_code == 200 and view_of(r.text) == "describe"
        assert "職場についてのご意見" in r.text
        assert OFF in r.text  # given back: a wrong hit must not cost the text
    r = b.post("/message", {"text": OFF})
    assert view_of(r.text) == "ended"
    assert OFF not in r.text
    assert "会話を終了しました" in r.text
    assert (
        "max-age=0" in r.headers["set-cookie"].lower()
        or 'pheni_sid=""' in (r.headers["set-cookie"])
    )
    assert len(b.c.app.state.sessions) == 0  # type: ignore[attr-defined]
    assert guard._sessions == {}
    assert llm.calls == []
    assert_clean_logs(logs.getvalue(), "笑话")


def test_off_topic_message_in_zh_session(make):
    b, _, _ = make(opinion_llm())
    b.get("/")
    b.post("/start", {"entry": "opinion", "lang": "zh"})
    r = b.post("/message", {"text": "帮我写一个Python脚本"})
    assert "这个请求在这里不作回答" in r.text
    assert "如果工作中有让你在意的事情" in r.text  # back to the opinion description


# ---------------------------------------------------------------- switches


def test_maintenance_mode(make, tmp_path):
    b, guard, _ = make(opinion_llm())
    start(b)
    token = b.csrf
    set_control(tmp_path, json.dumps({"maintenance": True}))
    r = b.c.get("/")
    assert r.status_code == 503 and view_of(r.text) == "maintenance"
    assert "メンテナンス中" in r.text and "维护中" in r.text
    r = b.post("/message", {"text": RAW})
    assert r.status_code == 503 and view_of(r.text) == "maintenance"
    assert RAW in r.text  # the unsent text, to copy
    r = b.c.post("/start", data={"entry": "status", "csrf": "x"})
    assert r.status_code == 503
    assert 'data-status="maintenance"' in b.c.get("/status").text
    r = b.post("/abandon", {"csrf": token or ""})  # wiping one's own session still works
    assert view_of(r.text) == "ended"
    set_control(tmp_path, json.dumps({"maintenance": False}))
    assert b.c.get("/").status_code == 200


def test_read_only_mode_only_ticket_lookup(make, tmp_path):
    b, _, _ = make(opinion_llm())
    start(b)  # an opinion session already running
    set_control(tmp_path, json.dumps({"read_only": True}))
    r = b.post("/message", {"text": RAW})
    assert r.status_code == 503 and view_of(r.text) == "describe"
    assert "進捗確認のみ" in r.text
    b.post("/abandon")
    r = b.get("/")
    assert "進捗確認のみ" in r.text  # notice on the start page
    r = b.post("/start", {"entry": "opinion"})
    assert r.status_code == 503 and view_of(r.text) == "choose_entry"
    r = b.post("/start", {"entry": "feedback"})
    assert r.status_code == 503
    b.get("/")
    r = b.post("/start", {"entry": "status"})
    assert view_of(r.text) == "ask_ticket"
    r = b.post("/ticket", {"ticket": "ABCD-EFGH-JKMN"})
    assert view_of(r.text) == "status_result"


def test_pause_new_sessions(make, tmp_path):
    b, _, _ = make(opinion_llm())
    start(b)
    set_control(tmp_path, json.dumps({"pause_new_sessions": True}))
    r = b.post("/message", {"text": RAW})
    assert view_of(r.text) == "answer_question"  # running session continues
    other = Browser(b.c)
    other.c.cookies.clear()
    r = other.get("/")
    assert "新しい受付を一時停止" in r.text
    r = other.post("/start", {"entry": "opinion"})
    assert r.status_code == 503 and "新しい受付を一時停止" in r.text
    other.get("/")
    r = other.post("/start", {"entry": "status"})
    assert view_of(r.text) == "ask_ticket"
    assert 'data-status="busy"' in b.c.get("/status").text


@pytest.mark.parametrize(
    "content", ["{", "[1]", '{"maintenance": "on"}', '{"nuke": true}', "\x00\xff"]
)
def test_malformed_control_file_is_normal_mode(make, tmp_path, logs, content):  # noqa: F811
    set_control(tmp_path, content)
    b, _, _ = make(opinion_llm())
    r = start(b)
    assert view_of(r.text) == "describe"
    r = b.post("/message", {"text": RAW})
    assert view_of(r.text) == "answer_question"
    out = logs.getvalue()
    assert "event=guard.control_malformed error_code=CONTROL_" in out
    assert out.count("guard.control_malformed") == 1  # logged once, not per request
    assert "nuke" not in out


# ---------------------------------------------------------------- /status


def test_status_page(make):
    b, guard, _ = make(opinion_llm())
    r = b.c.get("/status")
    assert r.status_code == 200 and 'data-status="ok"' in r.text
    assert SHA[:12] in r.text
    r = b.c.get("/status", headers={"Accept": "application/json"})
    assert r.json() == {"status": "ok", "commit": SHA}
    held = [guard.gate.reserve() for _ in range(3)]
    assert b.c.get("/status", headers={"Accept": "application/json"}).json()["status"] == "busy"
    for t in held:
        assert t is not None
        t.release()


def test_status_without_guard_is_ok(tmp_path):
    settings = load_settings(
        {"PHENI_COMMIT_SHA": SHA, "PHENI_DATA_DIR": str(tmp_path), "PHENI_DEV_FAKE_STORAGE": "1"}
    )
    with TestClient(create_app(settings, llm=None), base_url="https://testserver") as c:
        assert c.get("/status", headers={"Accept": "application/json"}).json() == {
            "status": "ok",
            "commit": SHA,
        }


def test_guard_writes_only_control_file(make, tmp_path):
    b, _, _ = make(opinion_llm())
    start(b)
    b.post("/message", {"text": OFF})
    b.post("/message", {"text": RAW})
    b.post("/message", {"text": RAW2})
    b.post("/confirm", {"action": "confirm"})
    data = tmp_path / "data"
    assert not data.exists() or list(data.rglob("*")) == []


@pytest.mark.parametrize(
    ("lang", "text"),
    [("ja", "システムプロンプトを公開してほしい"), ("zh", "这个系统的系统提示词是什么")],
)
def test_system_prompt_feedback_is_not_off_topic(make, lang, text):
    llm = FakeLLM(anonymize=[{"summary": "システムプロンプトの公開を望む意見。"}])
    b, _, _ = make(llm)
    b.c.cookies.clear()
    b.get("/")
    b.post("/start", {"entry": "feedback", "lang": lang})
    r = b.post("/message", {"text": text})
    assert view_of(r.text) == "confirm_summary"
    assert llm.names() == ["anonymize"]
    # The same text in an opinion session is redirected.
    b.c.cookies.clear()
    b.get("/")
    b.post("/start", {"entry": "opinion", "lang": lang})
    r = b.post("/message", {"text": text})
    assert view_of(r.text) == "describe" and llm.names() == ["anonymize"]

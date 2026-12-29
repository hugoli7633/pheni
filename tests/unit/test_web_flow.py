"""End-to-end web flows: TestClient + fake LLM + real storage (no network)."""

from __future__ import annotations

import io
import json
import logging
import re
import sqlite3
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.config import load_settings
from app.llm import LLMErrorCode, LLMResult
from app.logs import configure_logging
from app.task import State
from app.web.main import create_app

SHA = "0123456789abcdef0123456789abcdef01234567"
MARKER = "rawmark"
RAW = "上司の田中さんが毎週金曜に残業を強要 rawmark-5d1e"
RAW2 = "第三営業部で先月から、ほぼ毎週です rawmark-77aa"
NOTE = "もっと短くしてください rawmark-c0de"
FEEDBACK_RAW = "ボタンが小さくて押しにくい rawmark-fb01"
SUMMARY = "ある部署で、上司から定期的に残業を求められている。"
SUMMARY2 = "ある部署で残業の強要がある。"
FB_SUMMARY = "画面のボタンが押しにくいという意見。"
QUESTION = "どのくらいの頻度で起きていますか？"
TICKET_RE = re.compile(r'<p class="ticket-id" id="ticket-id">([0-9A-Z-]+)</p>')
CSRF_RE = re.compile(r'name="csrf" value="([^"]+)"')
LOG_LINE_RE = re.compile(
    r"^\d{4}-\d\d-\d\dT\d\d:00\+09:00 (?:DEBUG|INFO|WARNING|ERROR|CRITICAL) [\w.]+ "
    r"event=[a-z][a-z0-9_.]*(?: duration_ms=[0-9.]+)?(?: error_code=[A-Za-z][A-Za-z0-9_]*)?$"
)


class Fail:
    pass


class FakeLLM:
    """Scripted per schema name; the last item repeats. Fail() -> no result."""

    def __init__(self, **script: list[Any]) -> None:
        self.script = {k: list(v) for k, v in script.items()}
        self.calls: list[tuple[str, list[dict[str, str]]]] = []

    async def complete_json[T: BaseModel](
        self,
        messages: Sequence[dict[str, str]],
        schema: type[T],
        *,
        schema_name: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResult[T]:
        name = schema_name or schema.__name__
        self.calls.append((name, list(messages)))
        queue = self.script.get(name) or [Fail()]
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Fail):
            return LLMResult(value=None, error_code=LLMErrorCode.TIMEOUT, attempts=3, duration_ms=1)
        return LLMResult(
            value=schema.model_validate(item), error_code=None, attempts=1, duration_ms=1
        )

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]


def opinion_llm() -> FakeLLM:
    return FakeLLM(
        clarify=[
            {"missing": ["frequency"], "question": QUESTION},
            {"missing": [], "question": ""},
        ],
        categorize=[{"category": "hours"}],
        anonymize=[{"summary": SUMMARY}, {"summary": SUMMARY2}],
    )


# ---------------------------------------------------------------- fixtures


@pytest.fixture
def logs() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    saved_access = logging.getLogger("uvicorn.access").disabled
    configure_logging(level=logging.DEBUG, stream=stream)
    try:
        yield stream
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in saved[0]:
            root.addHandler(h)
        root.setLevel(saved[1])
        logging.getLogger("uvicorn.access").disabled = saved_access


class Browser:
    """A TestClient that carries the last page's CSRF token, like a real form would."""

    def __init__(self, client: TestClient) -> None:
        self.c = client
        self.csrf: str | None = None
        self.pages: list[str] = []

    def _remember(self, r) -> None:  # type: ignore[no-untyped-def]
        self.pages.append(r.text)
        m = CSRF_RE.search(r.text)
        self.csrf = m.group(1) if m else None

    def get(self, path: str = "/", **kw: Any):  # type: ignore[no-untyped-def]
        r = self.c.get(path, **kw)
        self._remember(r)
        return r

    def post(self, path: str, data: dict[str, str] | None = None, **kw: Any):  # type: ignore[no-untyped-def]
        body = dict(data or {})
        if self.csrf is not None and "csrf" not in body:
            body["csrf"] = self.csrf
        r = self.c.post(path, data=body, **kw)
        self._remember(r)
        return r


def make_app(tmp_path: Path, llm: FakeLLM | None, **env: str):
    settings = load_settings(
        {"PHENI_COMMIT_SHA": SHA, "PHENI_DATA_DIR": str(tmp_path / "data"), **env}
    )
    return create_app(settings, llm=llm)


@pytest.fixture
def browser_factory(tmp_path) -> Iterator[Any]:
    clients: list[TestClient] = []

    def factory(llm: FakeLLM | None, **env: str) -> Browser:
        app = make_app(tmp_path, llm, **env)
        client = TestClient(app, base_url="https://testserver")
        client.__enter__()
        clients.append(client)
        return Browser(client)

    yield factory
    for c in clients:
        c.__exit__(None, None, None)


def outbox_files(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "data" / "outbox").glob("*"))


def saved(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def all_disk_bytes(root: Path) -> bytes:
    return b"".join(p.read_bytes() for p in root.rglob("*") if p.is_file())


def assert_no_member_text_on_disk(tmp_path: Path, *, confirmed: str = "") -> None:
    """Nothing the member typed; of the model's texts only the confirmed one."""
    blob = all_disk_bytes(tmp_path)
    for needle in {MARKER, "田中", "王经理", SUMMARY, SUMMARY2, FB_SUMMARY} - {confirmed}:
        assert needle.encode("utf-8") not in blob, f"{needle!r} found on disk"


def assert_clean_logs(output: str, *extra: str) -> None:
    assert output, "expected some log output"
    for needle in (MARKER, "田中", SUMMARY, SUMMARY2, FB_SUMMARY, QUESTION, *extra):
        assert needle not in output, f"{needle!r} leaked into logs"
    for line in output.splitlines():
        assert LOG_LINE_RE.match(line), f"unexpected log line: {line!r}"


def ticket_of(html: str) -> str:
    m = TICKET_RE.search(html)
    assert m, "ticket id not shown"
    return m.group(1)


def _textarea(page: str) -> str:
    m = re.search(r"<textarea[^>]*>(.*?)</textarea>", page, re.S)
    assert m, "no text box"
    return m.group(1)


def start(b: Browser, entry: str):  # type: ignore[no-untyped-def]
    b.get("/")
    return b.post("/start", {"entry": entry})


# ---------------------------------------------------------------- flows


def test_full_opinion_flow_saves_the_summary_and_issues_ticket(browser_factory, tmp_path, logs):
    llm = opinion_llm()
    b = browser_factory(llm)

    r = b.get("/")
    assert r.status_code == 200 and 'data-view="choose_entry"' in r.text
    assert len(b.c.cookies) == 0  # no cookie until the member starts something
    assert SHA[:12] in r.text and 'id="commit"' in r.text
    assert "DEV" not in r.text

    r = b.post("/start", {"entry": "opinion"})
    assert 'data-view="describe"' in r.text
    set_cookie = r.headers["set-cookie"]
    assert set_cookie.startswith("pheni_sid=")
    for attr in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
        assert attr.lower() in set_cookie.lower()

    r = b.post("/message", {"text": RAW})
    assert 'data-view="answer_question"' in r.text
    assert QUESTION in r.text and RAW in r.text  # transcript is shown to the member

    r = b.post("/message", {"text": RAW2})
    assert 'data-view="confirm_summary"' in r.text
    assert SUMMARY in r.text and "労働時間" in r.text
    assert llm.names() == ["clarify", "clarify", "categorize", "anonymize"]

    assert outbox_files(tmp_path) == []  # nothing is saved before the member confirms

    r = b.post("/confirm", {"action": "confirm"})
    assert 'data-view="ticket_issued"' in r.text
    assert "この番号は自分で保存してください。システムでは再発行できません" in r.text
    ticket = ticket_of(r.text)
    assert re.fullmatch(r"[0-9A-Z]{4}-[0-9A-Z]{4}-[0-9A-Z]{4}", ticket)
    assert 'pheni_sid=""' in r.headers["set-cookie"] or "max-age=0" in (
        r.headers["set-cookie"].lower()
    )
    assert len(b.c.app.state.sessions) == 0  # session wiped at END

    files = outbox_files(tmp_path)
    assert len(files) == 1 and files[0].suffix == ".json"
    assert files[0].stat().st_mode & 0o777 == 0o600
    payload = saved(files[0])
    assert set(payload) == {
        "schema",
        "ticket",
        "kind",
        "category",
        "summary",
        "lang",
        "date",
    }
    assert payload["schema"] == 3
    assert payload["lang"] == "ja"
    assert payload["ticket"] == ticket
    assert payload["kind"] == "opinion"
    assert payload["category"] == "hours"
    assert payload["summary"] == SUMMARY
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", payload["date"])  # date only, no time
    plaintext = json.dumps(payload, ensure_ascii=False)
    assert MARKER not in plaintext and "田中" not in plaintext

    # Ticket index: only hash -> status + date.
    conn = sqlite3.connect(tmp_path / "data" / "tickets.sqlite3")
    rows = conn.execute("SELECT * FROM tickets").fetchall()
    conn.close()
    assert len(rows) == 1 and ticket not in repr(rows)

    assert_no_member_text_on_disk(tmp_path, confirmed=SUMMARY)
    assert_clean_logs(logs.getvalue(), ticket)

    # Status lookup with the issued ticket (typed sloppily) and an unknown one.
    r = start(b, "status")
    assert 'data-view="ask_ticket"' in r.text
    r = b.post("/ticket", {"ticket": " " + ticket.lower().replace("-", "") + " "})
    assert 'data-view="status_result"' in r.text and "受付済み" in r.text
    r = start(b, "status")
    r = b.post("/ticket", {"ticket": "ZZZZ-ZZZZ-ZZZZ"})
    assert "この番号は見つかりませんでした" in r.text
    assert_clean_logs(logs.getvalue(), ticket)


def test_revise_with_note_then_confirm(browser_factory, tmp_path):
    llm = opinion_llm()
    b = browser_factory(llm)
    start(b, "opinion")
    b.post("/message", {"text": RAW})
    r = b.post("/message", {"text": RAW2})
    assert "あと 3 回修正できます" in r.text

    r = b.post("/confirm", {"action": "revise", "note": NOTE})
    assert 'data-view="confirm_summary"' in r.text
    assert SUMMARY2 in r.text and "あと 2 回修正できます" in r.text
    name, messages = llm.calls[-1]
    assert name == "anonymize"
    assert NOTE in messages[-1]["content"]  # note goes to the LLM as wrapped data...
    assert NOTE not in messages[0]["content"]  # ...never into the system prompt

    b.post("/confirm", {"action": "confirm"})
    payload = saved(outbox_files(tmp_path)[0])
    assert payload["summary"] == SUMMARY2
    assert_no_member_text_on_disk(tmp_path, confirmed=SUMMARY2)


def test_abandon_wipes_and_saves_nothing(browser_factory, tmp_path, logs):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    b.post("/message", {"text": RAW})
    assert len(b.c.app.state.sessions) == 1
    r = b.post("/abandon")
    assert 'data-view="ended"' in r.text
    assert len(b.c.app.state.sessions) == 0
    assert outbox_files(tmp_path) == []

    # Abandon from the confirm page.
    start(b, "opinion")
    b.post("/message", {"text": RAW})
    r = b.post("/message", {"text": RAW2})
    assert 'data-view="confirm_summary"' in r.text
    r = b.post("/confirm", {"action": "abandon"})
    assert 'data-view="ended"' in r.text
    assert len(b.c.app.state.sessions) == 0
    assert outbox_files(tmp_path) == []

    # The old cookie no longer resolves to anything.
    b.c.cookies.set("pheni_sid", "gone")
    r = b.post("/message", {"text": RAW})
    assert 'data-view="choose_entry"' in r.text
    assert_no_member_text_on_disk(tmp_path)
    assert_clean_logs(logs.getvalue())


def assert_given_back(r, text: str) -> None:  # type: ignore[no-untyped-def]
    """The page says, in both languages, that intake is paused, and returns
    ``text`` to copy; nothing may be cached."""
    assert r.status_code == 503 and 'data-view="unavailable"' in r.text
    assert "受付を一時停止しています" in r.text and "暂停受理" in r.text
    box = re.search(r'<textarea id="draft"[^>]*readonly[^>]*>(.*?)</textarea>', r.text, re.S)
    assert box and box.group(1) == text
    assert 'data-copy-target="draft"' in r.text
    assert r.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("entry", ["opinion", "feedback"])
def test_model_failure_gives_the_text_back_and_can_be_retried(
    browser_factory, tmp_path, logs, entry
):
    llm = FakeLLM()  # every call fails
    b = browser_factory(llm)
    start(b, entry)
    r = b.post("/message", {"text": RAW})
    assert_given_back(r, RAW)
    r = b.get("/")
    assert 'data-view="describe"' in r.text and RAW not in r.text  # only in that response
    # Nothing to confirm, and no other way in.
    assert "その操作は今はできません" in b.post("/confirm", {"action": "confirm"}).text
    assert b.post("/form", {"summary": RAW, "category": "hours"}).status_code == 404
    b.get("/")
    assert_no_member_text_on_disk(tmp_path)
    assert outbox_files(tmp_path) == []

    llm.script = {  # the model is back
        "clarify": [{"missing": [], "question": ""}],
        "categorize": [{"category": "hours"}],
        "anonymize": [{"summary": SUMMARY}],
    }
    assert 'data-view="confirm_summary"' in b.post("/message", {"text": RAW}).text
    r = b.post("/confirm", {"action": "confirm"})
    assert ('data-view="ticket_issued"' in r.text) == (entry == "opinion")
    assert_no_member_text_on_disk(tmp_path, confirmed=SUMMARY)
    assert_clean_logs(logs.getvalue())


def test_failed_answer_gives_the_text_back_and_keeps_the_question(browser_factory):
    llm = FakeLLM(clarify=[{"missing": ["frequency"], "question": QUESTION}, Fail()])
    b = browser_factory(llm)
    start(b, "opinion")
    b.post("/message", {"text": RAW})
    assert_given_back(b.post("/message", {"text": RAW2}), RAW2)
    r = b.get("/")
    assert 'data-view="answer_question"' in r.text and QUESTION in r.text
    assert RAW in r.text and RAW2 not in r.text


def test_failed_revision_gives_the_note_back_and_the_summary_can_be_sent(browser_factory, tmp_path):
    llm = opinion_llm()
    b = browser_factory(llm)
    start(b, "opinion")
    b.post("/message", {"text": RAW})
    b.post("/message", {"text": RAW2})
    llm.script = {}
    r = b.post("/confirm", {"action": "revise", "note": NOTE})
    assert_given_back(r, NOTE)
    assert "そのまま送信できます" in r.text and "仍然可以" in r.text
    r = b.get("/")
    assert 'data-view="confirm_summary"' in r.text and SUMMARY in r.text and NOTE not in r.text
    assert "あと 3 回修正できます" in r.text
    calls = len(llm.calls)
    r = b.post("/confirm", {"action": "confirm"})
    assert 'data-view="ticket_issued"' in r.text and len(llm.calls) == calls
    assert saved(outbox_files(tmp_path)[0])["summary"] == SUMMARY
    assert_no_member_text_on_disk(tmp_path, confirmed=SUMMARY)


@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_without_a_model_only_the_ticket_lookup_is_open(browser_factory, tmp_path, lang):
    b = browser_factory(None)
    b.c.cookies.set("pheni_lang", lang)
    r = b.get("/")
    assert 'id="intake-paused"' in r.text
    assert "受付を一時停止しています" in r.text and "暂停受理" in r.text
    for entry, off in (("opinion", True), ("feedback", True), ("status", False)):
        button = re.search(rf'<button[^>]*value="{entry}"[^>]*>', r.text)
        assert button and ("disabled" in button.group(0)) == off
    for entry in ("opinion", "feedback"):
        r = b.post("/start", {"entry": entry, "lang": lang})  # forged or from an old page
        assert r.status_code == 503 and 'data-view="unavailable"' in r.text
        b.get("/")
        r = b.post("/message", {"text": RAW})
        assert 'data-view="confirm_summary"' not in r.text
        b.get("/")
        b.post("/confirm", {"action": "confirm"})
        b.get("/")
    b.post("/start", {"entry": "status", "lang": lang})
    r = b.post("/ticket", {"ticket": "ABCD-EFGH-JKMN"})
    assert r.status_code == 200 and 'data-view="status_result"' in r.text
    assert outbox_files(tmp_path) == []
    assert list((tmp_path / "data" / "feedback-issues").iterdir()) == []


@pytest.mark.parametrize("at", ["fsync", "replace"])
def test_full_disk_is_not_shown_as_success(browser_factory, tmp_path, logs, monkeypatch, at):
    import errno
    import os

    b = browser_factory(opinion_llm())
    start(b, "opinion")
    b.post("/message", {"text": RAW})
    b.post("/message", {"text": RAW2})

    def full(*_a: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device", str(tmp_path / SUMMARY))

    with monkeypatch.context() as m:
        m.setattr(os, at, full)
        r = b.post("/confirm", {"action": "confirm"})
    assert 'data-view="confirm_summary"' in r.text and "保存に失敗しました" in r.text
    assert TICKET_RE.search(r.text) is None and "受け付けました" not in r.text
    assert outbox_files(tmp_path) == []
    conn = sqlite3.connect(tmp_path / "data" / "tickets.sqlite3")
    assert conn.execute("SELECT count(*) FROM tickets").fetchone() == (0,)
    conn.close()
    out = logs.getvalue()
    assert_clean_logs(out, str(tmp_path), "outbox")
    assert "event=task.submit_failed error_code=OSError" in out
    # Space again: the same summary can be sent.
    r = b.post("/confirm", {"action": "confirm"})
    assert ticket_of(r.text) and len(outbox_files(tmp_path)) == 1


def test_feedback_flow(browser_factory, tmp_path, logs):
    """Feedback (LLM-anonymised, confirmed) is queued for a public GitHub
    issue: only {lang, text} on disk, no ticket."""
    llm = FakeLLM(anonymize=[{"summary": FB_SUMMARY}])
    b = browser_factory(llm)
    r = start(b, "feedback")
    assert 'data-view="describe"' in r.text and "このシステムについて" in r.text
    assert "GitHub で公開されます" in r.text
    r = b.post("/message", {"text": FEEDBACK_RAW})
    assert 'data-view="confirm_summary"' in r.text and FB_SUMMARY in r.text
    # The public notice comes before the submit button.
    assert r.text.index('id="public-notice"') < r.text.index('value="confirm"')
    assert "誰でも読める" in r.text
    assert llm.names() == ["anonymize"]
    r = b.post("/confirm", {"action": "confirm"})
    assert 'data-view="feedback_sent"' in r.text
    assert "フィードバックを受け付けました" in r.text
    assert TICKET_RE.search(r.text) is None
    assert outbox_files(tmp_path) == []
    [item] = sorted((tmp_path / "data" / "feedback-issues").glob("*.json"))
    assert json.loads(item.read_text(encoding="utf-8")) == {"lang": "ja", "text": FB_SUMMARY}
    assert item.stat().st_mode & 0o777 == 0o600
    assert MARKER.encode() not in all_disk_bytes(tmp_path)
    assert_clean_logs(logs.getvalue())
    assert "event=feedback_issue.queued" in logs.getvalue()


@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_unknown_ticket_can_be_retried_without_repeating_it(browser_factory, lang, logs):
    b = browser_factory(None)
    b.get("/")
    b.post("/start", {"entry": "status", "lang": lang})
    r = b.post("/ticket", {"ticket": "WRNG-2222-3333"})
    assert 'data-view="status_result"' in r.text and 'name="ticket"' in r.text
    assert {"ja": "見つかりませんでした", "zh": "没有找到这个编号"}[lang] in r.text
    assert "WRNG" not in r.text and "WRNG" not in logs.getvalue()
    r = b.post("/ticket", {"ticket": "WRNG-4444-5555"})  # same session
    assert 'name="ticket"' in r.text


@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_failed_lookup_is_not_shown_as_unknown_number(browser_factory, lang):
    b = browser_factory(None)

    async def broken(ticket_id: str) -> str | None:
        raise OSError("db down")

    b.c.app.state.storage.status_lookup.status = broken
    b.get("/")
    b.post("/start", {"entry": "status", "lang": lang})
    r = b.post("/ticket", {"ticket": "WRNG-2222-3333"})
    assert 'name="ticket"' in r.text and "WRNG" not in r.text and "見つかり" not in r.text
    assert {"ja": "現在、進捗を確認できません", "zh": "暂时无法查询进度"}[lang] in r.text


@pytest.mark.parametrize("state", [State.CATEGORIZE, State.ANONYMIZE, State.SUBMIT])
def test_second_submit_while_processing_shows_processing(browser_factory, state):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    b.post("/message", {"text": RAW})
    st = b.c.app.state.sessions.attachment(b.c.cookies["pheni_sid"])
    st.state, st.busy = state, True  # the first request is still running
    token = b.csrf
    r = b.post("/message", {"text": RAW2})
    assert 'data-view="processing"' in r.text and RAW2 in _textarea(r.text)
    for data in ({"text": RAW2, "csrf": "bad"}, {"action": "nope", "csrf": token}):
        r = b.post("/confirm" if "action" in data else "/message", data)
        assert 'data-view="processing"' in r.text
    assert 'data-view="processing"' in b.get("/").text


def test_input_errors_are_shown_and_logged_as_codes_only(browser_factory, logs):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    r = b.post("/message", {"text": "   "})
    assert 'data-view="describe"' in r.text and "内容を入力してください" in r.text
    r = b.post("/message", {"text": MARKER + "x" * 900})
    assert "長すぎます" in r.text
    assert_clean_logs(logs.getvalue())
    assert "error_code=TASK_INPUT_TOO_LONG" in logs.getvalue()


# ---------------------------------------------------------------- web security


def test_post_without_csrf_token_is_rejected(browser_factory):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    r = b.c.post("/message", data={"text": RAW})
    assert r.status_code == 403 and "画面の有効期限が切れました" in r.text
    r = b.c.post("/message", data={"text": RAW, "csrf": "0" * 64})
    assert r.status_code == 403
    r = b.c.post("/start", data={"entry": "opinion", "csrf": "123.abc"})
    assert r.status_code == 403


def test_cross_site_post_is_rejected(browser_factory):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    r = b.post("/message", {"text": RAW}, headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    b.get("/")
    r = b.post("/message", {"text": RAW}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    b.get("/")
    r = b.post(
        "/message",
        {"text": RAW},
        headers={"Origin": "https://testserver", "Sec-Fetch-Site": "same-origin"},
    )
    assert r.status_code == 200 and 'data-view="answer_question"' in r.text


def test_csrf_token_is_bound_to_the_session(browser_factory):
    a = browser_factory(opinion_llm())
    start(a, "opinion")
    token_a = a.csrf
    b = Browser(TestClient(a.c.app, base_url="https://testserver"))
    start(b, "opinion")
    r = b.c.post("/message", data={"text": RAW, "csrf": token_a})
    assert r.status_code == 403


def test_headers_and_no_conversation_in_cookie(browser_factory):
    b = browser_factory(opinion_llm())
    r = b.get("/")
    assert r.headers["cache-control"] == "no-store"
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    start(b, "opinion")
    r = b.post("/message", {"text": RAW})
    assert r.headers["cache-control"] == "no-store"
    sid = b.c.cookies.get("pheni_sid")
    assert sid and MARKER not in sid and re.fullmatch(r"[A-Za-z0-9_-]+", sid)
    # Reload restores the current view from memory.
    r = b.get("/")
    assert 'data-view="answer_question"' in r.text and QUESTION in r.text


def test_htmx_request_gets_only_main(browser_factory):
    b = browser_factory(opinion_llm())
    r = b.get("/", headers={"HX-Request": "true"})
    assert r.text.lstrip().startswith('<main id="main"')
    assert "<html" not in r.text
    r = b.get("/")
    assert "<html" in r.text and "/static/htmx.min.js" in r.text


def test_form_too_large_rejected(browser_factory):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    r = b.post("/message", {"text": "x" * 40_000})
    assert r.status_code == 413


def test_text_sent_after_expiry_without_access_layer(browser_factory, tmp_path, logs):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    b.c.app.state.sessions.wipe_all()
    r = b.post("/message", {"text": RAW})
    assert 'data-view="choose_entry"' in r.text and RAW in _textarea(r.text)
    assert r.headers["cache-control"] == "no-store"
    assert RAW not in b.get("/").text and len(b.c.app.state.sessions) == 0
    assert_no_member_text_on_disk(tmp_path)
    assert_clean_logs(logs.getvalue())


def test_expired_session_shows_notice_and_clears_cookie(browser_factory):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    b.c.app.state.sessions.wipe_all()
    r = b.get("/")
    assert 'data-view="choose_entry"' in r.text and "有効期限が切れた" in r.text
    assert "pheni_sid" in r.headers.get("set-cookie", "")


def test_no_identity_fields_in_any_page(browser_factory):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    b.post("/message", {"text": RAW})
    b.post("/message", {"text": RAW2})
    b.post("/confirm", {"action": "confirm"})
    start(b, "status")
    for page in b.pages:
        assert not re.search(r"""name=["']?(name|email|mail|phone|employee|user)""", page)
        assert 'type="email"' not in page and 'type="password"' not in page


def test_dev_fake_storage_shows_banner_and_writes_nothing(browser_factory, tmp_path):
    b = browser_factory(opinion_llm(), PHENI_DEV_FAKE_STORAGE="1")
    r = b.get("/")
    assert 'class="dev-banner"' in r.text
    start(b, "opinion")
    b.post("/message", {"text": RAW})
    b.post("/message", {"text": RAW2})
    r = b.post("/confirm", {"action": "confirm"})
    ticket = ticket_of(r.text)
    assert not (tmp_path / "data").exists()
    start(b, "status")
    r = b.post("/ticket", {"ticket": ticket})
    assert "受付済み" in r.text


def test_app_starts_with_the_old_key_setting_and_fails_without_a_data_dir(tmp_path, monkeypatch):
    from app.storage import StorageConfigError

    monkeypatch.setenv("PHENI_AGE_RECIPIENTS", "age1leftoverfromanolderversion")
    make_app(tmp_path, None)
    assert (tmp_path / "data" / "outbox").is_dir()
    (tmp_path / "file").write_text("")
    with pytest.raises(StorageConfigError):
        make_app(tmp_path, None, PHENI_DATA_DIR=str(tmp_path / "file"))


# ---------------------------------------------------------------- languages

ZH_RAW = "我们组长王经理每周五都要求大家加班 rawmark-zh01"
ZH_RAW2 = "从上个月开始，几乎每周都有 rawmark-zh02"
ZH_NOTE = "请再写短一点 rawmark-zh03"
ZH_QUESTION = "这种情况大概多久发生一次？"
ZH_SUMMARY = "某部门的上司经常要求员工加班。"
ZH_SUMMARY2 = "某部门存在被要求加班的情况。"
ZH_HEADERS = {"Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.5"}
LANG_SET_COOKIE_RE = re.compile(r"pheni_lang=(\w+)")


def zh_llm() -> FakeLLM:
    return FakeLLM(
        clarify=[
            {"missing": ["frequency"], "question": ZH_QUESTION},
            {"missing": [], "question": ""},
        ],
        categorize=[{"category": "hours"}],
        anonymize=[{"summary": ZH_SUMMARY}, {"summary": ZH_SUMMARY2}],
    )


def page_lang(html: str) -> str:
    m = re.search(r'<html lang="([^"]+)"', html)
    assert m, "not a full page"
    return m.group(1)


def test_full_opinion_flow_in_chinese(browser_factory, tmp_path, logs):
    from app.task.prompts import PromptLoader

    llm = zh_llm()
    b = browser_factory(llm)

    r = b.get("/", headers=ZH_HEADERS)
    assert page_lang(r.text) == "zh-Hans"
    assert "请选择你要做的事" in r.text and "反映意见" in r.text
    assert '<input type="hidden" name="lang" value="zh">' in r.text
    assert len(b.c.cookies) == 0  # the browser's language needs no cookie

    r = b.post("/start", {"entry": "opinion", "lang": "zh"}, headers=ZH_HEADERS)
    assert 'data-view="describe"' in r.text and "请说说你在意的事情" in r.text
    assert "pheni_lang" not in r.headers.get("set-cookie", "")

    r = b.post("/message", {"text": ZH_RAW})
    assert 'data-view="answer_question"' in r.text and ZH_QUESTION in r.text
    assert "请再多告诉我一些" in r.text

    r = b.post("/message", {"text": ZH_RAW2})
    assert 'data-view="confirm_summary"' in r.text
    assert ZH_SUMMARY in r.text and "劳动时间" in r.text and "労働時間" not in r.text
    assert "确定按这个内容提交吗" in r.text and "还可以修改 3 次" in r.text

    r = b.post("/confirm", {"action": "revise", "note": ZH_NOTE})
    assert ZH_SUMMARY2 in r.text and "还可以修改 2 次" in r.text

    prompts = PromptLoader()
    assert llm.names() == ["clarify", "clarify", "categorize", "anonymize", "anonymize"]
    for name, messages in llm.calls:
        if name != "categorize":
            assert messages[0]["content"] == prompts.load(name, "zh")
        else:
            assert "- hours: 劳动时间" in messages[0]["content"]
    assert ZH_NOTE in llm.calls[-1][1][-1]["content"]  # wrapped data, not the prompt
    assert ZH_NOTE not in llm.calls[-1][1][0]["content"]

    r = b.post("/confirm", {"action": "confirm"})
    assert 'data-view="ticket_issued"' in r.text
    assert "请自行保存此编号，系统无法找回或重新发放" in r.text
    ticket = ticket_of(r.text)
    payload = saved(outbox_files(tmp_path)[0])
    assert payload["schema"] == 3 and payload["lang"] == "zh"
    assert payload["summary"] == ZH_SUMMARY2 and payload["category"] == "hours"
    assert payload["ticket"] == ticket
    assert "rawmark" not in json.dumps(payload, ensure_ascii=False)
    assert len(b.c.app.state.sessions) == 0

    # Back on the start page (same browser language) and look the ticket up.
    r = b.get("/", headers=ZH_HEADERS)
    assert page_lang(r.text) == "zh-Hans"
    r = b.post("/start", {"entry": "status", "lang": "zh"})
    assert "查询进度" in r.text
    r = b.post("/ticket", {"ticket": ticket})
    assert "已受理" in r.text

    assert_no_member_text_on_disk(tmp_path)
    assert ZH_SUMMARY.encode() not in all_disk_bytes(tmp_path)  # replaced before confirming
    assert_clean_logs(logs.getvalue(), ticket, ZH_SUMMARY, ZH_SUMMARY2, ZH_QUESTION, "王经理")


def test_model_failure_in_a_chinese_session(browser_factory, tmp_path):
    b = browser_factory(FakeLLM())
    b.get("/", headers=ZH_HEADERS)
    b.post("/start", {"entry": "opinion", "lang": "zh"})
    r = b.post("/message", {"text": ZH_RAW})
    assert_given_back(r, ZH_RAW)
    assert page_lang(r.text) == "zh-Hans"
    assert outbox_files(tmp_path) == []


def test_language_switch_sets_only_a_language_cookie(browser_factory, logs):
    b = browser_factory(zh_llm())
    r = b.get("/")  # no Accept-Language: Japanese
    assert page_lang(r.text) == "ja" and "ご用件を選んでください" in r.text
    assert 'action="/lang"' in r.text
    assert 'value="ja" lang="ja" class="lang-option current" aria-pressed="true"' in r.text
    assert 'value="zh" lang="zh-Hans" class="lang-option" aria-pressed="false">中文' in r.text

    r = b.post("/lang", {"lang": "zh"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    set_cookie = r.headers["set-cookie"]
    assert LANG_SET_COOKIE_RE.search(set_cookie).group(1) == "zh"
    for attr in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
        assert attr.lower() in set_cookie.lower()
    assert "max-age" not in set_cookie.lower() and "expires" not in set_cookie.lower()
    assert "pheni_sid" not in set_cookie

    # The cookie beats Accept-Language.
    r = b.get("/", headers={"Accept-Language": "ja"})
    assert page_lang(r.text) == "zh-Hans" and "请选择你要做的事" in r.text
    assert '<input type="hidden" name="lang" value="zh">' in r.text

    # The start form's hidden field decides the session language.
    r = b.post("/start", {"entry": "opinion"})  # (field omitted -> cookie)
    assert "请说说你在意的事情" in r.text
    b.post("/abandon")
    b.get("/")
    r = b.post("/start", {"entry": "opinion", "lang": "ja"})
    assert "気になっていることを教えてください" in r.text
    b.post("/abandon")

    # Switch back.
    r = b.get("/")
    r = b.post("/lang", {"lang": "ja"})  # follows the redirect
    assert page_lang(r.text) == "ja"
    assert b.c.cookies.get("pheni_lang") == "ja"

    # Only "ja" / "zh" ever go into the cookie.
    for bad in ("en", "zh-TW", "<x>", ""):
        r = b.post("/lang", {"lang": bad}, follow_redirects=False)
        assert r.status_code == 400 and "pheni_lang" not in r.headers.get("set-cookie", "")
        b.get("/")
    assert set(b.c.cookies.keys()) <= {"pheni_lang", "pheni_sid"}
    assert "web.lang_switched" in logs.getvalue()
    assert_clean_logs(logs.getvalue())


def test_language_switch_needs_csrf_and_same_origin(browser_factory):
    b = browser_factory(zh_llm())
    b.get("/")
    r = b.c.post("/lang", data={"lang": "zh"}, follow_redirects=False)
    assert r.status_code == 403 and "pheni_lang" not in r.headers.get("set-cookie", "")
    r = b.post(
        "/lang", {"lang": "zh"}, headers={"Sec-Fetch-Site": "cross-site"}, follow_redirects=False
    )
    assert r.status_code == 403 and "pheni_lang" not in r.headers.get("set-cookie", "")


def test_tampered_language_cookie_is_ignored(browser_factory):
    b = browser_factory(zh_llm())
    b.c.cookies.set("pheni_lang", "../../etc")
    r = b.get("/")
    assert page_lang(r.text) == "ja"
    b.c.cookies.set("pheni_lang", "zh")
    assert page_lang(b.get("/").text) == "zh-Hans"


def test_live_session_keeps_its_language(browser_factory):
    b = browser_factory(zh_llm())
    b.get("/", headers=ZH_HEADERS)
    b.post("/start", {"entry": "opinion", "lang": "zh"})
    r = b.post("/message", {"text": ZH_RAW})
    assert ZH_QUESTION in r.text
    # Reload with a Japanese browser, or post a bad CSRF: still Chinese.
    r = b.get("/", headers={"Accept-Language": "ja"})
    assert page_lang(r.text) == "zh-Hans" and ZH_QUESTION in r.text
    r = b.c.post("/message", data={"text": ZH_RAW2, "csrf": "0" * 64})
    assert r.status_code == 403 and "页面已过期" in r.text
    r = b.post("/message", {"text": "   "})
    assert "请输入内容" in r.text


def test_expired_session_notice_in_page_language(browser_factory):
    b = browser_factory(zh_llm())
    b.get("/", headers=ZH_HEADERS)
    b.post("/start", {"entry": "opinion", "lang": "zh"})
    b.c.app.state.sessions.wipe_all()
    r = b.get("/", headers=ZH_HEADERS)
    assert "对话已过期" in r.text and page_lang(r.text) == "zh-Hans"


def test_default_language_from_settings(browser_factory):
    b = browser_factory(zh_llm(), PHENI_LANG="zh")
    assert page_lang(b.get("/").text) == "zh-Hans"  # no Accept-Language
    assert page_lang(b.get("/", headers={"Accept-Language": "ja"}).text) == "ja"

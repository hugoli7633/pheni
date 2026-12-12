"""End-to-end web flows: TestClient + fake LLM + real age storage (no network).

The age identity here is generated per test and only ever exists in memory:
decrypting the queued file is something only tests (and the representative's
offline tools) do.
"""

from __future__ import annotations

import io
import json
import logging
import re
import sqlite3
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pyrage
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from pyrage import x25519

from app.config import load_settings
from app.llm import LLMErrorCode, LLMResult
from app.logs import configure_logging
from app.storage.queue import AGE_MAGIC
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
STATIC_SUMMARY = "職場で残業が多いと感じている。"
QUESTION = "どのくらいの頻度で起きていますか？"
TICKET_RE = re.compile(r'<p class="ticket-id" id="ticket-id">([0-9A-Z-]+)</p>')
CSRF_RE = re.compile(r'name="csrf" value="([^"]+)"')
LOG_LINE_RE = re.compile(
    r"^\S+ \S+ (?:DEBUG|INFO|WARNING|ERROR|CRITICAL) [\w.]+ "
    r"event=[a-z][a-z0-9_.]*(?: duration_ms=[0-9.]+)?(?: error_code=[A-Za-z][A-Za-z0-9_]*)?$"
)


class Fail:
    pass


class FakeLLM:
    """Scripted per schema name; the last item repeats. Fail() -> degraded result."""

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
def identity(monkeypatch) -> x25519.Identity:
    ident = x25519.Identity.generate()
    monkeypatch.setenv("PHENI_AGE_RECIPIENTS", str(ident.to_public()))
    monkeypatch.delenv("PHENI_DEV_FAKE_STORAGE", raising=False)
    return ident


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


def decrypt(path: Path, ident: x25519.Identity) -> dict[str, Any]:
    data = path.read_bytes()
    assert data.startswith(AGE_MAGIC)
    return json.loads(pyrage.decrypt(data, [ident]).decode("utf-8"))


def all_disk_bytes(root: Path) -> bytes:
    return b"".join(p.read_bytes() for p in root.rglob("*") if p.is_file())


def assert_no_member_text_on_disk(tmp_path: Path) -> None:
    blob = all_disk_bytes(tmp_path)
    for needle in (MARKER, "田中", SUMMARY, SUMMARY2, FB_SUMMARY, STATIC_SUMMARY):
        assert needle.encode("utf-8") not in blob, f"{needle!r} found in plaintext on disk"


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


def start(b: Browser, entry: str):  # type: ignore[no-untyped-def]
    b.get("/")
    return b.post("/start", {"entry": entry})


# ---------------------------------------------------------------- flows


def test_full_opinion_flow_encrypts_and_issues_ticket(browser_factory, identity, tmp_path, logs):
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
    assert len(files) == 1 and files[0].suffix == ".age"
    payload = decrypt(files[0], identity)
    assert set(payload) == {"schema", "ticket", "kind", "category", "summary", "degraded", "date"}
    assert payload["schema"] == 1
    assert payload["ticket"] == ticket
    assert payload["kind"] == "opinion"
    assert payload["category"] == "hours"
    assert payload["summary"] == SUMMARY
    assert payload["degraded"] is False
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", payload["date"])  # date only, no time
    plaintext = json.dumps(payload, ensure_ascii=False)
    assert MARKER not in plaintext and "田中" not in plaintext

    # Ticket index: only hash -> status + date.
    conn = sqlite3.connect(tmp_path / "data" / "tickets.sqlite3")
    rows = conn.execute("SELECT * FROM tickets").fetchall()
    conn.close()
    assert len(rows) == 1 and ticket not in repr(rows)

    assert_no_member_text_on_disk(tmp_path)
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


def test_revise_with_note_then_confirm(browser_factory, identity, tmp_path):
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
    payload = decrypt(outbox_files(tmp_path)[0], identity)
    assert payload["summary"] == SUMMARY2
    assert_no_member_text_on_disk(tmp_path)


def test_abandon_wipes_and_saves_nothing(browser_factory, identity, tmp_path, logs):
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


@pytest.mark.parametrize("llm", [None, FakeLLM()], ids=["no_llm", "llm_failing"])
def test_degraded_static_form(browser_factory, identity, tmp_path, logs, llm):
    b = browser_factory(llm)
    start(b, "opinion")
    r = b.post("/message", {"text": RAW})
    assert 'data-view="static_form"' in r.text
    assert "自動で要約するしくみが使えません" in r.text

    r = b.post("/form", {"summary": STATIC_SUMMARY})  # no category picked
    assert 'data-view="static_form"' in r.text and "分類を選んでください" in r.text

    r = b.post("/form", {"summary": STATIC_SUMMARY, "category": "hours"})
    assert 'data-view="confirm_summary"' in r.text and STATIC_SUMMARY in r.text

    r = b.post("/confirm", {"action": "revise"})  # back to the form, prefilled
    assert 'data-view="static_form"' in r.text and STATIC_SUMMARY in r.text
    b.post("/form", {"summary": STATIC_SUMMARY, "category": "hours"})

    r = b.post("/confirm", {"action": "confirm"})
    assert 'data-view="ticket_issued"' in r.text
    payload = decrypt(outbox_files(tmp_path)[0], identity)
    assert payload["degraded"] is True
    assert payload["summary"] == STATIC_SUMMARY and payload["category"] == "hours"
    assert_no_member_text_on_disk(tmp_path)
    assert_clean_logs(logs.getvalue(), STATIC_SUMMARY)


def test_feedback_flow(browser_factory, identity, tmp_path, logs):
    llm = FakeLLM(anonymize=[{"summary": FB_SUMMARY}])
    b = browser_factory(llm)
    r = start(b, "feedback")
    assert 'data-view="describe"' in r.text and "このシステムについて" in r.text
    r = b.post("/message", {"text": FEEDBACK_RAW})
    assert 'data-view="confirm_summary"' in r.text and FB_SUMMARY in r.text
    assert llm.names() == ["anonymize"]
    r = b.post("/confirm", {"action": "confirm"})
    assert "フィードバックを受け付けました" in r.text
    ticket = ticket_of(r.text)
    payload = decrypt(outbox_files(tmp_path)[0], identity)
    assert payload["kind"] == "feedback" and payload["category"] is None
    assert payload["summary"] == FB_SUMMARY and payload["ticket"] == ticket
    assert_no_member_text_on_disk(tmp_path)
    assert_clean_logs(logs.getvalue(), ticket)


def test_input_errors_are_shown_and_logged_as_codes_only(browser_factory, identity, logs):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    r = b.post("/message", {"text": "   "})
    assert 'data-view="describe"' in r.text and "内容を入力してください" in r.text
    r = b.post("/message", {"text": MARKER + "x" * 900})
    assert "長すぎます" in r.text
    assert_clean_logs(logs.getvalue())
    assert "error_code=TASK_INPUT_TOO_LONG" in logs.getvalue()


# ---------------------------------------------------------------- web security


def test_post_without_csrf_token_is_rejected(browser_factory, identity):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    r = b.c.post("/message", data={"text": RAW})
    assert r.status_code == 403 and "画面の有効期限が切れました" in r.text
    r = b.c.post("/message", data={"text": RAW, "csrf": "0" * 64})
    assert r.status_code == 403
    r = b.c.post("/start", data={"entry": "opinion", "csrf": "123.abc"})
    assert r.status_code == 403


def test_cross_site_post_is_rejected(browser_factory, identity):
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


def test_csrf_token_is_bound_to_the_session(browser_factory, identity):
    a = browser_factory(opinion_llm())
    start(a, "opinion")
    token_a = a.csrf
    b = Browser(TestClient(a.c.app, base_url="https://testserver"))
    start(b, "opinion")
    r = b.c.post("/message", data={"text": RAW, "csrf": token_a})
    assert r.status_code == 403


def test_headers_and_no_conversation_in_cookie(browser_factory, identity):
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


def test_htmx_request_gets_only_main(browser_factory, identity):
    b = browser_factory(opinion_llm())
    r = b.get("/", headers={"HX-Request": "true"})
    assert r.text.lstrip().startswith('<main id="main"')
    assert "<html" not in r.text
    r = b.get("/")
    assert "<html" in r.text and "/static/htmx.min.js" in r.text


def test_form_too_large_rejected(browser_factory, identity):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    r = b.post("/message", {"text": "x" * 40_000})
    assert r.status_code == 413


def test_expired_session_shows_notice_and_clears_cookie(browser_factory, identity):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    b.c.app.state.sessions.wipe_all()
    r = b.get("/")
    assert 'data-view="choose_entry"' in r.text and "有効期限が切れた" in r.text
    assert "pheni_sid" in r.headers.get("set-cookie", "")


def test_no_identity_fields_in_any_page(browser_factory, identity):
    b = browser_factory(opinion_llm())
    start(b, "opinion")
    b.post("/message", {"text": RAW})
    b.post("/message", {"text": RAW2})
    b.post("/confirm", {"action": "confirm"})
    start(b, "status")
    for page in b.pages:
        assert not re.search(r"""name=["']?(name|email|mail|phone|employee|user)""", page)
        assert 'type="email"' not in page and 'type="password"' not in page


def test_dev_fake_storage_shows_banner_and_writes_nothing(browser_factory, tmp_path, monkeypatch):
    monkeypatch.delenv("PHENI_AGE_RECIPIENTS", raising=False)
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


def test_app_fails_fast_without_recipients(tmp_path, monkeypatch):
    from app.storage import StorageConfigError

    monkeypatch.delenv("PHENI_AGE_RECIPIENTS", raising=False)
    with pytest.raises(StorageConfigError):
        make_app(tmp_path, None)
    monkeypatch.setenv("PHENI_AGE_RECIPIENTS", "age1notarealkey")
    with pytest.raises(StorageConfigError):
        make_app(tmp_path, None)
    assert not (tmp_path / "data").exists()

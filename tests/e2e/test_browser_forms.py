"""End to end in a real headless Chromium: the forms really post.

Runs in CI as the separate, non-required ``e2e`` job (.github/workflows/ci.yml),
which sets PHENI_E2E_REQUIRED=1 so a missing Playwright or browser fails
instead of skipping. Run locally:

    uv run --with playwright playwright install chromium   # once
    uv run --with playwright pytest tests/e2e -q

No request header is injected: the browser sends its own Origin /
Sec-Fetch-Site, which is the point (a no-referrer policy made Chromium post
``Origin: null`` and every form failed with WEB_CROSS_SITE).
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REQUIRED = os.environ.get("PHENI_E2E_REQUIRED") == "1"
if REQUIRED:
    import playwright.sync_api as sync_api
else:
    sync_api = pytest.importorskip(
        "playwright.sync_api", reason="needs Playwright: uv run --with playwright pytest tests/e2e"
    )

from app.guard.access_code import rotate  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
CODE = "kq7m-x4tr-9hzc"
MESSAGE = "残業が多くて、休憩がほとんど取れていません。"
ANSWER = "週に四回くらいです。"
QUESTION = "どのくらいの頻度ですか？"
SUMMARY = "残業が多く、休憩が取りにくい。"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextlib.contextmanager
def _serve(data_dir: Path, **extra: str) -> Iterator[str]:
    rotate(data_dir, CODE, grace_hours=0)
    port = _free_port()
    env = {
        **os.environ,
        "PHENI_HOST": "127.0.0.1",
        "PHENI_PORT": str(port),
        "PHENI_DATA_DIR": str(data_dir),
        "PHENI_DEV_FAKE_STORAGE": "1",
        "PHENI_COOKIE_SECURE": "0",
        # Nothing listens here: the model is "down", so the first message comes
        # back on the "unavailable" page (still a real form post).
        "PHENI_LLM_BASE_URL": "http://127.0.0.1:9/v1",
        "PHENI_LLM_MAX_RETRIES": "0",
        **extra,
    }
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "app"],
        cwd=REPO,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"{base}/healthz", timeout=1):  # noqa: S310
                    break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail("app did not start")
        yield base
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.fixture
def server(tmp_path) -> Iterator[str]:
    with _serve(tmp_path / "data") as base:
        yield base


@pytest.fixture
def fake_llm() -> Iterator[str]:
    """An OpenAI-compatible server in this process with canned answers: one
    follow-up question, then enough."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            schema = body["response_format"]["json_schema"]["schema"]["properties"]
            if "missing" in schema:
                asked = ANSWER in json.dumps(body["messages"], ensure_ascii=False)
                out = {"missing": [] if asked else ["frequency"]}
                out["question"] = "" if asked else QUESTION
            elif "category" in schema:
                out = {"category": "hours"}
            else:
                out = {"summary": SUMMARY}
            content = json.dumps(out, ensure_ascii=False)
            data = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}/v1"
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def browser() -> Iterator[object]:
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except sync_api.Error as e:  # browser not installed
            if REQUIRED:
                raise
            pytest.skip(f"Chromium not available: {e}")
        yield b
        b.close()


def _view(page) -> str:  # type: ignore[no-untyped-def]
    return page.locator("main").get_attribute("data-view") or ""


def _check_focus_stays_in_notice(page, js: bool) -> None:  # type: ignore[no-untyped-def]
    """Tab never reaches the page behind the notice; its close link stays reachable.

    Without JS the <dialog open> is not modal, so this rests on the server
    rendering the background ``inert``; with JS, showModal() does it (and app.js
    drops the inert attributes).
    """
    # expect() retries: app.js takes over a moment after the notice appears.
    sync_api.expect(page.locator("[inert]")).to_have_count(0 if js else 3)
    reached_close = False
    for _ in range(12):
        page.keyboard.press("Tab")
        focused = page.locator(":focus")
        if focused.count() == 0:  # focus left the document (browser UI)
            continue
        assert page.locator("dialog[data-guide]:focus-within").count() == 1, focused.evaluate(
            "el => el.outerHTML"
        )
        assert page.locator('button[name="entry"]:focus').count() == 0
        reached_close = reached_close or page.locator("[data-guide-close]:focus").count() == 1
    assert reached_close


@pytest.mark.parametrize("js", [True, False], ids=["htmx", "nojs"])
def test_member_can_post_every_form(server, browser, js):  # type: ignore[no-untyped-def]
    ctx = browser.new_context(java_script_enabled=js, viewport={"width": 390, "height": 844})
    page = ctx.new_page()
    requests: list = []
    page.on("requestfinished", requests.append)
    page.goto(server + "/")
    assert _view(page) == "access_code"
    assert page.locator('meta[name="referrer"]').get_attribute("content") == "same-origin"

    page.click('form.lang-switch button[value="zh"]')
    page.wait_for_load_state("networkidle")
    assert _view(page) == "access_code" and page.locator("html").get_attribute("lang") == "zh-Hans"

    page.fill("#code", CODE)
    page.click(".access-form button[type=submit]")
    page.wait_for_selector("dialog[data-guide]")
    assert _view(page) == "choose_entry"
    _check_focus_stays_in_notice(page, js)

    page.click("[data-guide-close]")  # JS: closes in place; no JS: GET /
    page.wait_for_selector("dialog", state="detached")
    assert _view(page) == "choose_entry"
    sync_api.expect(page.locator("[inert]")).to_have_count(0)

    page.click('button[name="entry"][value="opinion"]')
    page.wait_for_selector('main[data-view="describe"]')

    page.fill("textarea", MESSAGE)
    page.click('main form button[type="submit"].primary')
    # wait_for_function would eval a string, which the CSP forbids.
    page.wait_for_selector('main:not([data-view="describe"])', timeout=30_000)
    view = _view(page)
    assert view in {"answer_question", "unavailable", "busy"}, view
    assert page.locator("p.error").count() == 0, page.locator("p.error").inner_text()

    # Every POST carried the real origin (as sent on the wire), none refused.
    posts = [(r.url, r.all_headers().get("origin")) for r in requests if r.method == "POST"]
    assert [u.rsplit("/", 1)[1] for u, _ in posts] == ["lang", "access", "start", "message"]
    assert all(origin == server for _, origin in posts), posts
    ctx.close()


@pytest.fixture
def open_page(browser) -> Iterator[Callable[..., object]]:
    """A page past the access code, in a fresh context."""
    contexts: list = []

    def factory(base: str, js: bool = True, entry: str | None = None):  # type: ignore[no-untyped-def]
        ctx = browser.new_context(
            java_script_enabled=js, viewport={"width": 390, "height": 844}, locale="ja-JP"
        )
        contexts.append(ctx)
        page = ctx.new_page()
        page.goto(base + "/")
        page.fill("#code", CODE)
        page.click(".access-form button[type=submit]")
        page.click("[data-guide-close]")
        page.wait_for_selector("dialog", state="detached")
        if entry is not None:
            page.click(f'button[name="entry"][value="{entry}"]')
            page.wait_for_selector('main:not([data-view="choose_entry"])')
        return page

    yield factory
    for ctx in contexts:
        ctx.close()


def _send(page, text: str, view: str) -> None:  # type: ignore[no-untyped-def]
    page.fill("main form textarea", text)
    page.click('main form button[type="submit"].primary')
    page.wait_for_selector(f'main[data-view="{view}"]', timeout=30_000)


@pytest.mark.parametrize("js", [True, False], ids=["htmx", "nojs"])
def test_opinion_from_question_to_ticket_and_status(tmp_path, fake_llm, open_page, js):  # type: ignore[no-untyped-def]
    with _serve(
        tmp_path / "data",
        PHENI_LLM_BASE_URL=fake_llm,
        PHENI_LIMIT_RATE_PER_SESSION_SECONDS_BETWEEN_MESSAGES="0",
    ) as base:
        page = open_page(base, js, "opinion")
        _send(page, MESSAGE, "answer_question")
        assert QUESTION in page.inner_text("main") and MESSAGE in page.inner_text("main")
        _send(page, ANSWER, "confirm_summary")
        assert page.inner_text(".summary-card .summary") == SUMMARY
        page.click('button[name="action"][value="confirm"]')
        page.wait_for_selector('main[data-view="ticket_issued"]')
        ticket = page.inner_text("#ticket-id")
        assert MESSAGE not in page.content() and ANSWER not in page.content()

        # On to the next one in the same browser: no code, no usage notice.
        page.goto(base + "/")
        assert _view(page) == "choose_entry" and page.locator("dialog").count() == 0
        page.click('button[name="entry"][value="status"]')
        page.wait_for_selector('main[data-view="ask_ticket"]')
        page.fill("#ticket", "WRNG-2222-3333")  # a typo first
        page.click("main form button.primary")
        page.wait_for_selector("p.error")
        assert "WRNG" not in page.content()
        page.fill("#ticket", ticket)
        page.click("main form button.primary")
        page.wait_for_selector(".status-label")
        assert page.inner_text(".status-label") == "受付済み"


def test_public_feedback_shows_the_notice_before_sending(tmp_path, fake_llm, open_page):  # type: ignore[no-untyped-def]
    with _serve(tmp_path / "data", PHENI_LLM_BASE_URL=fake_llm) as base:
        page = open_page(base, entry="feedback")
        _send(page, "ボタンが小さいです。", "confirm_summary")
        notice, button = page.locator("#public-notice"), page.locator('button[value="confirm"]')
        assert notice.bounding_box()["y"] < button.bounding_box()["y"]
        button.click()
        page.wait_for_selector('main[data-view="feedback_sent"]')
        assert page.locator("#ticket-id").count() == 0


def _assert_text_kept(page) -> None:  # type: ignore[no-untyped-def]
    page.wait_for_selector("#send-failed")
    assert "入力した内容はこの画面に残っています" in page.inner_text("#send-failed")
    assert _view(page) == "describe" and page.input_value("#text") == MESSAGE
    assert page.locator("#text").is_enabled()


def test_text_stays_when_the_app_cannot_be_reached(server, open_page):  # type: ignore[no-untyped-def]
    page = open_page(server, entry="opinion")
    button = 'main form button[type="submit"].primary'
    page.fill("#text", MESSAGE)
    page.context.set_offline(True)
    page.click(button)
    _assert_text_kept(page)
    page.context.set_offline(False)

    # The reverse proxy's own page while the app restarts.
    for status in (502, 503, 504):
        page.route(
            "**/message",
            lambda r, _req, s=status: r.fulfill(status=s, body="<main>proxy page</main>"),
        )
        page.click(button)
        _assert_text_kept(page)
        assert "proxy page" not in page.content()
        page.unroute("**/message")

    page.click(button)  # back again: the same text goes through
    page.wait_for_selector('main:not([data-view="describe"])', timeout=30_000)
    assert page.locator("#send-failed").count() == 0
    # The app answered; its model is down, so the text is given back to copy.
    assert _view(page) == "unavailable" and page.input_value("#draft") == MESSAGE
    assert page.get_attribute("#draft", "readonly") is not None


@pytest.mark.parametrize("js", [True, False], ids=["htmx", "nojs"])
def test_model_outage_pauses_the_intake_but_not_the_ticket_lookup(server, open_page, js):  # type: ignore[no-untyped-def]
    page = open_page(server, js, "opinion")
    for _ in range(3):  # opens the circuit breaker
        _send(page, MESSAGE, "unavailable")
        assert page.input_value("#draft") == MESSAGE
        assert "受付を一時停止しています" in page.inner_text("main")
        assert "暂停受理" in page.inner_text("main")
        # Needs JavaScript; app.js shows it just after the swap.
        sync_api.expect(page.locator("button.copy")).to_be_visible(visible=js)
        page.goto(server + "/")
        assert _view(page) == "describe" and MESSAGE not in page.content()
        time.sleep(3)  # the rate limit between messages

    page = open_page(server, js)
    assert page.locator("#intake-paused").is_visible()
    for entry in ("opinion", "feedback"):
        assert page.locator(f'button[name="entry"][value="{entry}"]').is_disabled()
    page.click('button[name="entry"][value="status"]')
    page.wait_for_selector('main[data-view="ask_ticket"]')
    page.fill("#ticket", "ABCD-EFGH-JKMN")
    page.click("main form button.primary")
    page.wait_for_selector('main[data-view="status_result"]')


def test_the_apps_own_busy_page_is_still_shown(server, open_page):  # type: ignore[no-untyped-def]
    page = open_page(server, entry="opinion")
    page.route(
        "**/message",
        lambda r: r.fulfill(
            status=503,
            headers={"X-Pheni-Page": "1", "Content-Type": "text/html"},
            body='<main id="main" data-view="busy"><h1>busy</h1></main>',
        ),
    )
    _send(page, MESSAGE, "busy")


@pytest.mark.parametrize("js", [True, False], ids=["htmx", "nojs"])
def test_text_sent_after_the_session_expired_comes_back(tmp_path, open_page, js):  # type: ignore[no-untyped-def]
    with _serve(tmp_path / "data", PHENI_SESSION_IDLE_TTL_S="2") as base:
        page = open_page(base, js, "opinion")
        page.fill("#text", MESSAGE)
        time.sleep(2.5)
        page.click('main form button[type="submit"].primary')
        page.wait_for_selector('main[data-view="access_code"]')
        assert page.input_value("#draft") == MESSAGE
        assert page.input_value("#code") == ""
        page.goto(base + "/")
        assert MESSAGE not in page.content()

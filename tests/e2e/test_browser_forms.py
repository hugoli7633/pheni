"""End to end in a real headless Chromium: the forms really post.

Not part of CI (Playwright and a browser are not installed there; CI runs
tests/unit and tests/privacy only). Run locally:

    uvx --from playwright playwright install chromium   # once
    uv run --with playwright pytest tests/e2e -q

No request header is injected: the browser sends its own Origin /
Sec-Fetch-Site, which is the point (a no-referrer policy made Chromium post
``Origin: null`` and every form failed with WEB_CROSS_SITE).
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

sync_api = pytest.importorskip(
    "playwright.sync_api", reason="needs Playwright: uv run --with playwright pytest tests/e2e"
)

from app.guard.access_code import rotate  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
CODE = "kq7m-x4tr-9hzc"
MESSAGE = "残業が多くて、休憩がほとんど取れていません。"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def server(tmp_path) -> Iterator[str]:
    data_dir = tmp_path / "data"
    rotate(data_dir, CODE, grace_hours=0)
    port = _free_port()
    env = {
        **os.environ,
        "PHENI_HOST": "127.0.0.1",
        "PHENI_PORT": str(port),
        "PHENI_DATA_DIR": str(data_dir),
        "PHENI_DEV_FAKE_STORAGE": "1",
        "PHENI_COOKIE_SECURE": "0",
        # Nothing listens here: the model is "down", so the flow degrades to
        # the static form after the first message (still a real form post).
        "PHENI_LLM_BASE_URL": "http://127.0.0.1:9/v1",
        "PHENI_LLM_MAX_RETRIES": "0",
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
def browser() -> Iterator[object]:
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except sync_api.Error as e:  # browser not installed
            pytest.skip(f"Chromium not available: {e}")
        yield b
        b.close()


def _view(page) -> str:  # type: ignore[no-untyped-def]
    return page.locator("main").get_attribute("data-view") or ""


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

    page.click("[data-guide-close]")  # JS: closes in place; no JS: GET /
    page.wait_for_selector("dialog", state="detached")
    assert _view(page) == "choose_entry"

    page.click('button[name="entry"][value="opinion"]')
    page.wait_for_selector('main[data-view="describe"]')

    page.fill("textarea", MESSAGE)
    page.click('main form button[type="submit"].primary')
    # wait_for_function would eval a string, which the CSP forbids.
    page.wait_for_selector('main:not([data-view="describe"])', timeout=30_000)
    view = _view(page)
    assert view in {"answer_question", "static_form", "busy"}, view
    assert page.locator("p.error").count() == 0, page.locator("p.error").inner_text()

    # Every POST carried the real origin (as sent on the wire), none refused.
    posts = [(r.url, r.all_headers().get("origin")) for r in requests if r.method == "POST"]
    assert [u.rsplit("/", 1)[1] for u, _ in posts] == ["lang", "access", "start", "message"]
    assert all(origin == server for _, origin in posts), posts
    ctx.close()

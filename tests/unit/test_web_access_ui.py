"""Minimal access page, the usage / data notice after admission, footer links."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app.config import DEFAULT_SOURCE_URL, Settings, load_settings
from app.web.i18n import load_locale
from app.web.main import create_app
from tests.unit.test_guard_access_code import CODE, enter, gated, view_of  # noqa: F401
from tests.unit.test_web_flow import SHA

DIALOG_RE = re.compile(r"<dialog open[^>]*data-guide")
LANGS = ("ja", "zh")


def _main(html: str) -> str:
    return html.split("<main", 1)[1].split("</main>", 1)[0]


def _switch(b, lang: str):  # type: ignore[no-untyped-def]
    b.get("/")
    return b.post("/lang", {"lang": lang}, follow_redirects=True)


@pytest.mark.parametrize("lang", LANGS)
def test_access_page_is_minimal(gated, lang):  # noqa: F811
    t = load_locale(lang)
    b, _ = gated()
    r = _switch(b, lang)
    assert view_of(r.text) == "access_code"
    main = _main(r.text)
    # Kept: language switch, heading, code input, submit, where the code comes from.
    assert 'action="/lang"' in main
    assert t["access"]["heading"] in main
    assert 'name="code"' in main and t["access"]["submit"] in main
    assert t["access"]["hint"] in main
    assert ("社内公告" if lang == "ja" else "公司内部公告") in t["access"]["hint"]
    # Gone: the usage explanation, the privacy list and the notice.
    assert t["tagline"] not in main
    assert 'class="privacy"' not in main
    for point in t["guide"]["data"] + t["guide"]["usage"]:
        assert point not in main
    assert not DIALOG_RE.search(r.text)


@pytest.mark.parametrize("lang", LANGS)
def test_access_errors_still_shown(gated, lang):  # noqa: F811
    t = load_locale(lang)
    b, _ = gated(limit=1)
    _switch(b, lang)
    r = b.post("/access", {"code": "wrong-code-zzzz", "lang": lang})
    assert r.status_code == 403 and view_of(r.text) == "access_code"
    assert t["errors"]["GUARD_ACCESS_DENIED"] in r.text and 'role="alert"' in r.text
    r = b.post("/access", {"code": "wrong-code-yyyy", "lang": lang})
    assert view_of(r.text) == "access_code"
    assert t["errors"]["GUARD_ACCESS_THROTTLED"] in r.text


@pytest.mark.parametrize("lang", LANGS)
def test_notice_once_after_access_then_closed_by_plain_get(gated, lang):  # noqa: F811
    t = load_locale(lang)
    b, _ = gated()
    _switch(b, lang)
    r = b.post("/access", {"code": CODE, "lang": lang})
    assert r.status_code == 200 and view_of(r.text) == "choose_entry"
    page = r.text
    assert DIALOG_RE.search(page)
    assert 'aria-labelledby="guide-h"' in page and 'id="guide-h"' in page
    dialog = page.split("<dialog", 1)[1].split("</dialog>", 1)[0]
    assert t["guide"]["usage_heading"] in dialog and t["guide"]["data_heading"] in dialog
    for point in t["guide"]["usage"] + t["guide"]["data"]:
        assert point in dialog
    # No-JS close path: a plain link back to the same entry choice.
    assert re.search(r'<a href="/"[^>]*data-guide-close', dialog)
    assert t["guide"]["close"] in dialog
    assert "data-guide-close" in dialog
    # Still the entry choice underneath, with its forms working.
    assert 'action="/start"' in page
    # The close link (GET /) gives the same screen without the notice.
    r = b.get("/")
    assert view_of(r.text) == "choose_entry" and not DIALOG_RE.search(r.text)
    assert t["start"]["heading"] in r.text
    # ... and it does not come back on later pages.
    r = b.post("/start", {"entry": "status"})
    assert view_of(r.text) == "ask_ticket" and "<dialog" not in r.text
    r = b.get("/")
    assert "<dialog" not in r.text


def test_notice_after_access_htmx_partial(gated):  # noqa: F811
    b, _ = gated()
    b.get("/")
    r = b.post("/access", {"code": CODE}, headers={"HX-Request": "true"})
    assert r.text.lstrip().startswith("<main") and DIALOG_RE.search(r.text)


@pytest.mark.parametrize("lang", LANGS)
def test_notice_can_be_reopened_from_entry_choice(gated, lang):  # noqa: F811
    t = load_locale(lang)
    b, _ = gated()
    _switch(b, lang)
    b.post("/access", {"code": CODE, "lang": lang})
    r = b.get("/")
    assert 'href="/?guide=1"' in r.text and t["guide"]["link"] in r.text
    r = b.get("/?guide=1")
    assert view_of(r.text) == "choose_entry" and DIALOG_RE.search(r.text)
    # Only on the entry choice: not over a conversation view.
    b.post("/start", {"entry": "status"})
    r = b.get("/?guide=1")
    assert view_of(r.text) == "ask_ticket" and "<dialog" not in r.text


def test_reopen_link_before_access_shows_access_page(gated):  # noqa: F811
    b, _ = gated()
    r = b.get("/?guide=1")
    assert view_of(r.text) == "access_code" and "<dialog" not in r.text


def test_entry_choice_without_access_layer_has_link_not_dialog(tmp_path):
    settings = load_settings(
        {"PHENI_COMMIT_SHA": SHA, "PHENI_DATA_DIR": str(tmp_path), "PHENI_DEV_FAKE_STORAGE": "1"}
    )
    with TestClient(create_app(settings, llm=None)) as c:
        r = c.get("/")
        assert view_of(r.text) == "choose_entry" and "<dialog" not in r.text
        assert 'href="/?guide=1"' in r.text
        assert DIALOG_RE.search(c.get("/?guide=1").text)
        assert "<dialog" not in c.get("/?guide=yes").text


@pytest.mark.parametrize("lang", LANGS)
def test_footer_links_source_and_commit(tmp_path, lang):
    t = load_locale(lang)
    settings = load_settings(
        {"PHENI_COMMIT_SHA": SHA, "PHENI_DATA_DIR": str(tmp_path), "PHENI_DEV_FAKE_STORAGE": "1"}
    )
    with TestClient(create_app(settings, llm=None)) as c:
        c.cookies.set("pheni_lang", lang)
        body = c.get("/").text
    footer = body.split('<footer class="site-footer">', 1)[1].split("</footer>", 1)[0]
    assert DEFAULT_SOURCE_URL == "https://github.com/hugoli7633/pheni"
    assert (
        f'<a href="{DEFAULT_SOURCE_URL}" rel="noopener noreferrer">{t["footer"]["source_link"]}</a>'
        in footer
    )
    assert f'href="{DEFAULT_SOURCE_URL}/commit/{SHA}" rel="noopener noreferrer"' in footer
    assert SHA[:12] in footer
    assert "GitHub" in t["footer"]["source_link"]


def test_commit_plain_text_when_unknown(monkeypatch):
    monkeypatch.setattr("app.web.main.resolve_commit_hash", lambda _v: "unknown")
    with TestClient(create_app(Settings(), llm=None)) as c:
        body = c.get("/").text
    footer = body.split('<footer class="site-footer">', 1)[1]
    assert '<span id="version"><code>v' in footer
    assert 'id="commit"' not in footer and "unknown" not in footer
    assert "/commit/" not in footer
    assert f'href="{DEFAULT_SOURCE_URL}"' in footer  # the repository link stays


def test_csp_unchanged_and_no_external_loads(tmp_path):
    settings = load_settings(
        {"PHENI_COMMIT_SHA": SHA, "PHENI_DATA_DIR": str(tmp_path), "PHENI_DEV_FAKE_STORAGE": "1"}
    )
    with TestClient(create_app(settings, llm=None)) as c:
        r = c.get("/?guide=1")
    assert r.headers["content-security-policy"] == (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    )
    # Links to GitHub only; nothing is loaded from another host.
    assert not re.search(r'\ssrc="(https?:)?//', r.text)
    assert not re.search(r'<link[^>]+href="(https?:)?//', r.text)
    for href in re.findall(r'<a href="(https?://[^"]+)"([^>]*)>', r.text):
        assert href[0].startswith(DEFAULT_SOURCE_URL)
        assert 'rel="noopener noreferrer"' in href[1]


INERT_RE = re.compile(r"<(\w+)[^>]*\sinert[\s>]")


@pytest.mark.parametrize("lang", LANGS)
def test_notice_mentions_shared_access_code_stored_as_hash(gated, lang):  # noqa: F811
    # Same facts as docs/for-members.md, section 2 step 1 (ja and zh).
    t = load_locale(lang)
    words = ("社員全員で共有", "ハッシュだけ") if lang == "ja" else ("全员共用", "哈希")
    (point,) = [p for p in t["guide"]["data"] if all(w in p for w in words)]
    b, _ = gated()
    _switch(b, lang)
    r = b.post("/access", {"code": CODE, "lang": lang})
    dialog = r.text.split("<dialog", 1)[1].split("</dialog>", 1)[0]
    assert point in dialog


def test_background_inert_only_while_notice_shown(gated):  # noqa: F811
    b, _ = gated()
    b.get("/")
    page = b.post("/access", {"code": CODE}).text
    assert DIALOG_RE.search(page)
    # The entry buttons and the header / footer sit in inert containers ...
    assert sorted(INERT_RE.findall(page)) == ["div", "footer", "header"]
    behind = page.split("</dialog>", 1)[1]
    inert_div = behind.split("<div", 1)[1].split("</main>", 1)[0]
    assert re.match(r"[^>]*\sinert[\s>]", inert_div)
    assert 'name="entry"' in inert_div and 'action="/lang"' in inert_div
    # ... while the dialog (and its close link) is not inside any of them.
    before = page.split("<dialog", 1)[0]
    assert "inert" not in before.split("<main", 1)[1]
    dialog = page.split("<dialog", 1)[1].split("</dialog>", 1)[0]
    assert "inert" not in dialog and "data-guide-close" in dialog
    # Without the notice nothing is inert.
    r = b.get("/")
    assert view_of(r.text) == "choose_entry" and not DIALOG_RE.search(r.text)
    assert "inert" not in r.text
    assert "inert" not in b.post("/start", {"entry": "status"}).text


def test_background_inert_in_htmx_partial(gated):  # noqa: F811
    b, _ = gated()
    b.get("/")
    r = b.post("/access", {"code": CODE}, headers={"HX-Request": "true"})
    assert DIALOG_RE.search(r.text) and INERT_RE.findall(r.text) == ["div"]

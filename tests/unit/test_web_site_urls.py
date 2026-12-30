"""The main and the backup address (PHENI_PRIMARY_URL / PHENI_BACKUP_URL)."""

from __future__ import annotations

import re

import pytest

from app.config import load_settings
from app.web.i18n import load_locale
from app.web.main import CSP, _site_urls
from tests.unit.test_guard_access_code import CODE, gated, view_of  # noqa: F401

MAIN = "https://voice.example"
BACKUP = "https://mini.tailnet.example"
BOTH = {"PHENI_PRIMARY_URL": MAIN, "PHENI_BACKUP_URL": BACKUP}


@pytest.fixture
def site_env(monkeypatch):
    """`gated` builds its settings itself, so the two addresses are put in here."""

    def use(urls: dict[str, str]) -> None:
        settings = load_settings(urls)
        monkeypatch.setattr(
            "app.web.main._site_urls", lambda _settings, host: _site_urls(settings, host)
        )

    return use


def _enter(b, lang: str, host: str | None = None):  # type: ignore[no-untyped-def]
    if host is not None:
        b.c.headers["host"] = host
    b.get("/")
    b.post("/lang", {"lang": lang}, follow_redirects=True)
    return b.post("/access", {"code": CODE, "lang": lang})


def _text(html: str) -> str:
    return re.sub(r"<[^>]+>", "", html)


@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_shown_after_the_access_code_only(gated, site_env, lang):  # noqa: F811
    site_env(BOTH)
    t = load_locale(lang)["sites"]
    b, _ = gated()
    b.get("/")
    first = b.post("/lang", {"lang": lang}, follow_redirects=True).text
    assert view_of(first) == "access_code"
    for value in (MAIN, BACKUP, t["heading"], t["save_backup"], *t["usage"], *t["data"]):
        assert value not in first  # that page stays minimal, footer included

    r = _enter(b, lang)
    page = r.text
    dialog = page[page.index("<dialog") : page.index("</dialog>")]
    for value in (MAIN, BACKUP, t["heading"], *t["usage"], *t["data"]):
        assert value in _text(dialog)
    below = page[page.index("</dialog>") :]
    assert f"{t['save_backup']} {BACKUP}" in _text(below)
    assert f'href="{BACKUP}/" rel="noopener noreferrer"' in below
    # Plain links: the page itself still connects to nobody else.
    assert r.headers["content-security-policy"] == CSP
    assert "connect-src 'self'" in CSP and "http" not in CSP


@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_on_the_backup_address_the_main_one_is_named(gated, site_env, lang):  # noqa: F811
    site_env(BOTH)
    t = load_locale(lang)["sites"]
    b, _ = gated()
    page = _enter(b, lang, BACKUP.removeprefix("https://")).text
    below = _text(page[page.index("</dialog>") :])
    assert f"{t['save_primary']} {MAIN}" in below and t["save_backup"] not in below


def test_host_header_is_never_shown() -> None:
    settings = load_settings(BOTH)
    for host in ("evil.example", '"><script>', "", None):
        assert _site_urls(settings, host) == {
            "primary": MAIN,
            "backup": BACKUP,
            "other": BACKUP,
            "other_kind": "backup",
        }


@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_nothing_is_shown_or_claimed_while_unset(gated, lang):  # noqa: F811
    t = load_locale(lang)["sites"]
    b, _ = gated()
    page = _enter(b, lang).text
    assert "<dialog" in page and "other-site" not in page
    assert "Google Cloud" not in page and "Tailscale" not in page
    for value in (t["heading"], t["primary"], t["save_backup"], *t["usage"], *t["data"]):
        assert value not in page


@pytest.mark.parametrize(
    "bad",
    [
        "http://voice.example",
        "//voice.example",
        "voice.example",
        "javascript:alert(1)//a.example",
        "https://voice.example/path",
        "https://voice.example?x=1",
        "https://voice.example#x",
        "https://user@voice.example",
        'https://voice.example"onclick=x',
        "https://voice.example/\nhttps://b.example",
        "https://VOICE.example",
        "https://voice",
        "https://192.0.2.1",
        "https://voice.example:0",
        "https://-voice.example",
        "https://voice..example",
    ],
)
def test_only_plain_https_origins_are_accepted(bad: str) -> None:
    for name in BOTH:
        with pytest.raises(ValueError, match=name) as e:
            load_settings({**BOTH, name: bad})
        assert bad not in str(e.value)


def test_both_or_neither() -> None:
    assert load_settings({}).web.primary_url is None
    assert load_settings({"PHENI_PRIMARY_URL": "", "PHENI_BACKUP_URL": " "}).web.backup_url is None
    web = load_settings({**BOTH, "PHENI_PRIMARY_URL": MAIN + ":8443/"}).web
    assert (web.primary_url, web.backup_url) == (MAIN + ":8443", BACKUP)
    for env in (
        {"PHENI_PRIMARY_URL": MAIN},
        {"PHENI_BACKUP_URL": BACKUP},
        {"PHENI_PRIMARY_URL": MAIN, "PHENI_BACKUP_URL": MAIN + "/"},
    ):
        with pytest.raises(ValueError, match="or neither"):
            load_settings(env)

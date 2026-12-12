"""Vendored assets, templates and locale file."""

from __future__ import annotations

import base64
import hashlib
import re

from app.web.i18n import LOCALES_DIR, load_locale
from app.web.main import WEB_DIR

HTMX_SRI = "sha384-HGfztofotfshcF7+8n44JQL2oJmowVChPTg48S+jvZoztPfvwD79OC/LTtG6dMp+"


def test_vendored_htmx_matches_pinned_sri():
    data = (WEB_DIR / "static" / "htmx.min.js").read_bytes()
    digest = "sha384-" + base64.b64encode(hashlib.sha384(data).digest()).decode()
    assert digest == HTMX_SRI
    page = (WEB_DIR / "templates" / "page.html").read_text(encoding="utf-8")
    assert f'integrity="{HTMX_SRI}"' in page
    assert HTMX_SRI in (WEB_DIR / "static" / "VENDOR.md").read_text(encoding="utf-8")


def test_no_external_resources_in_templates_or_static():
    for path in [*(WEB_DIR / "templates").rglob("*.html"), *(WEB_DIR / "static").glob("*.css")]:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"(src|href)=\"(https?:)?//", text), path
        assert "@import" not in text and "url(http" not in text, path


def test_htmx_history_cache_disabled():
    # htmx would otherwise snapshot pages (conversation text) into localStorage.
    page = (WEB_DIR / "templates" / "page.html").read_text(encoding="utf-8")
    assert '"historyCacheSize": 0' in page


def test_locale_has_all_error_codes_and_falls_back_to_ja():
    from app.task import ErrorCode

    t = load_locale("ja")
    for code in ErrorCode:
        assert code.value in t["errors"]
    assert (LOCALES_DIR / "ja.yaml").is_file()
    assert load_locale("zz") == t  # unknown language -> Japanese

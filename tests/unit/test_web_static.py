"""Vendored assets, templates and locale file."""

from __future__ import annotations

import base64
import hashlib
import re

import pytest

from app.web.i18n import LOCALES_DIR, load_locale, negotiate_lang
from app.web.main import WEB_DIR

HTMX_SRI = "sha384-HGfztofotfshcF7+8n44JQL2oJmowVChPTg48S+jvZoztPfvwD79OC/LTtG6dMp+"


def test_vendored_htmx_matches_pinned_sri():
    data = (WEB_DIR / "static" / "htmx.min.js").read_bytes()
    digest = "sha384-" + base64.b64encode(hashlib.sha384(data).digest()).decode()
    assert digest == HTMX_SRI
    page = (WEB_DIR / "templates" / "page.html").read_text(encoding="utf-8")
    assert f'integrity="{HTMX_SRI}"' in page
    assert HTMX_SRI in (WEB_DIR / "static" / "VENDOR.md").read_text(encoding="utf-8")


def test_no_style_tags_or_style_attributes_in_templates():
    # The app CSP allows style-src 'self' only, so inline <style> blocks and
    # style= attributes would be dropped by the browser. Keep all CSS here.
    for path in (WEB_DIR / "templates").rglob("*.html"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"<style[\s>]", text), path
        assert not re.search(r"(?<![\w-])style\s*=", text), path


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


# ---------------------------------------------------------------- languages

_PLACEHOLDER = re.compile(r"\{[a-z_]+\}")


def _flatten(node, prefix=""):  # type: ignore[no-untyped-def]
    """{dotted key: str} for every leaf; list items get their index."""
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            out.update(_flatten(v, f"{prefix}{k}."))
        return out
    if isinstance(node, list):
        out = {}
        for i, v in enumerate(node):
            out.update(_flatten(v, f"{prefix}{i}."))
        return out
    return {prefix.rstrip("."): node}


def _raw(lang: str) -> dict:
    import yaml

    return yaml.safe_load((LOCALES_DIR / f"{lang}.yaml").read_text(encoding="utf-8"))


def test_every_supported_language_has_a_locale_file():
    from app.config import SUPPORTED_LANGS

    for lang in SUPPORTED_LANGS:
        assert (LOCALES_DIR / f"{lang}.yaml").is_file()
    assert sorted(p.stem for p in LOCALES_DIR.glob("*.yaml")) == sorted(SUPPORTED_LANGS)


def test_locale_files_have_exactly_the_same_keys_and_placeholders():
    ja, zh = _flatten(_raw("ja")), _flatten(_raw("zh"))
    assert set(ja) == set(zh), {
        "missing_in_zh": sorted(set(ja) - set(zh)),
        "extra_in_zh": sorted(set(zh) - set(ja)),
    }
    for key, text in ja.items():
        assert isinstance(text, str) and isinstance(zh[key], str), key
        assert text.strip() and zh[key].strip(), key
        assert sorted(_PLACEHOLDER.findall(text)) == sorted(_PLACEHOLDER.findall(zh[key])), key


def test_locales_identify_their_language():
    ja, zh = load_locale("ja"), load_locale("zh")
    assert (ja["html_lang"], ja["lang_name"]) == ("ja", "日本語")
    assert (zh["html_lang"], zh["lang_name"]) == ("zh-Hans", "中文")
    assert zh == _raw("zh")  # complete on its own, no Japanese fallback used
    assert zh["start"]["heading"] != ja["start"]["heading"]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, "ja"),
        ("", "ja"),
        ("en-US,en;q=0.9", "ja"),
        ("zh-CN,zh;q=0.9,en;q=0.8", "zh"),
        ("zh-TW", "zh"),
        ("ZH-hans", "zh"),
        ("ja-JP,ja;q=0.9,zh;q=0.8", "ja"),
        ("en;q=1, zh;q=0.5, ja;q=0.7", "ja"),
        ("en, zh;q=0.4", "zh"),
        ("zh;q=0, ja;q=0.1", "ja"),
        ("zh;q=abc", "ja"),
        ("zh;q=nan", "ja"),
        ("*", "ja"),
        ("zh," * 300, "ja"),  # absurdly long header: ignored
    ],
)
def test_negotiate_lang(header, expected):
    assert negotiate_lang(header, ("ja", "zh"), "ja") == expected


def test_negotiate_lang_default_is_configurable():
    assert negotiate_lang("en", ("ja", "zh"), "zh") == "zh"
    assert negotiate_lang("ja", ("ja", "zh"), "zh") == "ja"

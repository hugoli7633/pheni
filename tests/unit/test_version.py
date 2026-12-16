"""App version (pyproject.toml) in the footer, read once, never crashing the app."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import version as version_mod
from app.config import DEFAULT_SOURCE_URL, Settings, load_settings
from app.version import UNKNOWN, app_version, read_version
from app.web.i18n import load_locale
from app.web.main import create_app
from tests.unit.test_web_flow import SHA

REPO_ROOT = Path(__file__).resolve().parents[2]
LANGS = ("ja", "zh")


def _pyproject_version() -> str:
    with (REPO_ROOT / "pyproject.toml").open("rb") as f:
        return tomllib.load(f)["project"]["version"]


def _footer(settings: Settings, lang: str) -> str:
    with TestClient(create_app(settings, llm=None)) as c:
        c.cookies.set("pheni_lang", lang)
        body = c.get("/").text
    return body.split('<footer class="site-footer">', 1)[1].split("</footer>", 1)[0]


def _write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "pyproject.toml"
    p.write_text(text, encoding="utf-8")
    return p


# ------------------------------------------------------------ reading


def test_version_comes_from_repo_pyproject():
    assert read_version() == _pyproject_version()
    assert app_version() == _pyproject_version()


def test_pyproject_wins_over_installed_metadata(tmp_path, monkeypatch):
    # An editable install can carry stale metadata after a version bump.
    monkeypatch.setattr(version_mod.metadata, "version", lambda _name: "0.0.1")
    p = _write(tmp_path, '[project]\nname = "pheni"\nversion = "0.1.7"\n')
    assert read_version(p) == "0.1.7"


def test_falls_back_to_metadata_without_pyproject(tmp_path, monkeypatch):
    monkeypatch.setattr(version_mod.metadata, "version", lambda _name: "0.1.3")
    assert read_version(tmp_path / "missing.toml") == "0.1.3"


@pytest.mark.parametrize(
    "text",
    [
        "this is = not [valid toml",
        '[project]\nname = "other"\nversion = "9.9.9"\n',
        '[project]\nname = "pheni"\n',
        '[project]\nname = "pheni"\nversion = "<script>"\n',
        '[project]\nname = "pheni"\nversion = 3\n',
    ],
)
def test_unknown_when_nothing_usable(tmp_path, monkeypatch, text):
    def no_dist(_name: str) -> str:
        raise version_mod.metadata.PackageNotFoundError(_name)

    monkeypatch.setattr(version_mod.metadata, "version", no_dist)
    assert read_version(_write(tmp_path, text)) == UNKNOWN


def test_unexpected_error_does_not_raise(monkeypatch):
    def boom(_path: Path) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(version_mod, "_version_from_pyproject", boom)
    assert read_version() == UNKNOWN


def test_read_once_and_cached(monkeypatch):
    calls: list[int] = []

    def counting(*_a: object) -> str:
        calls.append(1)
        return "0.1.0"

    app_version.cache_clear()
    monkeypatch.setattr(version_mod, "read_version", counting)
    try:
        assert app_version() == app_version() == "0.1.0"
        assert len(calls) == 1
    finally:
        app_version.cache_clear()


# ------------------------------------------------------------ footer


@pytest.mark.parametrize("lang", LANGS)
def test_footer_version_with_commit(tmp_path, monkeypatch, lang):
    monkeypatch.setattr("app.web.main.app_version", lambda: "0.1.0")
    t = load_locale(lang)
    settings = load_settings(
        {"PHENI_COMMIT_SHA": SHA, "PHENI_DATA_DIR": str(tmp_path), "PHENI_DEV_FAKE_STORAGE": "1"}
    )
    footer = _footer(settings, lang)
    link = (
        f'<a href="{DEFAULT_SOURCE_URL}/commit/{SHA}" rel="noopener noreferrer" title="{SHA}">'
        f"<code>{SHA[:12]}</code></a>"
    )
    expected = (
        f'{t["footer"]["commit"]}: <span id="version"><code>v0.1.0</code> '
        f'(<span id="commit">{link}</span>)</span>'
    )
    assert expected in footer


@pytest.mark.parametrize("lang", LANGS)
def test_footer_version_without_commit(monkeypatch, lang):
    monkeypatch.setattr("app.web.main.app_version", lambda: "0.1.0")
    monkeypatch.setattr("app.web.main.resolve_commit_hash", lambda _v: UNKNOWN)
    t = load_locale(lang)
    footer = _footer(Settings(), lang)
    assert f'{t["footer"]["commit"]}: <span id="version"><code>v0.1.0</code></span>' in footer
    assert "/commit/" not in footer and 'id="commit"' not in footer


def test_footer_shows_unknown_version_without_crashing(monkeypatch):
    monkeypatch.setattr("app.web.main.app_version", lambda: UNKNOWN)
    footer = _footer(Settings(commit_sha=SHA), "ja")
    assert '<span id="version"><code>unknown</code> (<span id="commit">' in footer
    assert "vunknown" not in footer


# ------------------------------------------------------------ /healthz


def test_healthz_carries_version_from_pyproject():
    with TestClient(create_app(Settings(commit_sha=SHA), llm=None)) as c:
        health = c.get("/healthz").json()
    assert health["version"] == _pyproject_version() == app_version()
    assert health["status"] == "ok" and health["commit"] == SHA


def test_healthz_version_unknown_when_unreadable(monkeypatch):
    monkeypatch.setattr("app.web.main.app_version", lambda: UNKNOWN)
    with TestClient(create_app(Settings(commit_sha=SHA), llm=None)) as c:
        health = c.get("/healthz").json()
    assert health == {"status": "ok", "commit": SHA, "version": UNKNOWN}

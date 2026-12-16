"""Constraint 6: every page shows the deployed commit hash."""

from __future__ import annotations

import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.version import resolve_commit_hash
from app.web.main import create_app

from ._util import REPO_ROOT

SHA = "4bbaceb0123456789abcdef0123456789abcdef0"


def _page(settings: Settings) -> tuple[str, dict]:
    with TestClient(create_app(settings)) as client:
        return client.get("/").text, client.get("/healthz").json()


def test_commit_from_env_shown_on_page_and_healthz():
    body, health = _page(Settings(commit_sha=SHA))
    assert 'id="commit"' in body
    assert SHA[:12] in body
    assert set(health) <= {"status", "commit", "version"}
    assert health["status"] == "ok"
    assert health["commit"] == SHA


def test_commit_links_to_public_source_when_configured():
    body, _ = _page(Settings(commit_sha=SHA, source_url="https://github.com/example/pheni"))
    assert f'href="https://github.com/example/pheni/commit/{SHA}"' in body


def test_git_fallback_when_env_unset():
    git = shutil.which("git")
    if git is None:
        pytest.fail("git is required to verify the commit-hash fallback")
    head = subprocess.run(  # noqa: S603
        [git, "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert resolve_commit_hash(None) == head
    body, health = _page(Settings(commit_sha=None))
    assert head[:12] in body
    assert health["commit"] == head


@pytest.mark.parametrize(
    "bad", ["<script>alert(1)</script>", "feature/x", "xyz1234", "' onload='x"]
)
def test_untrusted_env_value_never_rendered(bad, monkeypatch):
    body, health = _page(Settings(commit_sha=bad))
    assert bad not in body
    assert health["commit"] != bad

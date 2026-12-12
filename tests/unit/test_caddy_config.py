"""Static checks on deploy/caddy/Caddyfile + the maintenance page, plus
`caddy validate` when a caddy binary is on PATH (skipped with a reason
otherwise -- this lives in tests/unit, not tests/privacy)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess  # noqa: S404
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CADDY_DIR = REPO_ROOT / "deploy" / "caddy"
CADDYFILE = CADDY_DIR / "Caddyfile"


def _directive_lines() -> list[str]:
    """Caddyfile lines with comments stripped (same view as the privacy tests)."""
    text = CADDYFILE.read_text(encoding="utf-8")
    return [line.split("#", 1)[0].strip() for line in text.splitlines()]


def test_no_request_access_log() -> None:
    for line in _directive_lines():
        assert not re.match(r"^log(\s|\{|$)", line), "Caddy access logging must stay off"


def test_reverse_proxy_to_app_with_env_upstream() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")
    assert "reverse_proxy {$PHENI_APP_UPSTREAM:127.0.0.1:8000}" in text


def test_listen_port_is_env_configurable() -> None:
    # 8080 is taken by the local LLM proxy on dev machines; default 8088.
    text = CADDYFILE.read_text(encoding="utf-8")
    assert re.search(r":\{\$PHENI_HTTP_PORT:8088\}\s*\{", text)
    assert ":8080 {" not in text


def test_maintenance_flag_path_is_env_configurable() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")
    assert "{$PHENI_DATA_DIR" in text
    assert "maintenance.flag" in text


def test_handle_errors_covers_upstream_failures() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")
    assert re.search(r"handle_errors\s+502\s+503\s+504\b", text)


def test_no_client_identity_header_forwarding() -> None:
    for line in _directive_lines():
        assert "X-Real-IP" not in line


def test_maintenance_page_is_self_contained_and_bilingual() -> None:
    html = (CADDY_DIR / "maintenance.html").read_text(encoding="utf-8")
    assert "<script" not in html  # no JS
    assert not re.search(r"(src|href)=\"https?://", html)  # no external resources
    assert "<style" in html  # inline CSS
    assert 'name="viewport"' in html  # mobile friendly
    assert 'lang="ja"' in html and 'lang="zh"' in html  # bilingual on one page
    assert '{{ include "maintenance_info.html" }}' in html  # recovery info from a small file
    info = (CADDY_DIR / "maintenance_info.html").read_text(encoding="utf-8")
    assert info.strip()
    assert "<script" not in info


@pytest.mark.skipif(
    shutil.which("caddy") is None,
    reason="caddy binary not on PATH; see deploy/README.md for the validate command",
)
def test_caddy_validate() -> None:
    caddy = shutil.which("caddy")
    assert caddy is not None
    env = {
        **os.environ,
        "PHENI_DATA_DIR": "/tmp/pheni-caddy-test-data",
        "PHENI_CADDY_ROOT": str(CADDY_DIR),
        "PHENI_APP_UPSTREAM": "127.0.0.1:8000",
    }
    proc = subprocess.run(  # noqa: S603
        [caddy, "validate", "--config", str(CADDYFILE), "--adapter", "caddyfile"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr

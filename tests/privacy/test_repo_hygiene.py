"""Checks over repository files: constraint 4 (no private key on the server /
in the repo) and constraint 3 (reverse proxy writes no access log)."""

from __future__ import annotations

import re
import subprocess

from ._util import REPO_ROOT

AGE_SECRET = re.compile(r"AGE-SECRET-KEY-1[0-9A-Z]{20,}")


def _tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    ).stdout
    return [p for p in out.decode().split("\0") if p]


def test_no_age_private_key_committed():
    for rel in _tracked_files():
        path = REPO_ROOT / rel
        if not path.is_file() or path.stat().st_size > 2_000_000:
            continue
        text = path.read_bytes().decode("utf-8", errors="ignore")
        assert not AGE_SECRET.search(text), f"age private key in {rel}"


def test_gitignore_excludes_key_and_data_files():
    ignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("*.age-key", "*.key", ".env", "data/"):
        assert pattern in ignore, f".gitignore must contain {pattern}"


def _caddy_directives() -> list[str]:
    text = (REPO_ROOT / "deploy/caddy/Caddyfile").read_text(encoding="utf-8")
    return [line.split("#", 1)[0].strip() for line in text.splitlines()]


def test_caddy_has_no_access_log():
    for line in _caddy_directives():
        assert not re.match(r"^log(\s|\{|$)", line), "Caddy access logging must stay off"


def test_caddy_does_not_forward_identity_headers_to_logs_or_upstream_beyond_need():
    lines = _caddy_directives()
    assert any(line.startswith("reverse_proxy") for line in lines)
    # The app must not see the raw client IP in more places than needed;
    # P2 rate limiting reads exactly one header, which it hashes in memory.
    assert not any("header_up X-Real-IP" in line for line in lines)

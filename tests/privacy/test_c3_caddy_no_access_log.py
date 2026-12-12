"""Constraint 3 (and 1): the reverse proxy writes no request access log.

In a Caddyfile a ``log`` directive (in a site block, or as a global option)
turns on per-request access logging, which records the client IP, method,
URI and headers. PROJECT_SPEC.md section 1.3 requires the proxy's access log
to be off, so no Caddyfile in deploy/ may contain one. ``import`` is refused
too: an imported file or snippet could bring a ``log`` in unseen.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ._util import REPO_ROOT, rel

DEPLOY = REPO_ROOT / "deploy"
FORBIDDEN = {
    "log": "turns on the per-request access log",
    "import": "could pull in a log directive this test cannot see",
}
# A comment starts with '#' at the beginning of a token.
_COMMENT = re.compile(r"(^|\s)#.*$")


def caddyfiles() -> list[Path]:
    return sorted(p for p in DEPLOY.rglob("*") if p.is_file() and p.name.startswith("Caddyfile"))


def directive_tokens(text: str) -> list[tuple[int, str]]:
    """(line number, token) for every token outside comments, with braces
    split off so ``log{`` and ``}log`` are seen as ``log``."""
    out: list[tuple[int, str]] = []
    for n, line in enumerate(text.splitlines(), start=1):
        code = _COMMENT.sub("", line)
        for token in re.split(r"[\s{}]+", code):
            if token:
                out.append((n, token))
    return out


def violations(text: str) -> list[str]:
    return [
        f"line {n}: `{tok}` {FORBIDDEN[tok]}"
        for n, tok in directive_tokens(text)
        if tok in FORBIDDEN
    ]


def test_deploy_has_a_caddyfile():
    assert caddyfiles(), "deploy/ has no Caddyfile: this test would check nothing"


@pytest.mark.parametrize("path", caddyfiles(), ids=rel)
def test_caddyfile_has_no_access_log(path: Path):
    found = violations(path.read_text(encoding="utf-8"))
    assert found == [], f"{rel(path)}: " + "; ".join(found)


@pytest.mark.parametrize(
    "snippet",
    [
        ":8088 {\n\tlog\n\treverse_proxy 127.0.0.1:8000\n}\n",
        ":8088 {\n\tlog {\n\t\toutput file /var/log/caddy/access.log\n\t}\n}\n",
        "{\n\tlog default {\n\t\toutput stderr\n\t}\n}\n",
        ":8088 {\n\thandle {\n\t\tlog\n\t}\n}\n",
        ":8088 {\n\tlog{\n\t}\n}\n",
        ":8088 {\n\timport logging.caddy\n}\n",
    ],
)
def test_checker_catches_log_directives(snippet: str):
    assert violations(snippet), f"checker missed: {snippet!r}"


@pytest.mark.parametrize(
    "snippet",
    [
        "# there is deliberately NO `log` directive\n:8088 {\n}\n",
        ":8088 {\n\treverse_proxy 127.0.0.1:8000 # no log here\n}\n",
        ":8088 {\n\troot * /srv/blog\n\tfile_server\n}\n",
    ],
)
def test_checker_ignores_comments_and_lookalikes(snippet: str):
    assert violations(snippet) == []

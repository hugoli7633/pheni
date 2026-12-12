"""Deployed commit hash, shown on every page (privacy constraint 6)."""

from __future__ import annotations

import re
import shutil
import subprocess  # noqa: S404 - fixed argv, no shell, no user input
from pathlib import Path

UNKNOWN = "unknown"
_HEX = re.compile(r"^[0-9a-f]{7,40}$")
_REPO_ROOT = Path(__file__).resolve().parent.parent


def _clean(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip().lower()
    return value if _HEX.match(value) else None


def _from_git() -> str | None:
    git = shutil.which("git")
    if git is None:
        return None
    try:
        out = subprocess.run(  # noqa: S603
            [git, "rev-parse", "HEAD"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return _clean(out.stdout)


def resolve_commit_hash(env_value: str | None) -> str:
    """Full commit hash from PHENI_COMMIT_SHA, else `git rev-parse HEAD`, else "unknown".

    Anything that is not a 7-40 char hex string is rejected so the value is
    always safe to render.
    """
    return _clean(env_value) or _from_git() or UNKNOWN


def short(commit: str) -> str:
    return commit if commit == UNKNOWN else commit[:12]

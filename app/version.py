"""Deployed version and commit hash, shown on every page (privacy constraint 6).

The version comes from the repository's pyproject.toml, read at runtime
relative to this file. The Mac mini deploys by `git pull --ff-only` +
`uv sync --frozen`, and the project is installed editable, so installed
metadata (importlib.metadata) can lag behind the checked-out pyproject.toml;
the file in the checkout is the source of truth. Installed metadata is only a
fallback (e.g. a non-editable wheel install without the source tree).
"""

from __future__ import annotations

import re
import shutil
import subprocess  # noqa: S404 - fixed argv, no shell, no user input
import tomllib
from functools import cache
from importlib import metadata
from pathlib import Path

UNKNOWN = "unknown"
_HEX = re.compile(r"^[0-9a-f]{7,40}$")
_REPO_ROOT = Path(__file__).resolve().parent.parent
_PYPROJECT = _REPO_ROOT / "pyproject.toml"
_DIST_NAME = "pheni"
_SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:[-.+]?[0-9A-Za-z.]+)?$")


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


def _version_from_pyproject(path: Path) -> str | None:
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    project = data.get("project")
    if not isinstance(project, dict) or project.get("name") != _DIST_NAME:
        return None
    value = project.get("version")
    return value if isinstance(value, str) and _SEMVER.match(value) else None


def _version_from_metadata() -> str | None:
    try:
        value = metadata.version(_DIST_NAME)
    except (metadata.PackageNotFoundError, ValueError):
        return None
    return value if _SEMVER.match(value) else None


def read_version(pyproject: Path = _PYPROJECT) -> str:
    """App version: pyproject.toml in the checkout, else installed metadata, else "unknown".

    Never raises. Only a plain version string is let through, so it is safe to render.
    """
    try:
        return _version_from_pyproject(pyproject) or _version_from_metadata() or UNKNOWN
    except Exception:  # noqa: BLE001 - a broken version lookup must never stop the app
        return UNKNOWN


@cache
def app_version() -> str:
    """read_version(), read once per process."""
    return read_version()

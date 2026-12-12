"""Unit tests for scripts/check_privacy_pr_scope.py (PROJECT_SPEC §8 CI guard)."""

from __future__ import annotations

import importlib.util
import io
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "check_privacy_pr_scope", REPO_ROOT / "scripts" / "check_privacy_pr_scope.py"
)
assert _SPEC is not None and _SPEC.loader is not None
scope = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(scope)


@pytest.mark.parametrize(
    "paths",
    [
        [],
        ["app/web/main.py", "tests/unit/test_web_flow.py"],
        ["tests/privacy/test_c3_logs.py"],
        ["tests/privacy/test_c3_logs.py", "tests/privacy/_util.py", ""],
        ["tests/privacy_notes.md", "app/logs.py"],  # not under tests/privacy/
    ],
)
def test_allowed(paths):
    assert scope.violations(paths) == []


def test_mixed_pr_is_rejected_and_lists_other_files():
    paths = ["tests/privacy/test_c3_logs.py", "app/logs.py", "README.md"]
    assert scope.violations(paths) == ["README.md", "app/logs.py"]


def test_dot_slash_prefix_counts_as_protected():
    assert scope.violations(["./tests/privacy/conftest.py", "app/x.py"]) == ["app/x.py"]


def test_main_reads_stdin(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("tests/privacy/a.py\napp/b.py\n"))
    assert scope.main(["-"]) == 1
    assert "app/b.py" in capsys.readouterr().err

    monkeypatch.setattr("sys.stdin", io.StringIO("tests/privacy/a.py\n"))
    assert scope.main(["-"]) == 0


def test_main_without_input_is_usage_error(capsys):
    assert scope.main([]) == 2


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)  # noqa: S603, S607


def test_main_with_git_base(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "tests" / "privacy").mkdir(parents=True)
    (tmp_path / "tests" / "privacy" / "t.py").write_text("x = 1\n")
    (tmp_path / "app.py").write_text("y = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    monkeypatch.chdir(tmp_path)

    _git(tmp_path, "checkout", "-q", "-b", "only-privacy")
    (tmp_path / "tests" / "privacy" / "t.py").write_text("x = 2\n")
    _git(tmp_path, "commit", "-qam", "privacy only")
    assert scope.main(["--base", "main"]) == 0

    # Moving a privacy test out of tests/privacy/ is a mixed change.
    _git(tmp_path, "mv", "tests/privacy/t.py", "tests/t.py")
    _git(tmp_path, "commit", "-qm", "move")
    assert scope.main(["--base", "main"]) == 1

    assert scope.main(["--base", "no-such-ref"]) == 2

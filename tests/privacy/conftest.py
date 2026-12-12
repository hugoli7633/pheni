"""Privacy test harness (PROTECTED: see CLAUDE.md; changes need a separate PR).

Rules enforced here:

* A privacy test may be skipped only when it carries
  ``@pytest.mark.pending(phase=..., constraint=..., reason=...)``. Pending
  tests are placeholders for checks that need code from a later phase; they
  are listed loudly at the end of every run.
* Any other skip or xfail in tests/privacy fails the whole run, so a check
  cannot be switched off quietly (``pytest.skip``, ``importorskip``,
  ``skipif``, ``xfail``...).
* With ``PHENI_PRIVACY_STRICT=1`` pending placeholders fail instead of being
  skipped. Use it as the release gate once all phases have landed.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

PRIVACY_DIR = Path(__file__).resolve().parent
STRICT = os.environ.get("PHENI_PRIVACY_STRICT") == "1"

_pending: list[tuple[str, str, int, str]] = []
_violations: list[str] = []


def _in_privacy_dir(path: str | os.PathLike[str]) -> bool:
    try:
        Path(path).resolve().relative_to(PRIVACY_DIR)
    except ValueError:
        return False
    return True


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    if not _in_privacy_dir(item.path):
        return
    mark = item.get_closest_marker("pending")
    if mark is None:
        return
    phase = mark.kwargs.get("phase", "?")
    constraint = int(mark.kwargs.get("constraint", 0))
    reason = mark.kwargs.get("reason", "")
    _pending.append((item.nodeid, phase, constraint, reason))
    msg = f"PENDING[{phase}] privacy constraint {constraint}: {reason}"
    if STRICT:
        pytest.fail(msg + " (PHENI_PRIVACY_STRICT=1)", pytrace=False)
    pytest.skip(msg)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if not _in_privacy_dir(report.fspath):
        return
    if hasattr(report, "wasxfail"):
        _violations.append(f"{report.nodeid}: xfail is not allowed in tests/privacy")
        return
    if report.skipped and "PENDING[" not in str(report.longrepr):
        _violations.append(f"{report.nodeid}: skipped without @pytest.mark.pending")


def pytest_collectreport(report: pytest.CollectReport) -> None:
    if report.skipped and _in_privacy_dir(report.fspath):
        _violations.append(f"{report.nodeid}: module skipped at collection")


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if _violations and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:  # type: ignore[no-untyped-def]
    tr = terminalreporter
    if _pending:
        tr.section("PENDING privacy constraints (not yet enforced)", sep="=", yellow=True)
        for nodeid, phase, constraint, reason in _pending:
            tr.line(f"[{phase}] #{constraint} {reason}  ({nodeid})")
    if _violations:
        tr.section("PRIVACY HARNESS VIOLATIONS", sep="=", red=True)
        for v in _violations:
            tr.line(v, red=True)

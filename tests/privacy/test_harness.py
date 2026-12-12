"""The privacy harness itself: silent skips/xfails must fail the run."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

CONFTEST = Path(__file__).with_name("conftest.py")
INI = """[pytest]
markers =
    pending(phase, constraint, reason): placeholder
"""


def _run(tmp_path: Path, body: str, env_strict: bool = False) -> subprocess.CompletedProcess:
    d = tmp_path / "privacy"
    d.mkdir()
    shutil.copy(CONFTEST, d / "conftest.py")
    (d / "test_x.py").write_text("import pytest\n\n" + body, encoding="utf-8")
    (tmp_path / "pytest.ini").write_text(INI, encoding="utf-8")
    env = {"PATH": "", "PHENI_PRIVACY_STRICT": "1" if env_strict else "0"}
    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(d)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


@pytest.mark.parametrize(
    "body",
    [
        "def test_a():\n    pytest.skip('later')\n",
        "@pytest.mark.skip(reason='x')\ndef test_a():\n    pass\n",
        "@pytest.mark.skipif(True, reason='x')\ndef test_a():\n    pass\n",
        "@pytest.mark.xfail\ndef test_a():\n    assert False\n",
        "def test_a():\n    pytest.importorskip('no_such_module_xyz')\n",
        "pytest.skip('whole module', allow_module_level=True)\n",
    ],
)
def test_silent_skip_or_xfail_fails_run(tmp_path, body):
    r = _run(tmp_path, body)
    assert r.returncode != 0, r.stdout + r.stderr


def test_pending_is_reported_and_passes(tmp_path):
    body = (
        "@pytest.mark.pending(phase='P9', constraint=4, reason='later thing')\n"
        "def test_a():\n    raise NotImplementedError\n"
    )
    r = _run(tmp_path, body)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PENDING privacy constraints" in r.stdout
    assert "[P9] #4 later thing" in r.stdout


def test_pending_fails_in_strict_mode(tmp_path):
    body = (
        "@pytest.mark.pending(phase='P9', constraint=4, reason='later thing')\n"
        "def test_a():\n    raise NotImplementedError\n"
    )
    r = _run(tmp_path, body, env_strict=True)
    assert r.returncode != 0, r.stdout + r.stderr

"""Tests for the com.pheni.upload LaunchAgent and deploy/macos/run-upload.sh
(PROJECT_SPEC §2 / §6: encrypted outbox -> rclone -> representative's Google
Drive, failed uploads stay in the local outbox and are retried).

A fake `rclone` on PATH records its argv; the network is never touched and
nothing is loaded with launchctl.
"""

from __future__ import annotations

import os
import plistlib
import re
import subprocess  # noqa: S404
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MACOS_DIR = REPO_ROOT / "deploy" / "macos"
INSTALL_SH = MACOS_DIR / "install.sh"
UNINSTALL_SH = MACOS_DIR / "uninstall.sh"
RUN_UPLOAD = MACOS_DIR / "run-upload.sh"
UPLOAD_TEMPLATE = MACOS_DIR / "com.pheni.upload.plist.template"

RENDERED_PLIST = re.compile(r"^rendered: (\S+\.plist)$", re.MULTILINE)
SECRET = "super-secret-value-12345"


def _write_env_file(home: Path, body: str, mode: int = 0o600) -> Path:
    env_dir = home / ".config" / "pheni"
    env_dir.mkdir(parents=True, exist_ok=True)
    env_file = env_dir / "pheni.env"
    env_file.write_text(body, encoding="utf-8")
    env_file.chmod(mode)
    return env_file


def _env_body(data_dir: Path, extra: str = "") -> str:
    return (
        "PHENI_AGE_RECIPIENTS=age1RepresentativePublicKeyNotAnEchoValue\n"
        f"PHENI_LLM_API_KEY={SECRET}\n"
        f"PHENI_DATA_DIR={data_dir}\n" + extra
    )


@pytest.fixture
def fake_rclone(tmp_path: Path) -> Path:
    """A bin dir with a fake `rclone` that prints its argv and PHENI_ env."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    script = bin_dir / "rclone"
    script.write_text(
        "#!/bin/sh\n"
        'printf "FAKE-RCLONE"; for a in "$@"; do printf " [%s]" "$a"; done; printf "\\n"\n'
        "env | grep -E '^PHENI_' | sed 's/^/ENV /' || true\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return bin_dir


def _run_upload(home: Path, bin_dir: Path) -> subprocess.CompletedProcess[str]:
    # PHENI_RCLONE unset: the wrapper must fall back to `rclone` on PATH,
    # which is the fake one (first on PATH).
    return subprocess.run(  # noqa: S603
        [str(RUN_UPLOAD)],
        capture_output=True,
        text=True,
        env={
            "HOME": str(home),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        },
        check=False,
        timeout=60,
    )


def _rclone_args(stdout: str) -> list[str]:
    line = next(x for x in stdout.splitlines() if x.startswith("FAKE-RCLONE"))
    return re.findall(r"\[([^\]]*)\]", line)


# --- template / install ------------------------------------------------------


def test_upload_template_placeholders_and_parses() -> None:
    text = UPLOAD_TEMPLATE.read_text(encoding="utf-8")
    for placeholder in ("__REPO__", "__DATA_DIR__", "__RCLONE__", "__ENV_FILE__"):
        assert placeholder in text
    plistlib.loads(text.encode("utf-8"))


def test_dry_run_renders_upload_plist(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    rclone = tmp_path / "opt" / "rclone dir" / "rclone"
    result = subprocess.run(  # noqa: S603
        [str(INSTALL_SH), "--dry-run"],
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": str(home), "PHENI_RCLONE": str(rclone)},
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    # The binary does not exist: install.sh warns instead of failing.
    assert "rclone not found" in result.stdout
    rendered = [
        Path(raw)
        for raw in RENDERED_PLIST.findall(result.stdout)
        if raw.endswith("com.pheni.upload.plist")
    ]
    assert len(rendered) == 1
    assert "__" not in rendered[0].read_text(encoding="utf-8")
    upload = plistlib.loads(rendered[0].read_bytes())
    assert upload["Label"] == "com.pheni.upload"
    assert upload["ProgramArguments"] == [str(REPO_ROOT / "deploy/macos/run-upload.sh")]
    assert upload["StartInterval"] == 300
    assert upload["RunAtLoad"] is True
    assert "KeepAlive" not in upload
    assert upload["Umask"] == 63
    assert upload["EnvironmentVariables"]["PHENI_RCLONE"] == str(rclone)
    assert upload["EnvironmentVariables"]["PHENI_ENV_FILE"].endswith("pheni.env")
    assert upload["StandardOutPath"] == "/dev/null"
    assert upload["StandardErrorPath"].endswith("/logs/upload.log")
    assert "launchctl bootstrap" in result.stdout
    assert not (home / "Library").exists()


def test_dry_run_defaults_rclone_to_local_bin(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "PHENI_RCLONE"}
    # A PATH without rclone on it: the default is ~/.local/bin/rclone.
    env.update(HOME=str(home), PATH="/usr/bin:/bin")
    result = subprocess.run(  # noqa: S603
        [str(INSTALL_SH), "--dry-run"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    raw = next(
        p for p in RENDERED_PLIST.findall(result.stdout) if p.endswith("com.pheni.upload.plist")
    )
    upload = plistlib.loads(Path(raw).read_bytes())
    assert upload["EnvironmentVariables"]["PHENI_RCLONE"] == str(home / ".local/bin/rclone")


def test_install_and_uninstall_cover_the_upload_job() -> None:
    assert "com.pheni.upload" in INSTALL_SH.read_text(encoding="utf-8")
    assert "com.pheni.upload" in UNINSTALL_SH.read_text(encoding="utf-8")
    code = [
        line
        for line in RUN_UPLOAD.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]
    assert not any(re.search(r"\bsudo\b", line) for line in code)


# --- run-upload.sh -------------------------------------------------------------


def test_upload_runs_rclone_move_of_age_files_only(tmp_path: Path, fake_rclone: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    data = tmp_path / "data"
    (data / "outbox").mkdir(parents=True)
    _write_env_file(home, _env_body(data))

    result = _run_upload(home, fake_rclone)
    assert result.returncode == 0, result.stderr
    args = _rclone_args(result.stdout)
    assert args[:3] == ["move", str(data / "outbox"), "gdrive:pheni-outbox"]
    pairs = dict(zip(args, args[1:], strict=False))
    assert pairs["--include"] == "*.age"
    assert pairs["--min-age"] == "10s"
    assert pairs["--stats"] == "0"
    assert pairs["--retries"] == "3"
    assert "-q" in args
    # Never a sync/copy that could delete remote files or leave local ones.
    assert "sync" not in args and "copy" not in args
    # The env file is sourced, not exported: no app setting reaches rclone.
    assert not any(x.startswith("ENV ") for x in result.stdout.splitlines())
    combined = result.stdout + result.stderr
    assert SECRET not in combined
    assert "age1RepresentativePublicKeyNotAnEchoValue" not in combined


def test_upload_uses_configured_remote_and_binary(tmp_path: Path, fake_rclone: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    data = tmp_path / "data"
    (data / "outbox").mkdir(parents=True)
    _write_env_file(home, _env_body(data, "PHENI_RCLONE_REMOTE=other:somewhere\n"))
    result = subprocess.run(  # noqa: S603
        [str(RUN_UPLOAD)],
        capture_output=True,
        text=True,
        # rclone NOT on PATH: only the explicit PHENI_RCLONE path works.
        env={
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "PHENI_RCLONE": str(fake_rclone / "rclone"),
        },
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert _rclone_args(result.stdout)[2] == "other:somewhere"


def test_upload_exits_0_without_outbox(tmp_path: Path, fake_rclone: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _write_env_file(home, _env_body(tmp_path / "data"))
    result = _run_upload(home, fake_rclone)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr == ""


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
def test_upload_refuses_group_world_readable_env_file(
    tmp_path: Path, fake_rclone: Path, mode: int
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    data = tmp_path / "data"
    (data / "outbox").mkdir(parents=True)
    _write_env_file(home, _env_body(data), mode=mode)
    result = _run_upload(home, fake_rclone)
    assert result.returncode == 1
    assert "chmod 600" in result.stderr
    assert "FAKE-RCLONE" not in result.stdout
    assert SECRET not in result.stderr


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("PHENI_LLM_API_KEY=x\n", "PHENI_DATA_DIR is empty"),
        ("PHENI_DATA_DIR={data}\nPHENI_JUNK=Age-Secret-Key-1qqqq\n", "AGE-SECRET-KEY"),
    ],
)
def test_upload_refuses_bad_env(tmp_path: Path, fake_rclone: Path, body: str, message: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    data = tmp_path / "data"
    (data / "outbox").mkdir(parents=True)
    _write_env_file(home, body.format(data=data))
    result = _run_upload(home, fake_rclone)
    assert result.returncode == 1
    assert message in result.stderr
    assert "FAKE-RCLONE" not in result.stdout


def test_upload_refuses_missing_env_file(tmp_path: Path, fake_rclone: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    result = _run_upload(home, fake_rclone)
    assert result.returncode == 1
    assert "env file not found" in result.stderr

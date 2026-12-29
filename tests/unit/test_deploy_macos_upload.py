"""Tests for the com.pheni.upload LaunchAgent and deploy/macos/run-upload.sh
(PROJECT_SPEC §2 / §6: confirmed opinions -> rclone -> representative's Google
Drive, failed uploads stay in the local outbox and are retried).

A fake `rclone` on PATH records its argv; the network is never touched and
nothing is loaded with launchctl.
"""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess  # noqa: S404
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.jst import JST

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
        "PHENI_UPLOAD_RETRY_WAIT_S=0\n"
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


def _run_upload(home: Path, bin_dir: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    # PHENI_RCLONE unset: the wrapper must fall back to `rclone` on PATH,
    # which is the fake one (first on PATH).
    return subprocess.run(  # noqa: S603
        [str(RUN_UPLOAD), *argv],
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
    assert upload["StartCalendarInterval"] == {"Hour": 4, "Minute": 0}  # once a day
    assert "StartInterval" not in upload
    # A shutdown at 04:00 is made up for at the next login.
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


def test_upload_runs_rclone_move_of_json_files_only(tmp_path: Path, fake_rclone: Path) -> None:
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
    assert pairs["--include"] == "*.json"
    assert pairs["--min-age"] == "24h"  # completed days only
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


# --- daily run, retries, --now, files queued before the upgrade ----------------


def _ready(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    home.mkdir()
    outbox = tmp_path / "data" / "outbox"
    outbox.mkdir(parents=True)
    _write_env_file(home, _env_body(tmp_path / "data"))
    return home, outbox


def _fail_first(bin_dir: Path, times: int) -> None:
    """Make the fake rclone fail its first ``times`` calls."""
    count = bin_dir / "count"
    script = bin_dir / "rclone"
    script.write_text(
        "#!/bin/sh\n"
        f"echo x >>'{count}'\n"
        "echo FAKE-RCLONE\n"
        f"[ \"$(wc -l <'{count}')\" -gt {times} ] && exit 0\n"
        "echo 'ERROR : 0a1b.json: Failed to copy: 04:00:07' >&2\n"
        "exit 5\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("failures", "calls", "code"), [(0, 1, 0), (2, 3, 0), (5, 6, 0), (99, 6, 1)]
)
def test_failed_upload_is_retried_a_few_times(
    tmp_path: Path, fake_rclone: Path, failures: int, calls: int, code: int
) -> None:
    home, _ = _ready(tmp_path)
    _fail_first(fake_rclone, failures)
    result = _run_upload(home, fake_rclone)
    assert result.returncode == code
    assert result.stdout.count("FAKE-RCLONE") == calls
    assert ("stay in the outbox" in result.stderr) == (code == 1)
    # upload.log is this stderr: rclone's lines name files, so only the code.
    assert "0a1b" not in result.stderr and "04:00:07" not in result.stderr
    assert ("exit code 5" in result.stderr) == (code == 1)


def test_now_uploads_everything_once(tmp_path: Path, fake_rclone: Path) -> None:
    home, outbox = _ready(tmp_path)
    result = _run_upload(home, fake_rclone, "--now")
    assert result.returncode == 0, result.stderr
    args = _rclone_args(result.stdout)
    assert args[:3] == ["move", str(outbox), "gdrive:pheni-outbox"]
    assert "--min-age" not in args
    assert dict(zip(args, args[1:], strict=False))["--include"] == "*.json"

    _fail_first(fake_rclone, 99)
    result = _run_upload(home, fake_rclone, "--now")
    assert result.returncode != 0
    assert result.stdout.count("FAKE-RCLONE") == 1
    assert "0a1b.json" in result.stderr  # by hand, on a terminal: the reason


def test_unknown_argument_is_refused(tmp_path: Path, fake_rclone: Path) -> None:
    home, _ = _ready(tmp_path)
    result = _run_upload(home, fake_rclone, "--later")
    assert result.returncode == 2
    assert "usage" in result.stderr
    assert "FAKE-RCLONE" not in result.stdout


def test_files_already_queued_get_midnight_jst_of_their_date(
    tmp_path: Path, fake_rclone: Path
) -> None:
    home, outbox = _ready(tmp_path)
    cases = {
        "a.json": (datetime(2026, 12, 13, 0, 0, tzinfo=JST), 13),  # already set
        "b.json": (datetime(2026, 12, 13, 8, 59, 7, tzinfo=JST), 13),
        "c.json": (datetime(2026, 12, 13, 23, 59, 59, tzinfo=JST), 13),
        "d.json": (datetime(2026, 12, 14, 0, 0, 1, tzinfo=JST), 14),
    }
    for name, (when, _) in cases.items():
        (outbox / name).write_bytes(b"x")
        os.utime(outbox / name, (when.timestamp(), when.timestamp()))
    result = _run_upload(home, fake_rclone)
    assert result.returncode == 0, result.stderr
    for name, (_, day) in cases.items():
        assert (outbox / name).stat().st_mtime == datetime(2026, 12, day, tzinfo=JST).timestamp()
    assert sorted(p.name for p in outbox.iterdir()) == sorted(cases)


def test_an_opinion_is_uploaded_at_0400_on_the_day_after(tmp_path: Path) -> None:
    """The documented timing, from the real file time and the 04:00 / 24 h of
    the job: whatever the time of day of the submission."""
    from app.storage.queue import Outbox
    from tests.unit.test_storage_queue import DATA

    day = datetime(2026, 12, 13, tzinfo=JST)
    path = Outbox(tmp_path / "outbox").put(DATA, day=day.date())
    mtime = path.stat().st_mtime
    runs = [day + timedelta(days=n, hours=4) for n in range(3)]
    old_enough = [run.timestamp() - mtime >= 24 * 3600 for run in runs]
    assert old_enough == [False, True, True]


@pytest.mark.skipif(shutil.which("rclone") is None, reason="rclone binary not on PATH")
def test_real_rclone_takes_completed_days_then_the_rest_with_now(tmp_path: Path) -> None:
    """The real rclone, a local directory as the remote, no config, no network."""
    home, outbox = _ready(tmp_path)
    remote = tmp_path / "remote"
    env_file = home / ".config" / "pheni" / "pheni.env"
    env_file.write_text(
        _env_body(tmp_path / "data", f"PHENI_RCLONE_REMOTE={remote}\n"), encoding="utf-8"
    )
    today = datetime.now(JST).replace(hour=0, minute=0, second=0, microsecond=0)
    for name, when in {
        "today.json": today,
        "yesterday.json": today - timedelta(days=1),
        "queued-before.json": today - timedelta(hours=1),
    }.items():
        (outbox / name).write_bytes(b"x")
        os.utime(outbox / name, (when.timestamp(), when.timestamp()))
    (outbox / "partial.tmp").write_bytes(b"x")
    rclone = shutil.which("rclone")
    assert rclone is not None

    def run(*argv: str) -> None:
        result = subprocess.run(  # noqa: S603
            [str(RUN_UPLOAD), *argv],
            capture_output=True,
            text=True,
            env={"HOME": str(home), "PATH": "/usr/bin:/bin", "PHENI_RCLONE": rclone},
            check=False,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr

    run()
    assert sorted(p.name for p in remote.iterdir()) == ["queued-before.json", "yesterday.json"]
    assert sorted(p.name for p in outbox.iterdir()) == ["partial.tmp", "today.json"]
    run("--now")
    assert (remote / "today.json").exists()
    assert [p.name for p in outbox.iterdir()] == ["partial.tmp"]
    assert (remote / "today.json").stat().st_mtime == today.timestamp()

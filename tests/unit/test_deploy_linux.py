"""Tests for deploy/linux: unit files, run.sh, install.sh --dry-run and its
refusals. What needs a running systemd is checked by the `linux-install` CI job
(scripts/ci_linux_install.sh).

Nothing here needs Linux or root: the commands install.sh asks about the system
are replaced by fakes on PATH.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess  # noqa: S404
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
LINUX_DIR = REPO_ROOT / "deploy" / "linux"
COMMON = LINUX_DIR / "pheni-.service.d" / "common.conf"
SERVICES = ("pheni-app.service", "pheni-caddy.service", "pheni-upload.service")
FILTER = REPO_ROOT / "deploy" / "caddy" / "stderr-filter.awk"
SECRET = "super-secret-value-12345"


def _settings(path: Path) -> dict[str, str]:
    """NAME=value lines of a unit file (each name is used once per file)."""
    pairs = [
        line.split("=", 1)
        for line in path.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.startswith("#")
    ]
    names = [name for name, _ in pairs]
    assert len(names) == len(set(names)), path
    return dict(pairs)  # type: ignore[arg-type]


def _code(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


# --- units -------------------------------------------------------------------


def test_every_service_is_covered_by_the_common_rules() -> None:
    # systemd applies pheni-.service.d/ to names that start with "pheni-".
    assert {p.name for p in LINUX_DIR.glob("*.service")} == set(SERVICES)
    common = _settings(COMMON)
    assert common["User"] == common["Group"] == "pheni"
    assert common["UMask"] == "0077"
    # Exact times: nothing the services print may reach the journal.
    assert common["StandardOutput"] == common["StandardError"] == "null"
    # Conversations stay in memory. LimitCORE: 1, not 0, see the comment there.
    assert common["MemorySwapMax"] == "0"
    assert common["LimitCORE"] == "1" and common["CoredumpFilter"] == "0"
    assert {x.split(":")[0] for x in common["TemporaryFileSystem"].split()} == {"/tmp", "/var/tmp"}
    # Write access to the data directory only.
    assert common["ProtectSystem"] == "strict"
    assert common["ReadWritePaths"] == "/var/lib/pheni"
    assert common["NoNewPrivileges"] == "true" and common["CapabilityBoundingSet"] == ""
    for name in SERVICES:
        # A service must not loosen a common rule.
        assert not set(_settings(LINUX_DIR / name)) & set(common), name


@pytest.mark.parametrize("name", ["app", "caddy"])
def test_long_running_services_are_always_restarted(name: str) -> None:
    unit = _settings(LINUX_DIR / f"pheni-{name}.service")
    assert unit["ExecStart"] == f"/opt/pheni/deploy/linux/run.sh {name}"
    assert unit["Restart"] == "always" and unit["StartLimitIntervalSec"] == "0"
    assert unit["WantedBy"] == "multi-user.target"


def test_upload_timer_runs_at_4_japan_time_and_catches_up() -> None:
    timer = _settings(LINUX_DIR / "pheni-upload.timer")
    assert timer["OnCalendar"] == "*-*-* 04:00:00 Asia/Tokyo"
    assert timer["Persistent"] == "true"
    service = _settings(LINUX_DIR / "pheni-upload.service")
    assert service["Type"] == "oneshot" and "WantedBy" not in service
    assert service["ExecStart"] == "/opt/pheni/deploy/linux/run.sh upload"


def test_tailscaled_drop_in_has_the_same_memory_rules_and_no_log() -> None:
    drop_in = _settings(LINUX_DIR / "tailscaled.service.d" / "pheni.conf")
    common = _settings(COMMON)
    for name in ("MemorySwapMax", "LimitCORE", "CoredumpFilter", "StandardOutput", "StandardError"):
        assert drop_in[name] == common[name]
    assert drop_in["Environment"] == "TS_NO_LOGS_NO_SUPPORT=true"


def test_log_rotation_keeps_owner_and_open_files() -> None:
    text = (LINUX_DIR / "logrotate.conf").read_text(encoding="utf-8")
    assert "/var/lib/pheni/logs/*.log {" in text
    assert "su pheni pheni" in text and re.search(r"^\tcopytruncate$", text, re.MULTILINE)


# --- run.sh ------------------------------------------------------------------


def _fake(bin_dir: Path, name: str, body: str) -> None:
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    (bin_dir / name).chmod(0o755)


def _run_sh(tmp_path: Path, *argv: str, mode: int = 0o600) -> subprocess.CompletedProcess[str]:
    """run.sh with fake python / caddy / rclone; its logs are in tmp_path/logs."""
    bin_dir, logs, data = tmp_path / "bin", tmp_path / "logs", tmp_path / "data"
    logs.mkdir(exist_ok=True)
    (data / "outbox").mkdir(parents=True, exist_ok=True)
    for name in ("python", "caddy", "rclone"):
        _fake(bin_dir, name, f'echo "{name} $*"; echo "{name} $PHENI_COMMIT_SHA." >&2')
    env_file = tmp_path / "pheni.env"
    env_file.write_text(f"PHENI_DATA_DIR={data}\nPHENI_LLM_API_KEY={SECRET}\n", encoding="utf-8")
    env_file.chmod(mode)
    return subprocess.run(  # noqa: S603
        [str(LINUX_DIR / "run.sh"), *argv],
        capture_output=True,
        text=True,
        env={
            "HOME": str(tmp_path),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "PHENI_ENV_FILE": str(env_file),
            "PHENI_LOG_DIR": str(logs),
            "PHENI_PYTHON": str(bin_dir / "python"),
            "PHENI_CADDY": str(bin_dir / "caddy"),
            "PHENI_UPLOAD_RETRY_WAIT_S": "0",
        },
        check=False,
        timeout=60,
    )


def _wait_for(path: Path) -> str:
    """Caddy's log filter may finish just after run.sh."""
    deadline = time.monotonic() + 10
    while not (text := path.read_text(encoding="utf-8")) and time.monotonic() < deadline:
        time.sleep(0.05)
    return text


def test_run_app_writes_private_logs_and_passes_the_commit(tmp_path: Path) -> None:
    result = _run_sh(tmp_path, "app")
    # Nothing on stdout / stderr: that would be for the journal.
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    logs = tmp_path / "logs"
    assert (logs / "app.log").read_text() == "python -m app\n"
    assert re.fullmatch(r"python [0-9a-f]{40}\.\n", (logs / "app-error.log").read_text())
    for log in logs.iterdir():
        assert log.stat().st_mode & 0o777 == 0o600
        assert SECRET not in log.read_text()


def test_run_caddy_writes_only_the_filtered_messages(tmp_path: Path) -> None:
    result = _run_sh(tmp_path, "caddy")
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert re.fullmatch(r"caddy [0-9a-f]{40}\.\n", _wait_for(tmp_path / "logs" / "caddy.log"))


def test_run_upload_logs_nothing_when_it_works(tmp_path: Path) -> None:
    result = _run_sh(tmp_path, "upload")
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert (tmp_path / "logs" / "upload.log").read_text() == ""
    by_hand = _run_sh(tmp_path, "upload", "--now")
    assert by_hand.returncode == 0 and by_hand.stdout.startswith("rclone move ")
    assert "--min-age" not in by_hand.stdout


@pytest.mark.parametrize("argv", [(), ("other",), ("app", "x"), ("upload", "--later")])
def test_run_refuses_other_arguments(tmp_path: Path, argv: tuple[str, ...]) -> None:
    assert _run_sh(tmp_path, *argv).returncode == 2


def test_run_refuses_an_open_env_file(tmp_path: Path) -> None:
    assert _run_sh(tmp_path, "app", mode=0o640).returncode == 1
    log = (tmp_path / "logs" / "app-error.log").read_text()
    assert "group/world readable" in log and SECRET not in log


# --- Caddy's log filter with Debian's awk ------------------------------------


def test_mawk_writes_each_message_at_once(tmp_path: Path) -> None:
    """run-caddy.sh must ask mawk for line-by-line reading. Without that, mawk
    waits for 4 KB and a message gets the hour of a later one."""
    mawk = shutil.which("mawk")
    if mawk is None:
        if os.environ.get("PHENI_REQUIRE_PROXIES") == "1":
            pytest.fail("mawk is not installed but PHENI_REQUIRE_PROXIES=1")
        pytest.skip("mawk is not installed")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "awk").symlink_to(mawk)
    line = '{"level":"error","ts":1.5,"logger":"x","msg":"from 203.0.113.7","ip":"203.0.113.7"}'
    _fake(bin_dir, "caddy", f"echo '{line}' >&2; exec sleep 20")
    env_file = tmp_path / "pheni.env"
    env_file.touch(0o600)
    with (tmp_path / "log").open("wb") as log:
        proc = subprocess.Popen(  # noqa: S603
            [str(REPO_ROOT / "deploy" / "macos" / "run-caddy.sh")],
            env={
                "HOME": str(tmp_path),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "PHENI_ENV_FILE": str(env_file),
                "PHENI_CADDY": str(bin_dir / "caddy"),
            },
            stderr=log,
        )
    try:
        text = _wait_for(tmp_path / "log")
        assert proc.poll() is None, "the message came only after the end"
    finally:
        proc.kill()
        proc.wait(timeout=10)
    assert re.fullmatch(
        r'\{"level":"error","hour":"\d{4}-\d\d-\d\dT\d\d:00\+09:00","logger":"x",'
        r'"msg":"from <ip>"\}\n',
        text,
    )


# --- install.sh / uninstall.sh -----------------------------------------------

SUPPORTED = {
    "uname": "case $1 in -m) echo x86_64 ;; *) echo Linux ;; esac",
    "systemctl": "echo 252.39-1~deb12u1",
    "stat": "echo cgroup2fs",
}


def _dry_run(tmp_path: Path, **fakes: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "sysbin"
    for name, body in {**SUPPORTED, **fakes}.items():
        _fake(bin_dir, name, body)
    return subprocess.run(  # noqa: S603
        [str(LINUX_DIR / "install.sh"), "--dry-run"],
        capture_output=True,
        text=True,
        env={"HOME": str(tmp_path), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        check=False,
        timeout=60,
    )


def test_dry_run_lists_every_step(tmp_path: Path) -> None:
    result = _dry_run(tmp_path)
    assert result.returncode == 0, result.stderr
    out = result.stdout
    for name in (*SERVICES, "pheni-upload.timer", "pheni-.service.d/common.conf"):
        assert f"/etc/systemd/system/{name}" in out
    assert "install -d -m 0700 -o pheni -g pheni /var/lib/pheni" in out
    assert re.search(r"install -m 0600 -o pheni -g pheni \S+ /etc/pheni/pheni\.env", out)
    assert (
        "systemctl enable --quiet pheni-app.service pheni-caddy.service pheni-upload.timer" in out
    )
    assert "nothing was changed" in out
    # It names what the real run would stop at: this is not /opt/pheni.
    assert "PROBLEM: the repository must be at /opt/pheni" in out


def test_dry_run_picks_the_download_for_the_processor(tmp_path: Path) -> None:
    arm = _dry_run(tmp_path, uname="case $1 in -m) echo aarch64 ;; *) echo Linux ;; esac").stdout
    amd = _dry_run(tmp_path).stdout
    assert "linux_arm64.tar.gz" in arm and "uv-aarch64-" in arm
    assert "linux_amd64.tar.gz" in amd and "uv-x86_64-" in amd
    for out in (arm, amd):
        assert len(re.findall(r"https://github\.com/\S+ \(sha256 [0-9a-f]{64}\)", out)) == 2


@pytest.mark.parametrize(
    ("fakes", "reason"),
    [
        ({"uname": "echo Darwin"}, "deploy/macos/install.sh"),
        ({"uname": "case $1 in -m) echo armv7l ;; *) echo Linux ;; esac"}, "armv7l"),
        ({"systemctl": "exit 1"}, "systemd is not running"),
        ({"systemctl": "echo 249.11-0ubuntu3"}, "systemd 249 is too old"),
        ({"stat": "echo tmpfs"}, "cgroup v2"),
    ],
)
def test_install_refuses_unsupported_systems(
    tmp_path: Path, fakes: dict[str, str], reason: str
) -> None:
    result = _dry_run(tmp_path, **fakes)
    assert result.returncode == 1
    assert reason in result.stderr and "[dry-run]" not in result.stdout


def test_install_uses_the_caddy_version_of_the_tests() -> None:
    def version(path: Path) -> str:
        match = re.search(r"^CADDY_VERSION=(\S+)", path.read_text(encoding="utf-8"), re.MULTILINE)
        assert match is not None
        return match.group(1)

    ci = REPO_ROOT / "scripts" / "ci_install_proxies.sh"
    assert version(LINUX_DIR / "install.sh") == version(ci)


def test_scripts_open_no_port_and_delete_no_data() -> None:
    install, uninstall = _code(LINUX_DIR / "install.sh"), _code(LINUX_DIR / "uninstall.sh")
    for word in ("iptables", "nft", "ufw", "firewall-cmd", "tailscale", "gcloud"):
        assert word not in install
    removed = re.findall(r"^\s*rm(?:dir)? .*$", uninstall, re.MULTILINE)
    assert removed
    for line in removed:
        assert not re.search(r"/var/lib/pheni|/etc/pheni|/opt|-r", line), line
    assert "userdel" not in uninstall


def test_env_example_is_safe_as_it_is() -> None:
    text = (LINUX_DIR / "pheni.env.example").read_text(encoding="utf-8")
    env = dict(
        line.split("=", 1) for line in text.splitlines() if line and not line.startswith("#")
    )
    assert env["PHENI_DATA_DIR"] == "/var/lib/pheni"
    assert env["PHENI_GITHUB_ISSUE_TOKEN"] == ""
    # An empty value here would hide the one run.sh reads from the checkout.
    assert "PHENI_COMMIT_SHA" not in env

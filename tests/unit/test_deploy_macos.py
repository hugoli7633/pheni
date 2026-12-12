"""Tests for deploy/macos: plist templates, install.sh --dry-run rendering and
the run-app.sh / run-caddy.sh env-file guards.

Everything runs locally with a temporary HOME; nothing is loaded with
launchctl (the dry-run path only prints the launchctl commands) and no
network is touched.
"""

from __future__ import annotations

import os
import plistlib
import re
import stat
import subprocess  # noqa: S404
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MACOS_DIR = REPO_ROOT / "deploy" / "macos"
INSTALL_SH = MACOS_DIR / "install.sh"
RUN_APP = MACOS_DIR / "run-app.sh"
RUN_CADDY = MACOS_DIR / "run-caddy.sh"

APP_TEMPLATE = MACOS_DIR / "com.pheni.app.plist.template"
CADDY_TEMPLATE = MACOS_DIR / "com.pheni.caddy.plist.template"

RENDERED_PLIST = re.compile(r"^rendered: (\S+\.plist)$", re.MULTILINE)


def _write_env_file(home: Path, body: str, mode: int = 0o600) -> Path:
    """Write ~/.config/pheni/pheni.env under `home` with the given mode."""
    env_dir = home / ".config" / "pheni"
    env_dir.mkdir(parents=True, exist_ok=True)
    env_file = env_dir / "pheni.env"
    env_file.write_text(body, encoding="utf-8")
    env_file.chmod(mode)
    return env_file


VALID_ENV = """\
PHENI_AGE_RECIPIENTS=age1RepresentativePublicKeyNotAnEchoValue
PHENI_LLM_BASE_URL=http://127.0.0.1:11434/v1
PHENI_LLM_API_KEY=super-secret-value-12345
PHENI_DATA_DIR=PLACEHOLDER_DATA_DIR
"""
RECIPIENTS_LINE = "PHENI_AGE_RECIPIENTS=age1RepresentativePublicKeyNotAnEchoValue"


def _make_fake_bin(tmp_path: Path) -> Path:
    """A bin dir with fake `uv` / `caddy` that record their invocation."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    for name, marker in (("uv", "FAKE-UV"), ("caddy", "FAKE-CADDY")):
        script = bin_dir / name
        script.write_text(f'#!/bin/sh\nprintf "{marker} %s\\n" "$*"\n', encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir


def _run_wrapper(
    script: Path,
    home: Path,
    bin_dir: Path,
    *,
    env_file: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(home),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
    }
    if env_file is not None:
        env["PHENI_ENV_FILE"] = str(env_file)
    return subprocess.run(  # noqa: S603
        [str(script)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )


# --- templates -------------------------------------------------------------


@pytest.mark.parametrize(
    ("template", "placeholders"),
    [
        (APP_TEMPLATE, ("__REPO__", "__DATA_DIR__", "__UV__", "__ENV_FILE__")),
        (CADDY_TEMPLATE, ("__REPO__", "__DATA_DIR__", "__CADDY__", "__ENV_FILE__")),
    ],
)
def test_templates_contain_all_placeholders(template: Path, placeholders: tuple[str, ...]) -> None:
    text = template.read_text(encoding="utf-8")
    for placeholder in placeholders:
        assert placeholder in text, f"{template.name} is missing {placeholder}"
    # The rendered plist must be parseable XML once placeholders are gone;
    # check the skeleton parses with the placeholders left in place too.
    plistlib.loads(text.encode("utf-8"))


def test_app_template_has_keepalive_and_logs_under_data_dir() -> None:
    text = APP_TEMPLATE.read_text(encoding="utf-8")
    assert "<key>KeepAlive</key>" in text
    assert "<key>RunAtLoad</key>" in text
    assert "<key>ThrottleInterval</key>" in text
    assert "__DATA_DIR__/logs/" in text


def test_caddy_template_sends_stdout_to_devnull() -> None:
    text = CADDY_TEMPLATE.read_text(encoding="utf-8")
    stdout_block = text.split("<key>StandardOutPath</key>", 1)[1]
    assert "<string>/dev/null</string>" in stdout_block.split("</dict>", 1)[0]
    assert "__DATA_DIR__/logs/" in text.split("<key>StandardErrorPath</key>", 1)[1]


# --- install.sh --dry-run ---------------------------------------------------


def test_dry_run_renders_valid_plists_without_changing_home(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    result = subprocess.run(  # noqa: S603
        [str(INSTALL_SH), "--dry-run"],
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": str(home)},
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    paths = RENDERED_PLIST.findall(result.stdout)
    assert len(paths) == 2, f"expected two rendered plists, got: {result.stdout}"

    by_label = {}
    for raw in paths:
        plist_path = Path(raw)
        assert plist_path.is_file(), f"install.sh --dry-run did not write {raw}"
        parsed = plistlib.loads(plist_path.read_bytes())
        by_label[parsed["Label"]] = parsed
        raw_text = plist_path.read_text(encoding="utf-8")
        for placeholder in ("__REPO__", "__DATA_DIR__", "__UV__", "__CADDY__", "__ENV_FILE__"):
            assert placeholder not in raw_text, f"{placeholder} survived rendering"

    assert set(by_label) == {"com.pheni.app", "com.pheni.caddy"}
    app = by_label["com.pheni.app"]
    assert app["ThrottleInterval"] == 10
    assert app["KeepAlive"] is True and app["RunAtLoad"] is True
    assert app["StandardOutPath"].endswith("/logs/app.log")
    assert app["EnvironmentVariables"]["PHENI_UV"]
    # The env-file path must be baked in: launchd cannot source it itself.
    assert app["EnvironmentVariables"]["PHENI_ENV_FILE"].endswith("pheni.env")
    caddy = by_label["com.pheni.caddy"]
    assert caddy["StandardOutPath"] == "/dev/null"
    assert caddy["StandardErrorPath"].endswith("/logs/caddy.log")
    assert caddy["EnvironmentVariables"]["PHENI_CADDY"]
    assert caddy["EnvironmentVariables"]["PHENI_ENV_FILE"].endswith("pheni.env")

    # --dry-run must not create anything under $HOME (no launchctl either).
    assert not (home / "Library").exists()
    assert "launchctl bootstrap" in result.stdout
    assert "launchctl bootout" in result.stdout


def test_dry_run_bakes_custom_env_file_path(tmp_path: Path) -> None:
    """PHENI_ENV_FILE must reach the rendered plist: launchd cannot source it."""
    home = tmp_path / "home"
    home.mkdir()
    custom_env = tmp_path / "elsewhere" / "custom.env"
    custom_env.parent.mkdir()
    custom_env.write_text("", encoding="utf-8")
    result = subprocess.run(  # noqa: S603
        [str(INSTALL_SH), "--dry-run"],
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": str(home), "PHENI_ENV_FILE": str(custom_env)},
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    for raw in RENDERED_PLIST.findall(result.stdout):
        parsed = plistlib.loads(Path(raw).read_bytes())
        assert parsed["EnvironmentVariables"]["PHENI_ENV_FILE"] == str(custom_env)


# --- wrapper guards ---------------------------------------------------------


def test_wrapper_refuses_group_world_readable_env_file(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = _make_fake_bin(tmp_path)
    _write_env_file(home, VALID_ENV, mode=0o644)

    result = _run_wrapper(RUN_APP, home, bin_dir)
    assert result.returncode == 1
    assert "readable" in result.stderr
    assert "chmod 600" in result.stderr


def test_wrapper_refuses_lowercase_age_secret_key(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = _make_fake_bin(tmp_path)
    # Lower case on purpose: the guard must be case-insensitive.
    _write_env_file(
        home,
        VALID_ENV.replace("PLACEHOLDER_DATA_DIR", str(tmp_path / "data"))
        + "\nPHENI_JUNK=age-secret-key-1qqqqqqqqqqqqqqqqqqq\n",
    )

    result = _run_wrapper(RUN_APP, home, bin_dir)
    assert result.returncode == 1
    assert "AGE-SECRET-KEY" in result.stderr


def test_wrapper_refuses_empty_age_recipients(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = _make_fake_bin(tmp_path)
    _write_env_file(
        home,
        VALID_ENV.replace(RECIPIENTS_LINE, "PHENI_AGE_RECIPIENTS="),
    )

    result = _run_wrapper(RUN_APP, home, bin_dir)
    assert result.returncode == 1
    assert "PHENI_AGE_RECIPIENTS" in result.stderr


def test_wrapper_does_not_echo_env_values(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = _make_fake_bin(tmp_path)
    _write_env_file(home, VALID_ENV.replace("PLACEHOLDER_DATA_DIR", str(tmp_path / "data")))

    result = _run_wrapper(RUN_APP, home, bin_dir)
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    assert "FAKE-UV run python -m app" in combined
    # The env values themselves must never appear in the output.
    assert "super-secret-value-12345" not in combined
    assert "age1RepresentativePublicKeyNotAnEchoValue" not in combined


def test_wrapper_refuses_missing_env_file(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = _make_fake_bin(tmp_path)

    result = _run_wrapper(RUN_APP, home, bin_dir)
    assert result.returncode == 1
    assert "env file not found" in result.stderr


def test_caddy_wrapper_happy_path_passes_caddyfile_args(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = _make_fake_bin(tmp_path)
    _write_env_file(home, VALID_ENV.replace("PLACEHOLDER_DATA_DIR", str(tmp_path / "data")))

    result = _run_wrapper(RUN_CADDY, home, bin_dir)
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    assert "FAKE-CADDY run --config deploy/caddy/Caddyfile --adapter caddyfile" in combined
    assert "super-secret-value-12345" not in combined


def test_caddy_wrapper_refuses_group_world_readable_env_file(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = _make_fake_bin(tmp_path)
    _write_env_file(home, VALID_ENV, mode=0o664)

    result = _run_wrapper(RUN_CADDY, home, bin_dir)
    assert result.returncode == 1
    assert "chmod 600" in result.stderr

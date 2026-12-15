"""Tests for deploy/macos: plist templates, install.sh --dry-run rendering and
the run-app.sh / run-caddy.sh / run-llm.sh env-file guards.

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
RUN_LLM = MACOS_DIR / "run-llm.sh"
UNINSTALL_SH = MACOS_DIR / "uninstall.sh"

APP_TEMPLATE = MACOS_DIR / "com.pheni.app.plist.template"
CADDY_TEMPLATE = MACOS_DIR / "com.pheni.caddy.plist.template"
LLM_TEMPLATE = MACOS_DIR / "com.pheni.llm.plist.template"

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
        (LLM_TEMPLATE, ("__REPO__", "__DATA_DIR__", "__LLAMA_SERVER__", "__ENV_FILE__")),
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
    assert len(paths) == 4, f"expected four rendered plists, got: {result.stdout}"

    by_label = {}
    for raw in paths:
        plist_path = Path(raw)
        assert plist_path.is_file(), f"install.sh --dry-run did not write {raw}"
        parsed = plistlib.loads(plist_path.read_bytes())
        by_label[parsed["Label"]] = parsed
        raw_text = plist_path.read_text(encoding="utf-8")
        for placeholder in (
            "__REPO__",
            "__DATA_DIR__",
            "__UV__",
            "__CADDY__",
            "__LLAMA_SERVER__",
            "__RCLONE__",
            "__ENV_FILE__",
        ):
            assert placeholder not in raw_text, f"{placeholder} survived rendering"

    assert set(by_label) == {
        "com.pheni.app",
        "com.pheni.caddy",
        "com.pheni.llm",
        "com.pheni.upload",
    }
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
    # launchd creates the log files itself: owner-only (umask 077 = 63).
    assert {label: p["Umask"] for label, p in by_label.items()} == dict.fromkeys(by_label, 63)
    llm = by_label["com.pheni.llm"]
    assert llm["KeepAlive"] is True and llm["RunAtLoad"] is True
    assert llm["ThrottleInterval"] == 10
    assert llm["ProgramArguments"][0].endswith("/deploy/macos/run-llm.sh")
    assert llm["StandardOutPath"] == "/dev/null"
    assert llm["StandardErrorPath"].endswith("/logs/llm.log")
    assert llm["EnvironmentVariables"]["PHENI_LLAMA_SERVER"]
    assert llm["EnvironmentVariables"]["PHENI_ENV_FILE"].endswith("pheni.env")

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


# --- com.pheni.llm (llama-server) --------------------------------------------


def test_dry_run_bakes_llama_server_path(tmp_path: Path) -> None:
    """PHENI_LLAMA_SERVER at install time must reach the rendered llm plist."""
    home = tmp_path / "home"
    home.mkdir()
    llama = tmp_path / "opt" / "llama b13171" / "llama-server"
    result = subprocess.run(  # noqa: S603
        [str(INSTALL_SH), "--dry-run"],
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": str(home), "PHENI_LLAMA_SERVER": str(llama)},
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    # The binary does not exist: install.sh warns instead of failing.
    assert "llama-server not found" in result.stdout
    llm = [
        plistlib.loads(Path(raw).read_bytes())
        for raw in RENDERED_PLIST.findall(result.stdout)
        if raw.endswith("com.pheni.llm.plist")
    ]
    assert len(llm) == 1
    assert llm[0]["EnvironmentVariables"]["PHENI_LLAMA_SERVER"] == str(llama)


def test_install_and_uninstall_cover_the_llm_job() -> None:
    install = INSTALL_SH.read_text(encoding="utf-8")
    uninstall = UNINSTALL_SH.read_text(encoding="utf-8")
    assert "com.pheni.llm" in install
    assert "com.pheni.llm" in uninstall
    # Never sudo, in any of the deploy scripts (comments may mention it).
    for script in (INSTALL_SH, UNINSTALL_SH, RUN_APP, RUN_CADDY, RUN_LLM):
        code = [
            line
            for line in script.read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("#")
        ]
        assert not any(re.search(r"\bsudo\b", line) for line in code), script.name


def _make_fake_llama(tmp_path: Path) -> Path:
    """A fake llama-server that prints its argv and the PHENI_/LLAMA_ env it got."""
    fake = tmp_path / "fakellama" / "llama-server"
    fake.parent.mkdir()
    fake.write_text(
        "#!/bin/sh\n"
        'printf "FAKE-LLAMA"; for a in "$@"; do printf " [%s]" "$a"; done; printf "\\n"\n'
        "env | grep -E '^(PHENI_|LLAMA_ARG_)' | sed 's/^/ENV /' || true\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return fake


def _run_llm(
    home: Path, fake: Path, env_body: str, mode: int = 0o600
) -> subprocess.CompletedProcess[str]:
    _write_env_file(home, env_body, mode=mode)
    return subprocess.run(  # noqa: S603
        [str(RUN_LLM)],
        capture_output=True,
        text=True,
        env={
            "HOME": str(home),
            "PATH": os.environ.get("PATH", ""),
            "PHENI_LLAMA_SERVER": str(fake),
        },
        check=False,
        timeout=60,
    )


def _llm_env(model: Path, extra: str = "") -> str:
    return (
        "PHENI_LLM_API_KEY=super-secret-value-12345\n"
        "PHENI_LLM_BASE_URL=http://127.0.0.1:8090/v1\n"
        f"PHENI_LLM_MODEL_PATH={model}\n"
        "LLAMA_ARG_HOST=0.0.0.0\n"
        "LLAMA_ARG_SLOT_SAVE_PATH=/tmp/slots\n" + extra
    )


@pytest.fixture
def model_file(tmp_path: Path) -> Path:
    model = tmp_path / "models" / "model.gguf"
    model.parent.mkdir()
    model.write_bytes(b"GGUF")
    return model


def test_llm_wrapper_execs_llama_server_with_eval_flags(tmp_path: Path, model_file: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake = _make_fake_llama(tmp_path)
    # No PHENI_AGE_RECIPIENTS: the model must start without the public key.
    result = _run_llm(home, fake, _llm_env(model_file))
    assert result.returncode == 0, result.stderr
    line = next(x for x in result.stdout.splitlines() if x.startswith("FAKE-LLAMA"))
    args = re.findall(r"\[([^\]]*)\]", line)
    pairs = dict(zip(args, args[1:], strict=False))
    assert pairs["-m"] == str(model_file)
    assert pairs["-a"] == "gemma-4-26b-a4b-it-qat"
    assert pairs["--host"] == "127.0.0.1"
    assert pairs["--port"] == "8090"
    assert pairs["-c"] == "16384" and pairs["-np"] == "2"
    assert pairs["-ngl"] == "999" and pairs["-fa"] == "on"
    assert pairs["-ctk"] == "f16" and pairs["-ctv"] == "f16"
    assert pairs["--reasoning"] == "off" and pairs["--cache-ram"] == "0"
    assert pairs["-fit"] == "off"
    for flag in ("--jinja", "--no-slots", "--no-webui"):
        assert flag in args
    for forbidden in ("--slot-save-path", "--api-key", "--api-key-file", "-lv", "--verbose"):
        assert forbidden not in args
    assert args.count("--host") == 1


def test_llm_wrapper_exports_nothing_from_the_env_file(tmp_path: Path, model_file: Path) -> None:
    """The env file is sourced, not exported: no app secret and no LLAMA_ARG_*
    override (e.g. a 0.0.0.0 host) reaches llama-server."""
    home = tmp_path / "home"
    home.mkdir()
    fake = _make_fake_llama(tmp_path)
    result = _run_llm(home, fake, _llm_env(model_file))
    assert result.returncode == 0, result.stderr
    env_lines = [x for x in result.stdout.splitlines() if x.startswith("ENV ")]
    assert not any("LLAMA_ARG_" in x for x in env_lines)
    assert not any("PHENI_LLM_API_KEY" in x for x in env_lines)
    combined = result.stdout + result.stderr
    assert "super-secret-value-12345" not in combined
    assert "0.0.0.0" not in combined  # noqa: S104


def test_llm_wrapper_custom_port_and_alias(tmp_path: Path, model_file: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake = _make_fake_llama(tmp_path)
    body = (
        f"PHENI_LLM_MODEL_PATH={model_file}\n"
        "PHENI_LLM_PORT=8091\nPHENI_LLM_MODEL=other-model\n"
        "PHENI_LLM_BASE_URL=http://127.0.0.1:8091/v1\n"
    )
    result = _run_llm(home, fake, body)
    assert result.returncode == 0, result.stderr
    assert "[--port] [8091]" in result.stdout
    assert "[-a] [other-model]" in result.stdout
    assert "warning" not in result.stderr


def test_llm_wrapper_warns_on_base_url_mismatch(tmp_path: Path, model_file: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake = _make_fake_llama(tmp_path)
    body = f"PHENI_LLM_MODEL_PATH={model_file}\nPHENI_LLM_BASE_URL=http://127.0.0.1:11434/v1\n"
    result = _run_llm(home, fake, body)
    assert result.returncode == 0, result.stderr
    assert "does not point at this server" in result.stderr
    assert "11434" not in result.stderr


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("PHENI_LLM_BASE_URL=http://127.0.0.1:8090/v1\n", "PHENI_LLM_MODEL_PATH is empty"),
        ("PHENI_LLM_MODEL_PATH=/nonexistent/model.gguf\n", "does not point to a file"),
        ("PHENI_LLM_MODEL_PATH={model}\nPHENI_LLM_PORT=80a\n", "not a number"),
        ("PHENI_LLM_MODEL_PATH={model}\nPHENI_LLM_PORT=80\n", "between 1024 and 65535"),
        ("PHENI_LLM_MODEL_PATH={model}\nPHENI_LLM_MODEL='a b'\n", "may contain only"),
        ("PHENI_LLM_MODEL_PATH={model}\nPHENI_JUNK=Age-Secret-Key-1qqqq\n", "AGE-SECRET-KEY"),
    ],
)
def test_llm_wrapper_refuses_bad_config(
    tmp_path: Path, model_file: Path, body: str, message: str
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake = _make_fake_llama(tmp_path)
    result = _run_llm(home, fake, body.format(model=model_file))
    assert result.returncode == 1
    assert message in result.stderr
    assert "FAKE-LLAMA" not in result.stdout


def test_llm_wrapper_refuses_group_world_readable_env_file(
    tmp_path: Path, model_file: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake = _make_fake_llama(tmp_path)
    result = _run_llm(home, fake, _llm_env(model_file), mode=0o640)
    assert result.returncode == 1
    assert "chmod 600" in result.stderr
    assert "FAKE-LLAMA" not in result.stdout


def test_llm_wrapper_refuses_missing_env_file(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake = _make_fake_llama(tmp_path)
    result = subprocess.run(  # noqa: S603
        [str(RUN_LLM)],
        capture_output=True,
        text=True,
        env={
            "HOME": str(home),
            "PATH": os.environ.get("PATH", ""),
            "PHENI_LLAMA_SERVER": str(fake),
        },
        check=False,
        timeout=60,
    )
    assert result.returncode == 1
    assert "env file not found" in result.stderr

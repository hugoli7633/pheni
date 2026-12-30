"""Static checks on deploy/caddy/Caddyfile + the maintenance page, plus
`caddy validate`/`caddy adapt`/live-server checks when a caddy binary is on
PATH (skipped with a reason otherwise -- this lives in tests/unit, not
tests/privacy)."""

from __future__ import annotations

import http.client
import http.server
import json
import os
import re
import shutil
import socket
import subprocess  # noqa: S404
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CADDY_DIR = REPO_ROOT / "deploy" / "caddy"
CADDYFILE = CADDY_DIR / "Caddyfile"


def _directive_lines() -> list[str]:
    """Caddyfile lines with comments stripped (same view as the privacy tests)."""
    text = CADDYFILE.read_text(encoding="utf-8")
    return [line.split("#", 1)[0].strip() for line in text.splitlines()]


def test_no_request_access_log() -> None:
    for line in _directive_lines():
        assert not re.match(r"^log(\s|\{|$)", line), "Caddy access logging must stay off"


def test_reverse_proxy_to_app_with_env_upstream() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")
    assert "reverse_proxy {$PHENI_APP_UPSTREAM:127.0.0.1:8000}" in text


def test_listen_port_is_env_configurable() -> None:
    # 8080 is taken by the local LLM proxy on dev machines; default 8088.
    text = CADDYFILE.read_text(encoding="utf-8")
    assert re.search(r":\{\$PHENI_HTTP_PORT:8088\}\s*\{", text)
    assert ":8080 {" not in text


def test_bind_is_env_configurable_and_loopback_by_default() -> None:
    # Loopback only by default: on the Mac mini Tailscale Funnel is the only
    # inbound door and the LAN must not reach the app over plain HTTP
    # (deploy/macos/run-caddy.sh sets PHENI_HTTP_BIND=127.0.0.1 explicitly).
    # A deploy reachable from other hosts (e.g. Caddy in a container on
    # Linux) sets the variable itself; see the deploy/README.md table.
    text = CADDYFILE.read_text(encoding="utf-8")
    assert re.search(r"bind \{\$PHENI_HTTP_BIND:127\.0\.0\.1\}", text)


def test_maintenance_flag_path_is_env_configurable() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")
    assert "{$PHENI_DATA_DIR" in text
    assert "maintenance.flag" in text


def test_maintenance_matcher_uses_explicit_root() -> None:
    """Regression: the `file` matcher must carry an explicit root.

    Caddy joins each `try_files` entry onto the matcher's root. Without an
    explicit root it defaults to `{http.vars.root}`, which is only set by the
    `root` directive INSIDE `handle @flagged` -- i.e. after the matcher has
    already run -- so it falls back to the CWD and an absolute
    maintenance.flag path never matches (the flag was silently ignored).
    """
    caddy = shutil.which("caddy")
    if caddy is None:
        pytest.skip("caddy binary not on PATH")
    env = {
        **os.environ,
        "PHENI_DATA_DIR": "/tmp/pheni-matcher-test",
        "PHENI_CADDY_ROOT": str(CADDY_DIR),
        "PHENI_APP_UPSTREAM": "127.0.0.1:8000",
    }
    proc = subprocess.run(  # noqa: S603
        [caddy, "adapt", "--config", str(CADDYFILE), "--adapter", "caddyfile"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    cfg = json.loads(proc.stdout)
    (handler,) = cfg["apps"]["http"]["servers"]["srv0"]["named_routes"]["pheni"]["handle"]
    routes = handler["routes"]
    flagged = [r for r in routes if any("file" in m for m in r.get("match", []))]
    assert len(flagged) == 1, "expected exactly one file-matcher route"
    file_matcher = next(m["file"] for m in flagged[0]["match"] if "file" in m)
    assert file_matcher["root"] == "/tmp/pheni-matcher-test"
    assert file_matcher["try_files"] == ["maintenance.flag"]


def test_handle_errors_covers_upstream_failures() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")
    assert re.search(r"handle_errors\s+502\s+503\s+504\b", text)


def test_no_client_identity_header_forwarding() -> None:
    for line in _directive_lines():
        assert "X-Real-IP" not in line


def test_maintenance_page_is_self_contained_and_bilingual() -> None:
    html = (CADDY_DIR / "maintenance.html").read_text(encoding="utf-8")
    assert "<script" not in html  # no JS
    assert not re.search(r"(src|href)=\"https?://", html)  # no external resources
    assert "<style" in html  # inline CSS
    assert 'name="viewport"' in html  # mobile friendly
    assert 'lang="ja"' in html and 'lang="zh"' in html  # bilingual on one page
    # Extra text is optional and inserted raw, never run as a template.
    assert (
        '{{ if fileExists "maintenance_info.html" }}{{ readFile "maintenance_info.html" }}' in html
    )
    assert "include" not in html


def test_default_maintenance_text_needs_no_editing() -> None:
    html = (CADDY_DIR / "maintenance.html").read_text(encoding="utf-8")
    body = html.split("<body>", 1)[1]
    assert "メンテナンス中です。しばらくしてからもう一度お越しください。" in body
    assert "维护中，请稍后再试。" in body
    assert not re.search(r"@|mailto:|https?://|example|placeholder|問い合わせ|联系", body)
    # Nothing left in the repository that would have to be edited on the server.
    assert not (CADDY_DIR / "maintenance_info.html").exists()


def test_templates_read_only_the_maintenance_subdirectory() -> None:
    lines = [line for line in _directive_lines() if line]
    roots = [lines[i + 1] for i, line in enumerate(lines) if line.startswith("templates")]
    assert roots == ["root {$PHENI_DATA_DIR:/srv/pheni/data}/maintenance"]
    # Requests are only ever served from the page directory (the other `root`
    # is the flag matcher's, which serves nothing).
    served = [line for line in lines if line.startswith("root *")]
    assert served == ["root * {$PHENI_CADDY_ROOT:/srv/pheni/deploy/caddy}"]


@pytest.mark.skipif(
    shutil.which("caddy") is None,
    reason="caddy binary not on PATH; see deploy/README.md for the validate command",
)
@pytest.mark.parametrize("flagged", [True, False], ids=["flag", "app-down"])
def test_live_maintenance_page_custom_text_and_no_data_dir_access(
    tmp_path: Path, flagged: bool
) -> None:
    """The real Caddyfile with the app not running, with and without the flag."""
    caddy = shutil.which("caddy")
    assert caddy is not None
    data = tmp_path / "data"
    marker = "DATA-DIR-MARKER"
    private = [
        "outbox/0123.json",
        "tickets.sqlite3",
        "feedback-issues/1.json",
        "logs/app.log",
        "access_code.json",
        "control.json",
        "announcements.yaml",
    ]
    for name in private:
        (data / name).parent.mkdir(parents=True, exist_ok=True)
        (data / name).write_text(marker, encoding="utf-8")
    if flagged:
        (data / "maintenance.flag").write_text(marker, encoding="utf-8")
    with socket.socket() as a, socket.socket() as b:
        a.bind(("127.0.0.1", 0))
        b.bind(("127.0.0.1", 0))
        port, dead_port = a.getsockname()[1], b.getsockname()[1]
    proc = subprocess.Popen(  # noqa: S603
        [caddy, "run", "--config", str(CADDYFILE), "--adapter", "caddyfile"],
        env={
            **os.environ,
            "PHENI_DATA_DIR": str(data),
            "PHENI_CADDY_ROOT": str(CADDY_DIR),
            "PHENI_APP_UPSTREAM": f"127.0.0.1:{dead_port}",
            "PHENI_HTTP_PORT": str(port),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    def get(path: str) -> tuple[int, str]:
        # http.client sends the path as written: no client-side normalisation.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8")
        finally:
            conn.close()

    default = "维护中，请稍后再试。"
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                status, body = get("/")
                break
            except OSError:
                assert time.monotonic() < deadline, "caddy did not come up in time"
                time.sleep(0.2)
        # No maintenance/ directory at all: the default page.
        assert status == 503 and default in body

        # The custom text, with and without the file, no restart. Template
        # syntax in it stays text: it cannot pull in another file.
        info = data / "maintenance" / "maintenance_info.html"
        info.parent.mkdir()
        assert default in get("/")[1]
        raw = '<p>復旧予定 / 预计恢复 4:00</p>{{ readFile "../tickets.sqlite3" }}'
        info.write_text(raw, encoding="utf-8")
        status, body = get("/")
        assert status == 503 and default in body and raw in body

        names = [*private, "maintenance.flag", "maintenance/maintenance_info.html"]
        paths = [f"{prefix}{name}" for name in names for prefix in ("/", "/../", "/data/")]
        paths += [f"/..%2f{name}" for name in names] + [f"/%2e%2e/{name}" for name in names]
        paths += [f"/maintenance/../../{name}" for name in names]
        paths += [f"/maintenance.html?file={name}" for name in names]
        for path in paths:
            status, answer = get(path)
            assert marker not in answer, path
            # The same page for every path, so nothing even shows which exist
            # (Caddy may refuse a malformed path outright).
            assert (status == 503 and answer == body) or status in {400, 308}, (path, status)

        info.unlink()
        assert raw not in get("/")[1]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.mark.skipif(
    shutil.which("caddy") is None,
    reason="caddy binary not on PATH; see deploy/README.md for the validate command",
)
def test_maintenance_flag_live_503_and_recovery(tmp_path: Path) -> None:
    """End-to-end regression: the flag must actually flip Caddy to 503.

    Runs the real Caddyfile against a throwaway upstream and data dir:
    no flag -> 200 from upstream, flag present -> 503 maintenance page,
    flag removed -> 200 again.
    """
    caddy = shutil.which("caddy")
    assert caddy is not None

    class Upstream(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802  (http.server API name)
            body = b"UPSTREAM-OK"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:  # keep test output clean
            pass

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    upstream_port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        caddy_port = probe.getsockname()[1]

    env = {
        **os.environ,
        "PHENI_DATA_DIR": str(tmp_path),
        "PHENI_CADDY_ROOT": str(CADDY_DIR),
        "PHENI_APP_UPSTREAM": f"127.0.0.1:{upstream_port}",
        "PHENI_HTTP_PORT": str(caddy_port),
    }
    proc = subprocess.Popen(  # noqa: S603
        [caddy, "run", "--config", str(CADDYFILE), "--adapter", "caddyfile"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )

    def get(url: str) -> tuple[int, str]:
        try:
            # url is built from a localhost port, not user input.
            with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode("utf-8")

    url = f"http://127.0.0.1:{caddy_port}/"
    try:
        deadline = time.monotonic() + 20
        status = body = None
        while status is None:
            try:
                status, body = get(url)
            except OSError:
                if time.monotonic() > deadline:
                    stderr = proc.stderr.read() if proc.stderr else ""
                    pytest.fail(f"caddy did not come up in time; stderr:\n{stderr}")
                time.sleep(0.3)
        assert status == 200, body
        assert body == "UPSTREAM-OK"

        (tmp_path / "maintenance.flag").write_text("", encoding="utf-8")
        status, body = get(url)
        assert status == 503, body
        assert "UPSTREAM-OK" not in body  # the app was not involved
        assert 'lang="ja"' in body and 'lang="zh"' in body  # bilingual page

        (tmp_path / "maintenance.flag").unlink()
        status, body = get(url)
        assert status == 200, body
        assert body == "UPSTREAM-OK"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        upstream.shutdown()


@pytest.mark.skipif(
    shutil.which("caddy") is None,
    reason="caddy binary not on PATH; see deploy/README.md for the validate command",
)
def test_caddy_validate() -> None:
    caddy = shutil.which("caddy")
    assert caddy is not None
    env = {
        **os.environ,
        "PHENI_DATA_DIR": "/tmp/pheni-caddy-test-data",
        "PHENI_CADDY_ROOT": str(CADDY_DIR),
        "PHENI_APP_UPSTREAM": "127.0.0.1:8000",
    }
    proc = subprocess.run(  # noqa: S603
        [caddy, "validate", "--config", str(CADDYFILE), "--adapter", "caddyfile"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr


def test_trusted_proxies_is_loopback_only() -> None:
    """Caddy may only trust tailscaled on this machine (app/guard/ip_rate.py)."""
    lines = [line for line in _directive_lines() if line.startswith("trusted_proxies")]
    assert lines == ["trusted_proxies 127.0.0.1/32 ::1/128"]


def _non_loopback_address() -> str | None:
    """A local address that is not loopback (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))  # TEST-NET-1, never routed
        except OSError:
            return None
        addr = s.getsockname()[0]
    return None if addr.startswith("127.") or addr == "0.0.0.0" else addr  # noqa: S104


@pytest.mark.skipif(
    shutil.which("caddy") is None,
    reason="caddy binary not on PATH; see deploy/README.md for the validate command",
)
def test_forwarded_for_live(tmp_path: Path) -> None:
    """What the app receives as X-Forwarded-For through the real Caddyfile.

    From loopback (tailscaled in production) Caddy appends its peer to the
    header tailscaled set; from any other peer it replaces the header with
    that peer, so a client that reaches Caddy directly cannot inject one.
    """
    caddy = shutil.which("caddy")
    assert caddy is not None
    seen: list[str] = []

    class Upstream(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            seen.append(", ".join(self.headers.get_all("X-Forwarded-For") or []))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: object) -> None:
            pass

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        caddy_port = probe.getsockname()[1]
    env = {
        **os.environ,
        "PHENI_DATA_DIR": str(tmp_path),
        "PHENI_CADDY_ROOT": str(CADDY_DIR),
        "PHENI_APP_UPSTREAM": f"127.0.0.1:{upstream.server_address[1]}",
        "PHENI_HTTP_PORT": str(caddy_port),
        # All interfaces (IPv4+IPv6), exactly what omitting `bind` does, so
        # the non-loopback peer check below still applies. The Caddyfile's
        # own default is loopback-only (PHENI_HTTP_BIND=127.0.0.1), covered
        # by test_bind_loopback_only_live.
        "PHENI_HTTP_BIND": ":",
    }
    proc = subprocess.Popen(  # noqa: S603
        [caddy, "run", "--config", str(CADDYFILE), "--adapter", "caddyfile"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    def get(host: str, xff: str | None) -> None:
        req = urllib.request.Request(f"http://{host}:{caddy_port}/")  # noqa: S310
        if xff is not None:
            req.add_header("X-Forwarded-For", xff)
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            resp.read()

    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                get("127.0.0.1", "203.0.113.9")
                break
            except OSError:
                if time.monotonic() > deadline:
                    pytest.fail("caddy did not come up in time")
                time.sleep(0.3)
        assert seen[-1] == "203.0.113.9, 127.0.0.1"
        get("127.0.0.1", None)
        assert seen[-1] == "127.0.0.1"
        lan = _non_loopback_address()
        if lan is not None:
            get(lan, "203.0.113.9")
            assert seen[-1] == lan, "an untrusted peer's header must be replaced"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        upstream.shutdown()


@pytest.mark.skipif(
    shutil.which("caddy") is None,
    reason="caddy binary not on PATH; see deploy/README.md for the validate command",
)
def test_bind_loopback_only_live(tmp_path: Path) -> None:
    """PHENI_HTTP_BIND=127.0.0.1 -> Caddy listens on loopback only.

    This is what the macOS deploy runs: the LAN must not be able to reach
    the app over plain HTTP (deploy/macos/checklist.md verifies it on the
    mini with `lsof -nP -iTCP:8088 -sTCP:LISTEN`). `bind 127.0.0.1` does
    NOT cover ::1 either (verified against caddy v2.11.9), so both
    non-loopback probes below must fail to connect.
    """
    caddy = shutil.which("caddy")
    assert caddy is not None

    class Upstream(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: object) -> None:
            pass

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        caddy_port = probe.getsockname()[1]

    env = {
        **os.environ,
        "PHENI_DATA_DIR": str(tmp_path),
        "PHENI_CADDY_ROOT": str(CADDY_DIR),
        "PHENI_APP_UPSTREAM": f"127.0.0.1:{upstream.server_address[1]}",
        "PHENI_HTTP_PORT": str(caddy_port),
        "PHENI_HTTP_BIND": "127.0.0.1",
    }
    proc = subprocess.Popen(  # noqa: S603
        [caddy, "run", "--config", str(CADDYFILE), "--adapter", "caddyfile"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    def reachable(host: str) -> bool:
        req = urllib.request.Request(f"http://{host}:{caddy_port}/")  # noqa: S310
        try:
            with urllib.request.urlopen(req, timeout=2) as resp:  # noqa: S310
                return resp.status == 200
        except OSError:
            return False

    try:
        deadline = time.monotonic() + 20
        while not reachable("127.0.0.1"):
            if time.monotonic() > deadline:
                pytest.fail("caddy did not come up in time")
            time.sleep(0.3)
        assert reachable("127.0.0.1")
        assert not reachable("[::1]"), "bind 127.0.0.1 must not cover ::1"
        lan = _non_loopback_address()
        if lan is not None:
            assert not reachable(lan), "Caddy must not listen on the LAN address"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        upstream.shutdown()

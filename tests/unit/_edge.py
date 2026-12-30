"""Helpers for the live tests of the self-hosted entry (deploy/edge): the real
Caddyfile run by a real Caddy, PROXY v2 headers made by hand, a fake app.

Only the certificate source differs from production: `caddy adapt` turns the
Caddyfile into JSON and the ACME issuer in it is replaced (Caddy's internal
CA, or a local Pebble), because no public CA is available to a test.
"""

from __future__ import annotations

import contextlib
import http.client
import http.server
import ipaddress
import json
import os
import shutil
import socket
import ssl
import struct
import subprocess  # noqa: S404
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CADDY_DIR = REPO_ROOT / "deploy" / "caddy"
CADDYFILE = CADDY_DIR / "Caddyfile"
DOMAIN = "voice.example"
PROXY_V2 = b"\r\n\r\n\x00\r\nQUIT\n"


def binary(name: str) -> str:
    """Path of a proxy binary. Without it the test is skipped, except in CI
    (PHENI_REQUIRE_PROXIES=1), where it fails: CI installs all of them."""
    path = shutil.which(name)
    if path is None:
        if os.environ.get("PHENI_REQUIRE_PROXIES") == "1":
            pytest.fail(f"{name} is not on PATH but PHENI_REQUIRE_PROXIES=1")
        pytest.skip(f"{name} is not on PATH")
    return path


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def proxy_v2(src: str, port: int = 51234, *, command: int = 1) -> bytes:
    """What HAProxy's send-proxy-v2 puts in front of the connection."""
    a = ipaddress.ip_address(src)
    dst = "192.0.2.1" if a.version == 4 else "2001:db8::1"
    body = a.packed + ipaddress.ip_address(dst).packed + struct.pack("!HH", port, 443)
    family = 0x11 if a.version == 4 else 0x21
    return PROXY_V2 + struct.pack("!BBH", 0x20 | command, family, len(body)) + body


class FakeApp:
    """Records X-Forwarded-For. `/partial` breaks off in the middle of a reply."""

    def __init__(self) -> None:
        self.forwarded: list[list[str]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.forwarded.append(self.headers.get_all("X-Forwarded-For") or [])
                self.send_response(200)
                self.send_header("Content-Length", "1000" if self.path == "/partial" else "3")
                self.end_headers()
                self.wfile.write(b"APP")
                if self.path == "/partial":
                    self.close_connection = True

            def log_message(self, *args: object) -> None:
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def caddy_env(data: Path, *, http_port: int, app_port: int, edge_port: int = 0) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PHENI_")}
    env |= {
        "PHENI_DATA_DIR": str(data),
        "PHENI_CADDY_ROOT": str(CADDY_DIR),
        "PHENI_APP_UPSTREAM": f"127.0.0.1:{app_port}",
        "PHENI_HTTP_PORT": str(http_port),
    }
    if edge_port:
        env["PHENI_EDGE_PORT"] = str(edge_port)
        env["PHENI_EDGE_SITE"] = f"https://{DOMAIN}:{edge_port}"
    return env


def adapt(env: dict[str, str]) -> dict[str, Any]:
    done = subprocess.run(  # noqa: S603
        [binary("caddy"), "adapt", "--config", str(CADDYFILE), "--adapter", "caddyfile"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def use_internal_ca(config: dict[str, Any]) -> dict[str, Any]:
    (policy,) = config["apps"]["tls"]["automation"]["policies"]
    policy["issuers"] = [{"module": "internal"}]
    config["apps"]["pki"] = {"certificate_authorities": {"local": {"install_trust": False}}}
    return config


class Caddy:
    """Both entries of the real Caddyfile, stderr unfiltered in a file."""

    def __init__(
        self,
        tmp: Path,
        app_port: int,
        change: Callable[[dict[str, Any]], dict[str, Any]] = use_internal_ca,
        **env: str,
    ) -> None:
        self.data = tmp / "data"
        self.data.mkdir(exist_ok=True)
        self.http_port, self.edge_port = free_port(), free_port()
        self.stderr = tmp / "caddy-stderr"
        full = caddy_env(
            self.data, http_port=self.http_port, app_port=app_port, edge_port=self.edge_port
        )
        full |= {"XDG_DATA_HOME": str(tmp / "tls"), "XDG_CONFIG_HOME": str(tmp / "cfg"), **env}
        config = tmp / "caddy.json"
        config.write_text(json.dumps(change(adapt(full))), encoding="utf-8")
        with self.stderr.open("wb") as err:
            self._proc = subprocess.Popen(  # noqa: S603
                [binary("caddy"), "run", "--config", str(config)],
                env=full,
                stdout=subprocess.DEVNULL,
                stderr=err,
            )

    def log(self) -> str:
        return self.stderr.read_text(encoding="utf-8")

    def plain(self, path: str = "/", headers: dict[str, str] | None = None) -> tuple[int, str]:
        """The Funnel entry, as tailscaled talks to it."""
        conn = http.client.HTTPConnection("127.0.0.1", self.http_port, timeout=5)
        return _exchange(conn, path, headers)

    def edge(
        self,
        header: bytes,
        path: str = "/",
        headers: dict[str, str] | None = None,
        *,
        source: str = "127.0.0.1",
    ) -> tuple[int, str]:
        return https_get(self.edge_port, path, headers, prefix=header, source=source)

    def wait(self) -> None:
        wait_until(lambda: self.plain()[0] and self.edge(proxy_v2("192.0.2.200"))[0], self.log)

    def stop(self) -> None:
        self._proc.terminate()
        try:
            self._proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._proc.kill()


def wait_until(ready: Callable[[], object], log: Callable[[], str], timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while True:
        with contextlib.suppress(OSError, http.client.HTTPException):
            if ready():
                return
        if time.monotonic() > deadline:
            pytest.fail(f"not ready in time:\n{log()}")
        time.sleep(0.2)


def tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.check_hostname = False  # a private test CA; the name is sent as SNI
    context.verify_mode = ssl.CERT_NONE
    return context


def https_get(
    port: int,
    path: str = "/",
    headers: dict[str, str] | None = None,
    *,
    prefix: bytes = b"",
    source: str = "127.0.0.1",
) -> tuple[int, str]:
    """GET over TLS; `prefix` goes out before the TLS handshake."""
    raw = socket.create_connection(("127.0.0.1", port), timeout=5, source_address=(source, 0))
    try:
        raw.sendall(prefix)
        sock = tls_context().wrap_socket(raw, server_hostname=DOMAIN)
    except OSError:
        raw.close()
        raise
    conn = http.client.HTTPConnection(DOMAIN, timeout=5)
    conn.sock = sock
    return _exchange(conn, path, headers)


def _exchange(
    conn: http.client.HTTPConnection, path: str, headers: dict[str, str] | None
) -> tuple[int, str]:
    try:
        conn.request("GET", path, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.read().decode("utf-8")
    finally:
        conn.close()


@contextlib.contextmanager
def running(tmp: Path, **kwargs: Any) -> Iterator[tuple[Caddy, FakeApp]]:
    app = FakeApp()
    caddy = Caddy(tmp, app.port, **kwargs)
    try:
        caddy.wait()
        app.forwarded.clear()
        yield caddy, app
    finally:
        caddy.stop()
        app.close()


def other_local_address() -> str | None:
    """An address of this machine that is not loopback (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
        except OSError:
            return None
        addr = s.getsockname()[0]
    return None if addr.startswith("127.") or addr == "0.0.0.0" else addr  # noqa: S104

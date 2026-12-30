"""deploy/edge/: the entry server's HAProxy config. Static checks always run;
the live ones (HAProxy -> Caddy -> fake app) need `haproxy` and `caddy`."""

from __future__ import annotations

import http.client
import os
import re
import socket
import subprocess  # noqa: S404
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

import pytest

from ._edge import (
    DOMAIN,
    REPO_ROOT,
    binary,
    free_port,
    https_get,
    other_local_address,
    running,
    wait_until,
)

EDGE_DIR = REPO_ROOT / "deploy" / "edge"
CONFIG = EDGE_DIR / "haproxy.cfg"
DROP_IN = EDGE_DIR / "haproxy.service.d" / "pheni.conf"


def _lines(path: Path = CONFIG) -> list[str]:
    lines = (line.split("#", 1)[0].strip() for line in path.read_text("utf-8").splitlines())
    return [" ".join(line.split()) for line in lines if line]


def _seconds(value: str) -> int:
    return int(value[:-1]) * {"s": 1, "m": 60, "h": 3600}[value[-1]]


# ---------------------------------------------------------------- static


def test_no_log_output_of_any_kind() -> None:
    lines = _lines()
    assert [line for line in lines if re.search(r"\blog", line)] == ["no log"]
    for word in (
        "stats",
        "option",
        "ring",
        "peers",
        "capture",
        "debug",
        "email-alert",
        "server-state",
    ):
        assert not [line for line in lines if re.match(rf"{word}\b", line)], word
    drop_in = _lines(DROP_IN)
    assert {"StandardOutput=null", "StandardError=null", 'Environment="EXTRAOPTS="'} <= set(drop_in)


def test_tcp_only_one_port_and_no_tls_material() -> None:
    lines = _lines()
    assert [line for line in lines if line.startswith("mode")] == ["mode tcp"]
    assert [line for line in lines if line.startswith("bind")] == ["bind :443"]
    assert not re.search(r"\b(ssl|crt|key|http-request|alpn)\b", "\n".join(lines))
    assert [line for line in lines if line.startswith("server ")] == [
        'server mac_mini "${PHENI_EDGE_UPSTREAM}" send-proxy-v2'
    ]


def test_timeouts_and_limits() -> None:
    lines = _lines()
    timeouts = dict(line.split()[1:] for line in lines if line.startswith("timeout"))
    # The local model may need more than a minute; Caddy ends idle ones at 5 min.
    assert _seconds(timeouts["client"]) > 300 and _seconds(timeouts["server"]) > 300
    assert _seconds(timeouts["connect"]) <= 10
    (maxconn,) = [int(line.split()[1]) for line in lines if line.startswith("maxconn")]
    assert maxconn * 40 < 200_000  # KB, on a machine with 1 GB
    (table,) = [line for line in lines if line.startswith("stick-table")]
    assert "type ipv6" in table and "expire" in table and "conn_cur" in table
    rejects = [line for line in lines if line.startswith("tcp-request connection reject if")]
    assert len(rejects) == 2


def test_nothing_of_the_real_deployment_is_in_the_repository() -> None:
    for path in EDGE_DIR.rglob("*"):
        if path.is_file():
            text = path.read_text("utf-8")
            assert not re.search(r"[a-z0-9-]+\.(?!ts\.net\b)[a-z0-9-]+\.ts\.net", text), path
            for ip in re.findall(r"\b\d+\.\d+\.\d+\.\d+\b", text):
                allowed = ("127.", "192.0.2.", "0.0.0.0", "35.235.240.")  # noqa: S104
                assert ip.startswith(allowed), (path, ip)


# ---------------------------------------------------------------- live


class HAProxy:
    def __init__(self, tmp: Path, upstream: int, limit: int | None = None) -> None:
        self.port = free_port()
        text = CONFIG.read_text("utf-8").replace("bind :443", f"bind 127.0.0.1:{self.port}")
        # Dropping privileges needs root.
        text = re.sub(r"^\t(user|group|chroot) .*\n", "", text, flags=re.M)
        if limit is not None:
            text = text.replace("sc0_conn_cur gt 300", f"sc0_conn_cur gt {limit}")
        config = tmp / "haproxy.cfg"
        config.write_text(text, "utf-8")
        self.output = tmp / "haproxy-output"
        with self.output.open("wb") as out:
            self.proc = subprocess.Popen(  # noqa: S603
                [binary("haproxy"), "-db", "-f", str(config)],
                env={**os.environ, "PHENI_EDGE_UPSTREAM": f"127.0.0.1:{upstream}"},
                stdout=out,
                stderr=out,
            )
        wait_until(lambda: socket.create_connection(("127.0.0.1", self.port)).close() or True, str)

    def stop(self) -> str:
        self.proc.terminate()
        self.proc.wait(timeout=10)
        return self.output.read_text("utf-8")


@contextmanager
def haproxy(tmp: Path, upstream: int, limit: int | None = None) -> Iterator[HAProxy]:
    proxy = HAProxy(tmp, upstream, limit)
    try:
        yield proxy
    finally:
        output = proxy.stop()
    assert output == "", "HAProxy printed something"


def test_config_is_valid(tmp_path: Path) -> None:
    """The file as it is, where the haproxy user exists (Debian, CI)."""
    text = CONFIG.read_text("utf-8")
    if not Path("/var/lib/haproxy").is_dir():
        text = re.sub(r"^\t(user|group|chroot) .*\n", "", text, flags=re.M)
    config = tmp_path / "haproxy.cfg"
    config.write_text(text, "utf-8")
    done = subprocess.run(  # noqa: S603
        [binary("haproxy"), "-c", "-f", str(config)],
        env={**os.environ, "PHENI_EDGE_UPSTREAM": "192.0.2.10:8444"},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert "WARNING" not in done.stderr


def test_browser_to_app_through_both_proxies(tmp_path: Path) -> None:
    """HAProxy -> Caddy -> app: TLS passes through, the client's address arrives."""
    source = other_local_address()
    with running(tmp_path) as (caddy, app), haproxy(tmp_path, caddy.edge_port) as proxy:
        spoof = {"X-Forwarded-For": "198.51.100.23"}
        assert https_get(proxy.port, headers=spoof) == (200, "APP")
        assert app.forwarded[-1] == ["127.0.0.1"]
        if source is not None:
            assert https_get(proxy.port, headers=spoof, source=source) == (200, "APP")
            assert app.forwarded[-1] == [source]
        with pytest.raises((OSError, http.client.HTTPException)):
            https_get(proxy.port, "/partial")
        # Caddy goes away: the connection just closes.
        caddy.stop()
        with pytest.raises((OSError, http.client.HTTPException)):
            https_get(proxy.port)


def test_only_tls_is_passed_on(tmp_path: Path) -> None:
    with socket.create_server(("127.0.0.1", 0)) as upstream:
        upstream.settimeout(1)
        with haproxy(tmp_path, upstream.getsockname()[1]) as proxy:
            with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as s:
                s.sendall(f"GET / HTTP/1.1\r\nHost: {DOMAIN}\r\n\r\n".encode())
                with suppress(ConnectionResetError):
                    assert s.recv(1) == b""
            with pytest.raises(TimeoutError):
                upstream.accept()


def test_connections_per_address_are_limited(tmp_path: Path) -> None:
    """At most `limit` stay open. Which ones is up to HAProxy: its threads
    accept in any order."""

    def still_open(s: socket.socket) -> bool:
        s.settimeout(0.5)
        try:
            return s.recv(1) != b""
        except TimeoutError:
            return True
        except ConnectionResetError:
            return False

    with haproxy(tmp_path, free_port(), limit=3) as proxy:
        time.sleep(0.5)  # the readiness check's connection no longer counts
        held: list[socket.socket] = []
        try:
            for _ in range(8):
                with suppress(ConnectionResetError):  # refused at once
                    held.append(socket.create_connection(("127.0.0.1", proxy.port), timeout=5))
            assert sum(still_open(s) for s in held) == 3
        finally:
            for s in held:
                s.close()

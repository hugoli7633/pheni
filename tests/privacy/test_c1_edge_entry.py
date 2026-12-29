"""Constraints 1 and 3 on the way in: the member's address, from the public
entries through the real Caddy to the real app (PROTECTED).

There are up to two entries, both configured in deploy/caddy/Caddyfile:

* Tailscale Funnel -> Caddy over plain HTTP; tailscaled puts the member's
  address into ``X-Forwarded-For``.
* the self-hosted entry (deploy/edge/): HAProxy -> tailnet -> Caddy, which ends
  TLS; the address comes in a PROXY protocol v2 header.

What must hold for each entry that exists:

* the app counts every member by their own address: never one bucket shared by
  everybody, and no address a browser can choose;
* the address is only used in memory for the hashed limit: it is in no file and
  in no output, neither the app's nor Caddy's;
* the entry server's HAProxy config produces no log at all.

Whether the self-hosted entry exists is decided by the Caddyfile (does it use
``proxy_protocol``?), and test_both_halves_of_the_entry_exist_together makes sure
that this answer cannot go wrong unnoticed.

Without a ``caddy`` binary the live tests cannot run. If the self-hosted entry
exists, that is a failure: its privacy depends on what Caddy does. Before that
(main without the entry, where CI installs no Caddy) they only warn.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import time
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from app.guard.access_code import main as access_cli

from ._util import REPO_ROOT

CADDYFILE = REPO_ROOT / "deploy" / "caddy" / "Caddyfile"
RUN_CADDY = REPO_ROOT / "deploy" / "macos" / "run-caddy.sh"
EDGE_DIR = REPO_ROOT / "deploy" / "edge"
HAPROXY_CFG = EDGE_DIR / "haproxy.cfg"

CODE = "pvip-7k3m-q9xd"
DOMAIN = "voice.example"
# Documentation ranges (RFC 5737 / 3849); each is a distinct member.
MEMBER_A = "203.0.113.77"
MEMBER_B = "198.51.100.23"
MEMBER_C = "192.0.2.146"
MEMBER_V6 = "2001:db8:4a1:7c2::9"
SPOOFED = "203.0.113.201"
ALL_IPS = (MEMBER_A, MEMBER_B, MEMBER_C, MEMBER_V6, SPOOFED)


def config_lines(path: Path) -> list[str]:
    """Lines without comments, whitespace collapsed."""
    lines = (re.sub(r"(^|\s)#.*$", "", x) for x in path.read_text("utf-8").splitlines())
    return [" ".join(x.split()) for x in lines if x.strip()]


def has_edge_entry() -> bool:
    return any(line.startswith("proxy_protocol") for line in config_lines(CADDYFILE))


# ---------------------------------------------------------------- the configuration


def test_both_halves_of_the_entry_exist_together():
    """The Caddy half is what has_edge_entry() looks at; the HAProxy half sends
    the header. One without the other is a broken entry, or a way to switch
    the checks below off."""
    assert has_edge_entry() == HAPROXY_CFG.is_file(), (
        "deploy/caddy/Caddyfile and deploy/edge/haproxy.cfg disagree about the self-hosted entry"
    )


def haproxy_violations(lines: list[str]) -> list[str]:
    bad = [x for x in lines if re.match(r"(log|log-format|log-tag|capture|ring|stats)\b", x)]
    bad += [x for x in lines if re.match(r"option (tcplog|httplog|log-)", x)]
    bad += [x for x in lines if re.match(r"mode (?!tcp$)", x)]
    bad += [x for x in lines if re.search(r"\b(ssl|crt)\b", x)]  # it must never decrypt
    if "no log" not in lines:
        bad.append("`no log` is missing from the defaults")
    servers = [x for x in lines if x.startswith("server ")]
    if not servers or not all("send-proxy-v2" in x.split() for x in servers):
        bad.append("every server needs send-proxy-v2, or all members share one address")
    return bad


def test_entry_server_writes_no_log():
    if not has_edge_entry():
        return  # no such server; test_both_halves... keeps this honest
    configs = sorted(p for p in EDGE_DIR.rglob("*.cfg"))
    assert HAPROXY_CFG in configs
    for path in configs:
        assert haproxy_violations(config_lines(path)) == [], path.name
    units = [x for p in sorted(EDGE_DIR.rglob("*.conf")) for x in config_lines(p)]
    assert "StandardOutput=null" in units and "StandardError=null" in units


@pytest.mark.parametrize(
    "extra",
    [
        "log /dev/log local0",
        "log stdout format raw local0",
        "option tcplog",
        "stats socket /run/haproxy/admin.sock",
        "mode http",
        "bind :443 ssl crt /x.pem",
        "server other 192.0.2.1:8444",
    ],
)
def test_haproxy_checker_catches(extra: str):
    good = ["mode tcp", "no log", 'server mac "${UP}" send-proxy-v2']
    assert haproxy_violations(good) == []
    assert haproxy_violations([*good, extra])
    assert haproxy_violations([x for x in good if x != "no log"])


# ---------------------------------------------------------------- the real Caddy + app


def caddy_binary() -> str | None:
    """Path of caddy, or None (with a warning) where it may be missing."""
    path = shutil.which("caddy")
    if path is None:
        assert not has_edge_entry(), (
            "the self-hosted entry can only be checked with a caddy binary on PATH; install Caddy"
        )
        warnings.warn("NOT CHECKED: no caddy binary, live entry tests did nothing", stacklevel=2)
    return path


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def proxy_v2(src: str) -> bytes:
    """What HAProxy's send-proxy-v2 sends in front of the connection."""
    a = ipaddress.ip_address(src)
    dst = ipaddress.ip_address("192.0.2.1" if a.version == 4 else "2001:db8::1")
    body = a.packed + dst.packed + struct.pack("!HH", 51234, 443)
    family = 0x11 if a.version == 4 else 0x21
    return b"\r\n\r\n\x00\r\nQUIT\n" + struct.pack("!BBH", 0x21, family, len(body)) + body


# Started by run-caddy.sh in place of `caddy`: same Caddyfile and environment,
# but free ports, and Caddy's internal CA because no public one is reachable.
SHIM = """#!{python}
import json, os, subprocess, sys
env = dict(os.environ)
site = env.get("PHENI_EDGE_SITE")
if site:
    env["PHENI_EDGE_PORT"] = "{port}"
    env["PHENI_EDGE_SITE"] = site.rsplit(":", 1)[0] + ":{port}"
out = subprocess.run([{caddy!r}, "adapt", *sys.argv[2:]], env=env, check=True, capture_output=True)
config = json.loads(out.stdout)
if site:
    for policy in config["apps"]["tls"]["automation"]["policies"]:
        policy["issuers"] = [{{"module": "internal"}}]
    config["apps"]["pki"] = {{"certificate_authorities": {{"local": {{"install_trust": False}}}}}}
with open({config!r}, "w") as f:
    json.dump(config, f)
os.execve({caddy!r}, [{caddy!r}, "run", "--config", {config!r}], env)
"""


class Stack:
    """run-caddy.sh -> Caddy -> `python -m app`, each a real process. Every file
    they write (data, certificates, temp files, output) is below ``root``."""

    def __init__(self, root: Path, caddy: str, *, upstream: int | None = None) -> None:
        self.root = root
        self.funnel_port, self.edge_port, app_port = free_port(), free_port(), free_port()
        self.caddy_log, self.app_log = root / "caddy.log", root / "app.log"
        self._procs: list[subprocess.Popen[bytes]] = []
        data, tls, tmp = root / "data", root / "tls", root / "tmp"
        for d in (data, tls, tmp):
            d.mkdir(mode=0o700)
        env = {"PATH": os.environ["PATH"], "HOME": str(root), "TMPDIR": str(tmp)}
        env |= {"XDG_CONFIG_HOME": str(root / "xdg"), "PYTHONDONTWRITEBYTECODE": "1"}

        if upstream is None:
            stdin, sys.stdin = sys.stdin, io.StringIO(CODE + "\n")
            try:
                assert access_cli(["--data-dir", str(data), "set"]) == 0
            finally:
                sys.stdin = stdin
            self._start(
                [sys.executable, "-m", "app"],
                self.app_log,
                {
                    **env,
                    "PHENI_DATA_DIR": str(data),
                    "PHENI_PORT": str(app_port),
                    "PHENI_LLM_BASE_URL": f"http://127.0.0.1:{free_port()}/v1",
                    "PHENI_LIMIT_RATE_SESSIONS_PER_IP_HASH_PER_DAY": "1",
                },
            )
        # run-caddy.sh wants a registered ACME account; no CA is contacted here.
        account = tls / "caddy/acme/acme-v02.api.letsencrypt.org-directory/users/default"
        account.mkdir(parents=True)
        (account / "default.json").write_text("{}")
        shim = root / "caddy-shim"
        shim.write_text(
            SHIM.format(
                python=sys.executable,
                port=self.edge_port,
                caddy=caddy,
                config=str(root / "caddy.json"),
            )
        )
        shim.chmod(0o700)
        env_file = root / "pheni.env"
        env_file.write_text(
            f"PHENI_DATA_DIR={data}\n"
            f"PHENI_CADDY_ROOT={CADDYFILE.parent}\n"
            f"PHENI_HTTP_PORT={self.funnel_port}\n"
            f"PHENI_APP_UPSTREAM=127.0.0.1:{upstream or app_port}\n"
            f"PHENI_EDGE_DOMAIN={DOMAIN}\n"
            f"PHENI_EDGE_TLS_DIR={tls}\n"
        )
        env_file.chmod(0o600)
        self._start(
            [str(RUN_CADDY)],
            self.caddy_log,
            {**env, "PHENI_ENV_FILE": str(env_file), "PHENI_CADDY": str(shim)},
        )

    def _start(self, argv: list[str], log: Path, env: dict[str, str]) -> None:
        with log.open("wb") as out:
            self._procs.append(
                subprocess.Popen(  # noqa: S603
                    argv, cwd=REPO_ROOT, env=env, stdout=out, stderr=out
                )
            )

    def stop(self) -> None:
        for proc in reversed(self._procs):
            proc.terminate()
        for proc in self._procs:
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()

    def output(self) -> str:
        return "\n".join(p.read_text("utf-8") for p in (self.caddy_log, self.app_log) if p.exists())

    def wait(self, ready: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 40
        while True:
            with contextlib.suppress(OSError, http.client.HTTPException):
                if ready():
                    return
            assert time.monotonic() < deadline, f"not ready in time:\n{self.output()}"
            time.sleep(0.2)

    # Connections, as the two forwarders make them.

    def funnel(self, member: str, spoof: str | None = None) -> http.client.HTTPConnection:
        """tailscaled drops what the browser sent, so there is nothing to spoof."""
        conn = http.client.HTTPConnection("127.0.0.1", self.funnel_port, timeout=10)
        conn.pheni_headers = {"X-Forwarded-For": member}  # type: ignore[attr-defined]
        return conn

    def edge(self, member: str, spoof: str | None = None) -> http.client.HTTPConnection:
        raw = socket.create_connection(("127.0.0.1", self.edge_port), timeout=10)
        context = ssl.create_default_context()
        context.check_hostname = False  # a private CA made for this run
        context.verify_mode = ssl.CERT_NONE
        try:
            raw.sendall(proxy_v2(member))
            sock = context.wrap_socket(raw, server_hostname=DOMAIN)
        except OSError:
            raw.close()
            raise
        conn = http.client.HTTPConnection(DOMAIN, timeout=10)
        conn.sock = sock
        conn.pheni_headers = {"X-Forwarded-For": spoof} if spoof else {}  # type: ignore[attr-defined]
        return conn


Connect = Callable[..., http.client.HTTPConnection]


def entries(stack: Stack) -> list[Connect]:
    return [stack.funnel, stack.edge] if has_edge_entry() else [stack.funnel]


def get(conn: http.client.HTTPConnection, path: str = "/") -> int:
    try:
        conn.request("GET", path, headers=conn.pheni_headers)  # type: ignore[attr-defined]
        response = conn.getresponse()
        response.read()
        return response.status
    finally:
        conn.close()


def start_conversation(conn: http.client.HTTPConnection, seen: list[str]) -> str:
    """A fresh browser: access code, then a new opinion. Returns the view."""
    cookies: dict[str, str] = {}
    page = ""

    def step(method: str, path: str, form: str = "") -> None:
        nonlocal page
        headers = dict(conn.pheni_headers)  # type: ignore[attr-defined]
        if cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        if form:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            token = re.search(r'name="csrf" value="([^"]+)"', page)
            assert token, "no form on the page"
            form += f"&csrf={token.group(1)}"
        conn.request(method, path, body=form or None, headers=headers)
        r = conn.getresponse()
        for value in r.headers.get_all("Set-Cookie") or []:
            name, _, rest = value.partition("=")
            cookies[name] = rest.split(";", 1)[0]
        page = r.read().decode("utf-8")
        seen.append(f"{r.headers}\n{page}")

    try:
        step("GET", "/")
        step("POST", "/access", f"code={CODE}")
        step("POST", "/start", "entry=opinion&lang=ja")
    finally:
        conn.close()
    view = re.search(r'data-view="([a-z_]+)"', page)
    assert view, page[:300]
    return view.group(1)


@contextlib.contextmanager
def running(root: Path, upstream: int | None = None) -> Iterator[Stack | None]:
    caddy = caddy_binary()
    if caddy is None:
        yield None
        return
    stack = Stack(root, caddy, upstream=upstream)
    try:
        yield stack
    finally:
        stack.stop()


def spellings(ip: str) -> list[str]:
    a = ipaddress.ip_address(ip)
    out = {ip, a.compressed, a.exploded, a.packed.hex(), str(int(a))}
    if a.version == 6:
        out |= {":".join(ip.split(":")[:4]), ":".join(a.exploded.split(":")[:4])}
    return sorted(out)


def assert_nowhere(root: Path, seen: list[str]) -> None:
    needles = [n for ip in ALL_IPS for n in spellings(ip)]
    files = [p for p in root.rglob("*") if p.is_file()]
    assert files
    for path in files:
        data = path.read_bytes()
        for n in needles:
            assert n.encode() not in data, f"{n} in {path.relative_to(root)}"
    for text in seen:
        for n in needles:
            assert n not in text, f"{n} in a response"


def test_each_member_has_their_own_limit_and_no_address_is_kept(tmp_path):
    """Limit: one conversation per address and day."""
    seen: list[str] = []
    with running(tmp_path) as stack:
        if stack is None:
            return
        for entry in entries(stack):
            stack.wait(lambda entry=entry: get(entry(MEMBER_C), "/healthz") == 200)

        # Funnel: two members, two buckets.
        assert start_conversation(stack.funnel(MEMBER_A), seen) == "describe"
        assert start_conversation(stack.funnel(MEMBER_A), seen) == "daily_limit"
        assert start_conversation(stack.funnel(MEMBER_B), seen) == "describe"
        if has_edge_entry():
            # The same member is the same bucket on the other entry ...
            assert start_conversation(stack.edge(MEMBER_A), seen) == "daily_limit"
            # ... whatever the browser claims ...
            for claim in (SPOOFED, f"{SPOOFED}, 127.0.0.1", "127.0.0.1"):
                assert start_conversation(stack.edge(MEMBER_A, claim), seen) == "daily_limit"
            # ... and nobody else is affected.
            assert start_conversation(stack.edge(MEMBER_V6), seen) == "describe"
            assert start_conversation(stack.edge(MEMBER_V6), seen) == "daily_limit"
            assert start_conversation(stack.edge(MEMBER_C), seen) == "describe"
    log = stack.app_log.read_text("utf-8")
    assert "event=guard.rejected.ip_rate" in log  # control: this really is the app's output
    assert "guard.ip_unknown" not in log, "a member's address did not reach the app"
    assert_nowhere(tmp_path, seen)


def test_edge_refuses_connections_without_an_address(tmp_path):
    """Without the PROXY header every member would look like 127.0.0.1."""
    with running(tmp_path) as stack:
        if stack is None or not has_edge_entry():
            return
        stack.wait(lambda: get(stack.edge(MEMBER_C), "/healthz") == 200)
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection(("127.0.0.1", stack.edge_port), timeout=10)
        with raw, pytest.raises(OSError):
            context.wrap_socket(raw, server_hostname=DOMAIN)


def test_caddys_own_messages_name_no_member(tmp_path):
    """Caddy reports some failures with the whole request, X-Forwarded-For
    included: here a reply that breaks off, a failed TLS handshake and a broken
    PROXY header. The filter for this came with the self-hosted entry; it has
    to cover both entries."""
    if not has_edge_entry():
        return
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(0.1)
        with running(tmp_path, upstream=server.getsockname()[1]) as stack:
            assert stack is not None

            def broken_reply(connect: Connect, member: str) -> None:
                conn = connect(member, SPOOFED)
                try:
                    conn.request("GET", "/", headers=conn.pheni_headers)  # type: ignore[attr-defined]
                    server.settimeout(10)
                    upstream, _ = server.accept()
                    with upstream:
                        request = upstream.recv(65536)
                        upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 999\r\n\r\nabc")
                    assert member.encode() in request  # control: Caddy knew the address
                    with pytest.raises((OSError, http.client.HTTPException)):
                        conn.getresponse().read()
                finally:
                    conn.close()

            for port in (stack.funnel_port, stack.edge_port):
                stack.wait(
                    lambda port=port: (
                        socket.create_connection(("127.0.0.1", port), timeout=1).close() is None
                    )
                )
            stack.wait(lambda: stack.edge(MEMBER_C).close() is None)  # certificate is there
            broken_reply(stack.funnel, MEMBER_A)
            broken_reply(stack.edge, MEMBER_B)
            broken_reply(stack.edge, MEMBER_V6)
            for junk in (
                proxy_v2(MEMBER_C) + b"\x16\x03\x01\x00\x05hello",
                proxy_v2(MEMBER_C)[:20],
            ):
                with socket.create_connection(("127.0.0.1", stack.edge_port), timeout=10) as s:
                    s.sendall(junk)
            stack.wait(lambda: stack.output().count("aborting with incomplete response") >= 3)
        assert_nowhere(tmp_path, [])
        assert json.loads(stack.caddy_log.read_text("utf-8").splitlines()[0])  # still readable

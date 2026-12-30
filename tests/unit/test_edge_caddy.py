"""The self-hosted entry in deploy/caddy/Caddyfile, against a real Caddy: what
it takes from the PROXY header, what it refuses, what it shares with the Funnel
entry, and what Caddy's own messages say about it."""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import socket
import subprocess  # noqa: S404
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.guard.ip_rate import ClientAddressResolver

from ._edge import (
    CADDY_DIR,
    CADDYFILE,
    DOMAIN,
    PROXY_V2,
    REPO_ROOT,
    Caddy,
    FakeApp,
    adapt,
    binary,
    caddy_env,
    free_port,
    other_local_address,
    proxy_v2,
    running,
    wait_until,
)

V4 = "203.0.113.77"
V6 = "2001:db8:4a1:7c2::9"
SPOOF = "198.51.100.23"
FILTER = CADDY_DIR / "stderr-filter.awk"
RUN_CADDY = REPO_ROOT / "deploy" / "macos" / "run-caddy.sh"
REFUSED = (OSError, http.client.HTTPException)


@pytest.fixture(scope="module")
def entry(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Caddy, FakeApp]]:
    with running(tmp_path_factory.mktemp("edge")) as both:
        yield both


# ---------------------------------------------------------------- the config


def test_without_a_domain_only_the_funnel_entry_exists(tmp_path: Path) -> None:
    config = adapt(caddy_env(tmp_path, http_port=8088, app_port=8000))
    servers = config["apps"]["http"]["servers"]
    assert [s["listen"] for s in servers.values()] == [["127.0.0.1:8088"]]
    assert "listener_wrappers" not in servers["srv0"]
    assert set(config["apps"]) == {"http"}  # no tls app: no certificate, no CA
    assert "acme" not in json.dumps(config) and "8444" not in json.dumps(config)


def test_with_a_domain(tmp_path: Path) -> None:
    env = caddy_env(tmp_path, http_port=8088, app_port=8000, edge_port=8444)
    env["PHENI_HTTP_BIND"] = "0.0.0.0"  # noqa: S104 - must not widen the entry
    config = adapt(env)
    assert config["admin"] == {"disabled": True}
    funnel, edge = config["apps"]["http"]["servers"].values()
    assert edge["listen"] == ["127.0.0.1:8444"]
    assert edge["protocols"] == ["h1", "h2"]
    # In front of TLS, and only here.
    assert [w["wrapper"] for w in edge["listener_wrappers"]] == ["proxy_protocol", "tls"]
    assert edge["listener_wrappers"][0]["fallback_policy"] == "REQUIRE"
    assert "listener_wrappers" not in funnel and "tls_connection_policies" not in funnel
    denied = [ipaddress.ip_network(n) for n in edge["listener_wrappers"][0]["deny"]]
    v4 = [n for n in denied if n.version == 4]
    loopback = ipaddress.ip_network("127.0.0.0/8")
    assert not any(n.overlaps(loopback) for n in v4)
    assert sum(n.num_addresses for n in v4) + loopback.num_addresses == 2**32
    assert ipaddress.ip_network("::/0") in denied
    # One definition of what happens to a request, used by both.
    assert funnel["named_routes"] == edge["named_routes"]
    assert funnel["automatic_https"] == edge["automatic_https"] == {"disable_redirects": True}

    (policy,) = config["apps"]["tls"]["automation"]["policies"]
    assert policy["subjects"] == [DOMAIN]
    assert policy["issuers"] == [
        {
            "module": "acme",
            "ca": "https://acme-v02.api.letsencrypt.org/directory",
            "challenges": {
                "bind_host": "127.0.0.1",
                "http": {"disabled": True},
                "tls-alpn": {"alternate_port": 8444},
            },
        }
    ]


def test_shared_parts_are_written_once() -> None:
    text = "\n".join(
        line.split("#", 1)[0] for line in CADDYFILE.read_text(encoding="utf-8").splitlines()
    )
    assert len(re.findall(r"^\s*reverse_proxy\b", text, re.M)) == 1
    assert len(re.findall(r"^\s*rewrite \* /maintenance\.html$", text, re.M)) == 1
    assert len(re.findall(r"^\s*invoke pheni$", text, re.M)) == 2


# ---------------------------------------------------------------- the client address


@pytest.mark.parametrize("client", [V4, V6])
@pytest.mark.parametrize(
    "spoof", [None, SPOOF, f"{SPOOF}, 127.0.0.1", "127.0.0.1"], ids=["none", "ip", "chain", "local"]
)
def test_app_gets_the_address_from_the_proxy_header(entry, client: str, spoof: str | None) -> None:
    caddy, app = entry
    headers = {"X-Forwarded-For": spoof} if spoof else {}
    assert caddy.edge(proxy_v2(client), headers=headers) == (200, "APP")
    assert app.forwarded[-1] == [client]
    # ... and that is the address the daily limit counts.
    resolver = ClientAddressResolver()
    assert resolver.client_key("127.0.0.1", app.forwarded[-1]) == resolver.client_key(client, [])


@pytest.mark.parametrize(
    "header",
    [
        b"",
        PROXY_V2[:-1] + b"X" + proxy_v2(V4)[12:],
        proxy_v2(V4)[:13] + b"\xff" + proxy_v2(V4)[14:],
        PROXY_V2 + b"\x31" + proxy_v2(V4)[13:],
    ],
    ids=["none", "bad-signature", "bad-family", "bad-version"],
)
def test_connection_without_a_valid_proxy_header_is_refused(entry, header: bytes) -> None:
    caddy, app = entry
    seen = len(app.forwarded)
    with pytest.raises(REFUSED):
        caddy.edge(header)
    assert len(app.forwarded) == seen


def test_silent_connection_is_closed(entry) -> None:
    caddy, _ = entry
    with socket.create_connection(("127.0.0.1", caddy.edge_port), timeout=10) as s:
        start = time.monotonic()
        assert s.recv(1) == b""  # `timeout 5s`
        assert time.monotonic() - start < 9


def test_proxy_header_from_another_address_is_refused(entry) -> None:
    source = other_local_address()
    if source is None:
        pytest.skip("this machine has no address besides loopback")
    caddy, app = entry
    seen = len(app.forwarded)
    with pytest.raises(REFUSED):
        caddy.edge(proxy_v2(V4), source=source)
    assert len(app.forwarded) == seen


@pytest.mark.parametrize(
    "header", [proxy_v2(V4, command=0), proxy_v2("127.0.0.1")], ids=["LOCAL", "loopback"]
)
def test_no_usable_address_gives_no_key(entry, header: bytes) -> None:
    """Such a request is not counted at all, never in one bucket for everyone,
    and the browser still cannot choose an address."""
    caddy, app = entry
    assert caddy.edge(header, headers={"X-Forwarded-For": SPOOF})[0] == 200
    assert app.forwarded[-1] == ["127.0.0.1"]
    assert ClientAddressResolver().client_key("127.0.0.1", app.forwarded[-1]) is None


def test_funnel_entry_is_unchanged(entry) -> None:
    caddy, app = entry
    assert caddy.plain(headers={"X-Forwarded-For": V4}) == (200, "APP")
    assert app.forwarded[-1] == [f"{V4}, 127.0.0.1"]
    # It does not read PROXY headers: this is not HTTP.
    with socket.create_connection(("127.0.0.1", caddy.http_port), timeout=5) as s:
        s.sendall(proxy_v2(SPOOF) + b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        assert b" 400 " in s.recv(4096).split(b"\r\n", 1)[0]


# ---------------------------------------------------------------- maintenance


def test_maintenance_page_on_both_entries(tmp_path: Path) -> None:
    default = "维护中，请稍后再试。"
    with running(tmp_path) as (caddy, app):
        flag = caddy.data / "maintenance.flag"
        flag.touch()
        for status, body in (caddy.plain("/x"), caddy.edge(proxy_v2(V4), "/x")):
            assert status == 503 and default in body
        assert app.forwarded == []
        flag.unlink()
        assert caddy.plain()[0] == caddy.edge(proxy_v2(V4))[0] == 200
        app.close()  # the app is down
        for status, body in (caddy.plain(), caddy.edge(proxy_v2(V4))):
            assert status == 503 and default in body


# ---------------------------------------------------------------- Caddy's own messages


def _filtered(text: str) -> str:
    return subprocess.run(  # noqa: S603
        ["awk", "-f", str(FILTER)],  # noqa: S607
        input=text,
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
    ).stdout


def _provoke_messages(caddy: Caddy) -> None:
    """Everything that could make Caddy mention a client."""
    for header in (proxy_v2(V4), proxy_v2(V6)):
        with pytest.raises(REFUSED):
            caddy.edge(header, "/partial")
        with socket.create_connection(("127.0.0.1", caddy.edge_port), timeout=5) as s:
            s.sendall(header + b"\x16\x03\x01\x00\x05hello")  # TLS handshake fails
            s.recv(100)
        with socket.create_connection(("127.0.0.1", caddy.edge_port), timeout=5) as s:
            s.sendall(header[:20])  # half a PROXY header
    with pytest.raises(REFUSED):
        caddy.edge(b"")
    with pytest.raises(REFUSED):
        caddy.plain("/partial", {"X-Forwarded-For": SPOOF})


def test_messages_name_clients_and_the_filter_removes_them(tmp_path: Path) -> None:
    # The page directory is missing, so the maintenance page itself fails too.
    with running(tmp_path, PHENI_CADDY_ROOT=str(tmp_path / "missing")) as (caddy, app):
        _provoke_messages(caddy)
        app.close()
        for entry in (
            lambda: caddy.edge(proxy_v2(V4), "/secret-path", {"User-Agent": "marker-agent"}),
            lambda: caddy.plain("/secret-path", {"X-Forwarded-For": SPOOF}),
        ):
            assert entry()[0] in {502, 503}
        raw = caddy.log()
    # Control: without the filter these addresses would be in caddy.log.
    for value in (V4, V6, SPOOF, "secret-path", "marker-agent"):
        assert value in raw
    out = _filtered(raw)
    for value in (V4, V6, SPOOF, "secret-path", "marker-agent", "127.0.0.1", "remote_ip"):
        assert value not in out
    # It is still of use: what happened, and where.
    assert "aborting with incomplete response" in out
    assert "error handling handler error" in out
    assert len(out.splitlines()) == len(raw.splitlines())


def test_filter_on_single_lines() -> None:
    def one(line: str) -> str:
        return _filtered(line + "\n").rstrip("\n")

    acme = json.loads(
        one(
            '{"level":"error","ts":1.5,"logger":"tls.obtain","msg":"will retry",'
            '"error":"203.0.113.77: Timeout; CAA record forbids issuance","remote":"198.51.100.23"}'
        )
    )
    assert acme["error"] == "<ip>: Timeout; CAA record forbids issuance"
    assert acme["level"] == "error" and acme["logger"] == "tls.obtain"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:00\+09:00", acme.pop("hour"))
    assert set(acme) == {"level", "logger", "msg", "error"}
    for text in (
        '{"level":"error","ts":1,"logger":"http.stdlib","msg":"http: panic serving ADDR: x"}',
        '{"level":"error","ts":1,"logger":"http.log.error","msg":"x","error":"from ADDR"}',
        '{"level":"error","ts":1,"logger":"x\\"y","msg":"ADDR"}',
        '{"remote_ip":"ADDR","level":"error"}',
        "plain text with ADDR in it",
    ):
        for addr in ("203.0.113.77", "203.0.113.77:5", "2001:db8::9", "[2001:DB8:1:2:3:4:5:6]:443"):
            out = one(text.replace("ADDR", addr))
            assert "203.0" not in out and "db8" not in out.lower(), out


# ---------------------------------------------------------------- run-caddy.sh


SHIM = """#!{python}
# Stands in for `caddy`: the arguments run-caddy.sh passes, the environment it
# sets, other ports and the internal CA; then the real Caddy.
import json, os, subprocess, sys
env = dict(os.environ)
site = env.get("PHENI_EDGE_SITE")
with open({record!r}, "w") as f:
    json.dump({{"argv": sys.argv[1:], **{{k: v for k, v in env.items()
        if k.startswith("PHENI_EDGE_") or k == "XDG_DATA_HOME"}}}}, f)
if site:
    env["PHENI_EDGE_PORT"] = "{port}"
    env["PHENI_EDGE_SITE"] = site.replace(":8444", ":{port}")
out = subprocess.run([{caddy!r}, "adapt", *sys.argv[2:]], env=env, check=True, capture_output=True)
config = json.loads(out.stdout)
if site:
    config["apps"]["tls"]["automation"]["policies"][0]["issuers"] = [{{"module": "internal"}}]
    config["apps"]["pki"] = {{"certificate_authorities": {{"local": {{"install_trust": False}}}}}}
with open({config!r}, "w") as f:
    json.dump(config, f)
os.execve({caddy!r}, [{caddy!r}, "run", "--config", {config!r}], env)
"""


class Wrapper:
    def __init__(self, tmp: Path, app_port: int, env_lines: str, account: bool = True) -> None:
        self.http_port, self.edge_port = free_port(), free_port()
        self.record = tmp / "record.json"
        self.tls_dir = tmp / "pheni-tls"
        data = tmp / "data"
        data.mkdir()
        if account:
            folder = self.tls_dir / "caddy/acme"
            folder /= "acme-v02.api.letsencrypt.org-directory/users/default"
            folder.mkdir(parents=True)
            (folder / "default.json").write_text("{}")
            self.tls_dir.chmod(0o700)
        shim = tmp / "caddy-shim"
        shim.write_text(
            SHIM.format(
                python=sys.executable,
                record=str(self.record),
                port=self.edge_port,
                caddy=binary("caddy"),
                config=str(tmp / "config.json"),
            )
        )
        shim.chmod(0o700)
        env_file = tmp / "pheni.env"
        env_file.write_text(
            f"PHENI_DATA_DIR={data}\nPHENI_CADDY_ROOT={CADDY_DIR}\n"
            f"PHENI_APP_UPSTREAM=127.0.0.1:{app_port}\nPHENI_HTTP_PORT={self.http_port}\n"
            f"PHENI_EDGE_TLS_DIR={self.tls_dir}\n{env_lines}"
        )
        env_file.chmod(0o600)
        self.stderr = tmp / "caddy.log"
        with self.stderr.open("wb") as err:
            self.proc = subprocess.Popen(  # noqa: S603
                [str(RUN_CADDY)],
                env={
                    "PATH": os.environ["PATH"],
                    "HOME": str(tmp),
                    "PHENI_ENV_FILE": str(env_file),
                    "PHENI_CADDY": str(shim),
                },
                stdout=subprocess.DEVNULL,
                stderr=err,
            )

    def log(self) -> str:
        return self.stderr.read_text(encoding="utf-8")

    plain = Caddy.plain
    edge = Caddy.edge

    def stop(self) -> None:
        self.proc.terminate()
        self.proc.wait(timeout=15)


def test_run_caddy_with_the_entry_and_filtered_messages(tmp_path: Path) -> None:
    app = FakeApp()
    w = Wrapper(tmp_path, app.port, f"PHENI_EDGE_DOMAIN={DOMAIN}\n")
    try:
        wait_until(lambda: w.plain()[0] and w.edge(proxy_v2(V4))[0], w.log)
        assert app.forwarded[-1] == [V4]
        seen = json.loads(w.record.read_text())
        assert " ".join(seen["argv"]) == ("run --config deploy/caddy/Caddyfile --adapter caddyfile")
        assert seen["PHENI_EDGE_SITE"] == f"https://{DOMAIN}:8444"
        assert seen["PHENI_EDGE_ACME_CA"] == "https://acme-v02.api.letsencrypt.org/directory"
        assert seen["XDG_DATA_HOME"] == str(w.tls_dir.resolve())
        _provoke_messages(w)  # type: ignore[arg-type]
        wait_until(lambda: "aborting with incomplete response" in w.log(), w.log)
    finally:
        w.stop()  # the signal reaches Caddy itself: launchd's process is Caddy
        app.close()
    wait_until(lambda: "shutting down" in w.log() or "exiting" in w.log(), w.log)
    for value in (V4, V6, SPOOF, "127.0.0.1", "headers"):
        assert value not in w.log()
    # Certificates and keys: in that directory, for the owner only.
    files = [p for p in (w.tls_dir / "caddy").rglob("*") if p.is_file()]
    assert any(p.name == f"{DOMAIN}.key" for p in files)
    created = [p for p in files if p.name != "default.json"]
    assert all(p.stat().st_mode & 0o077 == 0 for p in created)


@pytest.mark.parametrize(
    ("lines", "account", "reason"),
    [
        ("", True, None),
        ("PHENI_EDGE_DOMAIN=\n", True, None),
        ("PHENI_EDGE_SITE=https://evil.example:8444\n", True, None),
        ("PHENI_EDGE_DOMAIN='a.example, :80'\n", True, "host name"),
        ("PHENI_EDGE_DOMAIN='a.example {'\n", True, "host name"),
        ("PHENI_EDGE_DOMAIN='a.example\nb.example'\n", True, "host name"),
        ("PHENI_EDGE_DOMAIN=192.0.2.1\n", True, "host name"),
        (f"PHENI_EDGE_DOMAIN={DOMAIN}\nPHENI_EDGE_ACME=other\n", True, "PHENI_EDGE_ACME"),
        (f"PHENI_EDGE_DOMAIN={DOMAIN}\n", False, "no registered ACME account"),
        (f"PHENI_EDGE_DOMAIN={DOMAIN}\nPHENI_EDGE_ACME=staging\n", True, "no registered ACME"),
        (f"PHENI_EDGE_DOMAIN={DOMAIN}\nPHENI_EDGE_TLS_DIR=./deploy/caddy\n", True, "outside"),
    ],
)
def test_run_caddy_without_the_entry(
    tmp_path: Path, lines: str, account: bool, reason: str | None
) -> None:
    """Off, or set wrongly: the Funnel entry runs, the other one does not."""
    app = FakeApp()
    w = Wrapper(tmp_path, app.port, lines, account)
    try:
        wait_until(lambda: w.plain()[0] == 200, w.log)
        seen = json.loads(w.record.read_text())
        assert "PHENI_EDGE_SITE" not in seen and "XDG_DATA_HOME" not in seen
        with pytest.raises(OSError):
            w.edge(proxy_v2(V4))
        assert ("self-hosted entry is OFF" in w.log()) == (reason is not None)
        assert (reason or "") in w.log()
        assert "evil.example" not in w.log() and "a.example" not in w.log()
    finally:
        w.stop()
        app.close()


def test_run_caddy_refuses_an_open_certificate_directory(tmp_path: Path) -> None:
    app = FakeApp()
    (tmp_path / "pheni-tls").mkdir()
    (tmp_path / "pheni-tls").chmod(0o755)
    w = Wrapper(tmp_path, app.port, f"PHENI_EDGE_DOMAIN={DOMAIN}\n", account=False)
    try:
        wait_until(lambda: w.plain()[0] == 200, w.log)
        assert "has mode 755" in w.log()
    finally:
        w.stop()
        app.close()

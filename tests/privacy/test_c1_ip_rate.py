"""Constraint 1 (and 3): the per-IP-hash rate limit keeps no identity (PROTECTED).

Guard slot 2 (app/guard/ip_rate.py) and the per-IP access-code throttle see
the client address. What must hold:

* The raw address (any spelling: as sent, compressed, exploded, integer,
  packed bytes, the IPv6 /64 key) never reaches the logs (emitted lines,
  raw records before the privacy filter, stdout / stderr), any response
  (body, headers, cookies), the disk (any file, any transient file, any
  path), an exception, or an object that outlives the request.
* The salted hash is not leaked either: it may only live in the guard's
  in-memory counters.
* Counters and per-IP access-code windows are wiped when the daily salt
  rotates; yesterday's hashes are gone.
* X-Forwarded-For is ignored unless the direct peer is a trusted proxy
  (loopback), and even then only the right-most untrusted hop counts: a
  client cannot pick its own bucket.

The app runs with the production builder (``build_guard``) and, where disk
is checked, real age storage. Requests reach the app either directly from a
public peer or "via Caddy": loopback peer plus ``X-Forwarded-For``.
"""

from __future__ import annotations

import base64
import contextlib
import inspect
import io
import ipaddress
import logging
import re
import traceback
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pyrage import x25519

from app.guard.access_code import main as access_cli
from app.guard.chain import GuardChain, build_client_ip, build_guard
from app.guard.ip_rate import ClientAddressResolver, TrustedProxyConfigError
from app.guard.limits import AccessCodeLimits, GuardLimits, RateLimits
from app.logs import configure_logging

from ._flows import FakeLLM, running_app, settings_for
from ._guard import WriteRecorder, sandbox  # noqa: F401 - fixture
from ._util import REPO_ROOT, deep_strings

CODE = "pvip-7k3m-q9xd"
# Documentation ranges (RFC 5737 / 3849); each is a distinct member.
V4_DIRECT = "203.0.113.77"
V4_A = "198.51.100.23"
V4_B = "192.0.2.146"
V4_SPOOF = "203.0.113.201"
V6_A = "2001:db8:4a1:7c2::9"
V6_A_SIBLING = "2001:db8:4a1:7c2:ffff::1"  # same /64 as V6_A
ALL_IPS = (V4_DIRECT, V4_A, V4_B, V4_SPOOF, V6_A, V6_A_SIBLING)


def ip_needles(*ips: str) -> list[str]:
    """Every spelling of an address that must not leak."""
    out: list[str] = []
    for ip in ips:
        a = ipaddress.ip_address(ip)
        out += [ip, a.compressed, a.exploded, a.packed.hex(), str(int(a))]
        out.append(base64.b64encode(a.packed).decode("ascii"))
        if isinstance(a, ipaddress.IPv4Address):
            out.append(".".join(reversed(ip.split("."))))  # reverse-DNS order
        else:
            net = ipaddress.IPv6Network((int(a) >> 64 << 64, 64))
            out += [
                str(net),
                net.network_address.compressed,
                ":".join(a.exploded.split(":")[:4]),  # the /64 prefix, exploded
                ":".join(a.compressed.split(":")[:4]),
            ]
    return sorted(set(out))


def key_of(ip: str) -> str:
    """The key the app hashes for an address (what ClientAddressResolver gives)."""
    key = ClientAddressResolver().client_key(ip, [])
    assert key is not None
    return key


def hash_needles(guard: GuardChain, *ips: str) -> list[str]:
    """The salted hashes (and prefixes) of these addresses, today."""
    out: list[str] = []
    for ip in ips:
        h = guard.ip_hasher.hash_ip(key_of(ip))
        out += [h, h[:16], h[-16:]]
    return out


def via_caddy(client: str, *spoof: str) -> dict[str, str]:
    """Headers as Caddy sends them for a Funnel request (see funnel.md)."""
    return {"x-forwarded-for": ", ".join([*spoof, client, "127.0.0.1"])}


# ---------------------------------------------------------------- harness


class RawRecords(logging.Handler):
    """Sees each record *before* the privacy filter, including exc_info."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.texts: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        parts = [repr(record.msg), repr(record.args), repr(record.__dict__)]
        with contextlib.suppress(Exception):
            parts.append(record.getMessage())
        if record.exc_info and record.exc_info[1] is not None:
            parts.append("".join(traceback.format_exception(record.exc_info[1])))
        self.texts.append(" ".join(parts))


@pytest.fixture
def logs() -> Iterator[tuple[io.StringIO, RawRecords]]:
    stream = io.StringIO()
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    saved_access = logging.getLogger("uvicorn.access").disabled
    configure_logging(level=logging.DEBUG, stream=stream)
    raw = RawRecords()
    root.handlers.insert(0, raw)  # before the filtered handler
    try:
        yield stream, raw
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in saved[0]:
            root.addHandler(h)
        root.setLevel(saved[1])
        logging.getLogger("uvicorn.access").disabled = saved_access


class _Stdin(io.StringIO):
    def isatty(self) -> bool:
        return False


class WallClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _limits(per_day: int) -> GuardLimits:
    return replace(
        GuardLimits(),
        rate=RateLimits(
            per_session_seconds_between_messages=0, sessions_per_ip_hash_per_day=per_day
        ),
        access_code=AccessCodeLimits(
            max_failures_per_minute=1000, max_failures_per_ip_per_minute=2, reread_seconds=0
        ),
    )


@contextlib.contextmanager
def ip_app(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    peer: str,
    per_day: int = 2,
    wall: WallClock | None = None,
    raise_server_exceptions: bool = True,
) -> Iterator[Any]:
    """The real app, production guard (access code + IP quota), real storage."""
    data_dir = root / "data"
    if not (data_dir / "access_code.json").exists():
        monkeypatch.setattr("sys.stdin", _Stdin(CODE + "\n"))
        assert access_cli(["--data-dir", str(data_dir), "set"]) == 0
    monkeypatch.setenv("PHENI_AGE_RECIPIENTS", str(x25519.Identity.generate().to_public()))
    monkeypatch.delenv("PHENI_DEV_FAKE_STORAGE", raising=False)
    monkeypatch.delenv("PHENI_TRUSTED_PROXIES", raising=False)
    settings = settings_for(data_dir)
    guard = build_guard(settings, limits=_limits(per_day))
    names = [layer.name for layer in guard.layers]
    assert names[:3] == ["control", "access_code", "ip_rate"]  # really the production chain
    if wall is not None:
        guard.ip_hasher._clock = wall  # type: ignore[attr-defined]
    with running_app(
        data_dir,
        FakeLLM(),
        settings=settings,
        guard=guard,
        client_addr=(peer, 50123),
        raise_server_exceptions=raise_server_exceptions,
    ) as b:
        yield b, guard


def new_session(b: Any, entry: str = "opinion", headers: dict[str, str] | None = None) -> Any:
    """A fresh browser: access code, then the entry choice."""
    h = headers or {}
    b.c.cookies.clear()
    b.get("/", headers=h)
    r = b.post("/access", {"code": CODE}, headers=h)
    assert r.status_code == 200, f"access code refused ({r.status_code})"
    return b.post("/start", {"entry": entry}, headers=h)


def response_text(r: Any) -> str:
    headers = "\n".join(f"{k}: {v}" for k, v in r.headers.multi_items())
    return f"{r.status_code}\n{headers}\n{r.text}"


def assert_not_in(haystack: str, needles: list[str], where: str) -> None:
    for n in needles:
        assert n not in haystack, f"{n!r} leaked into {where}"


def _view(r: Any) -> str:
    m = re.search(r'data-view="([a-z_]+)"', r.text)
    return m.group(1) if m else ""


# ---------------------------------------------------------------- logs, responses, disk


def test_ip_and_hash_never_in_logs_responses_or_disk(sandbox, monkeypatch, logs, capfd):  # noqa: F811
    stream, raw = logs
    responses: list[Any] = []
    hashes: list[str] = []

    # 1. Direct public peer (no proxy): its own address is the key.
    with ip_app(sandbox, monkeypatch, peer=V4_DIRECT) as (b, guard):
        rec = WriteRecorder(monkeypatch)
        for entry in ("opinion", "feedback", "opinion", "status"):
            r = new_session(b, entry)
            responses.append(r)
        assert responses[2].status_code == 429 and _view(responses[2]) == "daily_limit"
        assert _view(responses[3]) == "ask_ticket"  # lookups still work
        # Wrong access codes until the per-IP throttle answers.
        b.c.cookies.clear()
        b.get("/")
        for _ in range(3):
            responses.append(b.post("/access", {"code": "wrong-code-pv"}))
        assert responses[-1].status_code == 429
        responses.append(b.get("/status"))
        hashes += hash_needles(guard, V4_DIRECT)
        assert guard.ip_quota is not None
        assert guard.ip_hasher.hash_ip(key_of(V4_DIRECT)) in guard.ip_quota._counts  # control

    # 2. Behind Caddy (loopback peer), several members incl. IPv6, with a
    #    client-chosen X-Forwarded-For prefix that must not matter.
    with ip_app(sandbox, monkeypatch, peer="127.0.0.1") as (b, guard):
        for client in (V4_A, V4_B, V6_A, V6_A_SIBLING):
            for _ in range(2):
                responses.append(new_session(b, "opinion", via_caddy(client, V4_SPOOF)))
        assert responses[-1].status_code == 429  # V6 /64 shares one bucket
        responses.append(new_session(b, "feedback", via_caddy(V4_A)))
        assert responses[-1].status_code == 429
        for client in (V4_A, V6_A):
            b.c.cookies.clear()
            b.get("/", headers=via_caddy(client))
            for _ in range(3):
                responses.append(b.post("/access", {"code": "wrong-pv"}, headers=via_caddy(client)))
            assert responses[-1].status_code == 429
        hashes += hash_needles(guard, V4_A, V4_B, V6_A)

    needles = ip_needles(*ALL_IPS) + hashes
    out, err = capfd.readouterr()
    emitted = stream.getvalue()
    for event in ("guard.rejected.ip_rate", "guard.access_throttled_ip"):
        assert f"event={event}" in emitted, f"{event} not logged"  # positive controls
    assert_not_in(emitted, needles, "the emitted log lines")
    assert_not_in("\n".join(raw.texts), needles, "a raw log record (before the filter)")
    assert_not_in(out + err, needles, "stdout / stderr")
    for r in responses:
        assert_not_in(response_text(r), needles, f"a response ({r.status_code})")
    # Disk: every file under the sandbox (data dir, outbox, index, cwd, tmp,
    # home), every transient file, and every path written.
    blobs = [(str(p), p.read_bytes()) for p in sandbox.rglob("*") if p.is_file()]
    blobs += [(f"transient {p}", data) for p, data in rec.transient]
    for where, data in blobs:
        for n in needles:
            assert n.encode() not in data, f"{n!r} on disk in {where}"
    for p in rec.written:
        assert_not_in(str(p), needles, "a written path")


def test_hostile_forwarded_for_never_raises_or_leaks(sandbox, monkeypatch, logs):  # noqa: F811
    """Odd X-Forwarded-For values must not turn the address into an exception
    message (ipaddress' ValueError quotes its input) or a server error."""
    stream, raw = logs
    hostile = [
        f"{V4_A}:443",
        f"{V4_A}, {V4_B}:80, 127.0.0.1",
        f"[{V6_A}]:8443",
        f"{V6_A}%eth0",
        "２０３.０.１１３.７７",  # full-width digits
        f"{V4_A}\tx",
        f"{V4_A}/32",
        ", ".join([V4_B] * 5000),
        "unknown, " + V4_A + "x",
    ]
    with ip_app(sandbox, monkeypatch, peer="127.0.0.1", raise_server_exceptions=False) as (b, _):
        for text in hostile:
            value = text.encode("utf-8")  # raw bytes on the wire, as a proxy could send
            b.c.cookies.clear()
            r = b.get("/", headers={"x-forwarded-for": value})
            assert r.status_code == 200, f"GET / failed for a hostile header ({r.status_code})"
            r = b.post("/access", {"code": CODE}, headers={"x-forwarded-for": value})
            assert r.status_code == 200
            r = b.post("/start", {"entry": "opinion"}, headers={"x-forwarded-for": value})
            assert r.status_code in (200, 429), r.status_code
            assert_not_in(response_text(r), ip_needles(V4_A, V4_B, V6_A), "a response")
    resolver = ClientAddressResolver()
    for value in hostile:
        resolver.client_key("127.0.0.1", [value])  # must not raise
        resolver.client_key(value, [])
    with pytest.raises(TrustedProxyConfigError) as e:
        build_client_ip({"PHENI_TRUSTED_PROXIES": f"127.0.0.1, {V4_A}x"})
    chain = "".join(traceback.format_exception(e.value))
    assert_not_in(chain, ip_needles(V4_A), "the config error")
    needles = ip_needles(V4_A, V4_B, V6_A)
    assert_not_in(stream.getvalue(), needles, "the emitted log lines")
    assert_not_in("\n".join(raw.texts), needles, "a raw log record / traceback")


# ---------------------------------------------------------------- memory


def test_only_hashes_in_memory_and_nothing_outlives_the_request(sandbox, monkeypatch):  # noqa: F811
    with ip_app(sandbox, monkeypatch, peer="127.0.0.1", per_day=3) as (b, guard):
        clients = (V4_A, V4_B, V6_A)
        for client in clients:
            new_session(b, "opinion", via_caddy(client, V4_SPOOF))
            b.c.cookies.clear()
            b.post("/access", {"code": "wrong-pv"}, headers=via_caddy(client))
        app = b.app
        # Positive control: the counters exist, keyed by today's hashes only.
        assert guard.ip_quota is not None
        expected = {guard.ip_hasher.hash_ip(key_of(c)) for c in clients}
        assert set(guard.ip_quota._counts) == expected
        for key in guard.ip_quota._counts:
            assert re.fullmatch(r"[0-9a-f]{64}", key)
        access_layer = next(layer for layer in guard.layers if layer.name == "access_code")
        assert set(access_layer._per_ip) <= expected and access_layer._per_ip
        # No spelling of any address anywhere in the app's object graph:
        # guard, layers, quota, hasher, session store, engine, settings.
        blob = "\n".join(deep_strings(app.state._state)) + "\n".join(deep_strings(guard))
        assert_not_in(blob, ip_needles(*ALL_IPS), "a long-lived object")
        for obj in (guard, guard.ip_quota, guard.ip_hasher, *guard.layers):
            assert_not_in(repr(obj), ip_needles(*ALL_IPS) + sorted(expected), f"repr({obj!r})")


# ---------------------------------------------------------------- salt rotation


def test_counters_and_windows_are_wiped_at_salt_rotation(sandbox, monkeypatch):  # noqa: F811
    wall = WallClock()
    with ip_app(sandbox, monkeypatch, peer="127.0.0.1", per_day=1, wall=wall) as (b, guard):
        assert new_session(b, "opinion", via_caddy(V4_A)).status_code == 200
        assert new_session(b, "opinion", via_caddy(V4_A)).status_code == 429
        b.c.cookies.clear()
        for _ in range(3):
            b.post("/access", {"code": "wrong-pv"}, headers=via_caddy(V4_B))
        old = {guard.ip_hasher.hash_ip(key_of(ip)) for ip in (V4_A, V4_B)}
        access_layer = next(layer for layer in guard.layers if layer.name == "access_code")
        assert old <= set(guard.ip_quota._counts) | set(access_layer._per_ip)  # control

        wall.now += timedelta(days=1)  # UTC midnight: new salt
        new = {guard.ip_hasher.hash_ip(key_of(ip)) for ip in (V4_A, V4_B)}
        assert not (new & old), "the salt did not rotate"
        # The first request of the new day: counters start empty.
        assert new_session(b, "opinion", via_caddy(V4_A)).status_code == 200
        assert set(guard.ip_quota._counts) == {guard.ip_hasher.hash_ip(key_of(V4_A))}
        assert not (set(access_layer._per_ip) & old)
        blob = "\n".join(deep_strings(guard))
        for h in old:
            assert h not in blob, "yesterday's hash survived the rotation"
        # V4_B may try codes again (its window was dropped with the salt).
        b.c.cookies.clear()
        b.get("/", headers=via_caddy(V4_B))
        assert b.post("/access", {"code": CODE}, headers=via_caddy(V4_B)).status_code == 200


# ---------------------------------------------------------------- untrusted headers


def test_untrusted_forwarded_for_is_ignored(sandbox, monkeypatch):  # noqa: F811
    # Direct public peer: whatever X-Forwarded-For it sends, its bucket is its own.
    with ip_app(sandbox, monkeypatch, peer=V4_DIRECT, per_day=1) as (b, _):
        assert new_session(b, "opinion", {"x-forwarded-for": V4_A}).status_code == 200
        for fake in (V4_B, "127.0.0.1", f"{V4_SPOOF}, 127.0.0.1", "::1"):
            r = new_session(b, "opinion", {"x-forwarded-for": fake})
            assert r.status_code == 429, f"a direct client escaped its bucket with {fake!r}"
    # A tailnet / LAN peer is not a trusted proxy either.
    with ip_app(sandbox, monkeypatch, peer="100.101.102.103", per_day=1) as (b, _):
        assert new_session(b, "opinion", via_caddy(V4_A)).status_code == 200
        assert new_session(b, "opinion", via_caddy(V4_B)).status_code == 429
    # Behind Caddy: the client-chosen part (left of the hop Caddy received
    # from tailscaled) never picks the bucket.
    with ip_app(sandbox, monkeypatch, peer="127.0.0.1", per_day=1) as (b, _):
        assert new_session(b, "opinion", via_caddy(V4_A, V4_SPOOF)).status_code == 200
        r = new_session(b, "opinion", via_caddy(V4_A, V4_B))
        assert r.status_code == 429, "the left-most (client-chosen) hop picked the bucket"
        # No usable address: never limited, never one shared bucket.
        for _ in range(3):
            assert new_session(b, "opinion").status_code == 200
        assert new_session(b, "opinion", via_caddy(V4_B)).status_code == 200


def test_single_trust_point_in_deployment():
    """uvicorn must not rewrite the peer from headers, and Caddy may only
    trust loopback (tailscaled) -- otherwise the checks above are moot."""
    import app.__main__ as entry

    assert "proxy_headers=False" in inspect.getsource(entry.main)
    caddyfile = (REPO_ROOT / "deploy" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    lines = [
        line.split("#", 1)[0].strip()
        for line in caddyfile.splitlines()
        if line.split("#", 1)[0].strip().startswith("trusted_proxies")
    ]
    assert lines == ["trusted_proxies 127.0.0.1/32 ::1/128"]
    assert "client_ip_headers" not in caddyfile

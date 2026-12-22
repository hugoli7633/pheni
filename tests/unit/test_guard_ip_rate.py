"""Guard slot 2: per-IP-hash daily session quota, client-address resolution,
and the per-IP access-code throttle."""

from __future__ import annotations

import asyncio
import inspect
import io
import logging
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import load_settings
from app.guard import GuardChain, GuardLimits
from app.guard.access_code import AccessCodeLayer, StaticAccessCode, read_access_file, rotate
from app.guard.chain import GuardContext, build_client_ip
from app.guard.control import NORMAL
from app.guard.ip_hash import DailyIpSessionQuota, DailySaltIpHasher
from app.guard.ip_rate import (
    ClientAddressResolver,
    IpSessionQuotaLayer,
    TrustedProxyConfigError,
)
from app.guard.limits import AccessCodeLimits, RateLimits
from app.logs import configure_logging
from app.web.main import create_app
from tests.unit.test_web_flow import RAW, RAW2, SHA, Browser, opinion_llm

CLIENT = "203.0.113.9"
OTHER = "198.51.100.23"
SPOOF = "192.0.2.66"
CODE = "kq7m-x4tr-9hzc"


def run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


class WallClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Mono:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def captured() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    configure_logging(level=logging.DEBUG, stream=stream)
    try:
        yield stream
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in saved[0]:
            root.addHandler(h)
        root.setLevel(saved[1])


# ---------------------------------------------------------------- resolver


R = ClientAddressResolver()


@pytest.mark.parametrize(
    "peer, xff, expected",
    [
        # Direct, untrusted peer: its own address; any header is ignored.
        (CLIENT, [], CLIENT),
        (CLIENT, [SPOOF], CLIENT),
        (CLIENT, [f"{SPOOF}, 127.0.0.1"], CLIENT),
        # Behind Caddy (loopback): right-most hop that is not a trusted proxy.
        ("127.0.0.1", [f"{CLIENT}, 127.0.0.1"], CLIENT),
        ("127.0.0.1", [CLIENT], CLIENT),
        ("::1", [f"{CLIENT}, ::1"], CLIENT),
        # A client-supplied entry further left is never used.
        ("127.0.0.1", [f"{SPOOF}, {CLIENT}, 127.0.0.1"], CLIENT),
        # Several header lines are one list.
        ("127.0.0.1", [SPOOF, f"{CLIENT}, 127.0.0.1"], CLIENT),
        # No usable client address: skip, never a shared bucket.
        ("127.0.0.1", [], None),
        ("127.0.0.1", ["127.0.0.1"], None),
        ("127.0.0.1", ["127.0.0.1, ::1"], None),
        ("127.0.0.1", [f"{CLIENT}, not-an-ip"], None),  # malformed hop stops the walk
        ("127.0.0.1", ["unknown"], None),
        (None, [CLIENT], None),
        ("", [CLIENT], None),
        ("testclient", [CLIENT], None),
        # Brackets and IPv4-mapped IPv6 are normalised.
        ("127.0.0.1", [f"[::ffff:{CLIENT}]"], CLIENT),
    ],
)
def test_resolver_trusts_only_loopback_and_takes_rightmost_untrusted(peer, xff, expected):
    assert R.client_key(peer, xff) == expected


def test_ipv6_clients_are_keyed_by_their_64():
    a = R.client_key("2001:db8:1:2::1", [])
    b = R.client_key("2001:db8:1:2:ffff::9", [])
    c = R.client_key("2001:db8:1:3::1", [])
    assert a == b == "v6/2001:db8:1:2::/64" and a != c


def test_only_the_last_hops_are_looked_at():
    many = ", ".join(["127.0.0.1"] * 100)
    assert R.client_key("127.0.0.1", [f"{CLIENT}, {many}"]) is None


def test_custom_trusted_proxies_and_config_errors():
    r = ClientAddressResolver("10.0.0.0/8, 127.0.0.1")
    assert r.client_key("10.1.2.3", [f"{CLIENT}, 10.9.9.9"]) == CLIENT
    assert ClientAddressResolver().client_key("10.1.2.3", [CLIENT]) == "10.1.2.3"
    with pytest.raises(TrustedProxyConfigError) as e:
        ClientAddressResolver("127.0.0.1, secret-host-name")
    assert "secret-host-name" not in str(e.value) and "entry 2" in str(e.value)
    with pytest.raises(TrustedProxyConfigError):
        ClientAddressResolver(" , ")
    assert isinstance(build_client_ip({}), ClientAddressResolver)
    assert (
        build_client_ip({"PHENI_TRUSTED_PROXIES": "10.0.0.0/8"}).client_key("10.0.0.1", [CLIENT])
        == CLIENT
    )
    with pytest.raises(TrustedProxyConfigError):
        build_client_ip({"PHENI_TRUSTED_PROXIES": "nope"})


def test_resolver_never_raises_on_odd_requests():
    class Broken:
        @property
        def client(self):  # type: ignore[no-untyped-def]
            raise RuntimeError(CLIENT)

    assert R.from_request(Broken()) is None
    assert R.from_request(object()) is None
    assert CLIENT not in repr(R)


# ---------------------------------------------------------------- quota layer


def _ctx(action: str, client_hash: str | None, **form: str) -> GuardContext:
    return GuardContext(
        request=None,
        action=action,  # type: ignore[arg-type]
        form=form,
        now=0.0,
        flags=NORMAL,
        client_hash=client_hash,
    )


def test_quota_counts_only_new_opinion_and_feedback_sessions(captured):
    clock = WallClock()
    hasher = DailySaltIpHasher(clock)
    layer = IpSessionQuotaLayer(DailyIpSessionQuota(hasher, 2))
    h = hasher.hash_ip(CLIENT)
    for _ in range(5):  # status lookups and other actions are free
        assert run(layer.check(_ctx("start", h, entry="status"))) is None
        assert run(layer.check(_ctx("message", h, text="x"))) is None
        assert run(layer.check(_ctx("access", h, code="x"))) is None
    assert run(layer.check(_ctx("start", h, entry="opinion"))) is None
    assert run(layer.check(_ctx("start", h, entry="feedback"))) is None
    d = run(layer.check(_ctx("start", h, entry="opinion")))
    assert d is not None and d.error_code == "GUARD_RATE_IP"
    assert d.status_code == 429 and d.view == "daily_limit" and not d.keep_draft
    assert run(layer.check(_ctx("start", h, entry="status"))) is None
    # Another address has its own count.
    assert run(layer.check(_ctx("start", hasher.hash_ip(OTHER), entry="opinion"))) is None
    # Unknown client: skipped, only an event is logged.
    for _ in range(5):
        assert run(layer.check(_ctx("start", None, entry="opinion"))) is None
    assert "event=guard.ip_unknown" in captured.getvalue()
    # Next day: new salt, counters cleared.
    clock.now += timedelta(days=1)
    assert run(layer.check(_ctx("start", hasher.hash_ip(CLIENT), entry="opinion"))) is None


def test_quota_try_start_and_hashed_agree():
    clock = WallClock()
    hasher = DailySaltIpHasher(clock)
    q = DailyIpSessionQuota(hasher, 1)
    assert q.try_start(CLIENT)
    assert not q.try_start_hashed(hasher.hash_ip(CLIENT))
    assert q.limit == 1 and CLIENT not in repr(q)


# ---------------------------------------------------------------- chain


def _limits(**kw: Any) -> GuardLimits:
    return replace(GuardLimits(), rate=RateLimits(per_session_seconds_between_messages=0, **kw))


def test_slot_2_is_present_only_with_a_resolver():
    assert "ip_rate" not in [layer.name for layer in GuardChain().layers]
    g = GuardChain(_limits(), client_ip=ClientAddressResolver())
    names = [layer.name for layer in g.layers]
    assert names[:3] == ["control", "ip_rate", "session_rate"]
    g0 = GuardChain(_limits(sessions_per_ip_hash_per_day=0), client_ip=ClientAddressResolver())
    assert "ip_rate" not in [layer.name for layer in g0.layers]
    assert repr(g.layers[1]) == "IpSessionQuotaLayer(<redacted>)"


def test_chain_order_with_access_code(tmp_path):
    rotate(tmp_path, CODE, grace_hours=0)
    g = GuardChain(
        access=StaticAccessCode(read_access_file(tmp_path)), client_ip=ClientAddressResolver()
    )
    assert [layer.name for layer in g.layers][:4] == [
        "control",
        "access_code",
        "ip_rate",
        "session_rate",
    ]


def test_check_parts_takes_a_hash_and_counts(captured):
    g = GuardChain(_limits(sessions_per_ip_hash_per_day=1), client_ip=ClientAddressResolver())
    h = g.ip_hasher.hash_ip(CLIENT)
    assert run(g.check_parts("start", {"entry": "opinion"}, None, client_hash=h)).allowed
    d = run(g.check_parts("start", {"entry": "opinion"}, None, client_hash=h))
    assert not d.allowed and d.error_code == "GUARD_RATE_IP"
    out = captured.getvalue()
    assert "error_code=GUARD_RATE_IP" in out
    assert h not in out and h[:12] not in out and CLIENT not in out


# ---------------------------------------------------------------- access code per IP


def _access_layer(tmp_path, mono: Mono, hasher: DailySaltIpHasher, **kw: Any) -> AccessCodeLayer:
    rotate(tmp_path, CODE, grace_hours=0)
    return AccessCodeLayer(
        StaticAccessCode(read_access_file(tmp_path)),
        is_admitted=lambda sid: False,
        clock=mono,
        ip_day=lambda: hasher.day,
        **kw,
    )


def test_access_throttle_is_per_ip_with_a_global_backstop(tmp_path, captured):
    mono, clock = Mono(), WallClock()
    hasher = DailySaltIpHasher(clock)
    layer = _access_layer(
        tmp_path, mono, hasher, max_failures_per_ip_per_minute=3, max_failures_per_minute=7
    )
    a, b, c = (hasher.hash_ip(ip) for ip in (CLIENT, OTHER, SPOOF))

    def attempt(h: str | None, code: str = "wrong-wrong") -> str | None:
        d = run(layer.check(_ctx("access", h, code=code)))
        return None if d is None else d.error_code

    for _ in range(3):
        assert attempt(a) == "GUARD_ACCESS_DENIED"
    assert attempt(a) == "GUARD_ACCESS_THROTTLED"
    assert attempt(a, CODE) == "GUARD_ACCESS_THROTTLED"  # refused without checking
    # Someone else is not blocked by A.
    assert attempt(b, CODE) is None
    for _ in range(3):
        assert attempt(b) == "GUARD_ACCESS_DENIED"
    # Global backstop: 6 failures so far; one more fills it for everyone.
    assert attempt(c) == "GUARD_ACCESS_DENIED"
    assert attempt(c, CODE) == "GUARD_ACCESS_THROTTLED"
    assert attempt(None, CODE) == "GUARD_ACCESS_THROTTLED"
    mono.t += 60
    assert attempt(a, CODE) is None
    out = captured.getvalue()
    assert "event=guard.access_throttled_ip" in out and "event=guard.access_throttled " in out
    assert a not in out and CLIENT not in out and "wrong-wrong" not in out


def test_access_ip_windows_clear_at_salt_rotation(tmp_path):
    mono, clock = Mono(), WallClock()
    hasher = DailySaltIpHasher(clock)
    layer = _access_layer(tmp_path, mono, hasher, max_failures_per_ip_per_minute=2)
    a = hasher.hash_ip(CLIENT)
    for _ in range(2):
        run(layer.check(_ctx("access", a, code="wrong-wrong")))
    assert run(layer.check(_ctx("access", a, code=CODE))).error_code == "GUARD_ACCESS_THROTTLED"  # type: ignore[union-attr]
    clock.now += timedelta(days=1)
    run(layer.check(_ctx("access", hasher.hash_ip(CLIENT), code=CODE)))
    assert a not in layer._per_ip  # yesterday's hash is gone
    assert run(layer.check(_ctx("access", hasher.hash_ip(CLIENT), code=CODE))) is None


def test_access_success_frees_its_ip_slot(tmp_path):
    mono, clock = Mono(), WallClock()
    hasher = DailySaltIpHasher(clock)
    layer = _access_layer(tmp_path, mono, hasher, max_failures_per_ip_per_minute=1)
    a = hasher.hash_ip(CLIENT)
    for _ in range(5):  # many members behind one IP entering the right code
        assert run(layer.check(_ctx("access", a, code=CODE))) is None


# ---------------------------------------------------------------- web


@pytest.fixture
def web(tmp_path) -> Iterator[Any]:
    clients: list[TestClient] = []

    def factory(addr: tuple[str, int], *, per_day: int = 2) -> tuple[Browser, GuardChain]:
        guard = GuardChain(
            replace(
                GuardLimits(),
                rate=RateLimits(
                    per_session_seconds_between_messages=0, sessions_per_ip_hash_per_day=per_day
                ),
                access_code=AccessCodeLimits(reread_seconds=0),
            ),
            client_ip=ClientAddressResolver(),
        )
        settings = load_settings(
            {
                "PHENI_COMMIT_SHA": SHA,
                "PHENI_DATA_DIR": str(tmp_path / "data"),
                "PHENI_DEV_FAKE_STORAGE": "1",
            }
        )
        app = create_app(settings, llm=opinion_llm(), guard=guard)
        c = TestClient(app, base_url="https://testserver", client=addr)
        c.__enter__()
        clients.append(c)
        return Browser(c), guard

    yield factory
    for c in clients:
        c.__exit__(None, None, None)


def _view(html: str) -> str:
    i = html.index('data-view="') + len('data-view="')
    return html[i : html.index('"', i)]


def _start(b: Browser, entry: str = "opinion", **kw: Any):  # type: ignore[no-untyped-def]
    b.c.cookies.clear()
    b.get("/", **kw)
    return b.post("/start", {"entry": entry}, **kw)


def test_web_daily_limit_page_and_status_still_works(web, captured):
    b, guard = web((CLIENT, 4242))
    assert _view(_start(b).text) == "describe"
    assert _view(_start(b, "feedback").text) == "describe"
    r = _start(b)
    assert r.status_code == 429 and _view(r.text) == "daily_limit"
    assert "本日の受付上限" in r.text and "今天的受理次数已达上限" in r.text
    assert "style=" not in r.text and "<script>" not in r.text
    assert CLIENT not in r.text
    hx = _start(b, headers={"hx-request": "true"})
    assert hx.status_code == 429 and "<html" not in hx.text and _view(hx.text) == "daily_limit"
    assert _view(_start(b, "status").text) == "ask_ticket"  # lookups are not counted
    out = captured.getvalue()
    key = guard.ip_hasher.hash_ip(CLIENT)
    assert "error_code=GUARD_RATE_IP" in out
    for needle in (CLIENT, key, key[:16], "4242"):
        assert needle not in out


def test_web_behind_caddy_uses_forwarded_client_and_ignores_spoofing(web):
    b, _ = web(("127.0.0.1", 50000))
    via_caddy = {"x-forwarded-for": f"{SPOOF}, {CLIENT}, 127.0.0.1"}
    assert _view(_start(b, headers=via_caddy).text) == "describe"
    assert _view(_start(b, headers=via_caddy).text) == "describe"
    # Changing the client-chosen (left) part does not give a new bucket.
    r = _start(b, headers={"x-forwarded-for": f"{OTHER}, {CLIENT}, 127.0.0.1"})
    assert r.status_code == 429
    # A different real client is unaffected.
    assert _view(_start(b, headers={"x-forwarded-for": f"{OTHER}, 127.0.0.1"}).text) == "describe"
    # No usable address (a local request): not throttled, not one shared bucket.
    for _ in range(4):
        assert _view(_start(b).text) == "describe"


def test_web_direct_client_cannot_spoof_forwarded_for(web):
    b, _ = web((CLIENT, 4242), per_day=1)
    assert _view(_start(b, headers={"x-forwarded-for": OTHER}).text) == "describe"
    r = _start(b, headers={"x-forwarded-for": SPOOF})  # same peer, other header
    assert r.status_code == 429


# ---------------------------------------------------------------- entry point


def test_entrypoint_disables_uvicorn_proxy_headers_and_checks_trusted_proxies(
    tmp_path, monkeypatch
):
    import app.__main__ as entry

    src = inspect.getsource(entry.main)
    assert "proxy_headers=False" in src
    monkeypatch.setenv("PHENI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PHENI_DEV_FAKE_STORAGE", "1")
    monkeypatch.setenv("PHENI_TRUSTED_PROXIES", "not-a-cidr")
    monkeypatch.setattr(entry, "configure_logging", lambda: None)
    served: list[Any] = []
    monkeypatch.setattr(entry.uvicorn, "run", lambda *a, **k: served.append(k))
    with pytest.raises(SystemExit) as e:
        entry.main()
    assert served == [] and "not-a-cidr" not in str(e.value.code)
    monkeypatch.delenv("PHENI_TRUSTED_PROXIES")
    entry.main()
    assert served and served[0]["proxy_headers"] is False


def test_next_session_after_a_submission_counts_toward_the_daily_limit(tmp_path):
    rotate(tmp_path / "data", CODE, grace_hours=0)
    guard = GuardChain(
        replace(
            GuardLimits(),
            rate=RateLimits(per_session_seconds_between_messages=0, sessions_per_ip_hash_per_day=2),
        ),
        access=StaticAccessCode(read_access_file(tmp_path / "data")),
        client_ip=ClientAddressResolver(),
    )
    settings = load_settings(
        {
            "PHENI_COMMIT_SHA": SHA,
            "PHENI_DATA_DIR": str(tmp_path / "data"),
            "PHENI_DEV_FAKE_STORAGE": "1",
        }
    )
    app = create_app(settings, llm=opinion_llm(), guard=guard)
    with TestClient(app, base_url="https://testserver", client=(CLIENT, 4242)) as c:
        b = Browser(c)
        b.get("/")
        b.post("/access", {"code": CODE})
        assert _view(b.post("/start", {"entry": "opinion"}).text) == "describe"
        b.post("/message", {"text": RAW})
        b.post("/message", {"text": RAW2})
        assert _view(b.post("/confirm", {"action": "confirm"}).text) == "ticket_issued"
        assert _view(b.get("/").text) == "choose_entry"  # no code, no second /start yet
        assert _view(b.post("/start", {"entry": "opinion"}).text) == "describe"
        b.get("/")
        r = b.post("/start", {"entry": "opinion"})
        assert r.status_code == 429 and _view(r.text) == "daily_limit"

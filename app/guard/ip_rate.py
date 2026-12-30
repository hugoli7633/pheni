"""Per-IP-hash daily session quota (guard chain slot 2, PROJECT_SPEC.md §3).

Who is the client? The request path in production is::

    browser -> Tailscale Funnel relay -> tailscaled on the Mac (TLS ends here,
    HTTP reverse proxy) -> Caddy :8088 -> app 127.0.0.1:8000

tailscaled drops any X-Forwarded-For the browser sent and sets it to the
public client's IP; Caddy (``trusted_proxies`` = loopback) appends its own
peer (tailscaled, 127.0.0.1); the app's direct peer is Caddy on loopback.
See deploy/macos/funnel.md for what was verified and how.

Through the self-hosted entry (deploy/edge/README.md) Caddy takes the address
from HAProxy's PROXY header, drops the browser's X-Forwarded-For and sets it to
that address alone.

:class:`ClientAddressResolver` therefore trusts X-Forwarded-For only when the
direct peer is a trusted proxy (loopback by default, ``PHENI_TRUSTED_PROXIES``
to change), and takes the right-most hop that is not a trusted proxy. A
malformed hop stops the walk. If no usable client address is left (a local
request, or a TCP-mode funnel that passes no header), the result is ``None``
and the quota is skipped for that request -- it is never put into one shared
bucket with everyone else.

Privacy (constraint 1): the address exists only as a local variable while it
is turned into a key and hashed with :mod:`app.guard.ip_hash` (daily-rotating
in-memory salt). It is never stored, logged or put into an exception message;
counters are keyed by the hash, live in memory, and are cleared when the salt
rotates. Logs carry event types only -- never the address, never the hash.

IPv6 clients are keyed by their /64 network (one subscriber usually gets a
whole /64, so per-address keys would be trivial to evade).
"""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Iterable, Sequence
from typing import Any

from app.guard.ip_hash import DailyIpSessionQuota
from app.logs import log_event
from app.web.guard_hook import GuardDecision

logger = logging.getLogger("app.guard")

DEFAULT_TRUSTED_PROXIES = ("127.0.0.0/8", "::1/128")
ENV_TRUSTED_PROXIES = "PHENI_TRUSTED_PROXIES"
# More X-Forwarded-For entries than this are not looked at (only the
# right-most ones matter, and a huge header is not worth parsing).
MAX_FORWARDED_HOPS = 16
# Entries that start a new opinion / feedback session (status lookups do not
# count: no LLM work, and ticket ids are not guessable).
COUNTED_ENTRIES = frozenset({"opinion", "feedback"})

_Network = ipaddress.IPv4Network | ipaddress.IPv6Network
_Address = ipaddress.IPv4Address | ipaddress.IPv6Address


class TrustedProxyConfigError(ValueError):
    """PHENI_TRUSTED_PROXIES is malformed (fail fast at startup)."""


def parse_trusted_proxies(spec: str | Iterable[str]) -> tuple[_Network, ...]:
    items = spec.split(",") if isinstance(spec, str) else list(spec)
    nets: list[_Network] = []
    for i, item in enumerate(items):
        item = item.strip()
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            # Config, not member data -- but still no echo of the value.
            raise TrustedProxyConfigError(
                f"{ENV_TRUSTED_PROXIES}: entry {i + 1} is not an IP address or CIDR"
            ) from None
    if not nets:
        raise TrustedProxyConfigError(f"{ENV_TRUSTED_PROXIES}: no entries")
    return tuple(nets)


def _parse_ip(value: str) -> _Address | None:
    value = value.strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:  # its message would contain the value: never re-raise
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv6Address) and ip.scope_id:
        return ipaddress.IPv6Address(value.split("%", 1)[0])
    return ip


def _client_key(ip: _Address) -> str:
    """What gets hashed: the IPv4 address, or the IPv6 /64."""
    if isinstance(ip, ipaddress.IPv4Address):
        return ip.compressed
    net = ipaddress.IPv6Network((int(ip) >> 64 << 64, 64))
    return f"v6/{net.network_address.compressed}/64"


class ClientAddressResolver:
    """Finds the client address of a request, trusting only configured proxies."""

    def __init__(self, trusted: Sequence[str] | str = DEFAULT_TRUSTED_PROXIES) -> None:
        self._trusted = parse_trusted_proxies(trusted)

    def _is_trusted(self, ip: _Address) -> bool:
        return any(ip.version == net.version and ip in net for net in self._trusted)

    def client_key(self, peer: str | None, forwarded: Sequence[str]) -> str | None:
        """Key to hash for this client, or None if there is no usable address.

        ``peer``: the direct TCP peer. ``forwarded``: every X-Forwarded-For
        header value, in order."""
        if not peer:
            return None
        peer_ip = _parse_ip(peer)
        if peer_ip is None:
            return None
        if not self._is_trusted(peer_ip):
            return _client_key(peer_ip)  # a direct client: headers are not trusted
        hops = [h for value in forwarded for h in value.split(",")]
        for hop in reversed(hops[-MAX_FORWARDED_HOPS:]):
            ip = _parse_ip(hop)
            if ip is None:
                return None  # malformed chain: trust nothing further left
            if not self._is_trusted(ip):
                return _client_key(ip)
        return None

    def from_request(self, request: Any) -> str | None:
        try:
            client = getattr(request, "client", None)
            peer = client.host if client is not None else None
            forwarded = request.headers.getlist("x-forwarded-for")
            return self.client_key(peer, forwarded)
        except Exception:  # noqa: BLE001 - never let an address reach a traceback
            return None

    def __repr__(self) -> str:
        return f"ClientAddressResolver(trusted={len(self._trusted)})"


class IpSessionQuotaLayer:
    """Slot 2: at most ``sessions_per_ip_hash_per_day`` new opinion / feedback
    sessions per client-address hash per (JST) day."""

    name = "ip_rate"

    def __init__(self, quota: DailyIpSessionQuota) -> None:
        self.quota = quota

    async def check(self, ctx: Any) -> GuardDecision | None:
        if ctx.action != "start" or ctx.value("entry") not in COUNTED_ENTRIES:
            return None
        key = getattr(ctx, "client_hash", None)
        if key is None:
            log_event(logger, "guard.ip_unknown")
            return None
        if self.quota.try_start_hashed(key):
            return None
        return GuardDecision(
            allowed=False, error_code="GUARD_RATE_IP", status_code=429, view="daily_limit"
        )

    def __repr__(self) -> str:
        return "IpSessionQuotaLayer(<redacted>)"

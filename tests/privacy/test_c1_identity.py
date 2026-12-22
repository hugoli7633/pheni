"""Constraint 1: no identity. No login, no name/email, IP only as a salted
daily-rotating hash held in memory."""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime, time, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.guard import ip_hash
from app.guard.ip_hash import DailyIpSessionQuota, DailySaltIpHasher
from app.web.main import create_app

from ._util import deep_strings, imported_modules, rel

JST = timezone(timedelta(hours=9))
IPS = ["203.0.113.9", "198.51.100.23", "2001:db8::1:2"]


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 23, 59, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def test_same_day_hash_is_stable_and_not_the_ip():
    h = DailySaltIpHasher(Clock())
    for ip in IPS:
        a, b = h.hash_ip(ip), h.hash_ip(ip)
        assert a == b
        assert ip not in a
        assert re.fullmatch(r"[0-9a-f]{64}", a)
    assert len({h.hash_ip(ip) for ip in IPS}) == len(IPS)


def test_salt_rotates_daily_so_hashes_are_unlinkable():
    """Minute by minute over three days: one new salt per day, at midnight.

    The day may be the UTC or the Japan-time one, but always the same: exactly
    24 h between rotations, so no salt lives longer than a day, and every
    rotation is on the hour the date changes (not 24 h after the first use).
    """
    clock = Clock()
    h = DailySaltIpHasher(clock)
    hashes = [h.hash_ip(IPS[0])]
    rotations: list[datetime] = []
    for _ in range(3 * 24 * 60):
        clock.now += timedelta(minutes=1)
        current = h.hash_ip(IPS[0])
        assert h.hash_ip(IPS[0]) == current
        if current != hashes[-1]:
            hashes.append(current)
            rotations.append(clock.now)
    assert len(rotations) == 3
    assert len(set(hashes)) == len(hashes), "an earlier salt came back"
    assert {b - a for a, b in zip(rotations, rotations[1:], strict=False)} == {timedelta(days=1)}
    assert any(all(r.astimezone(tz).time() == time(0) for r in rotations) for tz in (UTC, JST))


def test_salt_is_random_per_process():
    assert DailySaltIpHasher(Clock()).hash_ip(IPS[0]) != DailySaltIpHasher(Clock()).hash_ip(IPS[0])


def test_raw_ip_never_retained_in_guard_state():
    clock = Clock()
    hasher = DailySaltIpHasher(clock)
    quota = DailyIpSessionQuota(hasher, limit_per_day=2)
    for ip in IPS:
        quota.try_start(ip)
        quota.try_start(ip)
    blob = "\n".join(deep_strings(quota)) + "\n".join(deep_strings(hasher))
    for ip in IPS:
        assert ip not in blob
        assert ip not in repr(quota) and ip not in repr(hasher)


def test_quota_counts_reset_with_salt_rotation():
    clock = Clock()
    quota = DailyIpSessionQuota(DailySaltIpHasher(clock), limit_per_day=1)
    assert quota.try_start(IPS[0])
    assert not quota.try_start(IPS[0])
    clock.now += timedelta(days=1)
    assert quota.try_start(IPS[0])


def test_ip_hash_module_has_no_persistence_imports():
    forbidden = {"sqlite3", "shelve", "pickle", "dbm", "json", "logging", "tempfile", "os"}
    path = Path(ip_hash.__file__)
    mods = imported_modules(path)
    assert not (mods & forbidden), f"{rel(path)}: {sorted(mods & forbidden)}"


def test_ip_hashing_writes_nothing_to_disk(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    q = DailyIpSessionQuota(DailySaltIpHasher(Clock()), limit_per_day=20)
    for ip in IPS * 5:
        q.try_start(ip)
    assert os.listdir(tmp_path) == []


def test_no_login_or_account_routes():
    app = create_app(Settings(commit_sha="abcdef1"))
    bad = re.compile(r"login|logout|signin|signup|register|account|auth|oauth|user|profile", re.I)
    for route in app.routes:
        path = getattr(route, "path", "")
        assert not bad.search(path), f"identity-related route: {path}"


def test_page_asks_for_no_identity():
    with TestClient(create_app(Settings(commit_sha="abcdef1"))) as client:
        body = client.get("/").text.lower()
        cookies = client.cookies
    assert not re.search(r"""name=["']?(name|email|mail|phone|employee|user)""", body)
    assert 'type="email"' not in body and 'type="password"' not in body
    assert len(cookies) == 0

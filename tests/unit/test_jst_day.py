"""Every daily boundary is 00:00 Japan time (app/jst.py)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta

import pyrage
import pytest
from pyrage import x25519

from app import jst
from app.guard.ip_hash import DailyIpSessionQuota, DailySaltIpHasher
from app.storage.queue import EncryptedOutbox
from app.storage.submit_hook import AgeSubmitHook
from app.storage.tickets import TicketIndex
from app.task.submit import Submission, SubmissionKind

IP = "203.0.113.9"
# 23:59:59 on 13 December and 00:00 on the 14th in Japan; both 13 December in UTC.
BEFORE = datetime(2026, 12, 13, 14, 59, 59, tzinfo=UTC)
MIDNIGHT = datetime(2026, 12, 13, 15, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _freeze(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(jst, "datetime", Frozen)


def test_quota_and_salt_change_at_midnight_jst_only():
    clock = Clock(BEFORE)
    hasher = DailySaltIpHasher(clock)
    quota = DailyIpSessionQuota(hasher, limit_per_day=1)
    first = hasher.hash_ip(IP)
    assert hasher.day == date(2026, 12, 13)
    assert quota.try_start(IP) and not quota.try_start(IP)

    clock.now = MIDNIGHT
    assert hasher.day == date(2026, 12, 14)
    second = hasher.hash_ip(IP)
    assert second != first
    assert quota.try_start(IP) and not quota.try_start(IP)

    # 09:00 JST (UTC midnight) is an ordinary moment of the same day.
    clock.now = MIDNIGHT + timedelta(hours=9, minutes=1)
    assert hasher.hash_ip(IP) == second
    assert not quota.try_start(IP)
    clock.now = MIDNIGHT + timedelta(hours=23, minutes=59)
    assert hasher.hash_ip(IP) == second
    clock.now = MIDNIGHT + timedelta(days=1)
    assert hasher.hash_ip(IP) != second


def test_default_clock_of_the_hasher_is_jst(monkeypatch):
    for now, day in ((BEFORE, 13), (MIDNIGHT, 14)):
        _freeze(monkeypatch, now)
        assert DailySaltIpHasher().day == date(2026, 12, day)


@pytest.mark.parametrize(("now", "day"), [(BEFORE, "2026-12-13"), (MIDNIGHT, "2026-12-14")])
def test_opinion_and_ticket_dates_are_jst(tmp_path, monkeypatch, now, day):
    _freeze(monkeypatch, now)
    ident = x25519.Identity.generate()
    db = tmp_path / "t.sqlite3"
    index = TicketIndex(db)
    hook = AgeSubmitHook([str(ident.to_public())], EncryptedOutbox(tmp_path / "outbox"), index)
    submission = Submission(kind=SubmissionKind.OPINION, summary="x", category="hours")
    ticket = asyncio.run(hook.submit(submission))
    (path,) = (tmp_path / "outbox").glob("*.age")
    assert json.loads(pyrage.decrypt(path.read_bytes(), [ident]))["date"] == day
    midnight = datetime.fromisoformat(f"{day}T00:00:00+09:00")
    assert path.stat().st_mtime == midnight.timestamp()

    def updated_at() -> str:
        with sqlite3.connect(db) as conn:
            return conn.execute("SELECT updated_at FROM tickets").fetchone()[0]

    assert updated_at() == day
    _freeze(monkeypatch, now + timedelta(days=1))
    index.set_status(ticket, "discussing")
    assert updated_at() == (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    index.close()

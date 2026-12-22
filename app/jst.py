"""Days are Japan-time days: every daily boundary is 00:00 JST.

Used for the daily session quota and its salt (app.guard.ip_hash), the date of
an opinion and of a ticket (app.storage) and the feedback issue title / cap.
Japan has no daylight saving time, so a fixed offset is exact and needs no
time zone database.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

JST = timezone(timedelta(hours=9), "JST")


def now_jst() -> datetime:
    return datetime.now(JST)


def today_jst() -> date:
    return now_jst().date()

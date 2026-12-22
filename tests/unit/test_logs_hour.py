"""The time of a log line is the Japan-time hour, nothing finer (app/logs.py)."""

from __future__ import annotations

import io
import json
import logging
import re
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from app import logs
from app.logs import HourFormatter, PrivacyFilter, configure_logging, log_event

LINE = re.compile(
    r"^\d{4}-\d\d-\d\dT\d\d:00\+09:00 [A-Z]+ [\w.]+ event=[a-z_.]+"
    r"(?: duration_ms=[0-9.]+)?(?: error_code=\w+)?$"
)
# 14:37:42.123456 in Japan.
NOW = datetime(2026, 12, 22, 5, 37, 42, 123456, tzinfo=UTC)


@pytest.fixture
def out() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    configure_logging(level=logging.DEBUG, stream=stream)
    yield stream
    root.handlers[:] = saved[0]
    root.setLevel(saved[1])


def _at(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    """Every record created from here on carries ``now``."""

    def factory(*args, **kwargs) -> logging.LogRecord:
        record = logging.LogRecord(*args, **kwargs)
        record.created = now.timestamp()
        record.msecs = now.microsecond / 1000
        record.relativeCreated = 98765.4321
        return record

    monkeypatch.setattr(logging, "_logRecordFactory", factory)


def test_events_exceptions_and_libraries_all_carry_the_hour_only(out, monkeypatch):
    _at(monkeypatch, NOW)
    log_event(logging.getLogger("app.x"), "llm.completion_ok", duration_ms=812.44)
    try:
        raise ValueError("at 14:37:42")
    except ValueError:
        logging.getLogger("app.x").exception("failed at %s", NOW)
    logging.getLogger("uvicorn.error").info("Started server process [%d]", 4242)
    logging.getLogger("asyncio").error("Task exception was never retrieved", exc_info=OSError("x"))
    lines = out.getvalue().splitlines()
    assert lines == [
        "2026-12-22T14:00+09:00 INFO app.x event=llm.completion_ok duration_ms=812.4",
        "2026-12-22T14:00+09:00 ERROR app.x event=log.unstructured error_code=ValueError",
        "2026-12-22T14:00+09:00 INFO uvicorn.error event=log.unstructured",
        "2026-12-22T14:00+09:00 ERROR asyncio event=log.unstructured error_code=OSError",
    ]
    assert all(LINE.match(line) for line in lines)


@pytest.mark.parametrize(
    ("now", "stamp"),
    [
        (datetime(2026, 12, 22, 5, 0, 0, tzinfo=UTC), "2026-12-22T14:00+09:00"),
        (datetime(2026, 12, 22, 5, 59, 59, 999999, tzinfo=UTC), "2026-12-22T14:00+09:00"),
        (datetime(2026, 12, 22, 6, 0, 0, tzinfo=UTC), "2026-12-22T15:00+09:00"),
        # Midnight in Japan; the year changes as well, while UTC is still in 2026.
        (datetime(2026, 12, 31, 14, 59, 59, tzinfo=UTC), "2026-12-31T23:00+09:00"),
        (datetime(2026, 12, 31, 15, 0, 0, tzinfo=UTC), "2027-01-01T00:00+09:00"),
    ],
)
def test_hour_and_day_boundaries(out, monkeypatch, now, stamp):
    _at(monkeypatch, now)
    log_event(logging.getLogger("app.x"), "a.b")
    assert out.getvalue() == f"{stamp} INFO app.x event=a.b\n"


def test_the_stamp_does_not_depend_on_the_system_time_zone(out, monkeypatch):
    import time

    monkeypatch.setenv("TZ", "America/St_Johns")  # UTC-03:30: a half-hour offset
    time.tzset()
    try:
        _at(monkeypatch, NOW)
        log_event(logging.getLogger("app.x"), "a.b")
        assert out.getvalue().startswith("2026-12-22T14:00+09:00 ")
    finally:
        monkeypatch.undo()
        time.tzset()


def test_no_time_field_of_the_record_keeps_more_than_the_hour(monkeypatch):
    _at(monkeypatch, NOW)
    record = logging.getLogger("app.x").makeRecord("app.x", 20, "f", 1, "m", None, None)
    PrivacyFilter().filter(record)
    assert (record.msecs, record.relativeCreated) == (0.0, 0.0)
    assert record.created % 3600 == 0
    # Nor does any other way of formatting it bring the time back.
    formatted = HourFormatter("%(asctime)s %(created)f %(msecs)d %(relativeCreated)d", "%S").format(
        record
    )
    assert formatted == f"2026-12-22T14:00+09:00 {record.created:f} 0 0"
    fields = json.dumps(record.__dict__, default=str)
    for finer in ("37:42", "123456", "98765", str(int(NOW.timestamp()))):
        assert finer not in fields


def test_order_is_kept_and_no_field_was_added(out):
    for i in range(20):
        log_event(logging.getLogger("app.x"), f"step.s{i}")
    lines = out.getvalue().splitlines()
    assert [line.rsplit("event=", 1)[1] for line in lines] == [f"step.s{i}" for i in range(20)]
    assert logs.FORMAT == "%(asctime)s %(levelname)s %(name)s %(message)s"

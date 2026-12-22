"""Privacy-safe logging (privacy constraint 3).

Application logs may contain only: event type, duration, error code.

* Code logs through :func:`log_event`, which carries those three fields.
* :class:`PrivacyFilter` is installed on every handler by
  :func:`configure_logging`. It rewrites *every* record, including ones from
  third-party libraries (uvicorn, httpx, ...), down to those three fields.
  Free-text messages, format args, exception text, stack traces and extra
  attributes are dropped, so conversation text and IPs cannot reach a log
  even by accident.
* The time of a line is the Japan-time hour, e.g. ``2026-12-22T14:00+09:00``,
  for stronger anonymity. The order of the lines is kept; nothing finer than
  the hour is written, and :func:`_hour` is the only place that decides it.
"""

from __future__ import annotations

import logging
import math
import re
import sys
from datetime import datetime
from typing import IO, Any

from app.jst import JST

EVENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}(?:\.[a-z][a-z0-9_]{0,40}){0,5}$")
CODE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")

_FIELDS = "pheni_fields"
_STANDARD_ATTRS = frozenset(logging.LogRecord("x", 0, "x", 0, "x", None, None).__dict__) | {
    "message",
    "asctime",
}

UNSTRUCTURED = "log.unstructured"
INVALID_EVENT = "log.invalid_event"
INVALID_CODE = "INVALID_CODE"


def log_event(
    logger: logging.Logger,
    event: str,
    *,
    duration_ms: float | None = None,
    error_code: str | None = None,
    level: int = logging.INFO,
) -> None:
    """Log one event. ``event`` / ``error_code`` must be code constants."""
    logger.log(
        level,
        event,
        extra={_FIELDS: {"event": event, "duration_ms": duration_ms, "error_code": error_code}},
    )


def _safe_event(value: Any) -> str:
    return value if isinstance(value, str) and EVENT_RE.match(value) else INVALID_EVENT


def _safe_code(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and CODE_RE.match(value) else INVALID_CODE


def _safe_duration(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value):
        return None
    return round(float(value), 1)


def _hour(timestamp: float) -> datetime:
    """The Japan-time hour ``timestamp`` falls in."""
    return datetime.fromtimestamp(timestamp, JST).replace(minute=0, second=0, microsecond=0)


def render(fields: dict[str, Any]) -> str:
    parts = [f"event={fields['event']}"]
    if fields.get("duration_ms") is not None:
        parts.append(f"duration_ms={fields['duration_ms']}")
    if fields.get("error_code") is not None:
        parts.append(f"error_code={fields['error_code']}")
    return " ".join(parts)


class PrivacyFilter(logging.Filter):
    """Reduce any LogRecord to event / duration_ms / error_code and the hour."""

    def filter(self, record: logging.LogRecord) -> bool:
        raw = record.__dict__.get(_FIELDS)
        if isinstance(raw, dict):
            fields = {
                "event": _safe_event(raw.get("event")),
                "duration_ms": _safe_duration(raw.get("duration_ms")),
                "error_code": _safe_code(raw.get("error_code")),
            }
        else:
            # Third-party / free-text log: keep nothing of its content.
            fields = {"event": UNSTRUCTURED, "duration_ms": None, "error_code": None}

        if record.exc_info and record.exc_info[0] is not None and fields["error_code"] is None:
            fields["error_code"] = _safe_code(record.exc_info[0].__name__)

        # Drop everything that could carry content.
        for key in list(record.__dict__):
            if key not in _STANDARD_ATTRS:
                del record.__dict__[key]
        record.msg = render(fields)
        record.args = None
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        record.__dict__[_FIELDS] = fields
        # Every time field of the record, not only the one FORMAT prints.
        record.created = _hour(record.created).timestamp()
        record.msecs = 0.0
        record.relativeCreated = 0.0
        return True


class HourFormatter(logging.Formatter):
    """Prints the time as an hour, whatever ``datefmt`` says."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:  # noqa: N802
        return _hour(record.created).isoformat(timespec="minutes")


FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


def make_handler(stream: IO[str] | None = None) -> logging.Handler:
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.addFilter(PrivacyFilter())
    handler.setFormatter(HourFormatter(FORMAT))
    return handler


def configure_logging(level: int = logging.INFO, stream: IO[str] | None = None) -> None:
    """Route all logging through one filtered handler on the root logger."""
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(make_handler(stream))
    root.setLevel(level)
    # uvicorn installs its own handlers unless told otherwise; make sure every
    # record goes through the root (filtered) handler, and silence access logs
    # entirely: they contain client IPs and request paths.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "httpx", "httpcore"):
        lg = logging.getLogger(name)
        for h in list(lg.handlers):
            lg.removeHandler(h)
        lg.propagate = True
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

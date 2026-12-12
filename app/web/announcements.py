"""Banner announcements from config/announcements.yaml (PROJECT_SPEC.md §5).

The board is loaded once and re-read automatically when the file's mtime
changes, throttled to at most one reload per RELOAD_INTERVAL_S. A missing or
malformed file degrades to *no banners* (never a crash) and logs an event with
an error code only -- never the banner text (privacy constraint 3).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from jinja2 import Environment
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.logs import log_event

logger = logging.getLogger("pheni.web")

DEFAULT_ANNOUNCEMENTS_PATH = Path(__file__).resolve().parents[2] / "config" / "announcements.yaml"
# Reload at most once per this many seconds, however often the file changes.
RELOAD_INTERVAL_S = 10.0

Level = Literal["info", "warning", "critical"]


class AnnouncementError(ValueError):
    """config/announcements.yaml is missing or malformed."""


class Announcement(BaseModel):
    """One banner item. Only config/announcements.yaml feeds this model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    level: Level
    starts_at: datetime
    ends_at: datetime
    # At least one language must carry text; an empty one falls back to the
    # other language at display time.
    text_ja: str = ""
    text_zh: str = ""

    @model_validator(mode="after")
    def _check(self) -> Announcement:
        if self.starts_at.tzinfo is None or self.ends_at.tzinfo is None:
            raise ValueError("starts_at/ends_at must be timezone-aware")
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        if not self.text_ja.strip() and not self.text_zh.strip():
            raise ValueError("at least one of text_ja/text_zh must not be empty")
        return self


def _parse(raw: Any) -> list[Announcement]:
    """Validate the YAML document; an empty document is fine."""
    if raw is None:
        return []
    if isinstance(raw, dict):
        raw = raw.get("announcements")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise AnnouncementError("announcements must be a list")
    items: list[Announcement] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise AnnouncementError("each announcement must be a mapping")
        try:
            item = Announcement.model_validate(entry)
        except ValidationError as e:
            raise AnnouncementError("invalid announcement item") from e
        if item.id in seen:
            raise AnnouncementError("duplicate announcement id")
        seen.add(item.id)
        items.append(item)
    return items


def _load_items(path: Path) -> tuple[Announcement, ...]:
    """Read + validate the file; log (never raise) on any problem."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ()  # no file yet: no banners, nothing to report
    except (OSError, yaml.YAMLError):
        log_event(
            logger,
            "web.announcements_unreadable",
            error_code="ANNOUNCEMENTS_UNREADABLE",
            level=logging.WARNING,
        )
        return ()
    try:
        return tuple(_parse(raw))
    except AnnouncementError:
        log_event(
            logger,
            "web.announcements_invalid",
            error_code="ANNOUNCEMENTS_INVALID",
            level=logging.WARNING,
        )
        return ()


def _text_for(item: Announcement, lang: str) -> str:
    """Text in the requested language, falling back to the other if empty."""
    if lang == "ja":
        return item.text_ja if item.text_ja.strip() else item.text_zh
    return item.text_zh if item.text_zh.strip() else item.text_ja


class AnnouncementBoard:
    """Serves :meth:`active`; re-reads the YAML when its mtime changes.

    ``clock`` is injectable for tests; by default it is :func:`time.monotonic`.
    """

    def __init__(
        self,
        path: Path = DEFAULT_ANNOUNCEMENTS_PATH,
        *,
        reload_interval_s: float = RELOAD_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._path = path
        self._interval_s = reload_interval_s
        self._clock = clock
        self._lock = threading.Lock()
        self._items: tuple[Announcement, ...] = ()
        self._mtime: float | None = None
        self._checked_at = float("-inf")  # force a stat on first use
        self._items = _load_items(path)
        self._remember_mtime()

    def _remember_mtime(self) -> None:
        try:
            self._mtime = self._path.stat().st_mtime
        except OSError:
            self._mtime = None

    def _refresh(self) -> None:
        with self._lock:
            now = self._clock()
            if now - self._checked_at < self._interval_s:
                return
            self._checked_at = now
            try:
                mtime = self._path.stat().st_mtime
            except OSError:
                mtime = None
            if mtime == self._mtime:
                return
            self._items = _load_items(self._path)
            self._remember_mtime()
            log_event(logger, "web.announcements_reloaded")

    def active(self, now: datetime, lang: str) -> list[tuple[Level, str]]:
        """(level, text) per item with starts_at <= now < ends_at, in file order."""
        self._refresh()
        out: list[tuple[Level, str]] = []
        for item in self._items:
            if item.starts_at <= now < item.ends_at:
                out.append((item.level, _text_for(item, lang)))
        return out


_DEFAULT: AnnouncementBoard | None = None


def default_board() -> AnnouncementBoard:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = AnnouncementBoard()
    return _DEFAULT


def register(env: Environment) -> None:
    """Expose ``announcements_active(lang)`` to Jinja templates.

    app/web/main.py is expected to call ``announcements.register(templates.env)``
    once at startup; until then templates guard with ``is defined`` and simply
    show no banners.
    """
    board = default_board()

    def announcements_active(lang: str) -> list[tuple[Level, str]]:
        return board.active(datetime.now(UTC), lang)

    env.globals["announcements_active"] = announcements_active

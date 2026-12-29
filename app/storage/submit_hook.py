"""Real submit hook and ticket status lookup for the task engine.

:class:`OutboxSubmitHook` turns a confirmed opinion
(:class:`~app.task.submit.Submission`) into a plaintext item with a fixed set of
fields, writes it to the :class:`Outbox`, and registers a new random ticket in
the :class:`TicketIndex` (hash -> status only).

:func:`build_storage` wires it from settings at startup and fails fast when the
data dir cannot be used. PHENI_DEV_FAKE_STORAGE=1 selects the in-memory fake
(and the UI shows a DEV banner).
"""

from __future__ import annotations

import asyncio
import json
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from app.config import StorageSettings
from app.jst import today_jst
from app.storage.feedback_issues import (
    FeedbackIssuePublisher,
    InMemoryFeedbackSink,
    build_publisher,
)
from app.storage.queue import Outbox
from app.storage.tickets import TICKET_ALPHABET, TICKET_LENGTH, TicketIndex, new_ticket_id
from app.task.submit import (
    FeedbackSink,
    InMemorySubmitHook,
    Submission,
    SubmissionKind,
    SubmitHook,
    TicketStatusLookup,
)

# Bump when the item layout changes; the offline CLI checks it.
# 1, 2: encrypted items of older versions. 3: plaintext, without "degraded".
SCHEMA_VERSION = 3
OUTBOX_DIRNAME = "outbox"
TICKET_DB_NAME = "tickets.sqlite3"
_MAX_ID_ATTEMPTS = 5


class StorageConfigError(RuntimeError):
    """Storage cannot start (e.g. the data dir cannot be written)."""


def serialize_submission(submission: Submission, *, ticket_id: str, today: date) -> bytes:
    """What is saved, field by field. Date only: no time of day.

    The ticket id is in the item so the representative can later set the
    status of the right ticket (``pheni ticket set``); the index on the server
    holds only its hash.
    """
    item = {
        "schema": SCHEMA_VERSION,
        "ticket": ticket_id,
        "kind": submission.kind.value,
        "category": submission.category,
        "summary": submission.summary,
        "lang": submission.lang,
        "date": today.isoformat(),
    }
    return json.dumps(item, ensure_ascii=False, sort_keys=True).encode("utf-8")


class OutboxSubmitHook:
    """SubmitHook for opinions: item -> outbox, then register a ticket."""

    def __init__(
        self,
        outbox: Outbox,
        index: TicketIndex,
        *,
        today: Callable[[], date] = today_jst,
        new_id: Callable[[], str] = new_ticket_id,
    ) -> None:
        self._outbox = outbox
        self._index = index
        self._today = today
        self._new_id = new_id

    async def submit(self, submission: Submission) -> str:
        # File and SQLite I/O are blocking: keep them off the loop.
        return await asyncio.to_thread(self._submit_sync, submission)

    def _submit_sync(self, submission: Submission) -> str:
        if submission.kind != SubmissionKind.OPINION:
            raise ValueError("only opinions are stored")  # feedback: FeedbackSink
        for _ in range(_MAX_ID_ATTEMPTS):
            ticket = self._new_id()
            if self._index.get_status(ticket) is None:
                break
        else:
            raise RuntimeError("could not allocate a unique ticket id")
        today = self._today()  # once: the content and the file carry the same date
        item = serialize_submission(submission, ticket_id=ticket, today=today)
        path = self._outbox.put(item, day=today)
        try:
            self._index.create(ticket)
        except BaseException:
            # No ticket -> the member gets an error and can retry; do not
            # leave an orphan summary behind.
            path.unlink(missing_ok=True)
            raise
        return ticket


def normalize_ticket_id(raw: str) -> str | None:
    """Accept what a member might type (lower case, full width, no dashes...)."""
    text = unicodedata.normalize("NFKC", raw).upper()
    chars = [c for c in text if c not in " -‐‑‒–—−ーｰ"]
    if len(chars) != TICKET_LENGTH or any(c not in TICKET_ALPHABET for c in chars):
        return None
    return "-".join("".join(chars[i : i + 4]) for i in range(0, TICKET_LENGTH, 4))


class TicketIndexStatusLookup:
    """TicketStatusLookup backed by the SQLite ticket index. No LLM."""

    def __init__(self, index: TicketIndex) -> None:
        self._index = index

    async def status(self, ticket_id: str) -> str | None:
        ticket = normalize_ticket_id(ticket_id)
        if ticket is None:
            return None
        return await asyncio.to_thread(self._index.get_status, ticket)


@dataclass
class StorageBackend:
    submit_hook: SubmitHook
    status_lookup: TicketStatusLookup
    dev_fake: bool
    close: Callable[[], None] = field(default=lambda: None, repr=False)
    # Confirmed, LLM-anonymised system feedback -> public GitHub issue
    # (app.storage.feedback_issues). None: feedback cannot be submitted.
    feedback_sink: FeedbackSink | None = None


class DevMemoryStorage(InMemorySubmitHook):
    """PHENI_DEV_FAKE_STORAGE=1: the in-memory fake, with real-looking ticket ids.

    Nothing is written to disk; everything is lost on restart.
    """

    async def submit(self, submission: Submission) -> str:
        await super().submit(submission)  # keeps fail_next / submissions behaviour
        self.tickets.popitem()  # drop the fake's own token-style id
        ticket = new_ticket_id()
        self.tickets[ticket] = "received"
        return ticket

    async def status(self, ticket_id: str) -> str | None:
        ticket = normalize_ticket_id(ticket_id)
        return None if ticket is None else self.tickets.get(ticket)

    def __repr__(self) -> str:
        return f"DevMemoryStorage(submissions={len(self.submissions)})"


def fake_storage() -> StorageBackend:
    fake = DevMemoryStorage()
    return StorageBackend(
        submit_hook=fake,
        status_lookup=fake,
        dev_fake=True,
        feedback_sink=InMemoryFeedbackSink(),
    )


def build_storage(settings: StorageSettings | None) -> StorageBackend:
    """Storage for the app. Raises StorageConfigError instead of starting unsafely."""
    if settings is None or settings.dev_fake:
        return fake_storage()
    data_dir = Path(settings.data_dir)
    try:
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        outbox = Outbox(data_dir / OUTBOX_DIRNAME)
        index = TicketIndex(data_dir / TICKET_DB_NAME)
        publisher: FeedbackIssuePublisher = build_publisher(data_dir, settings.feedback_issues)
    except Exception as e:
        # The reason only: str(e) of an OSError has the path in it.
        reason = getattr(e, "strerror", None) or type(e).__name__
        raise StorageConfigError(f"cannot open data dir (PHENI_DATA_DIR): {reason}") from None
    return StorageBackend(
        submit_hook=OutboxSubmitHook(outbox, index),
        status_lookup=TicketIndexStatusLookup(index),
        dev_fake=False,
        close=index.close,
        feedback_sink=publisher,
    )

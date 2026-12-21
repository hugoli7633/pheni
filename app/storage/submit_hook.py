"""Real submit hook and ticket status lookup for the task engine.

:class:`AgeSubmitHook` turns a confirmed :class:`~app.task.submit.Submission`
into JSON, encrypts it in memory for the representative's age public keys,
writes only the ciphertext to the :class:`EncryptedOutbox`, and registers a
new random ticket in the :class:`TicketIndex` (hash -> status only).

:func:`build_storage` wires it from settings at startup and fails fast when
PHENI_AGE_RECIPIENTS is missing or invalid, unless PHENI_DEV_FAKE_STORAGE=1,
which selects the in-memory fake (and the UI shows a DEV banner).
"""

from __future__ import annotations

import asyncio
import json
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from app.config import StorageSettings
from app.storage.crypto import ENV_RECIPIENTS, RecipientConfigError, encrypt, load_recipients
from app.storage.feedback_issues import (
    FeedbackIssuePublisher,
    InMemoryFeedbackSink,
    build_publisher,
)
from app.storage.queue import EncryptedOutbox
from app.storage.tickets import TICKET_ALPHABET, TICKET_LENGTH, TicketIndex, new_ticket_id
from app.task.submit import (
    FeedbackSink,
    InMemorySubmitHook,
    Submission,
    SubmitHook,
    TicketStatusLookup,
)

# Bump when the JSON layout changes; the offline CLI dispatches on it.
# 1: initial layout. 2: adds "lang" (conversation language, "ja" / "zh").
SCHEMA_VERSION = 2
OUTBOX_DIRNAME = "outbox"
TICKET_DB_NAME = "tickets.sqlite3"
_MAX_ID_ATTEMPTS = 5


class StorageConfigError(RuntimeError):
    """Storage cannot start (e.g. no valid age public key configured)."""


def _today_utc() -> date:
    return datetime.now(UTC).date()


def serialize_submission(submission: Submission, *, ticket_id: str, today: date) -> bytes:
    """The plaintext that gets encrypted. Date only: no time of day.

    The ticket id is inside the ciphertext so the representative can later
    set the status of the right ticket (``pheni ticket set``); the server
    side index holds only its hash.
    """
    payload = {
        "schema": SCHEMA_VERSION,
        "ticket": ticket_id,
        "kind": submission.kind.value,
        "category": submission.category,
        "summary": submission.summary,
        "degraded": submission.degraded,
        "lang": submission.lang,
        "date": today.isoformat(),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")


class AgeSubmitHook:
    """SubmitHook: age-encrypt -> outbox, then register a ticket."""

    def __init__(
        self,
        recipients: list[str],
        outbox: EncryptedOutbox,
        index: TicketIndex,
        *,
        today: Callable[[], date] = _today_utc,
        new_id: Callable[[], str] = new_ticket_id,
    ) -> None:
        if not recipients:
            raise StorageConfigError("no age recipients")
        self._recipients = list(recipients)
        self._outbox = outbox
        self._index = index
        self._today = today
        self._new_id = new_id

    def __repr__(self) -> str:
        return f"AgeSubmitHook(recipients={len(self._recipients)})"

    async def submit(self, submission: Submission) -> str:
        # Encryption, file and SQLite I/O are blocking: keep them off the loop.
        return await asyncio.to_thread(self._submit_sync, submission)

    def _submit_sync(self, submission: Submission) -> str:
        for _ in range(_MAX_ID_ATTEMPTS):
            ticket = self._new_id()
            if self._index.get_status(ticket) is None:
                break
        else:
            raise RuntimeError("could not allocate a unique ticket id")
        today = self._today()  # once: the content and the file carry the same date
        plaintext = serialize_submission(submission, ticket_id=ticket, today=today)
        ciphertext = encrypt(plaintext, self._recipients)
        del plaintext
        path = self._outbox.put(ciphertext, day=today)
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
    # (app.storage.feedback_issues). None: feedback is encrypted like opinions.
    feedback_sink: FeedbackSink | None = None


class DevMemoryStorage(InMemorySubmitHook):
    """PHENI_DEV_FAKE_STORAGE=1: the in-memory fake, with real-looking ticket ids.

    Nothing is encrypted or written to disk; everything is lost on restart.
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


def _validated_recipients() -> list[str]:
    # The configured values may include a private key pasted by mistake, so
    # nothing derived from them may reach the exception chain. The original
    # error is deliberately not chained (no "from e", and the raise happens
    # outside the except block so __context__ stays empty); only our own
    # position-only RecipientConfigError message is carried over.
    detail: str | None = None
    recipients: list[str] = []
    try:
        recipients = load_recipients()
        # load_recipients parses each key; a probe encryption is a final check
        # that the set is usable.
        encrypt(b"probe", recipients)
    except RecipientConfigError as e:
        detail = str(e)
    except Exception as e:  # noqa: BLE001 - reported by type only
        detail = f"probe encryption failed ({type(e).__name__})"
    if detail is not None:
        raise StorageConfigError(
            f"{ENV_RECIPIENTS} is missing or invalid ({detail}): set the representative's "
            "age public key(s) (age1...), or PHENI_DEV_FAKE_STORAGE=1 for local development"
        )
    return recipients


def build_storage(settings: StorageSettings | None) -> StorageBackend:
    """Storage for the app. Raises StorageConfigError instead of starting unsafely."""
    if settings is None or settings.dev_fake:
        return fake_storage()
    recipients = _validated_recipients()
    data_dir = Path(settings.data_dir)
    try:
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        outbox = EncryptedOutbox(data_dir / OUTBOX_DIRNAME)
        index = TicketIndex(data_dir / TICKET_DB_NAME)
        publisher: FeedbackIssuePublisher = build_publisher(data_dir, settings.feedback_issues)
    except Exception as e:
        # build_publisher validates the token before using it and never puts
        # it in an exception, so {e} cannot carry it.
        raise StorageConfigError(f"cannot open data dir (PHENI_DATA_DIR): {e}") from e
    return StorageBackend(
        submit_hook=AgeSubmitHook(recipients, outbox, index),
        status_lookup=TicketIndexStatusLookup(index),
        dev_fake=False,
        close=index.close,
        feedback_sink=publisher,
    )

"""Ticket index (PROJECT_SPEC.md §6): ticket-id hash -> status, nothing else.

The raw ticket id and the conversation content are never stored here, only
their sha256 hash, a status code, and a UTC date (no time of day, to reduce
timing correlation).
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

TICKET_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
TICKET_LENGTH = 12

VALID_STATUSES = frozenset({"received", "discussing", "submitted_to_company", "answered", "closed"})


def new_ticket_id() -> str:
    """A random, unguessable ticket id like XXXX-XXXX-XXXX (Crockford-ish)."""
    chars = [secrets.choice(TICKET_ALPHABET) for _ in range(TICKET_LENGTH)]
    return "-".join("".join(chars[i : i + 4]) for i in range(0, TICKET_LENGTH, 4))


class TicketIndex:
    """SQLite index storing only sha256(ticket id) -> status + UTC date."""

    def __init__(self, db_path: Path) -> None:
        self._conn = sqlite3.connect(db_path)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tickets (
                ticket_hash TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        self._conn.commit()

    @staticmethod
    def _hash(ticket_id: str) -> str:
        return hashlib.sha256(ticket_id.encode("utf-8")).hexdigest()

    def create(self, ticket_id: str) -> None:
        """Register a new ticket with status 'received'."""
        self._conn.execute(
            "INSERT OR REPLACE INTO tickets (ticket_hash, status, updated_at) VALUES (?, ?, ?)",
            (self._hash(ticket_id), "received", self._today()),
        )
        self._conn.commit()

    def get_status(self, ticket_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT status FROM tickets WHERE ticket_hash = ?", (self._hash(ticket_id),)
        ).fetchone()
        return None if row is None else row[0]

    def set_status(self, ticket_id: str, status: str) -> None:
        if status not in VALID_STATUSES:
            raise ValueError(f"unknown ticket status: {status!r}")
        self._conn.execute(
            "INSERT OR REPLACE INTO tickets (ticket_hash, status, updated_at) VALUES (?, ?, ?)",
            (self._hash(ticket_id), status, self._today()),
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    @staticmethod
    def _today() -> str:
        return datetime.now(UTC).date().isoformat()

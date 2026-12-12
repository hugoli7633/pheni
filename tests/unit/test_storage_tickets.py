"""Tests for app.storage.tickets (ticket ids + hash-only SQLite index)."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.storage.tickets import TICKET_ALPHABET, TicketIndex, new_ticket_id

TICKET_RE = re.compile(r"^[2-9A-HJKMNP-Z]{4}-[2-9A-HJKMNP-Z]{4}-[2-9A-HJKMNP-Z]{4}$")


def test_new_ticket_id_format() -> None:
    ticket = new_ticket_id()
    assert TICKET_RE.match(ticket), ticket
    assert set(ticket.replace("-", "")) <= set(TICKET_ALPHABET)


def test_new_ticket_id_is_random() -> None:
    ids = {new_ticket_id() for _ in range(200)}
    assert len(ids) == 200


@pytest.fixture
def index(tmp_path: Path) -> TicketIndex:
    return TicketIndex(tmp_path / "tickets.db")


def test_create_sets_received(index: TicketIndex) -> None:
    ticket = new_ticket_id()
    index.create(ticket)
    assert index.get_status(ticket) == "received"


def test_get_status_unknown_ticket(index: TicketIndex) -> None:
    assert index.get_status(new_ticket_id()) is None


def test_set_status_roundtrip(index: TicketIndex) -> None:
    ticket = new_ticket_id()
    index.create(ticket)
    for status in ("discussing", "submitted_to_company", "answered", "closed"):
        index.set_status(ticket, status)
        assert index.get_status(ticket) == status


def test_set_status_rejects_unknown(index: TicketIndex) -> None:
    ticket = new_ticket_id()
    index.create(ticket)
    with pytest.raises(ValueError):
        index.set_status(ticket, "exploded")
    assert index.get_status(ticket) == "received"


def test_set_status_unknown_ticket_raises_keyerror(index: TicketIndex) -> None:
    ticket = new_ticket_id()
    with pytest.raises(KeyError):
        index.set_status(ticket, "discussing")
    assert index.get_status(ticket) is None


def test_create_twice_raises_integrityerror(index: TicketIndex) -> None:
    ticket = new_ticket_id()
    index.create(ticket)
    index.set_status(ticket, "discussing")
    with pytest.raises(sqlite3.IntegrityError):
        index.create(ticket)
    # The existing row is untouched.
    assert index.get_status(ticket) == "discussing"


def test_concurrent_create_and_get_status(index: TicketIndex) -> None:
    tickets = [new_ticket_id() for _ in range(8)]

    def work(ticket: str) -> str:
        index.create(ticket)
        return index.get_status(ticket)  # type: ignore[no-any-return]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(work, tickets))

    assert results == ["received"] * 8
    for ticket in tickets:
        assert index.get_status(ticket) == "received"


def test_updated_at_is_date_only(tmp_path: Path) -> None:
    db_path = tmp_path / "tickets.db"
    index = TicketIndex(db_path)
    index.create(new_ticket_id())
    index.close()
    row = sqlite3.connect(db_path).execute("SELECT updated_at FROM tickets").fetchone()
    assert re.match(r"^\d{4}-\d{2}-\d{2}$", row[0]), row


def test_db_never_contains_raw_ticket_id(tmp_path: Path) -> None:
    db_path = tmp_path / "tickets.db"
    index = TicketIndex(db_path)
    ticket = "QQQQ-RRRR-SWWW"
    index.create(ticket)
    index.set_status(ticket, "submitted_to_company")

    raw = db_path.read_bytes()
    assert ticket.encode() not in raw
    for part in ticket.split("-"):
        assert part.encode() not in raw
    # The sha256 hash is there instead.
    assert hashlib.sha256(ticket.encode()).hexdigest().encode() in raw

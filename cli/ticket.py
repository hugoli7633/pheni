"""``pheni ticket`` — set / get / stats against the SQLite ticket index.

PROJECT_SPEC.md §7. Reads the same ``tickets.sqlite3`` the chat service
writes (hash -> status only), so nothing here can leak conversation
content. Ticket ids are only ever printed in their normalised
``XXXX-XXXX-XXXX`` form; hashes never appear in output.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import unicodedata
from pathlib import Path

from app.storage.submit_hook import TICKET_DB_NAME, normalize_ticket_id
from app.storage.tickets import VALID_STATUSES, TicketIndex
from app.web.i18n import load_locale

DATA_DIR_ENV = "PHENI_DATA_DIR"
DEFAULT_DATA_DIR = Path("data")
# Stable display order (same order as the state machine progresses).
STATUS_ORDER = ("received", "discussing", "submitted_to_company", "answered", "closed")
_LANGS = ("ja", "zh")


def _status_labels() -> dict[str, dict[str, str]]:
    """Canonical status -> locale label, from the web locales (ja, zh)."""
    return {lang: dict(load_locale(lang)["status"]["labels"]) for lang in _LANGS}


def _alias_to_code() -> dict[str, str]:
    """Any ja/zh status label -> canonical code (labels are unique per code)."""
    aliases: dict[str, str] = {}
    for by_code in _status_labels().values():
        for code, label in by_code.items():
            aliases[label] = code
    return aliases


def _resolve_status(raw: str) -> str | None:
    text = unicodedata.normalize("NFKC", raw).strip()
    if text in VALID_STATUSES:
        return text
    return _alias_to_code().get(text)


def _db_path(args: argparse.Namespace) -> Path:
    if args.data_dir:
        return Path(args.data_dir) / TICKET_DB_NAME
    return Path(os.environ.get(DATA_DIR_ENV, DEFAULT_DATA_DIR)) / TICKET_DB_NAME


def _db_error(e: sqlite3.Error) -> int:
    """A damaged / unreadable database: one line on stderr, exit code 2.

    sqlite messages name files and tables, never row content."""
    print(f"ticket database error ({type(e).__name__}): {e}", file=sys.stderr, flush=True)
    return 2


def _open_or_error(db_path: Path) -> TicketIndex | None:
    """TicketIndex, but never create the database: missing file is an error."""
    if not db_path.is_file():
        print(f"ticket database not found: {db_path}", file=sys.stderr, flush=True)
        return None
    try:
        return TicketIndex(db_path)
    except sqlite3.Error as e:
        _db_error(e)
        return None


def _cmd_set(args: argparse.Namespace) -> int:
    ticket_id = normalize_ticket_id(args.ticket_id)
    if ticket_id is None:
        print(
            "invalid ticket id: expected 12 characters like XXXX-XXXX-XXXX",
            file=sys.stderr,
            flush=True,
        )
        return 2
    status = _resolve_status(args.status)
    if status is None:
        print(
            f"invalid status: choose one of {', '.join(STATUS_ORDER)}", file=sys.stderr, flush=True
        )
        return 2
    index = _open_or_error(_db_path(args))
    if index is None:
        return 2
    try:
        index.set_status(ticket_id, status)
    except KeyError:
        print(f"unknown ticket: {ticket_id}", file=sys.stderr, flush=True)
        return 2
    except sqlite3.Error as e:
        return _db_error(e)
    finally:
        index.close()
    print(f"{ticket_id}: {status}", flush=True)
    return 0


def _cmd_get(args: argparse.Namespace) -> int:
    ticket_id = normalize_ticket_id(args.ticket_id)
    if ticket_id is None:
        print(
            "invalid ticket id: expected 12 characters like XXXX-XXXX-XXXX",
            file=sys.stderr,
            flush=True,
        )
        return 2
    index = _open_or_error(_db_path(args))
    if index is None:
        return 2
    try:
        status = index.get_status(ticket_id)
    except sqlite3.Error as e:
        return _db_error(e)
    finally:
        index.close()
    if status is None:
        print(f"unknown ticket: {ticket_id}", file=sys.stderr, flush=True)
        return 2
    labels = _status_labels()
    print(f"{ticket_id}: {status}", flush=True)
    for lang in _LANGS:
        print(f"  {lang}: {labels[lang][status]}", flush=True)
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    db_path = _db_path(args)
    if not db_path.is_file():
        print(f"ticket database not found: {db_path}", file=sys.stderr, flush=True)
        return 2
    # Read-only: stats must never create or modify anything.
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        counts = dict(conn.execute("SELECT status, COUNT(*) FROM tickets GROUP BY status"))
    except sqlite3.Error as e:
        return _db_error(e)
    finally:
        conn.close()
    for code in STATUS_ORDER:
        print(f"{code}: {counts.get(code, 0)}", flush=True)
    return 0


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Add the ``ticket`` subcommand; future commands register the same way."""
    parser = subparsers.add_parser(
        "ticket", help="look up and update ticket statuses (PROJECT_SPEC §7)"
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help=f"data directory holding {TICKET_DB_NAME} (default: ${DATA_DIR_ENV} or ./data)",
    )
    sub = parser.add_subparsers(dest="ticket_command", required=True)

    p_set = sub.add_parser("set", help="set a ticket's status")
    p_set.add_argument("ticket_id", help="ticket id, e.g. XXXX-XXXX-XXXX (case/dashes optional)")
    p_set.add_argument("status", help=f"one of {', '.join(STATUS_ORDER)} (or a ja/zh label)")
    p_set.set_defaults(func=_cmd_set)

    p_get = sub.add_parser("get", help="show a ticket's current status")
    p_get.add_argument("ticket_id")
    p_get.set_defaults(func=_cmd_get)

    p_stats = sub.add_parser("stats", help="count tickets per status")
    p_stats.set_defaults(func=_cmd_stats)


# Keep the order assertion honest: STATUS_ORDER must cover exactly VALID_STATUSES.
assert set(STATUS_ORDER) == set(VALID_STATUSES)

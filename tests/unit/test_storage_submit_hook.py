"""app.storage.submit_hook: what is saved, ticket allocation, fail-fast config."""

from __future__ import annotations

import asyncio
import errno
import json
import os
from datetime import date, datetime
from pathlib import Path

import pytest

from app.config import StorageSettings
from app.jst import JST
from app.storage import (
    OutboxSubmitHook,
    StorageConfigError,
    TicketIndexStatusLookup,
    build_storage,
    normalize_ticket_id,
)
from app.storage.queue import Outbox
from app.storage.tickets import TicketIndex
from app.task import Submission, SubmissionKind

SUMMARY = "ある部署で残業が多い。summary-marker-31"


def sub(kind: SubmissionKind = SubmissionKind.OPINION) -> Submission:
    return Submission(kind=kind, summary=SUMMARY, category="hours" if kind == "opinion" else None)


def make_hook(tmp_path: Path, **kw) -> tuple[OutboxSubmitHook, TicketIndex]:
    index = TicketIndex(tmp_path / "t.sqlite3")
    outbox = Outbox(tmp_path / "outbox")
    hook = OutboxSubmitHook(outbox, index, today=lambda: date(2026, 12, 13), **kw)
    return hook, index


def test_submit_writes_only_the_known_fields_and_registers_ticket(tmp_path):
    hook, index = make_hook(tmp_path)
    ticket = asyncio.run(hook.submit(sub()))
    assert index.get_status(ticket) == "received"
    (path,) = (tmp_path / "outbox").glob("*.json")
    assert json.loads(path.read_bytes()) == {
        "schema": 3,
        "ticket": ticket,
        "kind": "opinion",
        "category": "hours",
        "summary": SUMMARY,
        "lang": "ja",
        "date": "2026-12-13",
    }
    assert "summary-marker" not in repr(hook)


def test_file_time_matches_the_date_inside(tmp_path):
    index = TicketIndex(tmp_path / "t.sqlite3")
    # Midnight passes during the submission: both must use the first answer.
    days = iter([date(2026, 12, 13), date(2026, 12, 14)])
    hook = OutboxSubmitHook(Outbox(tmp_path / "outbox"), index, today=lambda: next(days))
    asyncio.run(hook.submit(sub()))
    (path,) = (tmp_path / "outbox").glob("*.json")
    payload = json.loads(path.read_bytes())
    assert payload["date"] == "2026-12-13"
    assert path.stat().st_mtime == datetime(2026, 12, 13, tzinfo=JST).timestamp()


def test_ticket_collision_is_retried(tmp_path):
    ids = iter(["AAAA-AAAA-AAAA", "AAAA-AAAA-AAAA", "BBBB-BBBB-BBBB"])
    hook, index = make_hook(tmp_path, new_id=lambda: next(ids))
    assert asyncio.run(hook.submit(sub())) == "AAAA-AAAA-AAAA"
    assert asyncio.run(hook.submit(sub())) == "BBBB-BBBB-BBBB"


def test_index_failure_removes_the_queued_file(tmp_path):
    hook, index = make_hook(tmp_path)

    def broken(_ticket: str) -> None:
        raise RuntimeError("disk full")

    index.create = broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        asyncio.run(hook.submit(sub()))
    assert list((tmp_path / "outbox").iterdir()) == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ABCD-EFGH-JKMN", "ABCD-EFGH-JKMN"),
        (" abcd efgh jkmn ", "ABCD-EFGH-JKMN"),
        ("abcdefghjkmn", "ABCD-EFGH-JKMN"),
        ("ＡＢＣＤ－ＥＦＧＨ－ＪＫＭＮ", "ABCD-EFGH-JKMN"),  # full width
        ("ABCD-EFGH-JKM", None),
        ("ABCD-EFGH-JKMO", None),  # O is not in the alphabet
        ("", None),
        ("x" * 200, None),
    ],
)
def test_normalize_ticket_id(raw, expected):
    assert normalize_ticket_id(raw) == expected


def test_status_lookup(tmp_path):
    index = TicketIndex(tmp_path / "t.sqlite3")
    index.create("ABCD-EFGH-JKMN")
    lookup = TicketIndexStatusLookup(index)
    assert asyncio.run(lookup.status("abcd-efgh-jkmn")) == "received"
    assert asyncio.run(lookup.status("ZZZZ-ZZZZ-ZZZZ")) is None
    assert asyncio.run(lookup.status("not a ticket")) is None


def test_feedback_never_goes_to_the_outbox(tmp_path):
    hook, _ = make_hook(tmp_path)
    with pytest.raises(ValueError):
        asyncio.run(hook.submit(sub(SubmissionKind.FEEDBACK)))
    assert list((tmp_path / "outbox").iterdir()) == []


def test_full_disk_means_no_ticket_and_no_leftover(tmp_path, monkeypatch):
    hook, index = make_hook(tmp_path)
    registered = []
    monkeypatch.setattr(index, "create", registered.append)

    def full(_fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    with pytest.raises(OSError):
        asyncio.run(hook.submit(sub()))
    assert registered == [] and list((tmp_path / "outbox").iterdir()) == []


@pytest.mark.parametrize("value", [None, "", "age1notarealkey", "AGE-SECRET-KEY-1QQQQ"])
def test_build_storage_ignores_the_old_key_setting(tmp_path, monkeypatch, value):
    """Env files of older versions still have PHENI_AGE_RECIPIENTS."""
    if value is None:
        monkeypatch.delenv("PHENI_AGE_RECIPIENTS", raising=False)
    else:
        monkeypatch.setenv("PHENI_AGE_RECIPIENTS", value)
    backend = build_storage(StorageSettings(data_dir=tmp_path / "data"))
    try:
        ticket = asyncio.run(backend.submit_hook.submit(sub()))
        assert asyncio.run(backend.status_lookup.status(ticket)) == "received"
    finally:
        backend.close()


def test_unusable_data_dir_fails_at_start_without_naming_it(tmp_path):
    (tmp_path / "private-name").write_text("a file, not a folder")
    with pytest.raises(StorageConfigError) as e:
        build_storage(StorageSettings(data_dir=tmp_path / "private-name"))
    assert "private-name" not in str(e.value) and "PHENI_DATA_DIR" in str(e.value)


def test_build_storage_real_and_dev(tmp_path):
    backend = build_storage(StorageSettings(data_dir=tmp_path / "data"))
    try:
        assert backend.dev_fake is False
        assert (tmp_path / "data" / "outbox").is_dir()
        assert (tmp_path / "data").stat().st_mode & 0o077 == 0
    finally:
        backend.close()

    dev = build_storage(StorageSettings(data_dir=tmp_path / "dev", dev_fake=True))
    assert dev.dev_fake is True
    ticket = asyncio.run(dev.submit_hook.submit(sub()))
    assert normalize_ticket_id(ticket) == ticket
    assert asyncio.run(dev.status_lookup.status(ticket.lower())) == "received"
    assert not (tmp_path / "dev").exists()
    assert build_storage(None).dev_fake is True

"""app.storage.submit_hook: encryption, ticket allocation, fail-fast config."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime
from pathlib import Path

import pyrage
import pytest
from pyrage import x25519

from app.config import StorageSettings
from app.storage import (
    AgeSubmitHook,
    StorageConfigError,
    TicketIndexStatusLookup,
    build_storage,
    normalize_ticket_id,
)
from app.storage.feedback_issues import JST
from app.storage.queue import EncryptedOutbox
from app.storage.tickets import TicketIndex
from app.task import Submission, SubmissionKind

SUMMARY = "ある部署で残業が多い。summary-marker-31"


def sub(kind: SubmissionKind = SubmissionKind.OPINION) -> Submission:
    return Submission(kind=kind, summary=SUMMARY, category="hours" if kind == "opinion" else None)


def make_hook(tmp_path: Path, ident: x25519.Identity, **kw) -> tuple[AgeSubmitHook, TicketIndex]:
    index = TicketIndex(tmp_path / "t.sqlite3")
    outbox = EncryptedOutbox(tmp_path / "outbox")
    hook = AgeSubmitHook(
        [str(ident.to_public())], outbox, index, today=lambda: date(2026, 12, 13), **kw
    )
    return hook, index


def test_submit_writes_only_ciphertext_and_registers_ticket(tmp_path):
    ident = x25519.Identity.generate()
    hook, index = make_hook(tmp_path, ident)
    ticket = asyncio.run(hook.submit(sub()))
    assert index.get_status(ticket) == "received"
    (path,) = (tmp_path / "outbox").glob("*.age")
    data = path.read_bytes()
    assert SUMMARY.encode() not in data
    payload = json.loads(pyrage.decrypt(data, [ident]))
    assert payload == {
        "schema": 2,
        "ticket": ticket,
        "kind": "opinion",
        "category": "hours",
        "summary": SUMMARY,
        "degraded": False,
        "lang": "ja",
        "date": "2026-12-13",
    }
    assert "summary-marker" not in repr(hook)


def test_file_time_matches_the_date_inside(tmp_path):
    ident = x25519.Identity.generate()
    index = TicketIndex(tmp_path / "t.sqlite3")
    # Midnight passes during the submission: both must use the first answer.
    days = iter([date(2026, 12, 13), date(2026, 12, 14)])
    hook = AgeSubmitHook(
        [str(ident.to_public())],
        EncryptedOutbox(tmp_path / "outbox"),
        index,
        today=lambda: next(days),
    )
    asyncio.run(hook.submit(sub()))
    (path,) = (tmp_path / "outbox").glob("*.age")
    payload = json.loads(pyrage.decrypt(path.read_bytes(), [ident]))
    assert payload["date"] == "2026-12-13"
    assert path.stat().st_mtime == datetime(2026, 12, 13, tzinfo=JST).timestamp()


def test_ticket_collision_is_retried(tmp_path):
    ident = x25519.Identity.generate()
    ids = iter(["AAAA-AAAA-AAAA", "AAAA-AAAA-AAAA", "BBBB-BBBB-BBBB"])
    hook, index = make_hook(tmp_path, ident, new_id=lambda: next(ids))
    assert asyncio.run(hook.submit(sub())) == "AAAA-AAAA-AAAA"
    assert asyncio.run(hook.submit(sub())) == "BBBB-BBBB-BBBB"


def test_index_failure_removes_the_queued_file(tmp_path):
    ident = x25519.Identity.generate()
    hook, index = make_hook(tmp_path, ident)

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


@pytest.mark.parametrize(
    "value",
    [None, "", "age1notarealkey", "ssh-ed25519 AAAA", "AGE-SECRET-KEY-1QQQQ"],
)
def test_build_storage_fails_fast_on_bad_recipients(tmp_path, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("PHENI_AGE_RECIPIENTS", raising=False)
    else:
        monkeypatch.setenv("PHENI_AGE_RECIPIENTS", value)
    with pytest.raises(StorageConfigError):
        build_storage(StorageSettings(data_dir=tmp_path / "data"))
    assert not (tmp_path / "data").exists()


def test_build_storage_rejects_private_key_even_next_to_a_public_one(tmp_path, monkeypatch):
    ident = x25519.Identity.generate()
    monkeypatch.setenv("PHENI_AGE_RECIPIENTS", f"{ident.to_public()},{ident}")
    with pytest.raises(StorageConfigError):
        build_storage(StorageSettings(data_dir=tmp_path / "data"))


def test_build_storage_real_and_dev(tmp_path, monkeypatch):
    ident = x25519.Identity.generate()
    monkeypatch.setenv("PHENI_AGE_RECIPIENTS", str(ident.to_public()))
    backend = build_storage(StorageSettings(data_dir=tmp_path / "data"))
    try:
        assert backend.dev_fake is False
        assert (tmp_path / "data" / "outbox").is_dir()
        assert (tmp_path / "data").stat().st_mode & 0o077 == 0
    finally:
        backend.close()

    monkeypatch.delenv("PHENI_AGE_RECIPIENTS")
    dev = build_storage(StorageSettings(data_dir=tmp_path / "dev", dev_fake=True))
    assert dev.dev_fake is True
    ticket = asyncio.run(dev.submit_hook.submit(sub()))
    assert normalize_ticket_id(ticket) == ticket
    assert asyncio.run(dev.status_lookup.status(ticket.lower())) == "received"
    assert not (tmp_path / "dev").exists()
    assert build_storage(None).dev_fake is True

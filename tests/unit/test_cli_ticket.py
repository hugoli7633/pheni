"""Unit tests for the representative's ``pheni ticket`` CLI (PROJECT_SPEC §7)."""

from __future__ import annotations

import hashlib

import pytest

from app.storage.submit_hook import TICKET_DB_NAME
from app.storage.tickets import TicketIndex
from cli.main import main

TICKET = "ABCD-EFGH-JKMN"


@pytest.fixture()
def data_dir(tmp_path):
    """A data dir with a ticket index holding two tickets, one 'received'."""
    path = tmp_path / "data"
    path.mkdir()
    index = TicketIndex(path / TICKET_DB_NAME)
    index.create(TICKET)
    index.create("ZZZZ-YYYY-XXXX")
    index.set_status("ZZZZ-YYYY-XXXX", "discussing")
    index.close()
    return path


def _argv(data_dir, *rest):
    return ["ticket", "--data-dir", str(data_dir), *rest]


def test_set_get_roundtrip(data_dir, capsys):
    assert main(_argv(data_dir, "set", TICKET, "closed")) == 0
    assert main(_argv(data_dir, "get", TICKET)) == 0
    out = capsys.readouterr().out
    assert f"{TICKET}: closed" in out
    assert "受付済み" not in out  # status was updated, not the old one


def test_set_accepts_ja_and_zh_label_aliases(data_dir, capsys):
    assert main(_argv(data_dir, "set", TICKET, "会社に提出済み")) == 0
    assert main(_argv(data_dir, "get", TICKET)) == 0
    out = capsys.readouterr().out
    assert f"{TICKET}: submitted_to_company" in out
    assert "会社に提出済み" in out
    assert main(_argv(data_dir, "set", TICKET, "已提交公司")) == 0
    assert main(_argv(data_dir, "get", TICKET)) == 0
    out = capsys.readouterr().out
    assert f"{TICKET}: submitted_to_company" in out
    assert "已提交公司" in out


def test_ticket_id_normalisation(data_dir, capsys):
    # lower case, missing dashes and full width all normalise to the same ticket
    assert main(_argv(data_dir, "get", "abcd-efgh-jkmn")) == 0
    assert main(_argv(data_dir, "get", "ＡＢＣＤＥＦＧＨＪＫＭＮ")) == 0  # full width
    assert main(_argv(data_dir, "set", "abcd efgh jkmn", "answered")) == 0
    assert main(_argv(data_dir, "get", "ABCD-EFGH-JKMN")) == 0
    assert "answered" in capsys.readouterr().out


def test_unknown_ticket_exits_2_and_echoes_only_normalised_id(data_dir, capsys):
    assert main(_argv(data_dir, "get", "qqqq-wwww-eeee")) == 2
    err = capsys.readouterr().err
    assert "QQQQ-WWWW-EEEE" in err  # the normalised id is fine to echo
    assert "qqqq-wwww-eeee" not in err  # the raw input is not


def test_invalid_status_exits_2_and_lists_valid(data_dir, capsys):
    assert main(_argv(data_dir, "set", TICKET, "finished")) == 2
    captured = capsys.readouterr()
    out = captured.out + captured.err
    for status in ("received", "discussing", "submitted_to_company", "answered", "closed"):
        assert status in out


def test_missing_db_is_not_created(tmp_path, capsys):
    path = tmp_path / "nothing-here"
    assert main(["ticket", "--data-dir", str(path), "get", TICKET]) == 2
    assert not (path / TICKET_DB_NAME).exists()
    assert main(["ticket", "--data-dir", str(path), "stats"]) == 2
    assert not (path / TICKET_DB_NAME).exists()


def test_stats_counts_per_status_only(data_dir, capsys):
    assert main(_argv(data_dir, "stats")) == 0
    out = capsys.readouterr().out
    assert "received: 1" in out
    assert "discussing: 1" in out
    assert "closed: 0" in out
    # only "<status>: <count>" lines: no hashes, no dates, no ticket ids
    lines = [line for line in out.splitlines() if line.strip()]
    assert len(lines) == 5
    for line in lines:
        code, _, count = line.partition(":")
        assert code in {"received", "discussing", "submitted_to_company", "answered", "closed"}
        assert count.strip().isdigit()


def test_no_hash_in_any_output(data_dir, capsys):
    digest = hashlib.sha256(TICKET.encode("utf-8")).hexdigest()
    for argv in (
        _argv(data_dir, "get", TICKET),
        _argv(data_dir, "set", TICKET, "closed"),
        _argv(data_dir, "stats"),
    ):
        assert main(argv) == 0
        captured = capsys.readouterr()
        assert digest not in captured.out + captured.err


def test_corrupt_database_is_one_line_exit_2(tmp_path, capsys):
    # A damaged tickets.sqlite3 must not raise a traceback.
    path = tmp_path / "data"
    path.mkdir()
    (path / TICKET_DB_NAME).write_bytes(b"this is definitely not sqlite")
    for argv in (
        _argv(path, "get", TICKET),
        _argv(path, "stats"),
        _argv(path, "set", TICKET, "closed"),
    ):
        assert main(argv) == 2
        err = capsys.readouterr().err
        lines = [line for line in err.splitlines() if line.strip()]
        assert len(lines) == 1  # exactly one line, no traceback
        assert "Traceback" not in err

"""app.storage.files and app.storage.queue: the plaintext outbox."""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
import uuid
from datetime import date, datetime
from pathlib import Path

import pytest

from app.jst import JST
from app.storage.feedback_issues import FeedbackIssueQueue
from app.storage.queue import ITEM_FIELDS, Outbox

DAY = date(2026, 12, 13)
ITEM = {
    "schema": 3,
    "ticket": "ABCD-EFGH-JKMN",
    "kind": "opinion",
    "category": "hours",
    "summary": "残業が多い。summary-marker-31",
    "lang": "ja",
    "date": "2026-12-13",
}
DATA = json.dumps(ITEM, ensure_ascii=False).encode()


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def outbox(tmp_path: Path) -> Outbox:
    return Outbox(tmp_path / "outbox")


def test_put_writes_a_private_uuid_named_json_file(outbox: Outbox) -> None:
    old = os.umask(0)  # the modes must not depend on it
    try:
        path = outbox.put(DATA, day=DAY)
    finally:
        os.umask(old)
    assert list(outbox.dir.iterdir()) == [path]
    assert path.suffix == ".json" and uuid.UUID(path.stem).version == 4
    assert path.read_bytes() == DATA
    assert mode(path) == 0o600 and mode(outbox.dir) == 0o700


def test_the_file_is_never_open_to_others_nor_seen_half_written(outbox, monkeypatch) -> None:
    seen = []
    real = os.replace

    def replace(src, dst):
        assert Path(src).suffix == ".tmp" and Path(src).parent == outbox.dir
        assert not Path(dst).exists()
        seen.append((mode(Path(src)), Path(src).read_bytes(), Path(src).stat().st_mtime))
        real(src, dst)

    def no_chmod(*_a, **_k):
        raise AssertionError("the file must be created 0600")

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "chmod", no_chmod)
    outbox.put(DATA, day=DAY)
    assert seen == [(0o600, DATA, datetime(2026, 12, 13, tzinfo=JST).timestamp())]


def test_file_time_is_midnight_jst_of_the_opinions_date(outbox: Outbox) -> None:
    for day in (DAY, date(2027, 1, 1)):
        stat_ = outbox.put(DATA, day=day).stat()
        assert stat_.st_mtime == datetime(day.year, day.month, day.day, tzinfo=JST).timestamp()
        assert stat_.st_mtime_ns % 10**9 == 0


@pytest.mark.parametrize(
    "data",
    [
        b"raw text",
        b"[]",
        json.dumps(ITEM | {"degraded": False}).encode(),
        json.dumps(ITEM | {"session": "x"}).encode(),
        json.dumps({k: v for k, v in ITEM.items() if k != "date"}).encode(),
        json.dumps(ITEM | {"kind": "feedback"}).encode(),
    ],
)
def test_put_refuses_anything_but_an_opinion(outbox: Outbox, data: bytes) -> None:
    with pytest.raises(ValueError):
        outbox.put(data, day=DAY)
    assert list(outbox.dir.iterdir()) == []
    assert set(ITEM) == ITEM_FIELDS


@pytest.mark.parametrize("failing", ["fsync", "utime", "replace"])
def test_a_failed_write_leaves_nothing_behind(outbox: Outbox, monkeypatch, failing) -> None:
    def full(*_a, **_k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, failing, full)
    with pytest.raises(OSError):
        outbox.put(DATA, day=DAY)
    assert list(outbox.dir.iterdir()) == []


@pytest.mark.parametrize("make", [Outbox, FeedbackIssueQueue])
def test_leftovers_of_a_crash_are_deleted_at_start(tmp_path: Path, caplog, make) -> None:
    folder = tmp_path / "queue"
    folder.mkdir(mode=0o755)
    done = folder / f"{uuid.uuid4()}.json"
    done.write_bytes(DATA)
    (folder / "tmpabc123.tmp").write_bytes(DATA[:40])
    with caplog.at_level(logging.INFO):
        make(folder)
    assert list(folder.iterdir()) == [done]
    assert mode(folder) == 0o700
    assert "storage.leftover_removed" in caplog.text
    assert "tmpabc123" not in caplog.text and str(tmp_path) not in caplog.text

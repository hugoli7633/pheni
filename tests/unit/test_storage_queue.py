"""Tests for app.storage.queue (encrypted outbox + uploader)."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.storage.queue import AGE_MAGIC, EncryptedOutbox, Uploader

FAKE_CIPHERTEXT = AGE_MAGIC + b"\n-> X25519 fake\ncontents\n"


@pytest.fixture
def outbox(tmp_path: Path) -> EncryptedOutbox:
    return EncryptedOutbox(tmp_path / "outbox")


def test_put_writes_uuid_named_age_file(outbox: EncryptedOutbox) -> None:
    path = outbox.put(FAKE_CIPHERTEXT)
    assert path.parent == outbox.dir
    assert path.name.endswith(".age")
    assert len(path.stem) == 32  # uuid4 hex
    assert path.read_bytes() == FAKE_CIPHERTEXT
    assert outbox.pending() == [path]


def test_put_refuses_plaintext(outbox: EncryptedOutbox) -> None:
    with pytest.raises(ValueError):
        outbox.put(b"plain text, not age ciphertext")
    assert outbox.pending() == []
    assert list(outbox.dir.iterdir()) == []  # no leftover temp files


def test_pending_sorted_and_mark_uploaded_deletes(outbox: EncryptedOutbox) -> None:
    first = outbox.put(FAKE_CIPHERTEXT)
    second = outbox.put(FAKE_CIPHERTEXT)
    assert outbox.pending() == sorted([first, second])

    outbox.mark_uploaded(first)
    assert outbox.pending() == [second]
    assert not first.exists()

    # Marking an already-deleted file is a no-op.
    outbox.mark_uploaded(first)


def test_uploader_uploads_all(outbox: EncryptedOutbox) -> None:
    outbox.put(FAKE_CIPHERTEXT)
    outbox.put(FAKE_CIPHERTEXT)
    seen: list[Path] = []

    def upload_fn(path: Path) -> None:
        seen.append(path)

    assert Uploader().run_once(outbox, upload_fn) == 2
    assert len(seen) == 2
    assert outbox.pending() == []


def test_failed_upload_keeps_file_and_continues(outbox: EncryptedOutbox) -> None:
    keep = outbox.put(FAKE_CIPHERTEXT)
    drop = outbox.put(FAKE_CIPHERTEXT)

    def upload_fn(path: Path) -> None:
        if path == keep:
            raise RuntimeError("rclone exploded")

    assert Uploader().run_once(outbox, upload_fn) == 1
    assert outbox.pending() == [keep]
    assert keep.read_bytes() == FAKE_CIPHERTEXT
    assert not drop.exists()

    # A later run succeeds and drains the queue.
    assert Uploader().run_once(outbox, lambda _p: None) == 1
    assert outbox.pending() == []

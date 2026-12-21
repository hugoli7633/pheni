"""Local outbox for age-encrypted files awaiting upload (PROJECT_SPEC.md §6).

Only ciphertext may reach disk: put() refuses anything that is not an age
file. Upload failures keep the file so it can be retried later.
"""

from __future__ import annotations

import os
import tempfile
import uuid
from collections.abc import Callable
from datetime import date, datetime, time
from pathlib import Path

from app.storage.feedback_issues import JST

AGE_MAGIC = b"age-encryption.org/v1"

UploadFn = Callable[[Path], object]


class EncryptedOutbox:
    """A directory of encrypted files waiting to be uploaded."""

    def __init__(self, dir: Path) -> None:
        self._dir = Path(dir)
        self._dir.mkdir(parents=True, exist_ok=True)

    @property
    def dir(self) -> Path:
        return self._dir

    def put(self, ciphertext: bytes, *, day: date) -> Path:
        """Atomically write ciphertext as <uuid4hex>.age and return its path.

        The file's modification time is set to 00:00 JST of ``day`` (the date
        inside the ciphertext), so the file, like its content, carries a date
        only. deploy/macos/run-upload.sh relies on this to upload whole days.

        Raises ValueError if the data is not age ciphertext, so plaintext can
        never reach disk through this queue.
        """
        if not ciphertext.startswith(AGE_MAGIC):
            raise ValueError("only age ciphertext can be queued")
        fd, tmp_name = tempfile.mkstemp(dir=self._dir, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(ciphertext)
            # Before the rename: the queue never holds a file with another time.
            midnight = datetime.combine(day, time.min, tzinfo=JST).timestamp()
            os.utime(tmp_name, (midnight, midnight))
            final = self._dir / f"{uuid.uuid4().hex}.age"
            os.replace(tmp_name, final)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return final

    def pending(self) -> list[Path]:
        """All queued files, oldest first by name."""
        return sorted(self._dir.glob("*.age"))

    def mark_uploaded(self, path: Path) -> None:
        """A file has been uploaded successfully; remove it from the queue."""
        path.unlink(missing_ok=True)


class Uploader:
    """Drains an outbox with an injected upload function (rclone later)."""

    def run_once(self, outbox: EncryptedOutbox, upload_fn: UploadFn) -> int:
        """Try to upload every pending file once.

        On success the file is marked uploaded; on exception the file is kept
        for a later retry and the loop continues. Returns the number of files
        uploaded in this run.
        """
        uploaded = 0
        for path in outbox.pending():
            try:
                upload_fn(path)
            except Exception:  # noqa: S112 - keep the file for a later retry
                continue
            outbox.mark_uploaded(path)
            uploaded += 1
        return uploaded

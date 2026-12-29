"""Small private files (0600 in a 0700 folder), used by the opinion outbox and
the feedback queue (PROJECT_SPEC.md §6).

A file appears under its final name only when it is complete and on disk. Its
name is random and its time is 00:00 JST of a day, so neither tells when the
member was here.
"""

from __future__ import annotations

import logging
import os
import tempfile
import uuid
from datetime import date, datetime, time
from pathlib import Path

from app.jst import JST
from app.logs import log_event

logger = logging.getLogger("app.storage")


def open_private_dir(path: Path) -> None:
    """Create ``path`` (or tighten it) to 0700 and delete what a crash in the
    middle of :func:`write_private` may have left there."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    for leftover in path.glob("*.tmp"):
        leftover.unlink(missing_ok=True)
        log_event(logger, "storage.leftover_removed")


def write_private(folder: Path, data: bytes, *, day: date) -> Path:
    """Write ``data`` to ``folder/<uuid4>.json`` atomically, or raise and
    leave nothing behind."""
    fd, tmp_name = tempfile.mkstemp(dir=folder, suffix=".tmp")  # created 0600
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            # Before the rename: the folder never holds an item with another time.
            midnight = datetime.combine(day, time.min, tzinfo=JST).timestamp()
            os.utime(tmp_name, (midnight, midnight))
            os.fsync(handle.fileno())
        final = folder / f"{uuid.uuid4()}.json"
        os.replace(tmp_name, final)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return final

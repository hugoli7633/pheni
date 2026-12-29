"""Local outbox: confirmed opinions waiting for the upload (PROJECT_SPEC.md §6).

The upload itself is deploy/macos/run-upload.sh (rclone); the app only writes.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from app.storage.files import open_private_dir, write_private

# The only fields of an item (PROJECT_SPEC.md §1.4). ``pheni summarize`` reads
# exactly these; tests/privacy/_disk.py allows nothing else.
ITEM_FIELDS = frozenset({"schema", "ticket", "kind", "category", "summary", "lang", "date"})


class Outbox:
    """``<data dir>/outbox/<uuid4>.json``: one confirmed opinion per file."""

    def __init__(self, dir: Path) -> None:
        self._dir = Path(dir)
        open_private_dir(self._dir)

    @property
    def dir(self) -> Path:
        return self._dir

    def put(self, data: bytes, *, day: date) -> Path:
        """Write one item (JSON). The file's modification time is 00:00 JST of
        ``day`` (the date in the item): deploy/macos/run-upload.sh relies on
        this to upload whole days.

        Raises ValueError for anything but an opinion with exactly
        :data:`ITEM_FIELDS`, so nothing else can get here by mistake.
        """
        item = json.loads(data)
        if not isinstance(item, dict) or set(item) != ITEM_FIELDS or item["kind"] != "opinion":
            raise ValueError("not an opinion item")
        return write_private(self._dir, data, day=day)

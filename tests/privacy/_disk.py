"""What the server may leave on disk, checked file by file (PROTECTED: see CLAUDE.md).

Constraint 4: the only member content on disk is a summary the member
confirmed, as an item in ``<data dir>/outbox``. An item is either

* plaintext JSON whose keys are a subset of :data:`PLAIN_KEYS`, each in its
  exact format, with a Japan-time date and nothing finer; or
* (transition) valid age ciphertext, only while the app still has its
  encryption module, holding such an item for this test's own key.

Everything else fails: an unknown key, an unknown file, a file name that is
not a random UUID, a modification time other than 00:00 Japan time of the
item's date, a mode other than 0600, or a text the member did not confirm.

TRANSITION: every line marked with that word goes once the plaintext storage
is on main and the age branch can be dropped.
"""

from __future__ import annotations

import builtins
import importlib.util
import io
import json
import os
import re
import sqlite3
import uuid
from collections.abc import Collection, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app.task.categories import load_categories

from ._flows import FEEDBACK_QUEUE_DIR, files_under, leaked

try:  # TRANSITION: the dependency goes away together with the encryption
    import pyrage
    from pyrage import x25519
except ImportError:
    pyrage = None

JST = timezone(timedelta(hours=9))
AGE_MAGIC = b"age-encryption.org/v1"  # TRANSITION
SQLITE_MAGIC = b"SQLite format 3\x00"
TICKET_DB = "tickets.sqlite3"
OUTBOX = "outbox"

# The only keys of a plaintext item. Adding one must be a reviewed change here.
PLAIN_KEYS = frozenset({"schema", "ticket", "kind", "category", "summary", "lang", "date"})
REQUIRED_KEYS = frozenset({"kind", "summary", "date"})
AGE_KEYS = PLAIN_KEYS | {"degraded"}  # TRANSITION: inside the ciphertext only
TICKET_FORMAT = re.compile(r"[2-9A-HJKMNP-Z]{4}(?:-[2-9A-HJKMNP-Z]{4}){2}")
DATE_FORMAT = re.compile(r"\d{4}-\d{2}-\d{2}")
MAX_SUMMARY = 1200

# TRANSITION: does this app still encrypt? Decided by the code, never by what
# is found on disk, so a plaintext app cannot fall back to "looks like age".
APP_ENCRYPTS = importlib.util.find_spec("app.storage.crypto") is not None

# A production env file may still hold this setting after the encryption is
# gone; the app must start with it (and ignore it).
STALE_RECIPIENT = "age1" + "q" * 58


class Identity:
    """TRANSITION: the representative's key for this test (memory only)."""

    def __init__(self) -> None:
        self.key = x25519.Identity.generate() if pyrage is not None else None

    @property
    def recipient(self) -> str:
        return str(self.key.to_public()) if self.key is not None else STALE_RECIPIENT

    def configure(self, monkeypatch: pytest.MonkeyPatch) -> Identity:
        """Real storage, configured as in production."""
        monkeypatch.setenv("PHENI_AGE_RECIPIENTS", self.recipient)
        monkeypatch.delenv("PHENI_DEV_FAKE_STORAGE", raising=False)
        return self


@pytest.fixture
def identity(monkeypatch: pytest.MonkeyPatch) -> Identity:
    return Identity().configure(monkeypatch)


# ---------------------------------------------------------------- one item


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    assert len(set(keys)) == len(keys), f"duplicate keys {sorted(keys)}"
    return dict(pairs)


def _check_fields(item: Any, allowed: frozenset[str], confirmed: Collection[str]) -> None:
    assert isinstance(item, dict), "not a JSON object"
    unknown = set(item) - allowed
    assert not unknown, f"fields that must not be saved: {sorted(unknown)}"
    assert set(item) >= REQUIRED_KEYS, f"missing fields: {sorted(REQUIRED_KEYS - set(item))}"
    if "schema" in item:
        assert type(item["schema"]) is int and 1 <= item["schema"] <= 99, "schema: small integer"
    if "ticket" in item:
        assert isinstance(item["ticket"], str) and TICKET_FORMAT.fullmatch(item["ticket"]), (
            "ticket: not a ticket id"
        )
    if item.get("category") is not None:
        assert item["category"] in load_categories().ids, "category: not a known id"
    if "lang" in item:
        assert item["lang"] in ("ja", "zh"), "lang: not ja / zh"
    assert isinstance(item["date"], str) and DATE_FORMAT.fullmatch(item["date"]), (
        "date: only YYYY-MM-DD, no time of day"
    )
    try:
        date.fromisoformat(item["date"])
    except ValueError as e:
        raise AssertionError("date: no such day") from e
    assert isinstance(item["summary"], str) and 0 < len(item["summary"]) <= MAX_SUMMARY, (
        "summary: not a text"
    )
    assert item["summary"] in confirmed, "summary: not a text the member confirmed"


def check_item(data: bytes, ident: Identity, confirmed: Collection[str]) -> dict[str, Any]:
    """The item in ``data``, or AssertionError if it may not be on disk."""
    if data.startswith(AGE_MAGIC):  # TRANSITION: this branch
        assert APP_ENCRYPTS and ident.key is not None, "age data from an app that has no age"
        try:
            plaintext = pyrage.decrypt(data, [ident.key])
        except pyrage.DecryptError as e:
            raise AssertionError("not valid age ciphertext for the representative's key") from e
        item = json.loads(plaintext, object_pairs_hook=_no_duplicate_keys)
        _check_fields(item, AGE_KEYS, confirmed)
        assert item["kind"] in ("opinion", "feedback")
        return item
    try:
        item = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except ValueError as e:
        raise AssertionError(f"not an allowlisted item: {data[:40]!r}") from e
    _check_fields(item, PLAIN_KEYS, confirmed)
    assert item["kind"] == "opinion", "only opinions are kept in the outbox"
    return item


def check_file(path: Path, ident: Identity, confirmed: Collection[str]) -> dict[str, Any]:
    """:func:`check_item`, plus the file's own name, time, mode and folder."""
    data = path.read_bytes()
    item = check_item(data, ident, confirmed)
    encrypted = data.startswith(AGE_MAGIC)  # TRANSITION
    assert path.suffix == (".age" if encrypted else ".json"), f"unexpected file name {path.name}"
    _check_random_name(path)
    st = path.stat()
    midnight = datetime.combine(date.fromisoformat(item["date"]), datetime.min.time(), tzinfo=JST)
    assert st.st_mtime_ns == int(midnight.timestamp()) * 10**9, (
        "the file time is not 00:00 Japan time of the item's date"
    )
    assert st.st_mode & 0o777 == 0o600, f"{path.name} is not 0600"
    if not encrypted:  # TRANSITION: always
        assert path.parent.stat().st_mode & 0o777 == 0o700, "the outbox is not 0700"
    return item


def _check_random_name(path: Path) -> None:
    try:
        name = uuid.UUID(path.stem)
    except ValueError as e:
        raise AssertionError(f"file name is not a random UUID: {path.name}") from e
    assert name.version == 4, f"file name is not a random (v4) UUID: {path.name}"


def saved_items(
    data_dir: Path, ident: Identity, confirmed: Collection[str]
) -> list[dict[str, Any]]:
    """Every item in the outbox, each one checked."""
    outbox = data_dir / OUTBOX
    return [check_file(p, ident, confirmed) for p in files_under(outbox)] if outbox.exists() else []


# ---------------------------------------------------------------- all writes


class DiskWatch:
    """Records every path opened for writing, and snapshots files before they
    are renamed or deleted (so a transient file is caught too)."""

    _WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.written: list[Path] = []
        self.transient: list[tuple[Path, bytes]] = []
        # (path, permission bits) of every file created by open() / os.open().
        self.created: list[tuple[Path, int]] = []
        real_open = builtins.open
        real_os_open = os.open
        real_connect = sqlite3.connect

        def guarded_open(file, mode="r", *a, **k):  # type: ignore[no-untyped-def]
            if isinstance(file, str | bytes | os.PathLike) and any(c in mode for c in "wax+"):
                self.written.append(Path(os.fsdecode(file)))
                self.created.append((Path(os.fsdecode(file)), 0o666))
            return real_open(file, mode, *a, **k)

        def guarded_os_open(path, flags, mode=0o777, **k):  # type: ignore[no-untyped-def]
            if flags & self._WRITE_FLAGS:
                self.written.append(Path(os.fsdecode(path)))
            if flags & os.O_CREAT:
                self.created.append((Path(os.fsdecode(path)), mode))
            return real_os_open(path, flags, mode, **k)

        def guarded_connect(database, *a, **k):  # type: ignore[no-untyped-def]
            if isinstance(database, str | bytes | os.PathLike):
                self.written.append(Path(os.fsdecode(database)))
            return real_connect(database, *a, **k)

        def snapshot(real):  # type: ignore[no-untyped-def]
            def wrapper(src, *a, **k):  # type: ignore[no-untyped-def]
                p = Path(os.fsdecode(src))
                if p.is_file():
                    self.transient.append((p, p.read_bytes()))
                return real(src, *a, **k)

            return wrapper

        monkeypatch.setattr(builtins, "open", guarded_open)
        monkeypatch.setattr(io, "open", guarded_open)
        monkeypatch.setattr(os, "open", guarded_os_open)
        monkeypatch.setattr(sqlite3, "connect", guarded_connect)
        for name in ("replace", "rename", "unlink", "remove"):
            monkeypatch.setattr(os, name, snapshot(getattr(os, name)))


def _check_feedback_item(data: bytes, confirmed: Collection[str]) -> None:
    """The public-feedback queue (owner decision 2026-12-16): exactly
    {"lang", "text"} with a confirmed, anonymised feedback summary."""
    item = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    assert set(item) == {"lang", "text"}, f"unexpected feedback keys {sorted(item)}"
    assert item["text"] in confirmed, "not a confirmed feedback summary"
    assert item["lang"] in ("ja", "zh")


def assert_disk_is_clean(
    root: Path,
    ident: Identity,
    *,
    confirmed: Collection[str],
    feedback: Collection[str] = (),
    needles: Sequence[str],
    watch: DiskWatch | None = None,
    also_allowed: Collection[str] = (),
) -> None:
    """Every file under ``root`` (and every transient one ``watch`` saw) is an
    allowed item, a feedback item or the ticket index, and nothing else.

    ``needles`` must not appear anywhere: not in a path, not in a file, not in
    any field of an item other than its confirmed text and its own ticket.
    ``also_allowed``: names directly in the data dir that another test covers
    (still searched for needles).
    """
    data_dir = root / "data"

    def check(path: Path, data: bytes, *, transient: bool) -> None:
        where = f"{'transient ' if transient else ''}{path}"
        assert not leaked(str(path.relative_to(root)), needles), f"needle in the path {where}"
        if path.parent == data_dir / OUTBOX:
            if transient:
                assert path.suffix in (".tmp", ".json", ".age"), where
                item = check_item(data, ident, confirmed)
            else:
                item = check_file(path, ident, confirmed)
            rest = {k: v for k, v in item.items() if k not in ("summary", "ticket")}
            data = json.dumps(rest, ensure_ascii=False).encode("utf-8")
        elif path.parent == data_dir / FEEDBACK_QUEUE_DIR:
            _check_feedback_item(data, feedback)
            if transient:
                assert path.suffix in (".tmp", ".json"), where
            else:
                assert path.suffix == ".json", where
                _check_random_name(path)
                assert path.stat().st_mode & 0o777 == 0o600, f"{where} is not 0600"
                if not APP_ENCRYPTS:  # TRANSITION: always
                    seconds = path.stat().st_mtime_ns / 10**9
                    when = datetime.fromtimestamp(seconds, JST)
                    assert when.time() == datetime.min.time(), f"{where}: a time of day"
            return
        elif path.parent == data_dir and path.name in also_allowed:
            pass
        elif not (transient and not data):
            # The ticket index, and SQLite's own journal next to it.
            assert path.parent == data_dir and path.name.startswith(TICKET_DB), (
                f"unexpected file {where}: {data[:40]!r}"
            )
            assert path.name != TICKET_DB or data.startswith(SQLITE_MAGIC), where
        found = leaked(data, needles)
        assert not found, f"{found} in {where}"

    for path in files_under(root):
        check(path, path.read_bytes(), transient=False)
    if watch is None:
        return
    for path, data in watch.transient:
        check(path, data, transient=True)
    resolved = root.resolve()
    for path in watch.written:
        p = path if path.is_absolute() else Path.cwd() / path
        assert p.resolve().is_relative_to(resolved), f"write outside the sandbox: {path}"
    for path, mode in watch.created:
        if path.parent.name in (OUTBOX, FEEDBACK_QUEUE_DIR):
            assert mode == 0o600, f"{path.name} was created with mode {mode:o}, not 0600"

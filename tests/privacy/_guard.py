"""Helpers for privacy tests of the Guard harness (PROTECTED: see CLAUDE.md).

Runs the real web app with the real :class:`app.guard.GuardChain` wired in
(control.json read from the data dir, fake clock), plus a recorder of every
attempt to write to disk.
"""

from __future__ import annotations

import builtins
import contextlib
import io
import os
import sqlite3
import tempfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from app.guard import GuardChain, GuardLimits
from app.guard.control import CONTROL_FILE, ControlSource
from app.guard.limits import RateLimits

from ._flows import Browser, FakeClock, leaked, running_app
from ._util import deep_strings

# Off-topic requests (rule based, never reach the LLM). They carry the
# "pvmark" marker, so NEEDLES in _flows catches any leak of them.
OFF_TOPIC = {"ja": "冗談を言ってよ pvmark-off-ja", "zh": "讲个笑话吧 pvmark-off-zh"}
BINARY = "pvmark-bin abc\x00def"
SID_COOKIE = "pheni_sid"


def limits(**sections: Any) -> GuardLimits:
    """Spec defaults, but no per-session rate limit unless asked for (the
    scripted flows post faster than one message per 3 s of fake time)."""
    base = {"rate": RateLimits(per_session_seconds_between_messages=0)}
    return replace(GuardLimits(), **{**base, **sections})


@contextlib.contextmanager
def guarded_app(
    data_dir: Path,
    llm: Any,
    *,
    clock: FakeClock | None = None,
    guard_clock: FakeClock | None = None,
    **kw: Any,
) -> Iterator[tuple[Browser, GuardChain]]:
    """The real app with the real guard. Limit sections (``rate=``,
    ``concurrency=``...) go to the guard, everything else to running_app."""
    sections = {k: kw.pop(k) for k in list(kw) if k in GuardLimits.__dataclass_fields__}
    gclock = guard_clock or FakeClock()
    guard = GuardChain(
        limits(**sections),
        control=ControlSource(data_dir, reread_s=0, clock=gclock),
        clock=gclock,
    )
    with running_app(data_dir, llm, clock=clock, guard=guard, **kw) as b:
        yield b, guard


def set_control(data_dir: Path, text: str) -> None:
    """Write control.json as the operator's CLI would (test side, not the app)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / CONTROL_FILE).write_text(text, encoding="utf-8")


def sid_of(b: Browser) -> str:
    sid = b.c.cookies.get(SID_COOKIE)
    assert sid, "no session cookie"
    return sid


def content_in(needles: tuple[str, ...] | list[str], *objs: object) -> list[str]:
    found: set[str] = set()
    for obj in objs:
        for s in deep_strings(obj):
            found.update(leaked(s, needles))
    return sorted(found)


class WriteRecorder:
    """Records (does not block) every attempt to open a file for writing, to
    open a database, or to make a temp file, so a write the app swallows in
    an ``except`` is still seen. Snapshots files before rename / delete so a
    transient file is caught too."""

    _WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.written: list[Path] = []
        self.transient: list[tuple[Path, bytes]] = []
        real_open = builtins.open
        real_os_open = os.open
        real_connect = sqlite3.connect
        real_ntf = tempfile.NamedTemporaryFile
        real_mkstemp = tempfile.mkstemp

        def rec_open(file, mode="r", *a, **k):  # type: ignore[no-untyped-def]
            if isinstance(file, str | bytes | os.PathLike) and any(c in mode for c in "wax+"):
                self.written.append(Path(os.fsdecode(file)))
            return real_open(file, mode, *a, **k)

        def rec_os_open(path, flags, *a, **k):  # type: ignore[no-untyped-def]
            if flags & self._WRITE_FLAGS:
                self.written.append(Path(os.fsdecode(path)))
            return real_os_open(path, flags, *a, **k)

        def rec_connect(database, *a, **k):  # type: ignore[no-untyped-def]
            self.written.append(Path(os.fsdecode(database)) if database else Path("<sqlite>"))
            return real_connect(database, *a, **k)

        def rec_ntf(*a, **k):  # type: ignore[no-untyped-def]
            f = real_ntf(*a, **k)
            self.written.append(Path(os.fsdecode(f.name)))
            return f

        def rec_mkstemp(*a, **k):  # type: ignore[no-untyped-def]
            fd, name = real_mkstemp(*a, **k)
            self.written.append(Path(os.fsdecode(name)))
            return fd, name

        def snapshot(real):  # type: ignore[no-untyped-def]
            def wrapper(src, *a, **k):  # type: ignore[no-untyped-def]
                p = Path(os.fsdecode(src))
                if p.is_file():
                    self.transient.append((p, p.read_bytes()))
                return real(src, *a, **k)

            return wrapper

        monkeypatch.setattr(builtins, "open", rec_open)
        monkeypatch.setattr(io, "open", rec_open)
        monkeypatch.setattr(os, "open", rec_os_open)
        monkeypatch.setattr(sqlite3, "connect", rec_connect)
        monkeypatch.setattr(tempfile, "NamedTemporaryFile", rec_ntf)
        monkeypatch.setattr(tempfile, "mkstemp", rec_mkstemp)
        for name in ("replace", "rename", "unlink", "remove"):
            monkeypatch.setattr(os, name, snapshot(getattr(os, name)))


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """cwd, HOME and every temp dir inside tmp_path, so a stray write lands
    where the test scans."""
    for name in ("cwd", "tmp", "home", "data"):
        (tmp_path / name).mkdir()
    monkeypatch.chdir(tmp_path / "cwd")
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(var, str(tmp_path / "tmp"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home" / ".config"))
    return tmp_path

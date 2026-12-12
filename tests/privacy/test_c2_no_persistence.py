"""Constraint 2: raw conversation lives only in memory and is destroyed on
end, idle timeout, max age, and shutdown."""

from __future__ import annotations

import builtins
import io
import os
import pathlib
import sqlite3
import tempfile

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.task import session_store
from app.task.session_store import InMemorySessionStore, SessionNotFound
from app.web.main import create_app

from ._util import deep_strings, imported_modules

TEXT = "我们部门每周加班超过二十小时 unique-convo-41c9"

ALLOWED_IMPORTS = {
    "__future__",
    "collections.abc",
    "dataclasses",
    "secrets",
    "threading",
    "time",
    "typing",
}


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _contains_text(store: InMemorySessionStore) -> bool:
    return any("unique-convo-41c9" in s for s in deep_strings(store))


def test_session_store_imports_nothing_that_can_persist():
    mods = imported_modules(pathlib.Path(session_store.__file__))
    assert mods <= ALLOWED_IMPORTS, f"unexpected imports: {sorted(mods - ALLOWED_IMPORTS)}"


@pytest.fixture
def no_disk(monkeypatch, tmp_path):
    """Make any filesystem / database write raise, and run in an empty cwd."""

    def boom(*_a, **_k):
        raise AssertionError("session store touched the filesystem")

    real_open = builtins.open

    def guarded_open(file, mode="r", *a, **k):
        if any(c in mode for c in "wax+"):
            boom()
        return real_open(file, mode, *a, **k)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)
    monkeypatch.setattr(os, "open", boom)
    monkeypatch.setattr(pathlib.Path, "write_text", boom)
    monkeypatch.setattr(pathlib.Path, "write_bytes", boom)
    monkeypatch.setattr(sqlite3, "connect", boom)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", boom)
    monkeypatch.setattr(tempfile, "mkstemp", boom)
    yield tmp_path
    assert os.listdir(tmp_path) == []


def test_full_lifecycle_never_touches_disk(no_disk):
    clock = FakeClock()
    store = InMemorySessionStore(idle_ttl_s=60, max_age_s=600, clock=clock)
    sid = store.create()
    store.append(sid, "user", TEXT)
    store.append(sid, "assistant", "收到")
    assert [m.text for m in store.messages(sid)] == [TEXT, "收到"]
    store.end(sid)
    other = store.create()
    store.append(other, "user", TEXT)
    clock.t += 61
    store.sweep()
    store.wipe_all()


def test_end_wipes_messages_immediately():
    store = InMemorySessionStore()
    sid = store.create()
    store.append(sid, "user", TEXT)
    held = store._sessions[sid]  # a stray reference elsewhere in the process
    assert store.end(sid)
    assert held.messages == []
    assert not _contains_text(store)
    with pytest.raises(SessionNotFound):
        store.messages(sid)


def test_idle_timeout_wipes_on_access():
    clock = FakeClock()
    store = InMemorySessionStore(idle_ttl_s=60, max_age_s=600, clock=clock)
    sid = store.create()
    store.append(sid, "user", TEXT)
    held = store._sessions[sid]
    clock.t += 61
    with pytest.raises(SessionNotFound):
        store.messages(sid)
    assert held.messages == []
    assert len(store) == 0


def test_sweep_wipes_idle_and_overage_sessions():
    clock = FakeClock()
    store = InMemorySessionStore(idle_ttl_s=60, max_age_s=100, clock=clock)
    idle = store.create()
    store.append(idle, "user", TEXT)
    busy = store.create()
    for _ in range(3):  # keeps it active...
        clock.t += 30
        store.append(busy, "user", TEXT)
    clock.t += 15  # ...but it is now past max age (105 > 100) while idle only 15s
    assert store.sweep() == 2
    assert len(store) == 0
    assert not _contains_text(store)


def test_active_session_survives_sweep():
    clock = FakeClock()
    store = InMemorySessionStore(idle_ttl_s=60, max_age_s=600, clock=clock)
    sid = store.create()
    store.append(sid, "user", TEXT)
    clock.t += 30
    assert store.sweep() == 0
    assert len(store.messages(sid)) == 1


def test_repr_never_contains_conversation():
    store = InMemorySessionStore()
    sid = store.create()
    store.append(sid, "user", TEXT)
    assert "unique-convo" not in repr(store)
    assert "unique-convo" not in repr(store._sessions[sid])
    assert sid not in repr(store._sessions[sid])


def test_app_shutdown_wipes_all_sessions():
    store = InMemorySessionStore()
    app = create_app(Settings(commit_sha="abcdef1"), session_store=store)
    with TestClient(app):
        sid = store.create()
        store.append(sid, "user", TEXT)
        held = store._sessions[sid]
    assert len(store) == 0
    assert held.messages == []


def test_app_wires_in_memory_store_with_configured_timeouts():
    app = create_app(Settings(commit_sha="abcdef1", session_idle_ttl_s=5, session_max_age_s=9))
    store = app.state.sessions
    assert type(store) is InMemorySessionStore
    assert store._idle_ttl_s == 5 and store._max_age_s == 9

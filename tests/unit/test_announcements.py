"""Unit tests for the announcements banner (app/web/announcements.py)."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader
from pytest import LogCaptureFixture

from app.web import announcements as ann

TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "app" / "web" / "templates"

T0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)


def _write(path: Path, items: list[dict]) -> None:
    path.write_text(yaml.safe_dump({"announcements": items}, allow_unicode=True), encoding="utf-8")


def _item(**over: object) -> dict:
    base: dict = {
        "id": "test-window",
        "level": "info",
        "starts_at": T0.isoformat(),
        "ends_at": (T0 + timedelta(hours=1)).isoformat(),
        "text_ja": "ja text",
        "text_zh": "zh text",
    }
    base.update(over)
    return base


def test_active_window_is_half_open(tmp_path: Path) -> None:
    path = tmp_path / "announcements.yaml"
    _write(path, [_item()])
    board = ann.AnnouncementBoard(path)
    # starts_at is inclusive, ends_at is exclusive.
    assert board.active(T0, "ja") == [("info", "ja text")]
    assert board.active(T0 + timedelta(minutes=30), "ja") == [("info", "ja text")]
    assert board.active(T0 + timedelta(hours=1), "ja") == []
    assert board.active(T0 - timedelta(seconds=1), "ja") == []


def test_language_falls_back_when_one_text_is_empty(tmp_path: Path) -> None:
    path = tmp_path / "announcements.yaml"
    _write(path, [_item(text_zh="")])
    board = ann.AnnouncementBoard(path)
    assert board.active(T0, "ja") == [("info", "ja text")]
    assert board.active(T0, "zh") == [("info", "ja text")]  # falls back to ja
    _write(path, [_item(text_ja="   ")])
    board2 = ann.AnnouncementBoard(path)
    assert board2.active(T0, "ja") == [("info", "zh text")]
    assert board2.active(T0, "zh") == [("info", "zh text")]


def test_malformed_yaml_degrades_to_empty_and_logs_error_code_only(
    tmp_path: Path, caplog: LogCaptureFixture
) -> None:
    path = tmp_path / "announcements.yaml"
    # Unclosed flow sequence -> YAML syntax error.
    path.write_text("announcements:\n  - id: SECRET-TOKEN\n   bad: [", encoding="utf-8")
    with caplog.at_level(logging.INFO):
        board = ann.AnnouncementBoard(path)
    assert board.active(T0, "ja") == []
    codes = [getattr(r, "pheni_fields", {}).get("error_code") for r in caplog.records]
    assert "ANNOUNCEMENTS_UNREADABLE" in codes
    # Privacy: the event log must never carry the file's text.
    assert "SECRET-TOKEN" not in caplog.text


def test_schema_violation_degrades_to_empty(tmp_path: Path, caplog: LogCaptureFixture) -> None:
    path = tmp_path / "announcements.yaml"
    _write(path, [_item(level="urgent", starts_at="2026-01-01T00:00:00")])  # bad level, naive ts
    with caplog.at_level(logging.INFO):
        board = ann.AnnouncementBoard(path)
    assert board.active(T0, "ja") == []
    codes = [getattr(r, "pheni_fields", {}).get("error_code") for r in caplog.records]
    assert "ANNOUNCEMENTS_INVALID" in codes


def test_reloads_on_mtime_change_but_at_most_every_interval(tmp_path: Path) -> None:
    path = tmp_path / "announcements.yaml"
    _write(path, [_item(text_ja="first")])
    now = [1000.0]
    board = ann.AnnouncementBoard(path, clock=lambda: now[0])
    assert board.active(T0, "ja") == [("info", "first")]
    _write(path, [_item(text_ja="second")])
    os.utime(path, (now[0], now[0] + 50))  # force a distinct, newer mtime
    # Within the 10 s window: no reload, even though the file changed.
    assert board.active(T0, "ja") == [("info", "first")]
    # Past the window: the change is picked up.
    now[0] += 11
    assert board.active(T0, "ja") == [("info", "second")]
    # And the new state sticks (mtime recorded again).
    assert board.active(T0, "ja") == [("info", "second")]


def _render(items: list[tuple[str, str]], *, register_global: bool = True) -> str:
    env = Environment(loader=FileSystemLoader(TEMPLATES_DIR), autoescape=True)
    if register_global:
        env.globals["announcements_active"] = lambda lang: items
    return env.get_template("_announcements.html").render(
        lang="ja", t={"announcements": {"region": "region-label"}}
    )


def test_template_escapes_text_and_sets_role_and_class_per_level() -> None:
    html = _render([("info", "<script>alert('x')</script>"), ("critical", "b & c")])
    # HTML in the text is escaped (autoescape, no |safe).
    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html
    assert "b &amp; c" in html
    assert 'class="announcement announcement-info"' in html
    assert 'role="status"' in html
    assert 'class="announcement announcement-critical"' in html
    assert 'role="alert"' in html
    assert 'aria-label="region-label"' in html


def test_template_without_registered_global_renders_nothing() -> None:
    # Until app/web/main.py calls announcements.register(env), pages stay clean.
    html = _render([("info", "should not appear")], register_global=False)
    assert "should not appear" not in html
    assert "announcement" not in html


def test_register_exposes_a_callable_global() -> None:
    env = Environment(autoescape=True)
    ann.register(env)
    fn = env.globals["announcements_active"]
    assert callable(fn)
    # The shipped config/announcements.yaml is an empty list.
    assert fn("ja") == []
    assert fn("zh") == []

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


def test_data_dir_file_replaces_the_default_while_it_exists(tmp_path: Path) -> None:
    default, override = tmp_path / "default.yaml", tmp_path / "override.yaml"
    _write(default, [_item(text_ja="default")])
    now = [0.0]
    board = ann.AnnouncementBoard(default, override=override, clock=lambda: now[0])

    def shown() -> list[str]:
        now[0] += ann.RELOAD_INTERVAL_S
        return [text for _, text in board.active(T0, "ja")]

    assert shown() == ["default"]
    _write(override, [_item(text_ja="override")])
    os.utime(override, (1, 1))  # an older mtime than the default must not matter
    assert shown() == ["override"]
    _write(override, [])  # an empty list means no banner, not "use the default"
    assert shown() == []
    override.write_text("announcements: [", encoding="utf-8")  # malformed: no banner
    assert shown() == []
    override.unlink()
    assert shown() == ["default"]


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


# ------------------------------------------------------------- web level


def test_start_page_shows_active_announcement_escaped_and_hides_expired(
    tmp_path: Path,
) -> None:
    """The banner is registered in main.py and reaches the rendered page."""
    from fastapi.testclient import TestClient

    from app.config import load_settings
    from app.web.main import create_app

    # Real path from settings: the server's own file lives in PHENI_DATA_DIR.
    path = tmp_path / "data" / "announcements.yaml"
    path.parent.mkdir()
    _write(
        path,
        [
            # Active far outside any realistic "now"; text carries HTML that
            # must reach the page escaped (autoescape, no |safe).
            _item(
                id="active-window",
                starts_at="2000-01-01T00:00:00+00:00",
                ends_at="2100-01-01T00:00:00+00:00",
                level="critical",
                text_ja="<b>ただいま</b> 確認中 &  Mixed",
                text_zh="<b>正在检查</b> 中 & Mixed",
            ),
            _item(
                id="expired-window",
                starts_at="2000-01-01T00:00:00+00:00",
                ends_at="2001-01-01T00:00:00+00:00",
                text_ja="古い告知",
                text_zh="过期通知",
            ),
        ],
    )
    settings = load_settings(
        {
            "PHENI_COMMIT_SHA": "0" * 40,
            "PHENI_DATA_DIR": str(tmp_path / "data"),
            "PHENI_DEV_FAKE_STORAGE": "1",
        }
    )
    with TestClient(create_app(settings, llm=None), base_url="https://testserver") as client:
        ja = client.get("/", cookies={"pheni_lang": "ja"}).text
        zh = client.get("/", cookies={"pheni_lang": "zh"}).text

    # Active item: per-language text, escaped, critical -> role="alert".
    assert '<div class="announcement announcement-critical" role="alert">' in ja
    assert "&lt;b&gt;ただいま&lt;/b&gt; 確認中 &amp;  Mixed" in ja
    assert "<b>ただいま</b>" not in ja  # raw HTML must not survive
    assert "&lt;b&gt;正在检查&lt;/b&gt; 中 &amp; Mixed" in zh
    # Expired item: never rendered.
    assert "古い告知" not in ja and "过期通知" not in zh

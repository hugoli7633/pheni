"""Access-code layer (guard chain slot 1): hash file, reload, CLI, web gate."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import stat
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import load_settings
from app.guard import GuardChain, GuardLimits
from app.guard.access_code import (
    ACCESS_FILE,
    AccessCodeConfigError,
    AccessCodeFileError,
    AccessCodeLayer,
    AccessCodeSource,
    StaticAccessCode,
    generate_code,
    main,
    normalize_code,
    parse_access_file,
    read_access_file,
    rotate,
)
from app.guard.chain import GuardContext, build_guard
from app.guard.control import NORMAL, ControlFlags, ControlSource, StaticControl
from app.guard.limits import AccessCodeLimits, RateLimits
from app.storage.submit_hook import DevMemoryStorage
from app.web.main import create_app
from tests.unit.test_web_flow import (  # noqa: F401 - fixture
    RAW,
    RAW2,
    SHA,
    Browser,
    assert_clean_logs,
    logs,
    opinion_llm,
)

CODE = "kq7m-x4tr-9hzc"
CODE2 = "p3wd-6fne-a8vu"
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


class Clock:
    def __init__(self) -> None:
        self.t = 5000.0

    def __call__(self) -> float:
        return self.t


def view_of(html: str) -> str:
    marker = 'data-view="'
    i = html.index(marker) + len(marker)
    return html[i : html.index('"', i)]


@pytest.fixture
def capture() -> Iterator[io.StringIO]:
    from app.logs import configure_logging

    stream = io.StringIO()
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    configure_logging(level=logging.DEBUG, stream=stream)
    try:
        yield stream
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in saved[0]:
            root.addHandler(h)
        root.setLevel(saved[1])


# ---------------------------------------------------------------- hash file


def test_normalize_accepts_ime_and_formatting_variants():
    assert normalize_code("KQ7M-X4TR-9HZC") == normalize_code(CODE) == "kq7mx4tr9hzc"
    assert normalize_code("ｋｑ７ｍ　ｘ４ｔｒ－９ｈｚｃ") == "kq7mx4tr9hzc"  # full-width
    assert normalize_code(" kq7m x4tr 9hzc\n") == "kq7mx4tr9hzc"


def test_generate_is_human_friendly_and_random():
    codes = {generate_code() for _ in range(50)}
    assert len(codes) == 50
    for c in codes:
        assert len(c) == 14 and c.count("-") == 2
        assert not set(c) & set("01ilo")
        assert len(normalize_code(c)) == 12


def test_file_holds_only_a_salted_hash_and_is_private(tmp_path):
    rotate(tmp_path, CODE, grace_hours=24, now=T0)
    path = tmp_path / ACCESS_FILE
    text = path.read_text(encoding="utf-8")
    for form in (CODE, CODE.upper(), normalize_code(CODE)):
        assert form not in text
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    raw = json.loads(text)
    assert raw["version"] == 1 and raw["previous"] is None
    assert raw["current"]["kdf"] == "scrypt" and raw["current"]["n"] >= 2**14
    assert raw["current"]["set_at"] == "2026-12-01T09:00:00Z"
    # Same code set again elsewhere: different salt, different hash.
    other = tmp_path / "other"
    rotate(other, CODE, grace_hours=0, now=T0)
    raw2 = json.loads((other / ACCESS_FILE).read_text(encoding="utf-8"))
    assert raw2["current"]["salt"] != raw["current"]["salt"]
    assert raw2["current"]["hash"] != raw["current"]["hash"]
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []  # no temp left


def test_verify_and_grace_period(tmp_path):
    rotate(tmp_path, CODE, grace_hours=24, now=T0)
    cfg = read_access_file(tmp_path)
    assert cfg.verify(CODE, T0) and cfg.verify("KQ7M X4TR 9HZC", T0)
    assert not cfg.verify(CODE2, T0) and not cfg.verify("", T0)
    assert not cfg.verify("x" * 500, T0)

    later = T0 + timedelta(days=30)
    rotate(tmp_path, CODE2, grace_hours=24, now=later)
    cfg = read_access_file(tmp_path)
    assert cfg.verify(CODE2, later)
    assert cfg.verify(CODE, later + timedelta(hours=23))  # grace
    assert not cfg.verify(CODE, later + timedelta(hours=24, seconds=1))
    assert cfg.previous is not None and cfg.previous.set_at == T0

    rotate(tmp_path, CODE, grace_hours=0, now=later)  # no grace: old one dies at once
    cfg = read_access_file(tmp_path)
    assert cfg.previous is None and not cfg.verify(CODE2, later)


def test_rotate_rejects_weak_or_unchanged_codes(tmp_path):
    with pytest.raises(ValueError):
        rotate(tmp_path, "abc-12", grace_hours=24)
    rotate(tmp_path, CODE, grace_hours=24, now=T0)
    with pytest.raises(ValueError, match="already"):
        rotate(tmp_path, CODE.upper(), grace_hours=24, now=T0)


@pytest.mark.parametrize(
    "mutate, code",
    [
        (lambda d: "nope", "ACCESS_INVALID_JSON"),
        (lambda d: [], "ACCESS_NOT_OBJECT"),
        (lambda d: {**d, "version": 2}, "ACCESS_BAD_VERSION"),
        (lambda d: {**d, "code": "x"}, "ACCESS_UNKNOWN_KEY"),
        (lambda d: {**d, "current": {**d["current"], "kdf": "md5"}}, "ACCESS_BAD_KDF"),
        (lambda d: {**d, "current": {**d["current"], "n": 1000}}, "ACCESS_BAD_KDF_PARAMS"),
        (lambda d: {**d, "current": {**d["current"], "n": 2**22}}, "ACCESS_BAD_KDF_PARAMS"),
        (lambda d: {**d, "current": {**d["current"], "salt": "!!"}}, "ACCESS_BAD_SALT"),
        (lambda d: {**d, "current": {**d["current"], "hash": "AAAA"}}, "ACCESS_BAD_HASH"),
        (lambda d: {**d, "previous": d["current"]}, "ACCESS_PREVIOUS_NO_EXPIRY"),
    ],
)
def test_parse_is_strict(tmp_path, mutate, code):
    rotate(tmp_path, CODE, grace_hours=0, now=T0)
    good = json.loads((tmp_path / ACCESS_FILE).read_text(encoding="utf-8"))
    bad = mutate(good)
    data = bad.encode() if isinstance(bad, str) else json.dumps(bad).encode()
    with pytest.raises(AccessCodeFileError) as e:
        parse_access_file(data)
    assert e.value.code == code


def test_source_reloads_on_change_and_keeps_last_good(tmp_path, capture):
    clock = Clock()
    rotate(tmp_path, CODE, grace_hours=0, now=T0)
    src = AccessCodeSource(tmp_path, reread_s=5, clock=clock)
    src.load_strict()
    assert src.config().verify(CODE, T0)  # type: ignore[union-attr]

    rotate(tmp_path, CODE2, grace_hours=0, now=T0)
    assert src.config().verify(CODE, T0)  # type: ignore[union-attr]  # not re-checked yet
    clock.t += 5
    cfg = src.config()
    assert cfg is not None and cfg.verify(CODE2, T0) and not cfg.verify(CODE, T0)

    (tmp_path / ACCESS_FILE).write_text("{broken", encoding="utf-8")
    clock.t += 5
    assert src.config().verify(CODE2, T0)  # type: ignore[union-attr]  # last good kept
    (tmp_path / ACCESS_FILE).unlink()
    clock.t += 5
    assert src.config().verify(CODE2, T0)  # type: ignore[union-attr]
    out = capture.getvalue()
    assert "guard.access_code_changed" in out
    assert "guard.access_code_malformed" in out and "ACCESS_INVALID_JSON" in out
    assert "ACCESS_MISSING" in out


def test_source_without_file_has_no_config(tmp_path):
    src = AccessCodeSource(tmp_path, reread_s=0)
    assert src.config() is None
    with pytest.raises(AccessCodeFileError):
        src.load_strict()


# ---------------------------------------------------------------- layer


def _layer(tmp_path: Path, clock: Clock, admitted: set[str], limit: int = 30) -> AccessCodeLayer:
    rotate(tmp_path, CODE, grace_hours=0, now=T0)
    return AccessCodeLayer(
        StaticAccessCode(read_access_file(tmp_path)),
        is_admitted=lambda sid: sid in admitted,
        max_failures_per_minute=limit,
        clock=clock,
    )


def _ctx(action: str, cookie: str | None = None, flags: ControlFlags = NORMAL, **form: str):  # type: ignore[no-untyped-def]
    return GuardContext(
        request=None, action=action, form=form, now=0.0, flags=flags, cookie_sid=cookie
    )  # type: ignore[arg-type]


def test_layer_gates_everything_but_lang_and_abandon(tmp_path):
    layer = _layer(tmp_path, Clock(), {"in"})
    for action in ("view", "start", "message", "static_form", "confirm", "ticket"):
        d = run(layer.check(_ctx(action)))
        assert d is not None and d.view == "access_code" and d.error_code == "GUARD_ACCESS_REQUIRED"
        assert run(layer.check(_ctx(action, "in"))) is None
        assert run(layer.check(_ctx(action, "stranger"))) is not None
    assert run(layer.check(_ctx("view"))).status_code == 200  # type: ignore[union-attr]
    assert run(layer.check(_ctx("lang"))) is None
    assert run(layer.check(_ctx("abandon"))) is None


def test_layer_checks_code_and_throttles_globally(tmp_path, capture):
    clock = Clock()
    layer = _layer(tmp_path, clock, set(), limit=3)
    assert run(layer.check(_ctx("access", code=CODE))) is None
    for _ in range(3):
        d = run(layer.check(_ctx("access", code="wrong-code-xx")))
        assert d is not None and d.error_code == "GUARD_ACCESS_DENIED" and d.status_code == 403
    # Window full: even the right code is refused without being checked.
    d = run(layer.check(_ctx("access", code=CODE)))
    assert d is not None and d.error_code == "GUARD_ACCESS_THROTTLED"
    clock.t += 60
    assert run(layer.check(_ctx("access", code=CODE))) is None
    # Empty / oversized input counts as a failure without hashing.
    d = run(layer.check(_ctx("access", code="")))
    assert d is not None and d.error_code == "GUARD_ACCESS_DENIED"
    out = capture.getvalue()
    assert "guard.access_granted" in out and "guard.access_denied" in out
    assert "guard.access_throttled" in out and "duration_ms=" in out
    assert "wrong-code-xx" not in out and CODE not in out


def test_layer_without_config_refuses(tmp_path):
    layer = AccessCodeLayer(AccessCodeSource(tmp_path, reread_s=0), is_admitted=lambda s: True)
    d = run(layer.check(_ctx("access", code=CODE)))
    assert d is not None and d.error_code == "GUARD_ACCESS_UNAVAILABLE"


def test_chain_puts_access_code_in_slot_1(tmp_path):
    rotate(tmp_path, CODE, grace_hours=0, now=T0)
    g = GuardChain(access=StaticAccessCode(read_access_file(tmp_path)))
    assert [layer.name for layer in g.layers][:3] == ["control", "access_code", "session_rate"]
    assert [layer.name for layer in GuardChain().layers][1] == "session_rate"  # no source: off
    d = run(g.check_parts("start", {"entry": "opinion"}, "sid-1"))
    assert not d.allowed and d.error_code == "GUARD_ACCESS_REQUIRED"
    g.bind_admission(lambda sid: sid == "sid-1")
    assert run(g.check_parts("start", {"entry": "opinion"}, "sid-1")).allowed
    assert repr(g.layers[1]) == "AccessCodeLayer(<redacted>)"


def test_read_only_mode_still_lets_members_enter(tmp_path):
    rotate(tmp_path, CODE, grace_hours=0, now=T0)
    g = GuardChain(access=StaticAccessCode(read_access_file(tmp_path)))
    g.control.value = ControlFlags(read_only=True)  # type: ignore[union-attr]
    assert run(g.check_parts("access", {"code": CODE}, None)).allowed
    g.control.value = ControlFlags(maintenance=True)  # type: ignore[union-attr]
    assert not run(g.check_parts("access", {"code": CODE}, None)).allowed


# ---------------------------------------------------------------- startup


def _settings(tmp_path: Path, **env: str):  # type: ignore[no-untyped-def]
    return load_settings({"PHENI_COMMIT_SHA": SHA, "PHENI_DATA_DIR": str(tmp_path), **env})


def test_build_guard_requires_a_code_in_production(tmp_path):
    with pytest.raises(AccessCodeConfigError) as e:
        build_guard(_settings(tmp_path))
    assert "ACCESS_MISSING" in str(e.value)
    (tmp_path / ACCESS_FILE).write_text("{}", encoding="utf-8")
    with pytest.raises(AccessCodeConfigError):
        build_guard(_settings(tmp_path))
    rotate(tmp_path, CODE, grace_hours=0)
    g = build_guard(_settings(tmp_path))
    assert "access_code" in [layer.name for layer in g.layers]


def test_build_guard_dev_mode_without_code_disables_layer(tmp_path, capture):
    g = build_guard(_settings(tmp_path, PHENI_DEV_FAKE_STORAGE="1"))
    assert "access_code" not in [layer.name for layer in g.layers]
    out = capture.getvalue()
    assert "guard.access_code_disabled" in out
    rotate(tmp_path, CODE, grace_hours=0)  # dev mode with a code: enforced
    g = build_guard(_settings(tmp_path, PHENI_DEV_FAKE_STORAGE="1"))
    assert "access_code" in [layer.name for layer in g.layers]


def test_entrypoint_refuses_to_start_without_code(tmp_path, monkeypatch):
    from pyrage import x25519

    import app.__main__ as entry

    monkeypatch.setenv("PHENI_AGE_RECIPIENTS", str(x25519.Identity.generate().to_public()))
    monkeypatch.setenv("PHENI_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("PHENI_DEV_FAKE_STORAGE", raising=False)
    monkeypatch.setattr(entry, "configure_logging", lambda: None)
    served: list[object] = []
    monkeypatch.setattr(entry.uvicorn, "run", lambda *a, **k: served.append(a))
    with pytest.raises(SystemExit) as e:
        entry.main()
    assert served == [] and "access_code" in str(e.value.code)
    rotate(tmp_path, CODE, grace_hours=0)
    entry.main()
    assert len(served) == 1


# ---------------------------------------------------------------- CLI


class _Stdin(io.StringIO):
    def isatty(self) -> bool:
        return False


def test_cli_set_reads_stdin_and_prints_no_secret(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", _Stdin(CODE + "\n"))
    assert main(["--data-dir", str(tmp_path), "set"]) == 0
    out = capsys.readouterr()
    assert CODE not in out.out + out.err and normalize_code(CODE) not in out.out + out.err
    assert "access code: set" in out.out and "previous code: none" in out.out
    assert read_access_file(tmp_path).verify(CODE, datetime.now(UTC))

    monkeypatch.setattr("sys.stdin", _Stdin(CODE2 + "\n"))
    assert main(["--data-dir", str(tmp_path), "set", "--grace-hours", "2"]) == 0
    out = capsys.readouterr()
    assert "still accepted until" in out.out and CODE2 not in out.out + out.err

    assert main(["--data-dir", str(tmp_path), "show"]) == 0
    out = capsys.readouterr().out
    assert "set at:" in out and "grace period" in out
    assert CODE not in out and CODE2 not in out


def test_cli_set_uses_hidden_prompt_on_a_tty(tmp_path, monkeypatch, capsys):
    class Tty(_Stdin):
        def isatty(self) -> bool:
            return True

    answers = iter([CODE, CODE])
    monkeypatch.setattr("sys.stdin", Tty(""))
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert main(["--data-dir", str(tmp_path), "set"]) == 0
    answers = iter([CODE2, CODE2 + "x"])
    assert main(["--data-dir", str(tmp_path), "set"]) == 1  # mismatch: unchanged
    assert read_access_file(tmp_path).verify(CODE, datetime.now(UTC))
    out = capsys.readouterr()
    assert CODE not in out.out + out.err


def test_cli_set_refuses_short_code_and_has_no_code_argument(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", _Stdin("abc\n"))
    assert main(["--data-dir", str(tmp_path), "set"]) == 1
    assert not (tmp_path / ACCESS_FILE).exists()
    with pytest.raises(SystemExit):
        main(["--data-dir", str(tmp_path), "set", CODE])  # argv is not accepted
    assert not (tmp_path / ACCESS_FILE).exists()


def test_cli_refuses_without_a_data_dir(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PHENI_DATA_DIR", raising=False)
    monkeypatch.setattr("sys.stdin", _Stdin(CODE + "\n"))
    for cmd in ("set", "show"):
        assert main([cmd]) == 2
        out = capsys.readouterr()
        assert "--data-dir" in out.err and "access code: set" not in out.out
    assert main(["generate"]) == 0  # touches no file: needs no directory
    assert list(tmp_path.iterdir()) == []


def test_cli_prints_the_file_it_works_on(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PHENI_DATA_DIR", str(tmp_path / "env"))
    (tmp_path / "env").mkdir()
    monkeypatch.setattr("sys.stdin", _Stdin(CODE + "\n"))
    assert main(["set"]) == 0
    path = (tmp_path / "env").resolve() / ACCESS_FILE
    out = capsys.readouterr()
    assert f"written: {path}" in out.out and "does not exist" not in out.err
    assert main(["show"]) == 0
    assert f"file: {path}" in capsys.readouterr().out
    # --data-dir wins over the environment; ~ is expanded.
    monkeypatch.setattr("sys.stdin", _Stdin(CODE + "\n"))
    assert main(["--data-dir=~/new", "set"]) == 0
    out = capsys.readouterr()
    assert (tmp_path / "new" / ACCESS_FILE).exists() and "does not exist yet" in out.err


def test_cli_show_and_generate(tmp_path, capsys):
    assert main(["--data-dir", str(tmp_path), "show"]) == 1
    assert "not set" in capsys.readouterr().out
    assert main(["--data-dir", str(tmp_path), "generate"]) == 0
    out = capsys.readouterr()
    assert len(normalize_code(out.out.strip())) == 12
    assert not (tmp_path / ACCESS_FILE).exists()  # generate does not set


# ---------------------------------------------------------------- web


@pytest.fixture
def gated(tmp_path) -> Iterator[Any]:
    clients: list[TestClient] = []

    def factory(*, limit: int = 30, clock: Clock | None = None) -> tuple[Browser, GuardChain]:
        clock = clock or Clock()
        data_dir = tmp_path / "data"
        rotate(data_dir, CODE, grace_hours=0)
        limits = replace(
            GuardLimits(),
            rate=RateLimits(per_session_seconds_between_messages=0),
            access_code=AccessCodeLimits(max_failures_per_minute=limit, reread_seconds=0),
        )
        guard = GuardChain(
            limits,
            control=ControlSource(data_dir, reread_s=0, clock=clock),
            access=AccessCodeSource(data_dir, reread_s=0, clock=clock),
            clock=clock,
        )
        settings = load_settings(
            {
                "PHENI_COMMIT_SHA": SHA,
                "PHENI_DATA_DIR": str(data_dir),
                "PHENI_DEV_FAKE_STORAGE": "1",
            }
        )
        client = TestClient(
            create_app(settings, llm=opinion_llm(), guard=guard), base_url="https://testserver"
        )
        client.__enter__()
        clients.append(client)
        return Browser(client), guard

    yield factory
    for c in clients:
        c.__exit__(None, None, None)


def enter(b: Browser, code: str = CODE):  # type: ignore[no-untyped-def]
    b.get("/")
    return b.post("/access", {"code": code})


def test_new_visitor_sees_access_page_first(gated):
    b, _ = gated()
    r = b.get("/")
    assert r.status_code == 200 and view_of(r.text) == "access_code"
    assert 'class="error"' not in r.text
    assert "アクセスコード" in r.text and 'action="/access"' in r.text
    assert "style=" not in r.text and "<script>" not in r.text  # CSP: no inline
    # Nothing else works before the code.
    r = b.post("/start", {"entry": "opinion"})
    assert r.status_code == 403 and view_of(r.text) == "access_code"
    assert "pheni_sid" not in r.cookies


def test_wrong_code_is_generic_and_never_echoed(gated, logs):  # noqa: F811
    b, _ = gated()
    b.get("/")
    secret_try = "guess-zz9q-rawmark"
    r = b.post("/access", {"code": secret_try})
    assert r.status_code == 403 and view_of(r.text) == "access_code"
    assert "正しくありません" in r.text
    assert secret_try not in r.text and normalize_code(secret_try) not in r.text
    assert "pheni_sid" not in r.cookies
    out = logs.getvalue()
    assert "guard.access_denied" in out
    assert_clean_logs(out, secret_try, CODE)


def test_right_code_admits_and_full_flow_works(gated, logs):  # noqa: F811
    b, guard = gated()
    r = enter(b, "ＫＱ７Ｍ－Ｘ４ＴＲ－９ＨＺＣ")  # full-width, upper case: same code
    assert r.status_code == 200 and view_of(r.text) == "choose_entry"
    assert "pheni_sid" in r.cookies
    assert CODE not in r.text
    assert view_of(b.get("/").text) == "choose_entry"  # reload keeps the admission
    r = b.post("/start", {"entry": "opinion"})
    assert view_of(r.text) == "describe"
    r = b.post("/message", {"text": RAW})
    r = b.post("/message", {"text": RAW2})
    r = b.post("/confirm", {"action": "confirm"})
    assert view_of(r.text) == "ticket_issued"
    assert guard._sessions == {}
    # The session ended; the new one that replaced it is past the code.
    assert view_of(b.get("/").text) == "choose_entry"
    out = logs.getvalue()
    assert "guard.access_granted" in out
    assert_clean_logs(out, CODE)


def test_ticket_lookup_is_behind_the_code(gated):
    b, _ = gated()
    b.get("/")
    r = b.post("/start", {"entry": "status"})
    assert view_of(r.text) == "access_code"
    enter(b)
    r = b.post("/start", {"entry": "status"})
    assert view_of(r.text) == "ask_ticket"
    r = b.post("/ticket", {"ticket": "ABCD-EFGH-JKMN"})
    assert view_of(r.text) == "status_result"
    # A retry needs the admitted session as well.
    token = b.csrf
    b.c.cookies.clear()
    r = b.post("/ticket", {"ticket": "ABCD-EFGH-JKMN", "csrf": token or ""})
    assert r.status_code == 403 and view_of(r.text) == "access_code"


@pytest.mark.parametrize("lang", ["ja", "zh"])
@pytest.mark.parametrize("switch", ["pause_new_sessions", "read_only"])
def test_entry_choice_after_the_code_says_what_is_closed(gated, tmp_path, switch, lang):
    b, guard = gated()
    text = {
        "pause_new_sessions": {"ja": "受付を一時停止しています", "zh": "暂停受理新的请求"},
        "read_only": {"ja": "進捗確認のみ", "zh": "只能查询受理编号"},
    }[switch][lang]
    b.c.cookies.set("pheni_lang", lang)
    assert text not in enter(b).text
    guard.control = StaticControl(ControlFlags(**{switch: True}))
    assert text in b.get("/").text
    b.post("/abandon")
    b.c.cookies.clear()
    b.c.cookies.set("pheni_lang", lang)
    assert text not in b.get("/").text  # the access page stays minimal
    r = b.post("/access", {"code": CODE, "lang": lang})
    assert view_of(r.text) == "choose_entry" and text in r.text


def test_forged_session_cookie_is_not_admitted(gated):
    b, _ = gated()
    b.c.cookies.set("pheni_sid", "made-up")
    r = b.get("/")
    assert view_of(r.text) == "access_code"
    r = b.post("/message", {"text": RAW})
    assert view_of(r.text) == "access_code"


def test_language_switch_before_and_after_the_code(gated):
    b, _ = gated()
    b.get("/")
    r = b.post("/lang", {"lang": "zh"}, follow_redirects=True)
    assert view_of(r.text) == "access_code" and "请输入访问码" in r.text
    r = b.post("/access", {"code": CODE})
    assert view_of(r.text) == "choose_entry" and "请选择" in r.text
    r = b.post("/lang", {"lang": "ja"}, follow_redirects=True)
    assert view_of(r.text) == "choose_entry" and "ご用件を選んでください" in r.text
    r = b.post("/start", {"entry": "opinion"})
    assert view_of(r.text) == "describe" and "気になっていること" in r.text


def test_access_post_needs_csrf_and_does_not_count_forged_posts(gated):
    b, _ = gated(limit=1)
    b.get("/")
    r = b.c.post("/access", data={"code": "x" * 10, "csrf": "nope"})
    assert r.status_code == 403 and view_of(r.text) == "access_code"
    r = b.c.post(
        "/access",
        data={"code": "x" * 10, "csrf": b.csrf or ""},
        headers={"sec-fetch-site": "cross-site"},
    )
    assert r.status_code == 403
    assert view_of(enter(b).text) == "choose_entry"  # the window was not used up


def test_throttle_on_the_web(gated):
    b, _ = gated(limit=2)
    for _ in range(2):
        b.get("/")
        assert b.post("/access", {"code": "wrong-wrong"}).status_code == 403
    b.get("/")
    r = b.post("/access", {"code": CODE})
    assert r.status_code == 429 and "1 分ほど" in r.text


@pytest.mark.parametrize("path,field", [("/message", "text"), ("/form", "summary")])
@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_text_sent_after_expiry_is_given_back_once(gated, logs, tmp_path, path, field, lang):  # noqa: F811
    b, guard = gated()
    b.c.cookies.set("pheni_lang", lang)
    enter(b)
    b.post("/start", {"entry": "opinion", "lang": lang})
    sessions = b.c.app.state.sessions
    sessions.wipe_all()  # expired, or the app was restarted
    r = b.post(path, {field: RAW, "code": CODE2})
    assert view_of(r.text) == "access_code" and RAW in r.text and "readonly" in r.text
    assert {"ja": "有効期限が切れた", "zh": "对话已过期"}[lang] in r.text
    assert CODE2 not in r.text
    assert r.headers["cache-control"] == "no-store"
    assert "max-age=0" in r.headers["set-cookie"].lower()
    # Nowhere else: not on the next page, in memory, on disk or in the logs.
    assert RAW not in b.get("/").text
    assert len(sessions) == 0 and guard._sessions == {}
    assert all(RAW.encode() not in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert_clean_logs(logs.getvalue(), RAW)


def test_wrong_code_is_not_put_into_the_unsent_box(gated):
    b, _ = gated()
    b.get("/")
    r = b.post("/access", {"code": CODE2, "text": CODE2, "note": CODE2, "summary": CODE2})
    assert r.status_code == 403 and CODE2 not in r.text and "readonly" not in r.text


def test_expired_session_goes_back_to_access_page_with_notice(gated):
    clock = Clock()
    b, _ = gated(clock=clock)
    enter(b)
    b.post("/start", {"entry": "opinion"})
    b.c.app.state.sessions.wipe_all()  # type: ignore[attr-defined]
    r = b.get("/")
    assert view_of(r.text) == "access_code" and "有効期限" in r.text
    assert 'class="error"' not in r.text


def test_rotation_takes_effect_without_restart(gated, tmp_path):
    b, _ = gated()
    rotate(tmp_path / "data", CODE2, grace_hours=0)
    os.utime(tmp_path / "data" / ACCESS_FILE)
    assert view_of(enter(b, CODE).text) == "access_code"
    assert view_of(enter(b, CODE2).text) == "choose_entry"


def test_no_access_code_layer_keeps_old_start_page(tmp_path):
    settings = load_settings(
        {"PHENI_COMMIT_SHA": SHA, "PHENI_DATA_DIR": str(tmp_path), "PHENI_DEV_FAKE_STORAGE": "1"}
    )
    with TestClient(
        create_app(settings, llm=None, guard=GuardChain()), base_url="https://testserver"
    ) as c:
        assert view_of(c.get("/").text) == "choose_entry"


# ---------------------------------------------------------------- the next session


async def _received(self, ticket_id: str) -> str:  # type: ignore[no-untyped-def]
    return "received"


def finish(b: Browser, how: str):  # type: ignore[no-untyped-def]
    """From the started conversation to a normal end."""
    if how == "status":
        return b.post("/ticket", {"ticket": "ABCD-EFGH-JKMN"})
    r = b.post("/message", {"text": RAW})
    if view_of(r.text) == "answer_question":
        r = b.post("/message", {"text": RAW2})
    assert view_of(r.text) == "confirm_summary"
    return b.post("/confirm", {"action": "confirm"})


@pytest.fixture
def known_ticket(monkeypatch) -> None:
    monkeypatch.setattr(DevMemoryStorage, "status", _received)


ENDS = {"opinion": "ticket_issued", "feedback": "feedback_sent", "status": "status_result"}


@pytest.mark.parametrize("lang", ["ja", "zh"])
@pytest.mark.parametrize("how", list(ENDS))
def test_normal_end_gives_a_fresh_admitted_session(gated, logs, known_ticket, how, lang):  # noqa: F811
    b, guard = gated()
    b.c.cookies.set("pheni_lang", lang)
    enter(b)
    sessions = b.c.app.state.sessions
    b.post("/start", {"entry": how, "lang": lang})
    old = b.c.cookies["pheni_sid"]
    old_session = sessions._sessions[old]
    r = finish(b, how)
    assert view_of(r.text) == ENDS[how]
    new = b.c.cookies["pheni_sid"]
    assert new != old and not sessions.is_admitted(old)
    assert old_session.messages == [] and old_session.attachment is None

    # The only live session is empty: admission and language, nothing else.
    assert list(sessions._sessions) == [new] and guard._sessions == {}
    s = sessions._sessions[new]
    assert s.messages == [] and s.admitted and s.follow_up
    state = repr(vars(s.attachment)) + repr(s)
    for text in (RAW, RAW2, "ABCD", old):
        assert text not in state
    # Straight to the entry choice, in the same language, without the guide.
    r = b.get("/")
    assert view_of(r.text) == "choose_entry" and "data-guide-close" not in r.text
    assert {"ja": "ご用件を選んでください", "zh": "请选择"}[lang] in r.text
    assert RAW not in r.text and RAW2 not in r.text
    assert view_of(b.post("/start", {"entry": "opinion", "lang": lang}).text) == "describe"
    out = logs.getvalue()
    assert old not in out and new not in out
    assert_clean_logs(out, RAW, RAW2, CODE)


def test_the_finished_sessions_cookie_is_dead(gated):
    b, _ = gated()
    enter(b)
    b.post("/start", {"entry": "opinion"})
    old = b.c.cookies["pheni_sid"]
    b.post("/message", {"text": RAW})
    b.post("/message", {"text": RAW2})
    b.post("/confirm", {"action": "confirm"})
    b.c.cookies.clear()
    b.c.cookies.set("pheni_sid", old)
    assert view_of(b.get("/").text) == "access_code"
    assert view_of(b.post("/start", {"entry": "opinion"}).text) == "access_code"


@pytest.mark.parametrize("how", ["abandon", "off_topic", "expired", "maintenance"])
def test_other_ends_need_the_code_again(gated, how):
    b, guard = gated()
    enter(b)
    b.post("/start", {"entry": "opinion"})
    if how == "abandon":
        b.post("/abandon")
    elif how == "off_topic":
        for _ in range(10):
            r = b.post("/message", {"text": "Pythonのコードを書いてください"})
            if view_of(r.text) not in ("describe", "answer_question"):
                break
        assert len(b.c.app.state.sessions) == 0
    elif how == "expired":
        b.c.app.state.sessions.wipe_all()
        b.post("/message", {"text": RAW})
    else:
        guard.control = StaticControl(ControlFlags(maintenance=True))
        b.post("/message", {"text": RAW})
        b.c.app.state.sessions.wipe_all()
        guard.control = StaticControl(ControlFlags())
    assert view_of(b.get("/").text) == "access_code"


def test_unknown_ticket_does_not_end_the_session(gated):
    b, _ = gated()
    enter(b)
    b.post("/start", {"entry": "status"})
    sid = b.c.cookies["pheni_sid"]
    b.post("/ticket", {"ticket": "ABCD-EFGH-JKMN"})
    assert b.c.cookies["pheni_sid"] == sid


@pytest.mark.parametrize("grace", [0, 24])
def test_code_changed_during_the_conversation_ends_the_admission(
    gated, tmp_path, known_ticket, grace
):
    b, _ = gated()
    enter(b)
    b.post("/start", {"entry": "status"})
    rotate(tmp_path / "data", CODE2, grace_hours=grace)
    r = b.post("/ticket", {"ticket": "ABCD-EFGH-JKMN"})  # not cut off
    assert view_of(r.text) == "status_result"
    assert "pheni_sid" not in b.c.cookies and len(b.c.app.state.sessions) == 0
    assert view_of(b.get("/").text) == "access_code"


@pytest.mark.parametrize("grace", [0, 24])
def test_code_changed_after_the_end_closes_the_next_session(gated, tmp_path, known_ticket, grace):
    b, _ = gated()
    enter(b)
    b.post("/start", {"entry": "status"})
    finish(b, "status")
    rotate(tmp_path / "data", CODE2, grace_hours=grace)
    assert view_of(b.post("/start", {"entry": "opinion"}).text) == "access_code"
    assert view_of(b.get("/").text) == "access_code"
    assert view_of(enter(b, CODE2).text) == "choose_entry"


def test_old_code_in_grace_is_good_for_one_conversation(gated, tmp_path, known_ticket):
    b, _ = gated()
    rotate(tmp_path / "data", CODE2, grace_hours=24)
    for _ in range(2):  # the grace period still lets the old code in, each time typed
        assert view_of(enter(b, CODE).text) == "choose_entry"
        b.post("/start", {"entry": "status"})
        finish(b, "status")
        assert view_of(b.get("/").text) == "access_code"
    enter(b, CODE2)
    b.post("/start", {"entry": "status"})
    finish(b, "status")
    assert view_of(b.get("/").text) == "choose_entry"

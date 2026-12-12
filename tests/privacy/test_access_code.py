"""Access code (PROJECT_SPEC §3 entry layer) privacy properties (PROTECTED).

The members' shared access code is a secret that every member knows, so it
must be handled like member input: never logged, never echoed, never on disk
in clear. Admission must not become an identity or a persistent record.

* C3  the submitted code (right or wrong) never reaches the logs: not the
      emitted lines, not the raw log records before the privacy filter, not
      stdout / stderr.
* C3  the submitted code is never echoed in any response (wrong code,
      throttled, CSRF failure, cross-site, oversized form, success; full page
      and HTMX): not in the body, the headers or a cookie, and the input field
      is never pre-filled.
* C4  only a salted scrypt hash is on disk: no encoding of the code in
      access_code.json, in a transient file, or anywhere under the data dir
      or the working directory; the stored hash really is
      scrypt(normalised code, salt) with a per-file random salt; mode 0600.
* C1  the CLI never takes the code from argv and never prints it on
      ``set`` / ``show``; on a TTY it reads with getpass (no echo).
* C1/C2  admission lives only in process memory, on the session, and dies
      with it (end, abandon, idle timeout, max age, restart).
* C1  admission issues a fresh random session id (no session fixation).
"""

from __future__ import annotations

import base64
import builtins
import contextlib
import hashlib
import io
import json
import logging
import os
import stat
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pyrage import x25519

from app.guard.access_code import ACCESS_FILE, main, normalize_code
from app.guard.chain import GuardChain, build_guard
from app.guard.limits import AccessCodeLimits, GuardLimits, RateLimits
from app.logs import configure_logging
from app.web.security import SESSION_COOKIE
from tests.privacy._flows import (
    JA_RAW1,
    JA_RAW2,
    Browser,
    FakeClock,
    FakeLLM,
    expect_view,
    running_app,
    settings_for,
)
from tests.privacy._util import REPO_ROOT

# The real code and the wrong guesses carry markers, so partial leaks show.
CODE = "pvac-7k3m-q9xd"
CODE2 = "pvac-2hwn-5rtz"
WRONG = "pvwrong-guess-4f2a"
WRONG_LONG = "pvwrong-long-" + "k" * 200  # over MAX_CODE_CHARS
FULLWIDTH = "ＰＶＡＣ－７Ｋ３Ｍ－Ｑ９ＸＤ"  # the same code typed on an IME


def code_needles(*codes: str) -> list[str]:
    """Every form of a code that must not leak: as typed, normalised, upper,
    and the usual byte encodings of both."""
    out: list[str] = ["pvac", "PVAC", "pvwrong", "ＰＶＡＣ"]
    for c in codes:
        n = normalize_code(c)
        for form in (c, n, c.upper(), n.upper()):
            raw = form.encode("utf-8")
            out += [
                form,
                raw.hex(),
                base64.b64encode(raw).decode("ascii"),
                base64.urlsafe_b64encode(raw).decode("ascii").rstrip("="),
            ]
    return out


def bytes_needles(*codes: str) -> list[bytes]:
    out: list[bytes] = []
    for s in code_needles(*codes):
        out.append(s.encode("utf-8"))
        out.append(s.encode("utf-16-le"))
    return out


# ---------------------------------------------------------------- harness


class RawRecords(logging.Handler):
    """Sees each record *before* the privacy filter rewrites it."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.texts: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        parts = [repr(record.msg), repr(record.args), repr(record.__dict__)]
        with contextlib.suppress(Exception):
            parts.append(record.getMessage())
        self.texts.append(" ".join(parts))


@pytest.fixture
def logs() -> Iterator[tuple[io.StringIO, RawRecords]]:
    stream = io.StringIO()
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    saved_access = logging.getLogger("uvicorn.access").disabled
    configure_logging(level=logging.DEBUG, stream=stream)
    raw = RawRecords()
    root.handlers.insert(0, raw)  # before the filtered handler
    try:
        yield stream, raw
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in saved[0]:
            root.addHandler(h)
        root.setLevel(saved[1])
        logging.getLogger("uvicorn.access").disabled = saved_access


class _Stdin(io.StringIO):
    def __init__(self, text: str, tty: bool = False) -> None:
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def cli_set(monkeypatch: pytest.MonkeyPatch, data_dir: Path, code: str, *extra: str) -> int:
    monkeypatch.setattr("sys.stdin", _Stdin(code + "\n"))
    return main(["--data-dir", str(data_dir), "set", *extra])


def make_guard(data_dir: Path, settings: Any, *, max_failures: int = 30) -> GuardChain:
    """The production builder (build_guard), with test-friendly limits."""
    limits = replace(
        GuardLimits(),
        rate=RateLimits(per_session_seconds_between_messages=0),
        access_code=AccessCodeLimits(max_failures_per_minute=max_failures, reread_seconds=0),
    )
    guard = build_guard(settings, limits=limits)
    assert "access_code" in [layer.name for layer in guard.layers]  # gate really on
    return guard


@contextlib.contextmanager
def gated_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    clock: FakeClock | None = None,
    max_failures: int = 30,
    set_code: bool = True,
    real_storage: bool = False,
) -> Iterator[Browser]:
    data_dir = tmp_path / "data"
    if set_code:
        assert cli_set(monkeypatch, data_dir, CODE) == 0
    if real_storage:
        monkeypatch.setenv("PHENI_AGE_RECIPIENTS", str(x25519.Identity.generate().to_public()))
        monkeypatch.delenv("PHENI_DEV_FAKE_STORAGE", raising=False)
        settings = settings_for(data_dir)
    else:
        settings = settings_for(data_dir, PHENI_DEV_FAKE_STORAGE="1")
    guard = make_guard(data_dir, settings, max_failures=max_failures)
    with running_app(data_dir, FakeLLM(), clock=clock, settings=settings, guard=guard) as b:
        yield b


def enter(b: Browser, code: str = CODE, **kw: Any) -> Any:
    b.get("/")
    return b.post("/access", {"code": code}, **kw)


HX = {"hx-request": "true"}


def response_text(r: Any) -> str:
    """Body, every header (including Set-Cookie) and the status line."""
    headers = "\n".join(f"{k}: {v}" for k, v in r.headers.multi_items())
    return f"{r.status_code}\n{headers}\n{r.text}"


def assert_not_in(haystack: str, needles: list[str], where: str) -> None:
    for n in needles:
        assert n not in haystack, f"{n!r} leaked into {where}"


# ---------------------------------------------------------------- C3 logs


def test_submitted_code_never_reaches_logs(tmp_path, monkeypatch, logs, capfd):
    stream, raw = logs
    with gated_app(tmp_path, monkeypatch, max_failures=4) as b:
        r = enter(b, WRONG)
        assert r.status_code == 403
        enter(b, WRONG_LONG)
        enter(b, FULLWIDTH, headers=HX)  # right code, HTMX, IME width
        expect_view(b, "choose_entry")
        b.c.cookies.clear()
        b.get("/")
        b.c.post("/access", data={"code": WRONG, "csrf": "forged"})
        b.c.post(
            "/access",
            data={"code": CODE, "csrf": b.csrf or ""},
            headers={"sec-fetch-site": "cross-site"},
        )
        enter(b, WRONG)
        enter(b, WRONG)
        r = enter(b, CODE)  # window full: throttled
        assert r.status_code == 429
    # The CLI goes through the same logging setup.
    assert cli_set(monkeypatch, tmp_path / "data", CODE2) == 0
    main(["--data-dir", str(tmp_path / "data"), "show"])

    emitted = stream.getvalue()
    # Positive controls: the events happened and were logged.
    for event in ("guard.access_granted", "guard.access_denied", "guard.access_throttled"):
        assert f"event={event}" in emitted, f"{event} not logged"
    assert "error_code=WEB_CSRF" in emitted
    needles = code_needles(CODE, CODE2, WRONG, WRONG_LONG, FULLWIDTH)
    assert_not_in(emitted, needles, "the emitted log lines")
    assert_not_in("\n".join(raw.texts), needles, "a raw log record (before the filter)")
    out, err = capfd.readouterr()
    assert_not_in(out + err, needles, "stdout / stderr")


# ---------------------------------------------------------------- C3 responses


@pytest.mark.parametrize("htmx", [False, True], ids=["full-page", "htmx"])
def test_submitted_code_never_echoed_in_any_response(tmp_path, monkeypatch, htmx):
    headers = HX if htmx else {}
    seen: list[tuple[str, Any]] = []
    with gated_app(tmp_path, monkeypatch, max_failures=3) as b:
        cookies_before = dict(b.c.cookies)

        r = enter(b, WRONG, headers=headers)
        assert r.status_code == 403 and b.view() == "access_code"
        seen.append(("wrong code", r))
        r = enter(b, WRONG_LONG, headers=headers)
        assert r.status_code == 403
        seen.append(("oversized code", r))
        b.get("/")
        r = b.c.post("/access", data={"code": WRONG, "csrf": "forged"}, headers=headers)
        assert r.status_code == 403
        seen.append(("CSRF failure", r))
        b.get("/")
        r = b.c.post(
            "/access",
            data={"code": WRONG, "csrf": b.csrf or ""},
            headers={**headers, "sec-fetch-site": "cross-site"},
        )
        assert r.status_code == 403
        seen.append(("cross-site", r))
        b.get("/")
        r = b.c.post(
            "/access",
            data={"code": WRONG + "x" * 40_000, "csrf": b.csrf or ""},
            headers=headers,
        )
        assert r.status_code == 413
        seen.append(("form too large", r))
        enter(b, WRONG, headers=headers)
        r = enter(b, CODE, headers=headers)  # window full (3 failures)
        assert r.status_code == 429
        seen.append(("throttled, right code", r))
        # No admission so far: the cookie jar is unchanged.
        assert dict(b.c.cookies) == cookies_before
        seen.append(("page after rejections", b.get("/", headers=headers)))

    with gated_app(tmp_path / "ok", monkeypatch) as b:
        r = enter(b, FULLWIDTH, headers=headers)
        assert r.status_code == 200 and b.view() == "choose_entry"
        seen.append(("success", r))
        seen.append(("page after success", b.get("/", headers=headers)))
        seen.append(("conversation page", b.post("/start", {"entry": "opinion"}, headers=headers)))
        assert set(b.c.cookies.keys()) <= {SESSION_COOKIE, "pheni_lang"}
        jar = " ".join(f"{k}={v}" for k, v in b.c.cookies.items())
        assert_not_in(jar, code_needles(CODE, FULLWIDTH), "the cookie jar")

    needles = code_needles(CODE, WRONG, WRONG_LONG, FULLWIDTH)
    for what, resp in seen:
        assert_not_in(response_text(resp), needles, f"the response ({what})")
        assert 'name="code" type="text" value=' not in resp.text
        assert ' value="pv' not in resp.text.lower()


# ---------------------------------------------------------------- C4 disk


def _scan_tree(root: Path, needles: list[bytes]) -> list[str]:
    hits = []
    for p in root.rglob("*"):
        if p.is_file():
            data = p.read_bytes()
            hits += [f"{p.relative_to(root)}: {n!r}" for n in needles if n in data]
    return hits


def test_only_a_salted_scrypt_hash_is_on_disk(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # catch stray writes into the working dir
    # Snapshot every file the CLI renames into place or deletes (temp files).
    transient: list[bytes] = []
    real_replace, real_unlink = os.replace, os.unlink

    def snap(path: Any) -> None:
        with contextlib.suppress(OSError):
            transient.append(Path(path).read_bytes())

    def spy_replace(src: Any, dst: Any, *a: Any, **k: Any) -> None:
        snap(src)
        real_replace(src, dst, *a, **k)

    def spy_unlink(path: Any, *a: Any, **k: Any) -> None:
        snap(path)
        real_unlink(path, *a, **k)

    monkeypatch.setattr(os, "replace", spy_replace)
    monkeypatch.setattr(os, "unlink", spy_unlink)

    data_dir = tmp_path / "data"
    # Rotation with a grace period: the file holds two hashes.
    with gated_app(tmp_path, monkeypatch, real_storage=True) as b:
        assert cli_set(monkeypatch, data_dir, CODE2, "--grace-hours", "24") == 0
        os.utime(data_dir / ACCESS_FILE)
        for code in (WRONG, CODE, FULLWIDTH, CODE2):  # old code still valid (grace)
            b.c.cookies.clear()
            enter(b, code)
        expect_view(b, "choose_entry")
        b.post("/start", {"entry": "opinion"})
        b.post("/message", {"text": JA_RAW1})
        b.post("/message", {"text": JA_RAW2})
        b.post("/confirm", {"action": "confirm"})
        expect_view(b, "ticket_issued")  # real storage wrote outbox + index

    path = data_dir / ACCESS_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    needles = bytes_needles(CODE, CODE2, WRONG, FULLWIDTH)
    assert _scan_tree(tmp_path, needles) == []
    assert transient, "expected the CLI to write through a temp file"
    for data in transient:
        assert not [n for n in needles if n in data], "plaintext code in a transient file"

    raw = json.loads(path.read_text(encoding="utf-8"))
    entries = [raw["current"], raw["previous"]]
    salts = set()
    for entry, code in zip(entries, (CODE2, CODE), strict=True):
        assert set(entry) <= {"kdf", "n", "r", "p", "salt", "hash", "set_at", "expires_at"}
        assert entry["kdf"] == "scrypt" and entry["n"] >= 2**14 and entry["r"] >= 8
        salt = base64.b64decode(entry["salt"])
        digest = base64.b64decode(entry["hash"])
        assert len(salt) >= 16 and salt != bytes(len(salt))
        salts.add(salt)
        expected = hashlib.scrypt(
            normalize_code(code).encode(),
            salt=salt,
            n=entry["n"],
            r=entry["r"],
            p=entry["p"],
            maxmem=64 * 1024 * 1024,
            dklen=len(digest),
        )
        assert digest == expected, "the stored hash is not scrypt(normalised code, salt)"
        for fast in (hashlib.sha256, hashlib.md5, hashlib.sha1):
            assert digest[:16] != fast(normalize_code(code).encode()).digest()[:16]
    assert len(salts) == 2, "each code must get its own random salt"

    # The same code set in another data dir gets a different salt and hash.
    other = tmp_path / "other"
    assert cli_set(monkeypatch, other, CODE2, "--grace-hours", "0") == 0
    o = json.loads((other / ACCESS_FILE).read_text(encoding="utf-8"))["current"]
    assert o["salt"] != raw["current"]["salt"] and o["hash"] != raw["current"]["hash"]


# ---------------------------------------------------------------- C1 CLI


def _run_cli(*args: str, data_dir: Path, stdin: str = "") -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PHENI_")}
    return subprocess.run(  # noqa: S603 - fixed argv, sys.executable
        [sys.executable, "-m", "app.guard.access_code", "--data-dir", str(data_dir), *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=env,
        timeout=60,
    )


def test_cli_never_takes_the_code_from_argv(tmp_path):
    data_dir = tmp_path / "data"
    for argv in (
        ["set", CODE],
        ["set", "--code", CODE],
        ["set", f"--code={CODE}"],
        ["--code", CODE, "set"],
        ["set", "--grace-hours", "1", CODE],
    ):
        r = _run_cli(*argv, data_dir=data_dir, stdin="")
        assert r.returncode != 0, f"argv accepted: {argv}"
        assert not (data_dir / ACCESS_FILE).exists(), f"code from argv was set: {argv}"
    # Through stdin it works, and even the argv-less run prints no secret.
    r = _run_cli("set", data_dir=data_dir, stdin=CODE + "\n")
    assert r.returncode == 0 and (data_dir / ACCESS_FILE).exists()
    assert_not_in(r.stdout + r.stderr, code_needles(CODE), "set output (subprocess)")
    r = _run_cli("show", data_dir=data_dir)
    assert r.returncode == 0 and "access code: set" in r.stdout
    assert_not_in(r.stdout + r.stderr, code_needles(CODE), "show output (subprocess)")


def test_cli_never_prints_the_code_on_set_or_show(tmp_path, monkeypatch, capsys):
    data_dir = tmp_path / "data"
    # stdin (piped)
    assert cli_set(monkeypatch, data_dir, CODE) == 0
    # TTY: getpass only (no echo); builtins.input would echo the code.
    answers = iter([CODE2, CODE2])
    prompts: list[str] = []

    def fake_getpass(prompt: str = "", stream: Any = None) -> str:
        prompts.append(prompt)
        return next(answers)

    def no_input(*_a: Any, **_k: Any) -> str:
        raise AssertionError("set read the code with input() (echoes on the terminal)")

    monkeypatch.setattr("sys.stdin", _Stdin("", tty=True))
    monkeypatch.setattr("getpass.getpass", fake_getpass)
    monkeypatch.setattr(builtins, "input", no_input)
    assert main(["--data-dir", str(data_dir), "set", "--grace-hours", "2"]) == 0
    assert prompts, "the TTY path did not use getpass"
    # Failure paths print no secret either.
    answers = iter([CODE, CODE + "x"])  # mismatch
    assert main(["--data-dir", str(data_dir), "set"]) == 1
    monkeypatch.setattr("sys.stdin", _Stdin(CODE2 + "\n"))
    assert main(["--data-dir", str(data_dir), "set", "--grace-hours", "2"]) == 1  # unchanged
    assert main(["--data-dir", str(data_dir), "show"]) == 0
    out = capsys.readouterr()
    assert "grace period" in out.out  # positive control: show printed its status
    assert_not_in(out.out + out.err, code_needles(CODE, CODE2), "set/show output")
    # And show prints nothing of the stored hash or salt either.
    stored = json.loads((data_dir / ACCESS_FILE).read_text(encoding="utf-8"))
    for entry in (stored["current"], stored["previous"]):
        assert entry["hash"] not in out.out and entry["salt"] not in out.out


# ---------------------------------------------------------------- C1/C2 admission


def _session(b: Browser, sid: str) -> Any:
    return b.app.state.sessions._sessions[sid]


def test_admission_is_memory_only_and_dies_with_the_session(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    clock = FakeClock()
    data_dir = tmp_path / "data"

    def snapshot() -> dict[str, bytes]:
        return {
            str(p.relative_to(tmp_path)): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()
        }

    with gated_app(tmp_path, monkeypatch, clock=clock) as b:
        store = b.app.state.sessions
        before = snapshot()

        def admitted_sid(entry: str | None = None) -> str:
            b.c.cookies.clear()
            enter(b)
            expect_view(b, "choose_entry")
            if entry is not None:
                b.post("/start", {"entry": entry})
            sid = b.c.cookies[SESSION_COOKIE]
            assert store.is_admitted(sid)  # positive control
            return sid

        def assert_dead(sid: str, held: Any, how: str) -> None:
            assert not store.is_admitted(sid), f"admission survived {how}"
            assert held.admitted is False, f"stray session object still admitted after {how}"
            b.c.cookies.clear()
            b.c.cookies.set(SESSION_COOKIE, sid)
            r = b.get("/")
            assert b.view() == "access_code", f"old cookie still admitted after {how}"
            r = b.post("/start", {"entry": "opinion"})
            assert b.view() == "access_code" and r.status_code == 403

        # 1. Ended by the flow (confirm).
        sid = admitted_sid("opinion")
        held = _session(b, sid)
        b.post("/message", {"text": JA_RAW1})
        b.post("/message", {"text": JA_RAW2})
        b.post("/confirm", {"action": "confirm"})
        expect_view(b, "ticket_issued")
        assert_dead(sid, held, "confirm")
        # 2. Abandon.
        sid = admitted_sid("opinion")
        held = _session(b, sid)
        b.post("/abandon")
        assert_dead(sid, held, "abandon")
        # 3. Idle timeout (sweep).
        sid = admitted_sid()
        held = _session(b, sid)
        clock.t += b.app.state.settings.session_idle_ttl_s + 1
        assert_dead(sid, held, "idle timeout (lazy expiry)")
        # 3b. Idle timeout found by the sweeper.
        sid = admitted_sid()
        held = _session(b, sid)
        clock.t += b.app.state.settings.session_idle_ttl_s + 1
        assert store.sweep() >= 1
        assert_dead(sid, held, "idle timeout (sweep)")
        # 4. Max age, kept active meanwhile.
        sid = admitted_sid()
        held = _session(b, sid)
        for _ in range(int(b.app.state.settings.session_max_age_s // 60) + 1):
            clock.t += 60
            with contextlib.suppress(Exception):
                store.touch(sid)
        assert_dead(sid, held, "max age")
        # 5. Replaced by /start (new conversation session).
        sid = admitted_sid()
        held = _session(b, sid)
        b.post("/start", {"entry": "status"})
        assert b.c.cookies[SESSION_COOKIE] != sid
        assert_dead(sid, held, "/start")
        # 6. Replaced by a new /access.
        sid = admitted_sid()
        held = _session(b, sid)
        enter(b)
        assert_dead(sid, held, "a second /access")
        # 7. Shutdown.
        sid = admitted_sid()
        held = _session(b, sid)
        last_cookie = sid

        # Nothing at all was written while members were admitted.
        assert snapshot() == before, "admission wrote to disk"
        # Admission is the session's flag, not a guard-side list of ids.
        guard = b.app.state.guard
        assert sid not in list(_strings(guard.__dict__, skip={"_sessions"}))
    assert held.admitted is False, "admission survived shutdown"

    # A restarted app (same data dir) does not know the old cookie.
    with gated_app(tmp_path, monkeypatch, set_code=False) as b2:
        b2.c.cookies.set(SESSION_COOKIE, last_cookie)
        b2.get("/")
        assert b2.view() == "access_code"
    assert data_dir.exists()


def _strings(obj: Any, skip: set[str]) -> Iterator[str]:
    from tests.privacy._util import deep_strings

    if isinstance(obj, dict):
        obj = {k: v for k, v in obj.items() if k not in skip}
    yield from deep_strings(obj)


# ---------------------------------------------------------------- C1 fixation


def test_admission_issues_a_fresh_session_id(tmp_path, monkeypatch):
    with gated_app(tmp_path, monkeypatch) as b:
        store = b.app.state.sessions
        engine = b.app.state.engine

        # (a) A cookie value planted by someone else (no such session).
        planted = "planted-by-attacker-0123456789abcdef"
        b.c.cookies.set(SESSION_COOKIE, planted)
        r = enter(b)
        new = r.cookies.get(SESSION_COOKIE)
        assert new and new != planted
        assert not store.is_admitted(planted)

        # (b) A *live* but not admitted session planted in the browser.
        live, _ = engine.start("ja")
        assert not store.is_admitted(live)
        b.c.cookies.clear()
        b.c.cookies.set(SESSION_COOKIE, live)
        r = enter(b)
        new = r.cookies.get(SESSION_COOKIE)
        assert new and new != live, "admission kept the planted session id"
        assert store.is_admitted(new) and not store.is_admitted(live)
        with pytest.raises(KeyError):
            store.attachment(live)  # the planted session was ended

        # (c) Already admitted: entering again still rotates the id.
        r = enter(b)
        again = r.cookies.get(SESSION_COOKIE)
        assert again and again not in (new, live)
        assert not store.is_admitted(new)

        # The new id is random, not derived from the code, and the cookie is
        # HttpOnly / SameSite=Strict / Secure.
        ids = set()
        for _ in range(5):
            b.c.cookies.clear()
            r = enter(b)
            ids.add(r.cookies[SESSION_COOKIE])
            set_cookie = r.headers["set-cookie"].lower()
            assert "httponly" in set_cookie and "samesite=strict" in set_cookie
            assert "secure" in set_cookie
        assert len(ids) == 5
        for sid in ids:
            assert len(sid) >= 32
            assert_not_in(sid, code_needles(CODE), "the session id")
            n = normalize_code(CODE).encode()
            for h in (
                hashlib.sha256(n),
                hashlib.md5(n, usedforsecurity=False),
                hashlib.sha1(n, usedforsecurity=False),
            ):
                assert h.hexdigest()[:16] not in sid

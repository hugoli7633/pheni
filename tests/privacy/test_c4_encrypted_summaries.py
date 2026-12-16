"""Constraint 4: only summaries the member confirmed are saved, and only as
age ciphertext made with the representative's public key. The server never
holds or reads a private key and never decrypts.

One exception, decided by the owner on 2026-12-16: system feedback that the
local LLM anonymised and the member confirmed (next to a "this will be
public" notice) is published as a GitHub issue, so it is not encrypted. It
waits in ``<data dir>/feedback-issues/*.json`` as exactly {"lang", "text"}
(0600). The disk scan below allows that and nothing more: only that
directory, only those keys, only the confirmed feedback summary.

These drive the real web app with a fake LLM and the real AgeSubmitHook in a
temporary data dir. The age identity used to check the ciphertext is
generated per test and exists only in test memory.
"""

from __future__ import annotations

import ast
import builtins
import dataclasses
import io
import json
import os
import sqlite3
import tempfile
from datetime import date
from pathlib import Path

import pyrage
import pytest
from pyrage import x25519

from app.storage.crypto import load_recipients
from app.storage.queue import AGE_MAGIC
from app.storage.submit_hook import StorageConfigError, build_storage, serialize_submission
from app.task.submit import Submission, SubmissionKind
from app.web.main import create_app

from ._flows import (
    DFB_SUMMARY,
    FB_SUMMARY,
    FEEDBACK_QUEUE_DIR,
    JA_NOTE,
    JA_RAW1,
    JA_RAW2,
    JA_SUMMARY,
    JA_SUMMARY2,
    NEEDLES,
    PUBLIC_FEEDBACK,
    STATIC_RAW,
    STATIC_SUMMARY,
    ZH_RAW1,
    ZH_RAW2,
    ZH_SUMMARY,
    ZH_SUMMARY2,
    Browser,
    FakeClock,
    FakeLLM,
    degraded_feedback_flow,
    degraded_flow,
    expect_view,
    feedback_flow,
    files_under,
    leaked,
    opinion_flow_ja,
    opinion_flow_zh,
    queued_feedback,
    running_app,
    settings_for,
    status_lookup,
)
from ._util import APP_DIR, app_python_files, rel, string_literals

SQLITE_MAGIC = b"SQLite format 3\x00"
TICKET_DB = "tickets.sqlite3"

# The only fields a Submission may carry, and the only keys of the JSON that
# gets encrypted. Adding one (e.g. a raw-text field) must be a reviewed change
# to this file.
SUBMISSION_FIELDS = {"kind", "summary", "category", "degraded", "lang"}
SUBMISSION_JSON_KEYS = {
    "schema",
    "ticket",
    "kind",
    "category",
    "summary",
    "degraded",
    "lang",
    "date",
}


@pytest.fixture
def identity(monkeypatch) -> x25519.Identity:
    ident = x25519.Identity.generate()
    monkeypatch.setenv("PHENI_AGE_RECIPIENTS", str(ident.to_public()))
    monkeypatch.delenv("PHENI_DEV_FAKE_STORAGE", raising=False)
    return ident


@pytest.fixture
def sandbox(tmp_path, monkeypatch) -> Path:
    """cwd, HOME and every temp dir point inside tmp_path, so all of them get scanned."""
    for name in ("cwd", "tmp", "home"):
        (tmp_path / name).mkdir()
    monkeypatch.chdir(tmp_path / "cwd")
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(var, str(tmp_path / "tmp"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home" / ".config"))
    return tmp_path


class DiskWatch:
    """Records every path opened for writing, and snapshots files before they
    are renamed or deleted (so a transient plaintext file is caught too)."""

    _WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.written: list[Path] = []
        self.transient: list[tuple[Path, bytes]] = []
        real_open = builtins.open
        real_os_open = os.open
        real_connect = sqlite3.connect

        def guarded_open(file, mode="r", *a, **k):  # type: ignore[no-untyped-def]
            if isinstance(file, str | bytes | os.PathLike) and any(c in mode for c in "wax+"):
                self.written.append(Path(os.fsdecode(file)))
            return real_open(file, mode, *a, **k)

        def guarded_os_open(path, flags, *a, **k):  # type: ignore[no-untyped-def]
            if flags & self._WRITE_FLAGS:
                self.written.append(Path(os.fsdecode(path)))
            return real_os_open(path, flags, *a, **k)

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


def _is_public_feedback_item(root: Path, path: Path, data: bytes) -> bool:
    """A public-feedback queue file (or its temp file before the rename):
    exactly {"lang", "text"} with the confirmed, anonymised feedback summary.
    Changed 2026-12-16 (owner decision: feedback becomes a public issue)."""
    if not PUBLIC_FEEDBACK:  # until PR #45: no plaintext exception at all
        return False
    if path.parent != root / "data" / FEEDBACK_QUEUE_DIR or path.suffix not in (".json", ".tmp"):
        return False
    item = json.loads(data.decode("utf-8"))
    assert set(item) == {"lang", "text"}, f"{path}: unexpected keys {sorted(item)}"
    assert item["text"] == FB_SUMMARY, f"{path}: not the confirmed feedback summary"
    assert item["lang"] in ("ja", "zh")
    if path.exists():
        assert path.stat().st_mode & 0o777 == 0o600, f"{path} is not 0600"
    return True


def _check_file(root: Path, path: Path, data: bytes) -> bool:
    """A file on disk is age ciphertext, the ticket index, or (returns True)
    a public-feedback queue item."""
    if data.startswith(AGE_MAGIC):
        return False
    if path.name == TICKET_DB and path.parent == root / "data" and data.startswith(SQLITE_MAGIC):
        return False
    if _is_public_feedback_item(root, path, data):
        return True
    raise AssertionError(f"{path} is neither age ciphertext nor the ticket index: {data[:40]!r}")


def _assert_disk_holds_only_ciphertext(root: Path, watch: DiskWatch, tickets: list[str]) -> None:
    needles = (*NEEDLES, *tickets)
    # In a public-feedback item the confirmed feedback summary is expected;
    # every other needle (raw text, opinions, questions, tickets) is not.
    public_needles = tuple(n for n in needles if n not in ("pvsum", FB_SUMMARY))
    for path in files_under(root):
        data = path.read_bytes()
        check = public_needles if _check_file(root, path, data) else needles
        assert not leaked(data, check), f"plaintext {leaked(data, check)} in {path}"
    for path, data in watch.transient:
        if not data:
            continue
        check = public_needles if _check_file(root, path, data) else needles
        assert not leaked(data, check), f"plaintext {leaked(data, check)} in transient {path}"
    resolved_root = root.resolve()
    for path in watch.written:
        p = path if path.is_absolute() else Path.cwd() / path
        assert p.resolve().is_relative_to(resolved_root), f"write outside the sandbox: {path}"


def _decrypt_all(outbox: Path, ident: x25519.Identity) -> list[dict]:
    out = []
    for p in sorted(outbox.glob("*")):
        data = p.read_bytes()
        assert data.startswith(AGE_MAGIC), p
        out.append(json.loads(pyrage.decrypt(data, [ident]).decode("utf-8")))
    return out


def _ticket_rows(data_dir: Path) -> int:
    db = data_dir / TICKET_DB
    if not db.exists():
        return 0
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------- encryption


def test_summary_encrypted_before_disk_write(sandbox, identity, monkeypatch):
    watch = DiskWatch(monkeypatch)
    data_dir = sandbox / "data"
    tickets: list[str] = []
    with running_app(data_dir, FakeLLM()) as b:
        tickets.append(opinion_flow_ja(b))
        tickets.append(opinion_flow_zh(b))
        fb_ticket = feedback_flow(b)  # public feedback: queued, no ticket (after #45)
        if fb_ticket is not None:
            tickets.append(fb_ticket)
        status_lookup(b, tickets[0])
        # Checked while the app (and its SQLite connection) is still open...
        _assert_disk_holds_only_ciphertext(sandbox, watch, tickets)
    with running_app(data_dir, FakeLLM(fail=["clarify", "anonymize"])) as b:
        tickets.append(degraded_flow(b))
        tickets.append(degraded_feedback_flow(b))
    # ...and after shutdown.
    _assert_disk_holds_only_ciphertext(sandbox, watch, tickets)

    # Positive control: the confirmed summaries did reach disk, inside the
    # ciphertext, so the scan above looked at the right bytes.
    # Public feedback is the one confirmed text outside the ciphertext;
    # member-written (degraded) feedback is still encrypted.
    payloads = _decrypt_all(data_dir / "outbox", identity)
    encrypted = [JA_SUMMARY2, ZH_SUMMARY2, STATIC_SUMMARY, DFB_SUMMARY]
    if PUBLIC_FEEDBACK:
        assert queued_feedback(data_dir) == [{"lang": "ja", "text": FB_SUMMARY}]
    else:  # until PR #45: feedback is still encrypted
        encrypted.append(FB_SUMMARY)
        assert queued_feedback(data_dir) == []
    assert sorted(p["summary"] for p in payloads) == sorted(encrypted)
    assert sorted(p["ticket"] for p in payloads) == sorted(tickets)
    for p in payloads:
        assert set(p) == SUBMISSION_JSON_KEYS
        assert not leaked(json.dumps(p, ensure_ascii=False), ("pvmark", "田中", "王经理"))
    # Positive control for the watcher: it saw the outbox's atomic rename.
    assert any(d.startswith(AGE_MAGIC) for _, d in watch.transient)


# ---------------------------------------------------------------- confirmation


def _reach_confirm(b: Browser, lang: str = "ja") -> None:
    b.start("opinion", lang)
    b.post("/message", {"text": JA_RAW1 if lang == "ja" else ZH_RAW1})
    b.post("/message", {"text": JA_RAW2 if lang == "ja" else ZH_RAW2})
    expect_view(b, "confirm_summary")


def test_only_confirmed_summaries_saved(tmp_path, identity):
    data_dir = tmp_path / "data"
    outbox = data_dir / "outbox"
    clock = FakeClock()

    def nothing_saved() -> None:
        assert files_under(outbox) == [], "a summary was saved without the member confirming"
        assert _ticket_rows(data_dir) == 0

    settings = settings_for(data_dir, PHENI_SESSION_IDLE_TTL_S="60", PHENI_SESSION_MAX_AGE_S="100")
    with running_app(data_dir, FakeLLM(), clock=clock, settings=settings) as b:
        idle = b.app.state.settings.session_idle_ttl_s
        max_age = b.app.state.settings.session_max_age_s

        # Abandon at CONFIRM (the abandon button on the confirm page).
        for lang in ("ja", "zh"):
            _reach_confirm(b, lang)
            b.post("/confirm", {"action": "abandon"})
            expect_view(b, "ended")
            nothing_saved()

        # Abandon at CONFIRM through /abandon.
        _reach_confirm(b)
        b.post("/abandon")
        expect_view(b, "ended")
        nothing_saved()

        # Abandon mid-intake: before and after the first message, and while
        # answering a follow-up question.
        b.start("opinion")
        b.post("/abandon")
        expect_view(b, "ended")
        b.start("opinion")
        b.post("/message", {"text": JA_RAW1})
        expect_view(b, "answer_question")
        b.post("/abandon")
        expect_view(b, "ended")
        b.start("feedback")
        b.post("/abandon")
        nothing_saved()

        # Revise (with and without a note), then abandon.
        _reach_confirm(b)
        b.post("/confirm", {"action": "revise", "note": JA_NOTE})
        expect_view(b, "confirm_summary")
        b.post("/confirm", {"action": "revise"})
        expect_view(b, "confirm_summary")
        b.post("/confirm", {"action": "abandon"})
        expect_view(b, "ended")
        nothing_saved()

        # Leaving the page at CONFIRM and starting something else.
        _reach_confirm(b)
        b.start("status")
        nothing_saved()

        # Idle timeout before confirm: the confirm click arrives too late.
        _reach_confirm(b)
        csrf = b.csrf
        clock.t += idle + 1
        b.post("/confirm", {"action": "confirm", "csrf": csrf or ""})
        expect_view(b, "choose_entry")
        nothing_saved()

        # Max age before confirm (kept active by revisions until too old).
        _reach_confirm(b)
        step = max_age / 3
        assert step < idle
        for _ in range(3):
            clock.t += step
            b.post("/confirm", {"action": "revise"})
            expect_view(b, "confirm_summary")
        clock.t += 2
        b.post("/confirm", {"action": "confirm"})
        expect_view(b, "choose_entry")
        nothing_saved()

        # Timed out and swept in the background before the click.
        _reach_confirm(b)
        csrf = b.csrf
        clock.t += idle + 1
        b.app.state.sessions.sweep()
        b.post("/confirm", {"action": "confirm", "csrf": csrf or ""})
        expect_view(b, "choose_entry")
        nothing_saved()

        # A confirm that fails CSRF / same-origin checks is not a confirmation.
        _reach_confirm(b)
        r = b.c.post("/confirm", data={"action": "confirm"})
        assert r.status_code == 403
        r = b.c.post(
            "/confirm",
            data={"action": "confirm", "csrf": b.csrf or ""},
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert r.status_code == 403
        r = b.c.post("/confirm", data={"action": "submit", "csrf": b.csrf or ""})
        assert r.status_code == 400
        nothing_saved()

        # Finally confirm: exactly one file, holding the confirmed summary.
        b.post("/confirm", {"action": "confirm"})
        expect_view(b, "ticket_issued")
        files = files_under(outbox)
        assert len(files) == 1 and files[0].suffix == ".age"
        assert _ticket_rows(data_dir) == 1
        [payload] = _decrypt_all(outbox, identity)
        assert payload["summary"] == JA_SUMMARY

    # Degraded static form: writing the summary is not confirming it.
    with running_app(data_dir, FakeLLM(fail=["clarify"])) as b:
        b.start("opinion")
        b.post("/message", {"text": STATIC_RAW})
        expect_view(b, "static_form")
        b.post("/form", {"summary": STATIC_SUMMARY, "category": "hours"})
        expect_view(b, "confirm_summary")
        assert len(files_under(outbox)) == 1
        b.post("/confirm", {"action": "abandon"})
        assert len(files_under(outbox)) == 1
        assert _ticket_rows(data_dir) == 1


# ---------------------------------------------------------------- keys


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    e: BaseException | None = exc
    while e is not None and e not in chain:
        chain.append(e)
        e = e.__cause__ or e.__context__
    return chain


SECRET_ENV_VARS = (
    "PHENI_AGE_IDENTITY",
    "PHENI_AGE_IDENTITY_FILE",
    "PHENI_AGE_KEY_FILE",
    "AGE_IDENTITY",
    "AGE_KEY_FILE",
    "SOPS_AGE_KEY_FILE",
)


def test_server_holds_public_key_only(sandbox, monkeypatch):
    ident = x25519.Identity.generate()
    secret = str(ident)
    public = str(ident.to_public())
    assert secret.startswith("AGE-SECRET-KEY-")
    monkeypatch.delenv("PHENI_DEV_FAKE_STORAGE", raising=False)
    data_dir = sandbox / "data"

    # 1. A private key in PHENI_AGE_RECIPIENTS refuses to start, alone or
    #    mixed with a valid public key, upper or lower case (age keys are
    #    Bech32, which is case-insensitive). No error message anywhere in the
    #    exception chain (load_recipients, build_storage, create_app) may
    #    contain the configured key: a traceback would print it.
    for value in (
        secret,
        f"{public},{secret}",
        secret.lower(),
        f"{public}, {secret.lower()} ",
    ):
        monkeypatch.setenv("PHENI_AGE_RECIPIENTS", value)
        for call, expected in (
            (load_recipients, ValueError),
            (lambda: build_storage(settings_for(data_dir).storage), StorageConfigError),
            (lambda: create_app(settings_for(data_dir), llm=None), StorageConfigError),
        ):
            with pytest.raises(expected) as exc_info:
                call()
            for err in _exception_chain(exc_info.value):
                text = " ".join([str(err), *map(str, err.args)]).upper()
                assert secret.upper() not in text, (
                    f"{type(err).__name__} message echoes the private key ({value[:6]!r}...)"
                )
        assert not data_dir.exists()

    # The entry point exits instead of serving.
    import app.__main__ as entry

    monkeypatch.setenv("PHENI_AGE_RECIPIENTS", secret)
    monkeypatch.setenv("PHENI_DATA_DIR", str(data_dir))
    monkeypatch.setattr(entry, "configure_logging", lambda: None)
    served: list[object] = []
    monkeypatch.setattr(entry.uvicorn, "run", lambda *a, **k: served.append(a))
    with pytest.raises(SystemExit) as sys_exit:
        entry.main()
    assert served == []
    assert secret.upper() not in str(sys_exit.value.code).upper()

    # 2. app/ contains no decryption code at all.
    forbidden_names = {"decrypt", "decrypt_file", "decrypt_io", "Identity", "passphrase"}
    forbidden_literals = {"--decrypt", "--identity"}
    offenders: list[str] = []
    for path in app_python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            name = None
            if isinstance(node, ast.Name):
                name = node.id
            elif isinstance(node, ast.Attribute):
                name = node.attr
            elif isinstance(node, ast.alias):
                name = node.name.rsplit(".", 1)[-1]
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                name = node.name
            if name is not None and name in forbidden_names:
                offenders.append(f"{rel(path)}:{getattr(node, 'lineno', '?')} {name}")
        for lit in string_literals(path):
            if any(tok in lit.split() for tok in forbidden_literals):
                offenders.append(f"{rel(path)}: string {lit!r}")
    assert APP_DIR.is_dir()
    assert offenders == [], "decryption code in app/: " + ", ".join(offenders)

    # 3. No identity file is read: plant private keys wherever a server might
    #    look and run startup + a full flow + shutdown.
    home = sandbox / "home"
    planted = [
        home / ".config" / "age" / "keys.txt",
        home / ".config" / "sops" / "age" / "keys.txt",
        home / ".age" / "key.txt",
        home / ".ssh" / "id_ed25519",
        data_dir / "identity.txt",
        data_dir / "key.txt",
        data_dir / "age.key",
        sandbox / "cwd" / "identity.txt",
        sandbox / "cwd" / "key.txt",
        sandbox / "cwd" / ".env",
    ]
    for p in planted:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(secret + "\n", encoding="utf-8")
    for var, p in zip(SECRET_ENV_VARS, planted, strict=False):
        monkeypatch.setenv(var, str(p))
    monkeypatch.setenv("PHENI_AGE_RECIPIENTS", public)

    opened: list[Path] = []
    real_open = builtins.open
    real_os_open = os.open

    def recording_open(file, *a, **k):  # type: ignore[no-untyped-def]
        if isinstance(file, str | bytes | os.PathLike):
            opened.append(Path(os.fsdecode(file)))
        return real_open(file, *a, **k)

    def recording_os_open(path, *a, **k):  # type: ignore[no-untyped-def]
        opened.append(Path(os.fsdecode(path)))
        return real_os_open(path, *a, **k)

    monkeypatch.setattr(builtins, "open", recording_open)
    monkeypatch.setattr(io, "open", recording_open)
    monkeypatch.setattr(os, "open", recording_os_open)
    with running_app(data_dir, FakeLLM()) as b:
        opinion_flow_ja(b)
    monkeypatch.setattr(builtins, "open", real_open)
    monkeypatch.setattr(io, "open", real_open)
    monkeypatch.setattr(os, "open", real_os_open)

    assert opened, "expected the app to open some files (templates, config)"
    planted_set = {p.resolve() for p in planted}
    for p in opened:
        full = (p if p.is_absolute() else sandbox / "cwd" / p).resolve()
        assert full not in planted_set, f"the app read an identity file: {p}"
        if full.is_file() and full.stat().st_size < 1_000_000:
            assert b"AGE-SECRET-KEY" not in full.read_bytes().upper(), f"read a private key: {p}"


# ---------------------------------------------------------------- submission shape


def test_submission_fields_and_json_keys_are_allowlisted():
    # The boundary object has no room for raw text.
    assert {f.name for f in dataclasses.fields(Submission)} == SUBMISSION_FIELDS
    assert Submission.__dataclass_params__.frozen  # type: ignore[attr-defined]

    sub = Submission(
        kind=SubmissionKind.OPINION, summary=JA_SUMMARY, category="hours", degraded=False, lang="ja"
    )
    payload = json.loads(serialize_submission(sub, ticket_id="ABCD-EFGH-JKMN", today=date.today()))
    assert set(payload) == SUBMISSION_JSON_KEYS
    assert payload["date"] == date.today().isoformat()  # date only, no time of day

    # The serializer picks keys by name: an extra attribute on a wider object
    # (e.g. a raw-text field added later) is not written into the ciphertext.
    @dataclasses.dataclass(frozen=True)
    class Wider(Submission):
        raw_text: str = JA_RAW1
        transcript: tuple[str, ...] = (JA_RAW1, JA_RAW2)

    wide = Wider(kind=SubmissionKind.OPINION, summary=JA_SUMMARY, category="hours")
    blob = serialize_submission(wide, ticket_id="ABCD-EFGH-JKMN", today=date.today())
    assert set(json.loads(blob)) == SUBMISSION_JSON_KEYS
    assert not leaked(blob, (JA_RAW1, JA_RAW2, "pvmark"))

    # repr of a Submission never shows the summary (it ends up in tracebacks).
    assert JA_SUMMARY not in repr(sub)
    assert ZH_SUMMARY not in repr(
        Submission(kind=SubmissionKind.OPINION, summary=ZH_SUMMARY, category="hours")
    )

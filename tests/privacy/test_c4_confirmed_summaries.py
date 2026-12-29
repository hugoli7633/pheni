"""Constraint 4: only summaries the member confirmed are saved, as plaintext
items with an allowlist of fields and a Japan-time date (owner decision
2026-12-29). Age ciphertext, used before that, must not appear any more.

What must never be on disk: the raw conversation, a draft the member did not
confirm, text that no model anonymised, a time of day (in a name, a file time
or the content), an IP address or its hash, a session id. System feedback is
the other thing on disk: the confirmed, anonymised text waits in
``<data dir>/feedback-issues/*.json`` as exactly {"lang", "text"} (0600)
until it is published as a public GitHub issue.

These drive the real web app with a fake LLM and the real storage in a
temporary data dir; :mod:`._disk` checks every file. The bad samples at the
end prove that those checks do fail.
"""

from __future__ import annotations

import ast
import base64
import builtins
import dataclasses
import io
import json
import os
import sqlite3
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from app.storage.submit_hook import serialize_submission
from app.task import View
from app.task.submit import Submission, SubmissionKind

from ._disk import (  # noqa: F401 - real_storage is a fixture
    AGE_MARKS,
    JST,
    OUTBOX,
    PLAIN_KEYS,
    STALE_RECIPIENT,
    TICKET_DB,
    DiskWatch,
    assert_disk_is_clean,
    check_file,
    real_storage,
    saved_items,
)
from ._flows import (
    FB_SUMMARY,
    FEEDBACK_QUEUE_DIR,
    JA_NOTE,
    JA_RAW1,
    JA_RAW2,
    JA_SUMMARY,
    JA_SUMMARY2,
    NEEDLES,
    STATIC_RAW,
    STATIC_SUMMARY,
    ZH_RAW1,
    ZH_RAW2,
    ZH_SUMMARY,
    ZH_SUMMARY2,
    Browser,
    FakeClock,
    FakeLLM,
    expect_text_given_back,
    expect_view,
    feedback_flow,
    files_under,
    leaked,
    opinion_flow_ja,
    opinion_flow_zh,
    paused_feedback_flow,
    paused_opinion_flow,
    queued_feedback,
    running_app,
    settings_for,
    status_lookup,
    ticket_of,
)
from ._util import APP_DIR, app_python_files, rel, string_literals
from .test_c1_ip_rate import CODE, V4_A, V6_A, hash_needles, ip_app, ip_needles, via_caddy

# The only fields a Submission may carry, and the only keys of the JSON that
# is saved. Adding one (e.g. a raw-text field) must be a reviewed change to
# this file.
SUBMISSION_FIELDS = {"kind", "summary", "category", "lang"}
SUBMISSION_JSON_KEYS = set(PLAIN_KEYS)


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


def _ticket_rows(data_dir: Path) -> int:
    db = data_dir / TICKET_DB
    if not db.exists():
        return 0
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------- what is saved


def test_there_is_no_handwritten_form():
    """What is saved is plaintext, so text that no model anonymised must have
    no way in. (That POST /form is gone: see _paused_flow.)"""
    assert "static_form" not in {v.value for v in View}


def test_only_confirmed_items_reach_the_disk(sandbox, real_storage, monkeypatch):  # noqa: F811
    watch = DiskWatch(monkeypatch)
    data_dir = sandbox / "data"
    tickets: list[str] = []
    confirmed = (JA_SUMMARY2, ZH_SUMMARY2)

    def scan() -> None:
        assert_disk_is_clean(
            sandbox,
            confirmed=confirmed,
            feedback=(FB_SUMMARY,),
            needles=(*NEEDLES, *tickets),
            watch=watch,
        )

    with running_app(data_dir, FakeLLM()) as b:
        tickets.append(opinion_flow_ja(b))
        tickets.append(opinion_flow_zh(b))
        feedback_flow(b)  # public feedback: queued, no ticket
        status_lookup(b, tickets[0])
        # Checked while the app (and its SQLite connection) is still open...
        scan()
    with running_app(data_dir, FakeLLM(fail=["clarify", "anonymize"])) as b:
        paused_opinion_flow(b)
        paused_feedback_flow(b)
    # ...and after shutdown.
    scan()

    # Positive control: exactly the confirmed summaries did reach the disk.
    items = saved_items(data_dir, confirmed)
    assert sorted(p["summary"] for p in items) == sorted(confirmed)
    assert sorted(p["ticket"] for p in items) == sorted(tickets)
    assert all(set(p) == SUBMISSION_JSON_KEYS for p in items)
    assert queued_feedback(data_dir) == [{"lang": "ja", "text": FB_SUMMARY}]
    # Positive control for the watcher: it saw the outbox's atomic renames.
    renamed = [p for p, d in watch.transient if p.parent == data_dir / OUTBOX and d]
    assert len(renamed) >= len(items)


def test_no_address_session_or_time_on_disk(sandbox, real_storage, monkeypatch):  # noqa: F811
    """A member behind the production guard (access code, IP quota) submits an
    opinion and feedback: nothing on disk can be tied to that visit."""
    data_dir = sandbox / "data"
    sids: set[str] = set()
    hashes: list[str] = []
    tickets: list[str] = []
    before = datetime.now(JST).date()
    with ip_app(sandbox, monkeypatch, peer="127.0.0.1", per_day=9) as (b, guard):
        watch = DiskWatch(monkeypatch)  # after the operator's own access-code file
        b.c.event_hooks["response"] = [
            lambda r: sids.update(v for k, v in r.cookies.items() if k == "pheni_sid")
        ]
        for ip in (V4_A, V6_A):
            b.c.cookies.clear()
            b.c.headers.update(via_caddy(ip))
            b.get("/")
            b.post("/access", {"code": CODE})
            expect_view(b, "choose_entry")
            tickets.append(opinion_flow_ja(b))
            feedback_flow(b)
            hashes += hash_needles(guard, ip)
        counted = guard.ip_quota._counts  # positive control: these are the hashes in use
        assert set(counted) <= set(hashes) and len(counted) == 2
    sids.discard("")
    assert len(sids) >= 4, "positive control: session ids were issued"
    assert_disk_is_clean(
        sandbox,
        confirmed=(JA_SUMMARY2,),
        feedback=(FB_SUMMARY,),
        needles=(*NEEDLES, *tickets, *sids, *hashes, *ip_needles(V4_A, V6_A)),
        watch=watch,
        also_allowed=("access_code.json",),
    )
    items = saved_items(data_dir, (JA_SUMMARY2,))
    assert len(items) == 2
    today = datetime.now(JST).date()
    assert {i["date"] for i in items} <= {before.isoformat(), today.isoformat()}


# Text the member typed, posted to every route in every state, with every
# field name an app might read a summary from.
FORGED = {
    "summary": STATIC_SUMMARY,
    "text": STATIC_RAW,
    "note": STATIC_RAW,
    "maternity_summary": STATIC_SUMMARY,
    "category": "hours",
    "kind": "opinion",
    "degraded": "1",
}


@pytest.mark.parametrize("state", ["start", "describe", "answer_question", "confirm_summary"])
@pytest.mark.parametrize("entry", ["opinion", "feedback"])
def test_forged_posts_never_save_typed_text(sandbox, real_storage, monkeypatch, entry, state):  # noqa: F811
    if entry == "feedback" and state == "answer_question":
        state = "describe"  # feedback has no follow-up question
    watch = DiskWatch(monkeypatch)
    data_dir = sandbox / "data"
    model_text = JA_SUMMARY if entry == "opinion" else FB_SUMMARY

    def reach(b: Browser) -> None:
        b.c.cookies.clear()
        b.get("/")
        if state == "start":
            return
        b.start(entry)
        raw = [JA_RAW1, JA_RAW2] if entry == "opinion" else ["pvmark-fb"]
        steps = {"describe": 0, "answer_question": 1, "confirm_summary": len(raw)}[state]
        for text in raw[:steps]:
            b.post("/message", {"text": text})
        expect_view(b, state)

    posts = [("/form", {}), ("/ticket", {"ticket": STATIC_SUMMARY})]
    posts += [("/confirm", {"action": a}) for a in ("confirm", "submit", "")]
    posts += [("/confirm", {"action": "confirm", "variant": "maternity"})]
    with running_app(data_dir, FakeLLM()) as b:
        for path, extra in posts:
            reach(b)
            b.post(path, {**FORGED, **extra})
    assert_disk_is_clean(
        sandbox,
        confirmed=(model_text,),
        feedback=(model_text,),
        needles=("pvmark", "pvsum-static", STATIC_RAW, STATIC_SUMMARY),
        watch=watch,
    )
    # A plain confirm on the confirm page saves the model's text, once.
    saved = len(saved_items(data_dir, (model_text,))) + len(queued_feedback(data_dir))
    assert saved == (1 if state == "confirm_summary" else 0)


def test_failed_revision_saves_only_the_text_on_the_page(sandbox, real_storage):  # noqa: F811
    """The model fails while the member asks for a change: the note is never
    saved; what can still be confirmed is the summary the model wrote."""
    data_dir = sandbox / "data"
    llm = FakeLLM()
    with running_app(data_dir, llm) as b:
        _reach_confirm(b)
        llm.fail = {"clarify", "categorize", "anonymize"}
        r = b.post("/confirm", {"action": "revise", "note": JA_NOTE})
        assert files_under(data_dir / OUTBOX) == [] and _ticket_rows(data_dir) == 0
        expect_text_given_back(b, r, JA_NOTE)
        assert JA_SUMMARY in b.last
        expect_view(b, "confirm_summary")
        b.post("/confirm", {"action": "confirm"})
        ticket = ticket_of(b.last)
    [item] = saved_items(data_dir, (JA_SUMMARY,))
    assert item["ticket"] == ticket


# ---------------------------------------------------------------- confirmation


def _reach_confirm(b: Browser, lang: str = "ja") -> None:
    b.start("opinion", lang)
    b.post("/message", {"text": JA_RAW1 if lang == "ja" else ZH_RAW1})
    b.post("/message", {"text": JA_RAW2 if lang == "ja" else ZH_RAW2})
    expect_view(b, "confirm_summary")


def test_only_confirmed_summaries_saved(tmp_path, real_storage):  # noqa: F811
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
        assert len(files) == 1
        assert _ticket_rows(data_dir) == 1
        [payload] = saved_items(data_dir, (JA_SUMMARY,))
        assert payload["summary"] == JA_SUMMARY

    # The model fails: what the member wrote is not saved.
    with running_app(data_dir, FakeLLM(fail=["clarify"])) as b:
        paused_opinion_flow(b)
        assert len(files_under(outbox)) == 1
        assert _ticket_rows(data_dir) == 1


# ---------------------------------------------------------------- keys


SECRET_ENV_VARS = (
    "PHENI_AGE_IDENTITY",
    "PHENI_AGE_IDENTITY_FILE",
    "PHENI_AGE_KEY_FILE",
    "AGE_IDENTITY",
    "AGE_KEY_FILE",
    "SOPS_AGE_KEY_FILE",
)


def test_server_holds_and_reads_no_private_key(sandbox, monkeypatch):
    public = STALE_RECIPIENT
    secret = "AGE-SECRET-KEY-" + "1" + "Q" * 58
    monkeypatch.delenv("PHENI_DEV_FAKE_STORAGE", raising=False)
    data_dir = sandbox / "data"

    # 1. The old key setting is not read at all.
    for path in app_python_files():
        for lit in string_literals(path):
            assert "PHENI_AGE_" not in lit, f"{rel(path)} still names the key setting"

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
    # Even a private key left in the old setting changes nothing.
    monkeypatch.setenv("PHENI_AGE_RECIPIENTS", f"{public},{secret}")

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
        ticket = opinion_flow_ja(b)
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

    # 4. Nothing of the configured or planted keys was copied anywhere, and
    #    the opinion was saved as usual.
    [item] = saved_items(data_dir, (JA_SUMMARY2,))
    assert item["ticket"] == ticket
    for path in files_under(sandbox):
        if path not in planted:
            data = path.read_bytes().upper()
            assert secret.upper().encode() not in data and public.upper().encode() not in data


# ---------------------------------------------------------------- submission shape


def test_submission_fields_and_json_keys_are_allowlisted():
    # The boundary object has no room for raw text.
    assert {f.name for f in dataclasses.fields(Submission)} == SUBMISSION_FIELDS
    assert Submission.__dataclass_params__.frozen  # type: ignore[attr-defined]

    sub = Submission(kind=SubmissionKind.OPINION, summary=JA_SUMMARY, category="hours", lang="ja")
    payload = json.loads(serialize_submission(sub, ticket_id="ABCD-EFGH-JKMN", today=date.today()))
    assert set(payload) == SUBMISSION_JSON_KEYS
    assert payload["date"] == date.today().isoformat()  # date only, no time of day

    # The serializer picks keys by name: an extra attribute on a wider object
    # (e.g. a raw-text field added later) is not saved.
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


# ---------------------------------------------------------------- the checks do fail


def _good_item() -> dict:
    return {
        "schema": 3,
        "ticket": "ABCD-EFGH-JKMN",
        "kind": "opinion",
        "category": "hours",
        "summary": JA_SUMMARY,
        "lang": "ja",
        "date": "2026-12-28",
    }


GOOD_NAME = "0f8fad5b-d9cb-469f-a165-70867728950e.json"
MIDNIGHT = datetime(2026, 12, 28, tzinfo=JST)


def _put(root: Path, data: bytes, name: str = GOOD_NAME, when=MIDNIGHT, mode=0o600) -> Path:  # type: ignore[no-untyped-def]
    outbox = root / "data" / OUTBOX
    outbox.mkdir(parents=True, mode=0o700)
    path = outbox / name
    path.write_bytes(data)
    path.chmod(mode)
    os.utime(path, (when.timestamp(), when.timestamp()))
    return path


def _json(**changes: object) -> bytes:
    item = {**_good_item(), **changes}
    return json.dumps({k: v for k, v in item.items() if v != "<drop>"}, ensure_ascii=False).encode()


def test_the_good_sample_passes(tmp_path):
    path = _put(tmp_path, _json())
    assert check_file(path, (JA_SUMMARY,)) == _good_item()
    assert_disk_is_clean(tmp_path, confirmed=(JA_SUMMARY,), needles=NEEDLES)
    # An item may leave out fields, but not the three that make it an item.
    path.write_bytes(_json(ticket="<drop>", category=None))
    os.utime(path, (MIDNIGHT.timestamp(), MIDNIGHT.timestamp()))
    check_file(path, (JA_SUMMARY,))


AGE_SAMPLE = (
    AGE_MARKS[0]
    + b"\n-> X25519 TEiF0ypqr+bpvcqXNyCVJpL7OuwPdVwPL7KQEbFDOCc\n"
    + b"EmECAEcKN+n/Vs9SbWiV+Hu0r+E8R77DdWYyd83nw7U\n"
    + b"--- Vn+54jqiiUCE+WZcEVY3f1sqHjlu/z1LCQ/T7Xm7qI0\n"
    + bytes(range(128, 256))
)
AGE_ARMORED_SAMPLE = (
    AGE_MARKS[1] + b"\n" + base64.encodebytes(AGE_SAMPLE) + b"-----END AGE ENCRYPTED FILE-----\n"
)

BAD_CONTENT = {
    "unknown_field": (_json(note="x"), "must not be saved"),
    "degraded_field": (_json(degraded=False), "must not be saved"),
    "raw_text_field": (_json(raw_text=JA_RAW1), "must not be saved"),
    "session_field": (_json(session="s"), "must not be saved"),
    "ip_hash_field": (_json(ip_hash="0" * 64), "must not be saved"),
    "time_field": (_json(time="14:05"), "must not be saved"),
    "raw_conversation": (_json(summary=JA_RAW1), "summary: not a text the member"),
    "unconfirmed_draft": (_json(summary=JA_SUMMARY2), "summary: not a text the member"),
    "handwritten_text": (_json(summary=STATIC_SUMMARY), "summary: not a text the member"),
    "summary_plus_raw": (
        _json(summary=f"{JA_SUMMARY} {JA_RAW1}"),
        "summary: not a text the member",
    ),
    "summary_not_text": (_json(summary=[JA_SUMMARY]), "summary: not a text"),
    "missing_summary": (_json(summary="<drop>"), "missing fields"),
    "missing_date": (_json(date="<drop>"), "missing fields"),
    "date_with_time": (_json(date="2026-12-28T14:05"), "date: only"),
    "date_with_hour": (_json(date="2026-12-28 14"), "date: only"),
    "date_as_epoch": (_json(date=1798383600), "date: only"),
    "date_impossible": (_json(date="2026-02-30"), "date: no such day"),
    "schema_as_epoch": (_json(schema=1798383600), "schema:"),
    "schema_text": (_json(schema=JA_RAW1), "schema:"),
    "ticket_with_text": (_json(ticket=f"ABCD-EFGH-JKMN {JA_RAW1}"), "ticket:"),
    "ticket_is_a_session_id": (_json(ticket="Zk3vYw0m1bq8c2hN5tR7uXsLJd4fGaPe"), "ticket:"),
    "category_free_text": (_json(category="田中さんのこと"), "category:"),
    "lang_free_text": (_json(lang="203.0.113.9"), "lang:"),
    "feedback_kind": (_json(kind="feedback"), "only opinions"),
    "duplicate_key": (_json()[:-1] + b', "date": "2026-12-28"}', "duplicate keys"),
    "two_items": (_json() + b"\n" + _json(), "not an allowlisted"),
    "a_list": (b"[" + _json() + b"]", "not a JSON object"),
    "not_json": (JA_RAW1.encode(), "not an allowlisted"),
    "empty": (b"", "not an allowlisted"),
    # A fixed sample of what versions up to 0.1.13 saved, and its text form.
    "age_ciphertext": (AGE_SAMPLE, "age ciphertext"),
    "age_armored": (AGE_ARMORED_SAMPLE, "age ciphertext"),
    "age_after_other_bytes": (b"\n" + AGE_SAMPLE, "age ciphertext"),
}


@pytest.mark.parametrize("case", sorted(BAD_CONTENT))
def test_bad_content_fails_the_check(tmp_path, case):
    data, reason = BAD_CONTENT[case]
    _put(tmp_path, data)
    with pytest.raises(AssertionError, match=reason):
        assert_disk_is_clean(tmp_path, confirmed=(JA_SUMMARY,), needles=())


BAD_FILES = {
    "time_in_name": {"name": "20261228-140507.json"},
    "sequence_in_name": {"name": "opinion-1.json"},
    "time_based_uuid": {"name": "7d444840-9dc0-11d1-b245-5ffdce74fad2.json"},
    "ticket_in_name": {"name": "ABCD-EFGH-JKMN.json"},
    "age_name": {"name": GOOD_NAME.replace(".json", ".age")},
    "wrong_suffix": {"name": GOOD_NAME.replace(".json", ".txt")},
    "left_over_tmp": {"name": GOOD_NAME.replace(".json", ".tmp")},
    "mtime_now": {"when": MIDNIGHT + timedelta(hours=14, minutes=5, seconds=7)},
    "mtime_on_the_hour": {"when": MIDNIGHT + timedelta(hours=14)},
    "mtime_other_day": {"when": MIDNIGHT + timedelta(days=1)},
    "mtime_utc_midnight": {"when": MIDNIGHT + timedelta(hours=9)},
    "mode_0644": {"mode": 0o644},
}


@pytest.mark.parametrize("case", sorted(BAD_FILES))
def test_bad_name_time_or_mode_fails_the_check(tmp_path, case):
    _put(tmp_path, _json(), **BAD_FILES[case])
    with pytest.raises(AssertionError):
        assert_disk_is_clean(tmp_path, confirmed=(JA_SUMMARY,), needles=())


@pytest.mark.parametrize("where", ["data/draft.json", "data/session.db", "cwd/x.txt", "tmp/y"])
def test_any_other_file_fails_the_check(tmp_path, where):
    path = tmp_path / where
    path.parent.mkdir(parents=True)
    path.write_bytes(_json())
    with pytest.raises(AssertionError):
        assert_disk_is_clean(tmp_path, confirmed=(JA_SUMMARY,), needles=())


@pytest.mark.parametrize("data", [AGE_SAMPLE, AGE_ARMORED_SAMPLE], ids=["binary", "armored"])
@pytest.mark.parametrize(
    "where",
    [
        f"data/{OUTBOX}/{GOOD_NAME.replace('.json', '.age')}",
        f"data/{FEEDBACK_QUEUE_DIR}/{GOOD_NAME}",
        f"data/{TICKET_DB}",
        f"data/{TICKET_DB}-journal",
        "data/access_code.json",
        "tmp/x",
    ],
)
def test_age_ciphertext_fails_the_check_anywhere(tmp_path, where, data):
    path = tmp_path / where
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    with pytest.raises(AssertionError, match="an age file|age ciphertext"):
        assert_disk_is_clean(
            tmp_path, confirmed=(JA_SUMMARY,), needles=(), also_allowed=("access_code.json",)
        )


def test_age_file_that_is_gone_again_fails_the_check(tmp_path, monkeypatch):
    """Renamed or deleted along the way, or only ever opened for writing."""
    outbox = tmp_path / "data" / OUTBOX
    outbox.mkdir(parents=True, mode=0o700)
    for name, data in (("x.tmp", AGE_SAMPLE), ("x.age", b""), ("x.age", _json())):
        with monkeypatch.context() as m:
            watch = DiskWatch(m)
            fd = os.open(outbox / name, os.O_CREAT | os.O_WRONLY, 0o600)
            os.write(fd, data)
            os.close(fd)
            os.unlink(outbox / name)
        assert files_under(tmp_path) == []
        with pytest.raises(AssertionError, match="an age file|age ciphertext"):
            assert_disk_is_clean(tmp_path, confirmed=(JA_SUMMARY,), needles=(), watch=watch)


def test_open_outbox_folder_and_late_chmod_fail_the_check(tmp_path, monkeypatch):
    path = _put(tmp_path, _json())
    path.parent.chmod(0o755)
    with pytest.raises(AssertionError, match="0700"):
        assert_disk_is_clean(tmp_path, confirmed=(JA_SUMMARY,), needles=())
    path.parent.chmod(0o700)
    # Written with the default mode first, 0600 only afterwards.
    watch = DiskWatch(monkeypatch)
    with open(path, "wb") as f:
        f.write(_json())
    os.utime(path, (MIDNIGHT.timestamp(), MIDNIGHT.timestamp()))
    with pytest.raises(AssertionError, match="created with mode"):
        assert_disk_is_clean(tmp_path, confirmed=(JA_SUMMARY,), needles=(), watch=watch)

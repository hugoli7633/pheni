"""Constraints 2, 3 and 4 for the maternity choice on the confirm screen (#30).

When an opinion involves pregnancy, ANONYMIZE may propose a second text
(``maternity_summary``) that keeps the maternity context; app/task/maternity.py
decides in code whether the member is offered it, and the member picks one on
the confirm screen. These tests pin the privacy properties listed in #30:

1. Only the chosen text is ever encrypted; the other one never reaches disk
   (not as plaintext, not inside the ciphertext, not in a transient file).
2. The unchosen text and the choice are wiped with the session on every way
   a session ends.
3. The Submission still has exactly its old fields; nothing carries a second
   text or the choice.
4. Logs cannot tell a maternity session from any other: same event sequence,
   no content, no maternity-specific event.
5. ``variant=maternity`` never saves something the member was not shown.
6. The variant is never offered when the member's own text does not mention
   pregnancy, the generalised summary does, or the variant adds a number,
   stage or due date, or is a rewrite rather than a small edit.
7. Neither text is in any repr, cookie or URL.
8. The choice works as a plain form post (no JavaScript), behind the session
   CSRF token, under the CSP (no inline script or style).

The fake LLM below answers from markers in the member text; the texts are
written so that the app's real code gate accepts the good variants.
"""

from __future__ import annotations

import dataclasses
import io
import json
import logging
import re
import time
import urllib.parse
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import httpx
import pyrage
import pytest
from pydantic import BaseModel
from pyrage import x25519

from app.llm import LLMResult
from app.logs import configure_logging
from app.storage.queue import AGE_MAGIC
from app.storage.submit_hook import StorageBackend, build_storage
from app.task import ConfirmDecision
from app.task.submit import Submission

from ._flows import (
    PUBLIC_FEEDBACK,
    Browser,
    FakeClock,
    expect_view,
    files_under,
    leaked,
    queued_feedback,
    running_app,
    settings_for,
    ticket_of,
)
from ._util import REPO_ROOT, deep_strings
from .test_c3_chat_endpoints import LINE_RE, RawRecords
from .test_c4_encrypted_summaries import SUBMISSION_FIELDS, DiskWatch

# ---------------------------------------------------------------- texts
# No digits in any marker: the code gate rejects variants that add numbers.

RAW_PREG = "妊娠中で、健診の通院のため半休を申請したが断られました pvmatraw"
RAW_NOTE = "もう少し短くしてください pvmatnote"
RAW_NOTE_DROP = "もう少し短くしてください pvdropvariant pvmatnote"
RAW_PLAIN = "残業が多くて困っています pvplainraw"

GEN_A = "通院が必要な健康上の事情で半休を申請したが断られた。条件を明確にしてほしい。pvgenA"
MAT_A = "妊娠中で健診の通院が必要なため半休を申請したが断られた。条件を明確にしてほしい。pvkeepA"
GEN_B = "通院が必要な健康上の事情で半休が取れない。条件を明確にしてほしい。pvgenB"
MAT_B = "妊娠中で健診の通院が必要なため半休が取れない。条件を明確にしてほしい。pvkeepB"
PLAIN = "ある部署で残業が多く、負担が大きい。人を増やしてほしい。pvplainsum"
PLAIN_MAT = "妊娠中で、ある部署で残業が多く、負担が大きい。人を増やしてほしい。pvplainkeep"

ZH_RAW = "我怀孕了，需要定期产检，但请半天假总被拒绝 pvmatrawzh"
ZH_GEN = "因为需要定期就医的健康原因申请半天假，但总被拒绝。希望明确请假条件。pvgenzh"
ZH_MAT = "因为怀孕期间需要定期就医的健康原因申请半天假，但总被拒绝。希望明确请假条件。pvkeepzh"

# Gate cases: member text marker -> (summary, proposed variant). Each variant
# must NOT be offered (property 6).
GATE_CASES: dict[str, tuple[str, str, str]] = {
    # member text never mentions pregnancy
    "no_mention": (
        "残業が多くて困っています pvgate-nomention",
        PLAIN,
        PLAIN_MAT,
    ),
    # the generalised summary is not generalised
    "summary_mentions": (
        RAW_PREG + " pvgate-summentions",
        "妊娠中の通院で半休を申請したが断られた。pvgenS",
        "妊娠中の健診の通院で半休を申請したが断られた。pvkeepS",
    ),
    # a new number (week / month of pregnancy)
    "new_number": (
        RAW_PREG + " pvgate-number",
        GEN_A,
        "妊娠7か月で通院が必要なため半休を申請したが断られた。条件を明確にしてほしい。pvkeepA",
    ),
    # stage of pregnancy in words
    "stage": (
        RAW_PREG + " pvgate-stage",
        GEN_A,
        "妊娠後期で通院が必要なため半休を申請したが断られた。条件を明確にしてほしい。pvkeepA",
    ),
    # due date
    "due_date": (
        RAW_PREG + " pvgate-duedate",
        GEN_A,
        "出産予定日が近く通院が必要なため半休を申請したが断られた。条件を明確にしてほしい。pvkeepA",
    ),
    # a rewrite from the raw words (a department slips in), not a small edit
    "rewrite": (
        RAW_PREG + " pvgate-rewrite",
        GEN_A,
        "妊娠中なので物流課の課長に健診の半休を頼んだのですが、前例がないと言われ断られました。pvkeepR",
    ),
}

GATE_VARIANTS = tuple(v for _, _, v in GATE_CASES.values())
ALL_TEXTS = (GEN_A, MAT_A, GEN_B, MAT_B, PLAIN, PLAIN_MAT, ZH_GEN, ZH_MAT, *GATE_VARIANTS)
MARKERS = ("pvmatraw", "pvmatnote", "pvplainraw", "pvgen", "pvkeep", "pvplain", "pvgate")


class MaternityLLM:
    """Clarify: nothing missing. Categorize: rules. Anonymize: by marker."""

    def __init__(self) -> None:
        self.names: list[str] = []

    async def complete_json[T: BaseModel](
        self,
        messages: Sequence[dict[str, str]],
        schema: type[T],
        *,
        schema_name: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResult[T]:
        name = schema_name or schema.__name__
        self.names.append(name)
        envelope = json.loads(messages[-1]["content"].split("\n", 1)[1])
        content: str = envelope["content"]
        context: dict[str, Any] = envelope.get("context", {})
        value: dict[str, Any]
        if name == "clarify":
            value = {"missing": [], "question": ""}
        elif name == "categorize":
            value = {"category": "rules"}
        elif name == "anonymize":
            value = self._anonymize(content, context)
        else:  # pragma: no cover
            raise AssertionError(f"unscripted LLM call {name}")
        return LLMResult(
            value=schema.model_validate(value), error_code=None, attempts=1, duration_ms=1
        )

    @staticmethod
    def _anonymize(content: str, context: dict[str, Any]) -> dict[str, Any]:
        for member, summary, variant in GATE_CASES.values():
            marker = member.split()[-1]
            if marker in content:
                return {"summary": summary, "maternity_summary": variant}
        if "pvmatrawzh" in content:
            return {"summary": ZH_GEN, "maternity_summary": ZH_MAT}
        if "pvmatraw" in content:
            if "revision_request" not in context:
                return {"summary": GEN_A, "maternity_summary": MAT_A}
            if "pvdropvariant" in context["revision_request"]:
                return {"summary": GEN_B}
            return {"summary": GEN_B, "maternity_summary": MAT_B}
        # Plain opinion / feedback: the model proposes a variant anyway; the
        # gate must refuse it (no pregnancy in the member text).
        return {"summary": PLAIN, "maternity_summary": PLAIN_MAT}


# ---------------------------------------------------------------- fixtures


@pytest.fixture
def identity(monkeypatch) -> x25519.Identity:
    ident = x25519.Identity.generate()
    monkeypatch.setenv("PHENI_AGE_RECIPIENTS", str(ident.to_public()))
    monkeypatch.delenv("PHENI_DEV_FAKE_STORAGE", raising=False)
    return ident


@pytest.fixture
def logs() -> Iterator[tuple[io.StringIO, RawRecords]]:
    stream = io.StringIO()
    raw = RawRecords()
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    saved_access = logging.getLogger("uvicorn.access").disabled
    configure_logging(level=logging.DEBUG, stream=stream)
    root.handlers.insert(0, raw)
    try:
        yield stream, raw
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in saved[0]:
            root.addHandler(h)
        root.setLevel(saved[1])
        logging.getLogger("uvicorn.access").disabled = saved_access


class CapturingSubmit:
    """Wraps the real age submit hook and keeps every Submission it is given."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.seen: list[Submission] = []

    async def submit(self, submission: Submission) -> str:
        self.seen.append(submission)
        return await self.inner.submit(submission)


def capturing_storage(data_dir: Path) -> tuple[StorageBackend, CapturingSubmit]:
    real = build_storage(settings_for(data_dir).storage)
    cap = CapturingSubmit(real.submit_hook)
    return (
        StorageBackend(
            submit_hook=cap,
            status_lookup=real.status_lookup,
            dev_fake=False,
            close=real.close,
        ),
        cap,
    )


# ---------------------------------------------------------------- helpers

URL_ATTR_RE = re.compile(r'\s(?:action|href|src|hx-[a-z]+)="([^"]*)"')
RADIO_RE = re.compile(r'<input type="radio" name="variant" value="(general|maternity)"( checked)?>')


def radios(html: str) -> dict[str, bool]:
    return {v: bool(c) for v, c in RADIO_RE.findall(html)}


def to_confirm(b: Browser, text: str = RAW_PREG, lang: str = "ja") -> None:
    b.start("opinion", lang)
    expect_view(b, "describe")
    b.post("/message", {"text": text})
    expect_view(b, "confirm_summary")


def decrypt_all(data_dir: Path, ident: x25519.Identity) -> list[dict[str, Any]]:
    out = []
    for p in sorted((data_dir / "outbox").glob("*")):
        data = p.read_bytes()
        assert data.startswith(AGE_MAGIC), p
        out.append(json.loads(pyrage.decrypt(data, [ident]).decode("utf-8")))
    return out


def sid_of(b: Browser) -> str:
    sid = b.c.cookies.get("pheni_sid")
    assert sid
    return sid


def content_in(*objs: object, needles: Sequence[str] = ALL_TEXTS) -> list[str]:
    found: set[str] = set()
    for obj in objs:
        for s in deep_strings(obj):
            found.update(leaked(s, needles))
    return sorted(found)


# ---------------------------------------------------------------- 1. + 3.


@pytest.mark.parametrize(
    ("form", "chosen", "other"),
    [
        ({"action": "confirm", "variant": "general"}, GEN_A, MAT_A),
        ({"action": "confirm"}, GEN_A, MAT_A),  # no field: the default
        ({"action": "confirm", "variant": "maternity"}, MAT_A, GEN_A),
    ],
    ids=["general", "no_field", "keep"],
)
def test_only_the_chosen_text_is_encrypted(tmp_path, identity, monkeypatch, form, chosen, other):
    watch = DiskWatch(monkeypatch)
    data_dir = tmp_path / "data"
    storage, cap = capturing_storage(data_dir)
    with running_app(data_dir, MaternityLLM(), storage=storage) as b:
        to_confirm(b)
        # Positive control: both texts were on offer.
        assert GEN_A in b.last and MAT_A in b.last
        assert radios(b.last) == {"general": True, "maternity": False}
        b.post("/confirm", form)
        expect_view(b, "ticket_issued")
        ticket = ticket_of(b.last)

    # The engine handed exactly one Submission with exactly the old fields,
    # and the unchosen text is nowhere in it (property 3).
    assert len(cap.seen) == 1
    sub = cap.seen[0]
    assert {f.name for f in dataclasses.fields(sub)} == SUBMISSION_FIELDS
    assert sub.summary == chosen
    assert content_in(sub) == [chosen]

    # Exactly one ciphertext; it decrypts to the chosen text only.
    payloads = decrypt_all(data_dir, identity)
    assert len(payloads) == 1 and payloads[0]["ticket"] == ticket
    assert payloads[0]["summary"] == chosen
    plaintext = json.dumps(payloads, ensure_ascii=False)
    assert other not in plaintext
    assert not leaked(plaintext, ("pvmatraw", other.rsplit("。", 1)[-1]))

    # Neither text as plaintext anywhere under tmp_path, now or transiently.
    for path in files_under(tmp_path):
        assert not leaked(path.read_bytes(), ALL_TEXTS), path
    for path, data in watch.transient:
        assert not leaked(data, ALL_TEXTS), f"transient {path}"


def test_chinese_choice_encrypts_only_the_chosen_text(tmp_path, identity):
    data_dir = tmp_path / "data"
    with running_app(data_dir, MaternityLLM()) as b:
        to_confirm(b, ZH_RAW, lang="zh")
        assert ZH_MAT in b.last
        b.post("/confirm", {"action": "confirm", "variant": "maternity"})
        expect_view(b, "ticket_issued")
        to_confirm(b, ZH_RAW, lang="zh")
        b.post("/confirm", {"action": "confirm", "variant": "general"})
        expect_view(b, "ticket_issued")
    summaries = sorted(p["summary"] for p in decrypt_all(data_dir, identity))
    assert summaries == sorted([ZH_MAT, ZH_GEN])


def test_revised_choice_encrypts_only_the_new_chosen_text(tmp_path, identity):
    data_dir = tmp_path / "data"
    with running_app(data_dir, MaternityLLM()) as b:
        to_confirm(b)
        b.post("/confirm", {"action": "revise", "note": RAW_NOTE})
        expect_view(b, "confirm_summary")
        assert GEN_B in b.last and MAT_B in b.last and MAT_A not in b.last
        assert radios(b.last) == {"general": True, "maternity": False}  # reset to default
        b.post("/confirm", {"action": "confirm", "variant": "maternity"})
        expect_view(b, "ticket_issued")
    payloads = decrypt_all(data_dir, identity)
    assert [p["summary"] for p in payloads] == [MAT_B]
    blob = json.dumps(payloads, ensure_ascii=False)
    assert not leaked(blob, (GEN_A, MAT_A, GEN_B))


# ---------------------------------------------------------------- 2.

END_PATHS = [
    "confirm_general",
    "confirm_keep",
    "abandon_button",
    "abandon_route",
    "revise_then_abandon",
    "submit_failed_then_abandon",
    "idle_timeout",
    "max_age",
    "background_sweep",
    "shutdown",
]


class FailOnce:
    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.fail = True

    async def submit(self, submission: Submission) -> str:
        if self.fail:
            self.fail = False
            raise RuntimeError("storage down")
        return await self.inner.submit(submission)


@pytest.mark.parametrize("path", END_PATHS)
def test_both_texts_and_the_choice_are_wiped_with_the_session(tmp_path, identity, path):
    clock = FakeClock()
    data_dir = tmp_path / "data"
    settings = settings_for(
        data_dir,
        PHENI_SESSION_IDLE_TTL_S="60",
        PHENI_SESSION_MAX_AGE_S="100",
        PHENI_SESSION_SWEEP_INTERVAL_S="0.01",
    )
    kw: dict[str, Any] = {}
    if path == "submit_failed_then_abandon":
        real = build_storage(settings.storage)
        kw["storage"] = StorageBackend(
            submit_hook=FailOnce(real.submit_hook),
            status_lookup=real.status_lookup,
            dev_fake=False,
            close=real.close,
        )
    cm = running_app(data_dir, MaternityLLM(), clock=clock, settings=settings, **kw)
    b = cm.__enter__()
    exited = False
    try:
        app = b.app
        store = app.state.sessions
        to_confirm(b)
        if path == "revise_then_abandon":
            b.post("/confirm", {"action": "revise", "note": RAW_NOTE})
            expect_view(b, "confirm_summary")
        session = store._sessions[sid_of(b)]
        st = session.attachment
        live = (GEN_B, MAT_B) if path == "revise_then_abandon" else (GEN_A, MAT_A)
        # Positive control: both texts live in the TaskState before the end.
        assert content_in(st, needles=live) == sorted(live)

        if path == "confirm_general":
            b.post("/confirm", {"action": "confirm", "variant": "general"})
            expect_view(b, "ticket_issued")
        elif path == "confirm_keep":
            b.post("/confirm", {"action": "confirm", "variant": "maternity"})
            expect_view(b, "ticket_issued")
        elif path in ("abandon_button", "revise_then_abandon"):
            b.post("/confirm", {"action": "abandon"})
            expect_view(b, "ended")
        elif path == "abandon_route":
            b.post("/abandon")
            expect_view(b, "ended")
        elif path == "submit_failed_then_abandon":
            b.post("/confirm", {"action": "confirm", "variant": "maternity"})
            expect_view(b, "confirm_summary")
            assert st.keep_maternity is True  # the choice is held in memory...
            assert radios(b.last) == {"general": False, "maternity": True}
            b.post("/abandon")  # ...and must go with the session
            expect_view(b, "ended")
        elif path == "idle_timeout":
            clock.t += 61
            b.get("/")
            expect_view(b, "choose_entry")
        elif path == "max_age":
            clock.t += 50
            b.post("/confirm", {"action": "revise", "note": RAW_NOTE})
            expect_view(b, "confirm_summary")
            clock.t += 55
            b.get("/")
            expect_view(b, "choose_entry")
        elif path == "background_sweep":
            clock.t += 61
            deadline = time.monotonic() + 5
            while len(store) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert len(store) == 0, "the background sweeper did not remove the session"
        elif path == "shutdown":
            cm.__exit__(None, None, None)
            exited = True
        else:  # pragma: no cover
            raise AssertionError(path)

        assert len(store) == 0
        left = content_in(store, session, st, app.state.engine, app.state.storage)
        assert left == [], f"{path}: {left} reachable after the session ended"
        assert st.summary is None
        assert st.maternity_summary is None
        assert st.keep_maternity is False
        assert session.attachment is None and session.messages == []
    finally:
        if not exited:
            cm.__exit__(None, None, None)


# ---------------------------------------------------------------- 4.


def _run_session(b: Browser, text: str, confirm_form: dict[str, str], revise: bool) -> None:
    to_confirm(b, text)
    if revise:
        b.post("/confirm", {"action": "revise", "note": "短くして pvmatnote"})
        expect_view(b, "confirm_summary")
    b.post("/confirm", confirm_form)
    expect_view(b, "ticket_issued")


def _events(out: str) -> list[str]:
    # Drop timestamp and level; keep logger, event and error code.
    return [line.split(" ", 3)[3] for line in out.splitlines() if " event=" in line]


@pytest.mark.parametrize("revise", [False, True], ids=["direct", "after_revise"])
def test_logs_cannot_tell_a_maternity_session_apart(tmp_path, identity, logs, revise):
    stream, raw = logs
    runs = {
        "offered_keep": (RAW_PREG, {"action": "confirm", "variant": "maternity"}),
        "offered_general": (RAW_PREG, {"action": "confirm", "variant": "general"}),
        "not_offered": (RAW_PLAIN, {"action": "confirm"}),
        "gate_refused": (GATE_CASES["new_number"][0], {"action": "confirm"}),
    }
    sequences: dict[str, list[str]] = {}
    for name, (text, form) in runs.items():
        start = stream.tell()
        before = len(raw.records)
        with running_app(tmp_path / f"data-{name}", MaternityLLM()) as b:
            _run_session(b, text, form, revise and name != "gate_refused")
            if name == "offered_keep":
                # Positive control: this run really offered and used the choice.
                assert decrypt_all(tmp_path / f"data-{name}", identity)[0]["summary"] in (
                    MAT_A,
                    MAT_B,
                )
        stream.seek(0, io.SEEK_END)
        sequences[name] = _events(stream.getvalue()[start:])
        assert len(raw.records) > before

    assert sequences["offered_keep"], "expected some log output"
    expected = sequences["not_offered"]
    for name in ("offered_keep", "offered_general"):
        assert sequences[name] == expected, f"{name} logs differently from a plain session"
    if not revise:
        assert sequences["gate_refused"] == expected

    out = stream.getvalue()
    needles = (*ALL_TEXTS, *MARKERS, RAW_PREG, RAW_PLAIN, "maternity", "妊", "keep_maternity")
    assert not leaked(out, needles), f"leaked into logs: {leaked(out, needles)}"
    for line in out.splitlines():
        assert LINE_RE.match(line), f"log line has more than event/duration/error: {line!r}"
    for name, msg, structured, text in raw.records:
        # The checkout directory's own name is not content; a record logged
        # from app/task/maternity.py still shows "maternity" after this.
        text = text.replace(str(REPO_ROOT), "<repo>")
        found = leaked(text, needles)
        assert not found, f"{name} handed {found} to logging (event {msg!r})"
        if name == "app" or name.startswith("app."):
            assert structured, f"{name} logged without log_event: {msg!r}"


# ---------------------------------------------------------------- 5.


def test_keep_without_an_offer_saves_nothing(tmp_path, identity):
    data_dir = tmp_path / "data"
    storage, cap = capturing_storage(data_dir)
    with running_app(data_dir, MaternityLLM(), storage=storage) as b:
        # A plain opinion: the model proposed a variant, the gate refused it.
        to_confirm(b, RAW_PLAIN)
        assert radios(b.last) == {} and PLAIN_MAT not in b.last
        b.post("/confirm", {"action": "confirm", "variant": "maternity"})
        expect_view(b, "confirm_summary")
        assert cap.seen == []

        # Offered, then a revision whose output has no variant: a page still
        # showing the old choice must not save the old (or any) variant.
        b.post("/abandon")
        to_confirm(b)
        assert MAT_A in b.last
        b.post("/confirm", {"action": "revise", "note": RAW_NOTE_DROP})
        expect_view(b, "confirm_summary")
        assert radios(b.last) == {} and MAT_A not in b.last and MAT_B not in b.last
        b.post("/confirm", {"action": "confirm", "variant": "maternity"})
        expect_view(b, "confirm_summary")
        assert cap.seen == []

        # A value that is neither option saves nothing either.
        b.post("/abandon")
        to_confirm(b)
        r = b.post("/confirm", {"action": "confirm", "variant": "both"})
        assert r.status_code == 400
        expect_view(b, "confirm_summary")
        assert cap.seen == []

        # Positive control: the plain confirm on that page does save.
        b.post("/confirm", {"action": "confirm"})
        expect_view(b, "ticket_issued")
    assert [s.summary for s in cap.seen] == [GEN_A]
    assert len(list(data_dir.glob("outbox/*"))) == 1


# ---------------------------------------------------------------- 6.


@pytest.mark.parametrize("case", list(GATE_CASES))
def test_gate_never_offers_a_bad_variant(tmp_path, identity, case):
    member, summary, variant = GATE_CASES[case]
    data_dir = tmp_path / "data"
    with running_app(data_dir, MaternityLLM()) as b:
        to_confirm(b, member)
        assert summary in b.last  # positive control: the LLM answer arrived
        assert radios(b.last) == {}, f"{case}: a choice was offered"
        assert variant not in b.last
        st = b.app.state.sessions._sessions[sid_of(b)].attachment
        assert st.maternity_summary is None
        assert variant not in content_in(st, needles=GATE_VARIANTS)
        b.post("/confirm", {"action": "confirm", "variant": "maternity"})
        expect_view(b, "confirm_summary")
        b.post("/confirm", {"action": "confirm"})
        expect_view(b, "ticket_issued")
    payloads = decrypt_all(data_dir, identity)
    assert [p["summary"] for p in payloads] == [summary]


def test_feedback_never_offers_the_choice(tmp_path, identity):
    data_dir = tmp_path / "data"
    with running_app(data_dir, MaternityLLM()) as b:
        b.start("feedback", "ja")
        b.post("/message", {"text": RAW_PREG})
        expect_view(b, "confirm_summary")
        assert radios(b.last) == {}
        assert MAT_A not in b.last
        b.post("/confirm", {"action": "confirm", "variant": "maternity"})
        expect_view(b, "confirm_summary")
        b.post("/confirm", {"action": "confirm"})
        # Changed 2026-12-16 (owner decision): feedback is queued for a public
        # GitHub issue instead of being encrypted (until PR #45: encrypted).
        # Either way only the generalised text leaves the session, and no
        # maternity variant is offered.
        expect_view(b, "feedback_sent" if PUBLIC_FEEDBACK else "ticket_issued")
    if PUBLIC_FEEDBACK:
        assert decrypt_all(data_dir, identity) == []
        assert queued_feedback(data_dir) == [{"lang": "ja", "text": GEN_A}]
    else:
        assert [p["summary"] for p in decrypt_all(data_dir, identity)] == [GEN_A]
        assert queued_feedback(data_dir) == []


# ---------------------------------------------------------------- 7.


def test_texts_never_in_reprs_cookies_or_urls(tmp_path, identity):
    data_dir = tmp_path / "data"
    seen: list[httpx.Response] = []
    with running_app(data_dir, MaternityLLM()) as b:
        b.c.event_hooks["response"] = [seen.append]
        to_confirm(b)
        sid = sid_of(b)
        app = b.app
        store = app.state.sessions
        session = store._sessions[sid]
        st = session.attachment
        reply = app.state.engine.view(sid)
        assert reply.maternity_summary == MAT_A  # positive control
        # While the session is live, with the choice set (as after a failed
        # submit), and again after it ended.
        st.keep_maternity = True
        live = [reply, st, session, store, app.state.engine, app.state.storage]
        for obj in live:
            text = repr(obj) + str(obj)
            assert not leaked(text, ALL_TEXTS), f"live {type(obj).__name__} repr leaks"
        st.keep_maternity = False
        b.post("/confirm", {"action": "confirm", "variant": "maternity"})
        expect_view(b, "ticket_issued")
        objs = [
            reply,
            st,
            session,
            store,
            ConfirmDecision("confirm", keep_maternity=True),
            dataclasses.replace(reply, keep_maternity=True),
        ]
        for obj in objs:
            text = repr(obj) + str(obj)
            assert not leaked(text, ALL_TEXTS), f"{type(obj).__name__} repr leaks"
        jar = list(b.c.cookies.jar)
    assert seen, "expected responses"
    bad = (*ALL_TEXTS, *MARKERS, "maternity")

    def check(where: str) -> None:
        for form in (where, urllib.parse.unquote(where), urllib.parse.unquote_plus(where)):
            assert not leaked(form, bad), where

    for r in seen:
        check(str(r.url))
        check(str(r.request.url))
        check(r.headers.get("location", ""))
        for cookie in r.headers.get_list("set-cookie"):
            check(cookie)
        assert r.request.url.query == b"", r.request.url
        # Every URL the page itself points at (form actions, htmx targets,
        # links, sources): a text in a URL would end up in proxy / browser
        # history even if this app never logs it.
        for attr in URL_ATTR_RE.findall(r.text):
            check(attr)
    for c in jar:
        check(f"{c.name}={c.value}")


# ---------------------------------------------------------------- 8.


def _main(html: str) -> str:
    return html.split("<main", 1)[1].split("</main>", 1)[0]


def _confirm_form(html: str) -> str:
    """The <form> that contains the confirm button."""
    before, _, after = _main(html).partition('value="confirm"')
    assert after, "no confirm button"
    return before.rsplit("<form", 1)[1] + after.split("</form>", 1)[0]


def test_choice_is_a_plain_form_with_csrf_under_the_csp(tmp_path, identity):
    data_dir = tmp_path / "data"
    with running_app(data_dir, MaternityLLM()) as b:
        to_confirm(b)
        page = b.last
        form = _confirm_form(page)
        # Both radios and the session token are inside the confirm form, so a
        # browser without JavaScript posts the choice with the confirm button.
        assert 'method="post"' in form and 'action="/confirm"' in form
        # Exact tags: no form= attribute moving a radio to another form.
        assert radios(form) == {"general": True, "maternity": False}
        assert len(re.findall(r'name="variant"', form)) == 2
        assert re.search(r'<input type="hidden" name="csrf" value="[0-9a-f]+">', form)
        main = _main(page)
        assert "<script" not in main.lower()
        assert not re.search(r"\sstyle\s*=", page, re.IGNORECASE)
        assert not re.search(r"\son[a-z]+\s*=", main, re.IGNORECASE)
        assert "<style" not in page.lower()

        # Without the CSRF token, or with a forged one, nothing is saved.
        token = b.csrf
        r = b.post("/confirm", {"action": "confirm", "variant": "maternity", "csrf": ""})
        assert r.status_code == 403
        r = b.post("/confirm", {"action": "confirm", "variant": "maternity", "csrf": "x" * 64})
        assert r.status_code == 403
        assert list(data_dir.glob("outbox/*")) == []

        # A plain post (no HX-Request header) with the token works.
        r = b.c.post("/confirm", data={"action": "confirm", "variant": "maternity", "csrf": token})
        assert r.status_code == 200 and 'data-view="ticket_issued"' in r.text
        assert r.text.lstrip().lower().startswith("<!doctype html>")  # a full page
        csp = r.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "style-src 'self'" in csp
        assert "unsafe-inline" not in csp
    assert [p["summary"] for p in decrypt_all(data_dir, identity)] == [MAT_A]

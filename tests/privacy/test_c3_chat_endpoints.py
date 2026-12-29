"""Constraint 3 (and 1), end to end: the chat endpoints log no content.

Full ja and zh flows plus the error paths (CSRF / cross-site rejection, too
long input, oversized form, LLM failure and LLM exception -> degrade, submit
failure, status lookup failure, unhandled error, expired session) are driven
through the web app while every log record and the process's stdout/stderr
are captured. No member text, summary, follow-up question, ticket id or
client IP may appear:

* in the emitted log lines (after the privacy filter), which must also have
  only event / duration_ms / error_code;
* in the raw log records before the filter (app code must not hand content
  to the logging system at all, so a misconfigured handler cannot leak it);
* on stdout / stderr.

(There is no SSE stream in P1: the chat is plain form posts + HTMX swaps.)
"""

from __future__ import annotations

import contextlib
import io
import logging
import re
import traceback
from collections.abc import Iterator

import pytest

from app.logs import configure_logging
from app.storage.submit_hook import StorageBackend, build_storage
from app.task.submit import Submission
from app.web.guard_hook import ALLOW

from ._disk import identity  # noqa: F401 - fixture, also for other modules
from ._flows import (
    JA_RAW1,
    JA_RAW2,
    NEEDLES,
    STATIC_FORM_APP,
    STATIC_RAW,
    STATIC_SUMMARY,
    ZH_RAW1,
    ZH_RAW2,
    Browser,
    FakeLLM,
    degraded_flow,
    expect_text_given_back,
    expect_view,
    feedback_flow,
    leaked,
    opinion_flow_ja,
    opinion_flow_zh,
    running_app,
    settings_for,
    status_lookup,
    ticket_of,
)
from ._util import LOG_TIME_RE

IPV4 = "203.0.113.77"
IPV6 = "2001:db8::beef"
TYPED_TICKET = "QQQQ-RRRR-SSSS"
LINE_RE = re.compile(
    rf"^{LOG_TIME_RE} (?:DEBUG|INFO|WARNING|ERROR|CRITICAL) [\w.]+ "
    r"event=[a-z][a-z0-9_.]*(?: duration_ms=[0-9.]+)?(?: error_code=[A-Za-z][A-Za-z0-9_]*)?$"
)
HEADERS = {"X-Forwarded-For": IPV4, "X-Real-IP": IPV6}


class RawRecords(logging.Handler):
    """Sees every record before the privacy filter rewrites it."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        # (logger name, original msg, structured?, everything as text). The
        # filter on the next handler mutates the record, so copy now.
        self.records: list[tuple[str, str, bool, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        parts = [str(record.msg), repr(record.args)]
        with contextlib.suppress(Exception):  # a bad format string is not a leak
            parts.append(record.getMessage())
        if record.exc_info and record.exc_info[1] is not None:
            parts.extend(traceback.format_exception(record.exc_info[1]))
        parts.extend(str(x) for x in (record.exc_text, record.stack_info) if x)
        parts.extend(repr(v) for v in record.__dict__.values())
        self.records.append(
            (record.name, str(record.msg), "pheni_fields" in record.__dict__, "\n".join(parts))
        )


@pytest.fixture
def logs() -> Iterator[tuple[io.StringIO, RawRecords]]:
    stream = io.StringIO()
    raw = RawRecords()
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    saved_access = logging.getLogger("uvicorn.access").disabled
    configure_logging(level=logging.DEBUG, stream=stream)
    root.handlers.insert(0, raw)  # before the filtered handler mutates records
    try:
        yield stream, raw
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in saved[0]:
            root.addHandler(h)
        root.setLevel(saved[1])
        logging.getLogger("uvicorn.access").disabled = saved_access


class FailingSubmit:
    """Real storage behind it, but the first submit fails with content in the message."""

    def __init__(self, inner) -> None:  # type: ignore[no-untyped-def]
        self.inner = inner
        self.failures = 1

    async def submit(self, submission: Submission) -> str:
        if self.failures:
            self.failures -= 1
            raise RuntimeError(f"disk full while storing {submission.summary!r} from {IPV4}")
        return await self.inner.submit(submission)


class FailingLookup:
    async def status(self, ticket_id: str) -> str | None:
        raise LookupError(f"index locked looking up {ticket_id}")


class ExplodingGuard:
    """Raises on /ticket with the typed ticket in the message: unhandled-error path."""

    async def check(self, request, action):  # type: ignore[no-untyped-def]
        if action == "ticket":
            form = await request.form()
            raise RuntimeError(f"guard crashed on {form.get('ticket')} from {IPV4}")
        return ALLOW


def _error_paths(b: Browser, lang: str) -> None:
    raw1, raw2 = (JA_RAW1, JA_RAW2) if lang == "ja" else (ZH_RAW1, ZH_RAW2)
    b.start("opinion", lang)
    b.post("/message", {"text": raw1}, headers=HEADERS)
    expect_view(b, "answer_question")
    # CSRF failure: missing and wrong token, and a bad start token.
    r = b.c.post("/message", data={"text": raw2}, headers=HEADERS)
    assert r.status_code == 403
    r = b.c.post("/message", data={"text": raw2, "csrf": "0" * 64}, headers=HEADERS)
    assert r.status_code == 403
    r = b.c.post("/start", data={"entry": "opinion", "csrf": "1.x", "lang": lang})
    assert r.status_code == 403
    # Cross-site.
    r = b.c.post(
        "/message",
        data={"text": raw2, "csrf": b.csrf or ""},
        headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example", **HEADERS},
    )
    assert r.status_code == 403
    # Too long input, and an oversized form.
    b.get("/")
    b.post("/message", {"text": raw2 + "x" * 900})
    expect_view(b, "answer_question")
    r = b.post("/message", {"text": (raw2 + " ") * 2000})
    assert r.status_code == 413
    # Too long revision note, at CONFIRM.
    b.get("/")
    b.post("/message", {"text": raw2})
    expect_view(b, "confirm_summary")
    b.post("/confirm", {"action": "revise", "note": raw1 + "y" * 900})
    expect_view(b, "confirm_summary")
    b.post("/abandon")
    # Expired session: content posted with a dead cookie.
    b.c.cookies.set("pheni_sid", "no-such-session")
    b.post("/message", {"text": raw1, "csrf": "0" * 64})
    expect_view(b, "choose_entry")
    b.c.cookies.clear()
    # Unknown ticket typed by the member.
    status_lookup(b, TYPED_TICKET, lang)


@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_chat_endpoints_log_no_content(tmp_path, identity, logs, capfd, lang):  # noqa: F811
    stream, raw = logs
    data_dir = tmp_path / "data"
    tickets: list[str] = []
    addr = (IPV4, 4242)
    flow = opinion_flow_ja if lang == "ja" else opinion_flow_zh

    # Happy paths and member-side errors.
    with running_app(data_dir, FakeLLM(), client_addr=addr) as b:
        tickets.append(flow(b))
        # Public feedback (changed 2026-12-16): queued for a GitHub issue,
        # no ticket; its queue event is checked below like every other log.
        feedback_flow(b, lang)
        status_lookup(b, tickets[0], lang)
        _error_paths(b, lang)

    # LLM degraded result, then LLM raising with content in the exception.
    with running_app(data_dir, FakeLLM(fail=["clarify"]), client_addr=addr) as b:
        tickets += degraded_flow(b, lang)
        if STATIC_FORM_APP:  # TRANSITION
            b.start("opinion", lang)
            b.post("/message", {"text": STATIC_RAW})
            b.post("/form", {"summary": STATIC_SUMMARY + "z" * 1300, "category": "hours"})
            expect_view(b, "static_form")
            b.post("/abandon")
    with running_app(
        data_dir, FakeLLM(raise_with=f"model crashed on {STATIC_RAW}"), client_addr=addr
    ) as b:
        b.start("opinion", lang)
        r = b.post("/message", {"text": STATIC_RAW})
        if STATIC_FORM_APP:  # TRANSITION
            expect_view(b, "static_form")
        else:
            expect_text_given_back(b, r, STATIC_RAW)
        b.post("/abandon")

    # Submit failure (content in the exception), then a successful retry;
    # a failing status lookup (ticket id in the exception).
    real = build_storage(settings_for(data_dir).storage)
    storage = StorageBackend(
        submit_hook=FailingSubmit(real.submit_hook),
        status_lookup=FailingLookup(),
        dev_fake=False,
        close=real.close,
    )
    with running_app(data_dir, FakeLLM(), client_addr=addr, storage=storage) as b:
        b.start("opinion", lang)
        for text in (JA_RAW1, JA_RAW2) if lang == "ja" else (ZH_RAW1, ZH_RAW2):
            b.post("/message", {"text": text})
        b.post("/confirm", {"action": "confirm"})
        expect_view(b, "confirm_summary")  # error shown, member can retry
        b.post("/confirm", {"action": "confirm"})
        expect_view(b, "ticket_issued")
        tickets.append(ticket_of(b.last))
        status_lookup(b, tickets[-1], lang)

    # Unhandled exception inside a request.
    with running_app(
        data_dir,
        FakeLLM(),
        client_addr=addr,
        guard=ExplodingGuard(),
        raise_server_exceptions=False,
    ) as b:
        b.start("status", lang)
        r = b.post("/ticket", {"ticket": tickets[0]})
        assert r.status_code == 500

    out = stream.getvalue()
    captured = capfd.readouterr()
    needles = (*NEEDLES, *tickets, TYPED_TICKET, IPV4, IPV6, "beef", "evil.example")

    # Positive controls: the error paths really ran and were logged as codes.
    for expected in (
        "error_code=WEB_CSRF",
        "error_code=WEB_CROSS_SITE",
        "error_code=TASK_INPUT_TOO_LONG",
        "error_code=WEB_TOO_LARGE",
        # TRANSITION: the event is named after what the app does then.
        f"event=task.{'degraded' if STATIC_FORM_APP else 'llm_unavailable'} error_code=LLM_TIMEOUT",
        "event=task.llm_exception error_code=RuntimeError",
        "event=task.submit_failed error_code=RuntimeError",
        "event=task.status_failed error_code=LookupError",
        "event=web.unhandled error_code=RuntimeError",
        "event=web.session_missing",
        "event=task.submitted",
        "event=feedback_issue.queued",
    ):
        assert expected in out, f"expected {expected!r} in the log"

    # 1. Emitted lines: only the three fields, no content.
    assert not leaked(out, needles), f"leaked into logs: {leaked(out, needles)}"
    for line in out.splitlines():
        assert LINE_RE.match(line), f"log line has more than event/duration/error: {line!r}"

    # 2. Raw records, before the filter.
    assert raw.records
    for name, msg, structured, text in raw.records:
        found = leaked(text, needles)
        assert not found, f"{name} handed {found} to logging (event {msg!r})"
        if name == "app" or name.startswith("app."):
            assert structured, f"{name} logged without log_event: {msg!r}"

    # 3. stdout / stderr.
    for name, text in (("stdout", captured.out), ("stderr", captured.err)):
        assert not leaked(text, needles), f"leaked to {name}: {leaked(text, needles)}"

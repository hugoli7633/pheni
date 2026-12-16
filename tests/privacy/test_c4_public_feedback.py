"""System feedback becomes a public GitHub issue (owner decision 2026-12-16).

Feedback about the system (kind=feedback) that the local LLM anonymised and
the member confirmed is no longer age-encrypted: it is published as an issue
in the project's public repository. What must still hold:

1. The member is told, on the confirm page and before the submit button, in
   ja and zh: not encrypted, published as a public GitHub issue, read by
   maintainers and AI, must not identify anyone. The guide says so too.
2. The issue carries only the confirmed text and its language: fixed title
   with a JST date, label member-feedback; no ticket, IP, session, time of
   day or user agent; nothing from opinions; no raw conversation.
3. The text cannot ping anyone or cross-reference anything (@mention, #1,
   GH-1, owner/repo#1, links) or break out of its code block.
4. Without a token or with GitHub failing, nothing is lost and the member
   sees no error; the queue holds only {"lang", "text"} with 0600.
5. Member-written (degraded) feedback is not published; opinions never are.
6. The token never reaches a log line, stdout/stderr, a page, a repr or an
   exception message. Logs stay event / duration / error code.

The GitHub API is always mocked here; nothing reaches the network.
"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import logging
import re
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel
from pyrage import x25519

from app.llm import LLMResult
from app.logs import configure_logging
from app.storage.submit_hook import StorageBackend, build_storage

from ._flows import (
    FB_RAW,
    FB_SUMMARY,
    FEEDBACK_QUEUE_DIR,
    NEEDLES,
    PUBLIC_FEEDBACK,
    PUBLIC_FEEDBACK_MARKS,
    TICKET_RE,
    Browser,
    FakeLLM,
    degraded_feedback_flow,
    degraded_flow,
    expect_view,
    feedback_flow,
    leaked,
    opinion_flow_ja,
    opinion_flow_zh,
    queued_feedback,
    running_app,
    settings_for,
)
from ._util import deep_strings

# The code under test arrives in PR #45, after this tests-only PR. Until then
# every test here is reported as PENDING (conftest.py), never silently
# skipped; once app.storage.feedback_issues exists they all run.
pytestmark = PUBLIC_FEEDBACK_MARKS
feedback_issues: Any = None
github_issues: Any = None
if PUBLIC_FEEDBACK:
    feedback_issues = importlib.import_module("app.storage.feedback_issues")
    github_issues = importlib.import_module("app.storage.github_issues")

TOKEN = "github_pat_11PRIVACYTEST0000000000_abcdefghijklmnopqrstuvwxyzABCDEFGH"
REPO = "hugoli7633/pheni"
ISSUES_URL = f"https://api.github.com/repos/{REPO}/issues"
JST = timezone(timedelta(hours=9))
IPV4 = "203.0.113.91"
UA = "Mozilla/5.0 pvua-member-browser"
HEADERS = {"X-Forwarded-For": IPV4, "User-Agent": UA}
LINE_RE = re.compile(
    r"^\S+ \S+ (?:DEBUG|INFO|WARNING|ERROR|CRITICAL) [\w.]+ "
    r"event=[a-z][a-z0-9_.]*(?: duration_ms=[0-9.]+)?(?: error_code=[A-Za-z][A-Za-z0-9_]*)?$"
)

# What the member is told before submitting, per language.
NOTICE_WORDS = {
    "ja": ("暗号化されません", "GitHub", "issue", "メンテナー", "AI", "特定できる"),
    "zh": ("不会加密", "GitHub", "issue", "维护者", "AI", "识别"),
}
GUIDE_WORDS = {
    "ja": ("暗号化されません", "GitHub", "issue", "メンテナー", "AI"),
    "zh": ("不加密", "GitHub", "issue", "维护者", "AI"),
}


@pytest.fixture
def identity(monkeypatch) -> x25519.Identity:
    ident = x25519.Identity.generate()
    monkeypatch.setenv("PHENI_AGE_RECIPIENTS", str(ident.to_public()))
    monkeypatch.delenv("PHENI_DEV_FAKE_STORAGE", raising=False)
    monkeypatch.delenv("PHENI_GITHUB_ISSUE_TOKEN", raising=False)
    return ident


@pytest.fixture(autouse=True)
def no_network(monkeypatch) -> list[str]:
    """Any real HTTP connection fails the test (the API is mocked)."""
    attempts: list[str] = []

    async def refuse(self, request):  # type: ignore[no-untyped-def]
        attempts.append(str(request.url))
        raise AssertionError("a privacy test tried to reach the network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    return attempts


@pytest.fixture
def logs() -> Iterator[io.StringIO]:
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


class GitHubMock:
    """Records every request; answers with ``status`` (or raises ``error``)."""

    def __init__(self, status: int = 201, error: type[Exception] | None = None) -> None:
        self.status = status
        self.error = error
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error(f"down; Authorization: Bearer {TOKEN}")  # type: ignore[call-arg]
        return httpx.Response(self.status, json={"message": f"echo {TOKEN}"})

    def payloads(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


def _storage(data_dir: Path, github: GitHubMock | None) -> StorageBackend:
    """The real storage, with the publisher's GitHub client on a mock transport."""
    real = build_storage(settings_for(data_dir).storage)
    client = (
        github_issues.GitHubIssueClient(TOKEN, REPO, transport=httpx.MockTransport(github))
        if github is not None
        else None
    )
    publisher = feedback_issues.FeedbackIssuePublisher(
        feedback_issues.FeedbackIssueQueue(data_dir / FEEDBACK_QUEUE_DIR),
        client,
        daily_cap=10,
        interval_s=3600,
    )
    return StorageBackend(
        submit_hook=real.submit_hook,
        status_lookup=real.status_lookup,
        dev_fake=False,
        close=real.close,
        feedback_sink=publisher,
    )


def _drain(b: Browser) -> Any:
    """One publishing pass, on the app's own event loop."""
    publisher = b.app.state.storage.feedback_sink
    return b.c.portal.call(publisher.drain)


def _notice_before_button(html: str) -> str:
    start = html.index('id="public-notice"')
    button = html.index('name="action" value="confirm"')
    assert start < button, "the public-issue notice must come before the submit button"
    return html[start:button]


# ---------------------------------------------------------------- 1. notice


@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_confirm_page_says_feedback_is_public_before_the_button(tmp_path, identity, lang):
    with running_app(tmp_path / "data", FakeLLM()) as b:
        b.start("feedback", lang)
        b.post("/message", {"text": FB_RAW})
        expect_view(b, "confirm_summary")
        notice = _notice_before_button(b.last)
        for word in NOTICE_WORDS[lang]:
            assert word in notice, f"{lang} notice does not say {word!r}"
        # Opinions: no such notice (they stay encrypted).
        b.post("/abandon")
        b.start("opinion", lang)
        b.post("/message", {"text": "x pvmark-op"})
        b.post("/message", {"text": "y pvmark-op"})
        expect_view(b, "confirm_summary")
        assert 'id="public-notice"' not in b.last


@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_guide_explains_public_feedback(tmp_path, identity, lang):
    with running_app(tmp_path / "data", FakeLLM()) as b:
        b.c.cookies.set("pheni_lang", lang)
        b.get("/?guide=1")
        guide = b.last[b.last.index("<dialog") : b.last.index("</dialog>")]
        for word in GUIDE_WORDS[lang]:
            assert word in guide, f"{lang} guide does not say {word!r}"


# ---------------------------------------------------------------- 2. issue content


def test_issue_holds_only_the_confirmed_text_and_language(tmp_path, identity, logs):
    data_dir = tmp_path / "data"
    github = GitHubMock()
    tickets: list[str] = []
    with running_app(data_dir, FakeLLM(), storage=_storage(data_dir, github)) as b:
        b.c.headers.update(HEADERS)
        tickets.append(opinion_flow_ja(b))
        feedback_flow(b, "ja")
        tickets.append(opinion_flow_zh(b))
        feedback_flow(b, "zh")
        cookie = b.c.cookies.get("pheni_sid") or ""
        assert github.requests == [], "published right at confirmation (timing link)"
        result = _drain(b)
    with running_app(data_dir, FakeLLM(fail=["clarify", "anonymize"])) as b:
        tickets.append(degraded_flow(b))
        tickets.append(degraded_feedback_flow(b))

    assert result.published == 2 and queued_feedback(data_dir) == []
    today = datetime.now(JST).date().isoformat()
    payloads = github.payloads()
    assert [p["body"].split("\n", 1)[0] for p in payloads] == [
        "Language: ja (日本語)",
        "Language: zh (中文)",
    ]
    for req, payload in zip(github.requests, payloads, strict=True):
        assert (req.method, str(req.url)) == ("POST", ISSUES_URL)
        assert set(payload) == {"title", "body", "labels"}
        assert payload["title"] == f"member feedback: {today}"
        assert payload["labels"] == ["member-feedback"]
        body = payload["body"]
        assert FB_SUMMARY in body  # positive control
        others = tuple(n for n in NEEDLES if n not in ("pvsum", FB_SUMMARY))
        forbidden = (*others, *tickets, IPV4, UA, "pvua", "pvmark-op")
        assert not leaked(body, forbidden), f"issue body has {leaked(body, forbidden)}"
        if cookie:
            assert cookie not in body
        assert not re.search(r"\b\d{1,2}:\d{2}\b", body), "time of day in the issue"
        assert TICKET_RE.search(body) is None
        # Nothing of the member's request travels in the headers either.
        sent = " ".join(f"{k}: {v}" for k, v in req.headers.items())
        assert IPV4 not in sent and "pvua" not in sent and "cookie" not in sent.lower()
    assert "event=feedback_issue.published" in logs.getvalue()


# ---------------------------------------------------------------- 3. neutralised


class InjectionLLM:
    """Anonymises feedback into a summary full of mentions, refs and links."""

    SUMMARY = (
        "@octocat @hugoli7633 please see #1, GH-2, hugoli7633/pheni#3 and other/repo#4.\n"
        "https://evil.example/x www.evil.example [x](http://evil.example)\n"
        "````\n</details><script>alert(1)</script>\n```` pvsum-inj"
    )

    async def complete_json[T: BaseModel](self, messages, schema: type[T], **_: Any):  # type: ignore[no-untyped-def]
        return LLMResult(
            value=schema.model_validate({"summary": self.SUMMARY}),
            error_code=None,
            attempts=1,
            duration_ms=1,
        )


def test_issue_text_cannot_ping_reference_link_or_break_out(tmp_path, identity):
    data_dir = tmp_path / "data"
    github = GitHubMock()
    with running_app(data_dir, InjectionLLM(), storage=_storage(data_dir, github)) as b:
        b.start("feedback", "ja")
        b.post("/message", {"text": FB_RAW})
        b.post("/confirm", {"action": "confirm"})
        expect_view(b, "feedback_sent")
        _drain(b)
    [payload] = github.payloads()
    body = payload["body"]
    assert "pvsum-inj" in body  # positive control
    assert "@" not in body and "#" not in body
    assert "://" not in body and not re.search(r"\bwww\.", body, re.I)
    assert not re.search(r"\bGH-\d", body, re.I)
    lines = body.split("\n")
    [opening] = [i for i, line in enumerate(lines) if re.fullmatch(r"`{3,}text", line)]
    fence = lines[opening].removesuffix("text")
    closing = [i for i, line in enumerate(lines) if line.strip() == fence]
    assert len(closing) == 1 and closing[0] > opening
    inner = lines[opening + 1 : closing[0]]
    assert not any(line.strip().startswith(fence) for line in inner)
    assert max(len(r) for r in re.findall(r"`+", "\n".join(inner))) < len(fence)
    joined = "\n".join(inner)
    assert "</details>" in joined and "<script>" in joined  # inert, inside the block
    assert "pvsum-inj" in joined
    assert "@" not in payload["title"] and "pvsum" not in payload["title"]


# ---------------------------------------------------------------- 4. nothing lost


@pytest.mark.parametrize(
    "github",
    [None, GitHubMock(status=401), GitHubMock(status=503), GitHubMock(error=httpx.ConnectError)],
    ids=["no_token", "http_401", "http_503", "network"],
)
def test_without_github_feedback_waits_in_the_queue(tmp_path, identity, logs, github):
    data_dir = tmp_path / "data"
    with running_app(data_dir, FakeLLM(), storage=_storage(data_dir, github)) as b:
        feedback_flow(b, "ja")  # the member sees the normal "received" page
        assert "error" not in b.last.split('data-view="feedback_sent"', 1)[1][:400].lower()
        result = _drain(b)
        assert result.published == 0 and result.held_by
        feedback_flow(b, "zh")
        _drain(b)
    items = queued_feedback(data_dir)
    assert sorted(items, key=lambda i: i["lang"]) == [
        {"lang": "ja", "text": FB_SUMMARY},
        {"lang": "zh", "text": FB_SUMMARY},
    ]
    queue = data_dir / FEEDBACK_QUEUE_DIR
    assert queue.stat().st_mode & 0o777 == 0o700
    for p in queue.iterdir():
        assert p.suffix == ".json" and p.stat().st_mode & 0o777 == 0o600
    out = logs.getvalue()
    assert "event=feedback_issue." in out
    assert TOKEN not in out and FB_SUMMARY not in out
    for line in out.splitlines():
        assert LINE_RE.match(line), line


# ---------------------------------------------------------------- 5. not published


def test_opinions_and_degraded_feedback_never_reach_github(tmp_path, identity):
    data_dir = tmp_path / "data"
    github = GitHubMock()
    storage = _storage(data_dir, github)
    with running_app(data_dir, FakeLLM(), storage=storage) as b:
        opinion_flow_ja(b)
        opinion_flow_zh(b)
        _drain(b)
    storage = _storage(data_dir, github)
    with running_app(data_dir, FakeLLM(fail=["clarify", "anonymize"]), storage=storage) as b:
        degraded_flow(b)
        degraded_feedback_flow(b)
        _drain(b)
    assert github.requests == []
    assert queued_feedback(data_dir) == []


# ---------------------------------------------------------------- 6. token secrecy


def test_token_never_logged_shown_or_in_errors(tmp_path, identity, monkeypatch, logs, capfd):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("PHENI_GITHUB_ISSUE_TOKEN", TOKEN)
    from app.config import load_settings
    from app.web.main import create_app

    settings = load_settings({"PHENI_DATA_DIR": str(data_dir), "PHENI_GITHUB_ISSUE_TOKEN": TOKEN})
    assert TOKEN not in repr(settings)
    storage = build_storage(settings.storage)
    assert TOKEN not in repr(storage) and TOKEN not in repr(storage.feedback_sink)

    # A failing GitHub that echoes the token in its answer and its errors.
    for github in (GitHubMock(status=401), GitHubMock(error=httpx.ReadTimeout)):
        with running_app(data_dir, FakeLLM(), storage=_storage(data_dir, github)) as b:
            feedback_flow(b, "ja")
            page = b.last
            result = _drain(b)
            assert result.held_by and TOKEN not in result.held_by
            assert TOKEN not in page
    # A malformed token (paste error) is refused without being echoed.
    bad = f"{TOKEN}\nX-Injected: 1"
    s2 = load_settings({"PHENI_DATA_DIR": str(data_dir), "PHENI_GITHUB_ISSUE_TOKEN": bad})
    app = create_app(s2, llm=None)
    assert app.state.storage.feedback_sink._client is None

    out = logs.getvalue()
    captured = capfd.readouterr()
    for where, text in (("log", out), ("stdout", captured.out), ("stderr", captured.err)):
        assert TOKEN not in text and "PRIVACYTEST" not in text, f"token in {where}"
    for line in out.splitlines():
        assert LINE_RE.match(line), line
    # The token is held by the client only, never by the engine or session state.
    engine_strings = list(deep_strings(app.state.engine))
    assert not any(TOKEN in s for s in engine_strings)


def test_publish_error_messages_never_carry_the_token(tmp_path):
    IssuePublishError = github_issues.IssuePublishError  # noqa: N806

    async def attempt(github: GitHubMock) -> Exception:
        c = github_issues.GitHubIssueClient(TOKEN, REPO, transport=httpx.MockTransport(github))
        try:
            await c.create_issue("t", "b", ("member-feedback",))
        except IssuePublishError as e:
            return e
        finally:
            await c.aclose()
        raise AssertionError("expected a failure")

    for github in (
        GitHubMock(status=401),
        GitHubMock(status=500),
        GitHubMock(error=httpx.ConnectError),
        GitHubMock(error=httpx.ReadTimeout),
    ):
        err = asyncio.run(attempt(github))
        chain: list[BaseException] = []
        e: BaseException | None = err
        while e is not None and e not in chain:
            chain.append(e)
            e = e.__cause__ or e.__context__
        for x in chain:
            assert TOKEN not in str(x) and TOKEN not in repr(x.args)
        assert re.fullmatch(r"GITHUB_[A-Z0-9_]+", err.code)

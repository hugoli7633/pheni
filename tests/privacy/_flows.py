"""End-to-end flow helpers for privacy tests (PROTECTED: see CLAUDE.md).

Drives the real web app (TestClient) with a scripted fake LLM and, unless a
test passes its own, the real age storage in a temporary data dir. Nothing
here talks to the network. Every piece of member-written text and every LLM
summary carries a distinctive marker so a leak is easy to spot in bytes,
logs and object graphs.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import re
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.config import Settings, load_settings
from app.llm import LLMErrorCode, LLMResult
from app.task.session_store import InMemorySessionStore
from app.web.main import create_app

SHA = "0123456789abcdef0123456789abcdef01234567"

# Member-written text (raw conversation). Never allowed on disk or in logs.
JA_RAW1 = "上司の田中さんが毎週金曜に残業を強要 pvmark-ja-raw1"
JA_RAW2 = "第三営業部で先月から、ほぼ毎週です pvmark-ja-raw2"
JA_NOTE = "もっと短くしてください pvmark-ja-note"
ZH_RAW1 = "我们组长王经理每周五都要求大家加班 pvmark-zh-raw1"
ZH_RAW2 = "从上个月开始，几乎每周都有 pvmark-zh-raw2"
ZH_NOTE = "请再写短一点 pvmark-zh-note"
FB_RAW = "ボタンが小さくて押しにくい pvmark-fb-raw"
STATIC_RAW = "倉庫の暖房が壊れたまま pvmark-static-raw"
# Written by the member into the degraded static form: it is the summary.
STATIC_SUMMARY = "職場の暖房設備が故障している。pvsum-static"

# LLM output. Only allowed on disk inside age ciphertext.
JA_QUESTION = "どのくらいの頻度で起きていますか？ pvq-ja"
ZH_QUESTION = "这种情况大概多久发生一次？ pvq-zh"
JA_SUMMARY = "ある部署で、上司から定期的に残業を求められている。pvsum-ja-1"
JA_SUMMARY2 = "ある部署で残業の強要がある。pvsum-ja-2"
ZH_SUMMARY = "某部门的上司经常要求员工加班。pvsum-zh-1"
ZH_SUMMARY2 = "某部门存在被要求加班的情况。pvsum-zh-2"
FB_SUMMARY = "画面のボタンが押しにくいという意見。pvsum-fb"
# Feedback written by the member into the degraded static form (no LLM
# anonymisation): it keeps the encrypted path, it is never published.
DFB_SUMMARY = "文字が小さくて読みにくい。pvsum-dfb"

# Feedback about the system (LLM-anonymised and confirmed) is published as a
# public GitHub issue (owner decision 2026-12-16). Until then it waits in this
# queue under the data dir as {"lang", "text"}: the only plaintext a privacy
# test allows on disk, and only FB_SUMMARY in it.
FEEDBACK_QUEUE_DIR = "feedback-issues"

# Transition (PR #44 lands before the code in PR #45): the public-feedback
# path exists iff this module exists. Before that, every changed feedback
# check keeps its old assertion (encrypted, ticket) and the checks of the new
# path are reported as PENDING (conftest.py; never a silent skip). After #45
# both run with the new assertions only. A later tests/privacy-only PR
# removes this switch and the old branches.
PUBLIC_FEEDBACK = importlib.util.find_spec("app.storage.feedback_issues") is not None
_NEEDS_PUBLIC_FEEDBACK = pytest.mark.pending(
    phase="P4",
    constraint=4,
    reason="needs app.storage.feedback_issues (system feedback -> public GitHub issue, PR #45)",
)


def public_feedback_only(obj):  # type: ignore[no-untyped-def]
    """Mark a test (or use as ``pytestmark``) that needs the public-feedback code."""
    return obj if PUBLIC_FEEDBACK else _NEEDS_PUBLIC_FEEDBACK(obj)


PUBLIC_FEEDBACK_MARKS = [] if PUBLIC_FEEDBACK else [_NEEDS_PUBLIC_FEEDBACK]

MEMBER_TEXTS = (JA_RAW1, JA_RAW2, JA_NOTE, ZH_RAW1, ZH_RAW2, ZH_NOTE, FB_RAW, STATIC_RAW)
SUMMARIES = (
    JA_SUMMARY,
    JA_SUMMARY2,
    ZH_SUMMARY,
    ZH_SUMMARY2,
    FB_SUMMARY,
    STATIC_SUMMARY,
    DFB_SUMMARY,
)
QUESTIONS = (JA_QUESTION, ZH_QUESTION)
# Substrings that must never show up where content is forbidden. The markers
# catch partial leaks (truncated / re-encoded text); the names catch leaks of
# the identifying part of the raw text.
NEEDLES = (
    "pvmark",
    "pvsum",
    "pvq-",
    "田中",
    "王经理",
    *MEMBER_TEXTS,
    *SUMMARIES,
    *QUESTIONS,
)

TICKET_RE = re.compile(r'<p class="ticket-id" id="ticket-id">([0-9A-Z-]+)</p>')
CSRF_RE = re.compile(r'name="csrf" value="([^"]+)"')
VIEW_RE = re.compile(r'data-view="([a-z_]+)"')


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeLLM:
    """Answers each schema from the request itself, so any number of flows work.

    * clarify: asks one follow-up question first, then reports nothing missing.
    * categorize: always "hours".
    * anonymize: summary 1, or summary 2 for a revision; ja / zh / feedback is
      recognised from the member text.

    ``fail`` (schema names) returns a degraded result for those calls;
    ``raise_with`` raises an exception whose message carries content (the
    engine must log only the exception type). It records call names only,
    never message content, so it does not keep member text alive itself.
    """

    def __init__(self, *, fail: Sequence[str] = (), raise_with: str | None = None) -> None:
        self.fail = set(fail)
        self.raise_with = raise_with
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
        if self.raise_with is not None:
            raise RuntimeError(self.raise_with)
        if name in self.fail:
            return LLMResult(value=None, error_code=LLMErrorCode.TIMEOUT, attempts=3, duration_ms=1)
        user = messages[-1]["content"]
        envelope = json.loads(user.split("\n", 1)[1])
        content: str = envelope["content"]
        context: dict[str, Any] = envelope.get("context", {})
        zh = "pvmark-zh" in content
        if name == "clarify":
            if context.get("questions_already_asked"):
                value: dict[str, Any] = {"missing": [], "question": ""}
            else:
                value = {"missing": ["frequency"], "question": ZH_QUESTION if zh else JA_QUESTION}
        elif name == "categorize":
            value = {"category": "hours"}
        elif name == "anonymize":
            revised = "revision_request" in context
            if "pvmark-fb" in content:
                summary = FB_SUMMARY
            elif zh:
                summary = ZH_SUMMARY2 if revised else ZH_SUMMARY
            else:
                summary = JA_SUMMARY2 if revised else JA_SUMMARY
            value = {"summary": summary}
        else:  # pragma: no cover - a new LLM state needs a scripted answer here
            raise AssertionError(f"unscripted LLM call {name}")
        return LLMResult(
            value=schema.model_validate(value), error_code=None, attempts=1, duration_ms=1
        )


class Browser:
    """A TestClient that carries the last page's CSRF token, like a real form."""

    def __init__(self, client: TestClient) -> None:
        self.c = client
        self.csrf: str | None = None
        self.last = ""

    @property
    def app(self) -> Any:
        return self.c.app

    def _remember(self, r: Any) -> None:
        self.last = r.text
        m = CSRF_RE.search(r.text)
        self.csrf = m.group(1) if m else None

    def get(self, path: str = "/", **kw: Any) -> Any:
        r = self.c.get(path, **kw)
        self._remember(r)
        return r

    def post(self, path: str, data: dict[str, str] | None = None, **kw: Any) -> Any:
        body = dict(data or {})
        if self.csrf is not None and "csrf" not in body:
            body["csrf"] = self.csrf
        r = self.c.post(path, data=body, **kw)
        self._remember(r)
        return r

    def view(self) -> str | None:
        m = VIEW_RE.search(self.last)
        return m.group(1) if m else None

    def start(self, entry: str, lang: str = "ja") -> Any:
        self.get("/")
        return self.post("/start", {"entry": entry, "lang": lang})


def settings_for(data_dir: Path, **env: str) -> Settings:
    return load_settings({"PHENI_COMMIT_SHA": SHA, "PHENI_DATA_DIR": str(data_dir), **env})


@contextlib.contextmanager
def running_app(
    data_dir: Path,
    llm: Any,
    *,
    clock: FakeClock | None = None,
    settings: Settings | None = None,
    client_addr: tuple[str, int] | None = None,
    raise_server_exceptions: bool = True,
    **create_kw: Any,
) -> Iterator[Browser]:
    """The real app (real storage from PHENI_AGE_RECIPIENTS unless ``storage=``)."""
    settings = settings or settings_for(data_dir)
    store = None
    if clock is not None:
        store = InMemorySessionStore(
            idle_ttl_s=settings.session_idle_ttl_s,
            max_age_s=settings.session_max_age_s,
            clock=clock,
        )
    app = create_app(settings, session_store=store, llm=llm, **create_kw)
    client_kw: dict[str, Any] = {"raise_server_exceptions": raise_server_exceptions}
    if client_addr:
        client_kw["client"] = client_addr
    with TestClient(app, base_url="https://testserver", **client_kw) as client:
        yield Browser(client)


def ticket_of(html: str) -> str:
    m = TICKET_RE.search(html)
    assert m, "ticket id not shown"
    return m.group(1)


def expect_view(b: Browser, view: str) -> None:
    assert b.view() == view, f"expected view {view!r}, got {b.view()!r}"


# ---------------------------------------------------------------- full flows
# Each returns the issued ticket id (feedback_flow: none, see there).


def opinion_flow_ja(b: Browser) -> str:
    b.start("opinion", "ja")
    expect_view(b, "describe")
    b.post("/message", {"text": JA_RAW1})
    expect_view(b, "answer_question")
    b.post("/message", {"text": JA_RAW2})
    expect_view(b, "confirm_summary")
    assert JA_SUMMARY in b.last
    b.post("/confirm", {"action": "revise", "note": JA_NOTE})
    expect_view(b, "confirm_summary")
    assert JA_SUMMARY2 in b.last
    b.post("/confirm", {"action": "confirm"})
    expect_view(b, "ticket_issued")
    return ticket_of(b.last)


def opinion_flow_zh(b: Browser) -> str:
    b.start("opinion", "zh")
    expect_view(b, "describe")
    b.post("/message", {"text": ZH_RAW1})
    expect_view(b, "answer_question")
    b.post("/message", {"text": ZH_RAW2})
    expect_view(b, "confirm_summary")
    assert ZH_SUMMARY in b.last
    b.post("/confirm", {"action": "revise", "note": ZH_NOTE})
    expect_view(b, "confirm_summary")
    assert ZH_SUMMARY2 in b.last
    b.post("/confirm", {"action": "confirm"})
    expect_view(b, "ticket_issued")
    return ticket_of(b.last)


def feedback_flow(b: Browser, lang: str = "ja") -> str | None:
    """System feedback. Returns the ticket (old path) or None (public path).

    Changed 2026-12-16 (owner decision): with the public-feedback code it ends
    on feedback_sent, shows no ticket, and the confirm page must carry the
    public-issue notice. Without it (until PR #45), the old check: encrypted,
    ticket_issued.
    """
    b.start("feedback", lang)
    expect_view(b, "describe")
    b.post("/message", {"text": FB_RAW})
    expect_view(b, "confirm_summary")
    if not PUBLIC_FEEDBACK:
        b.post("/confirm", {"action": "confirm"})
        expect_view(b, "ticket_issued")
        return ticket_of(b.last)
    assert 'id="public-notice"' in b.last, "no public-issue notice on the confirm page"
    b.post("/confirm", {"action": "confirm"})
    expect_view(b, "feedback_sent")
    assert TICKET_RE.search(b.last) is None, "public feedback must not issue a ticket"
    return None


def degraded_feedback_flow(b: Browser, lang: str = "ja") -> str:
    """Needs an LLM that fails: member-written feedback stays encrypted."""
    b.start("feedback", lang)
    b.post("/message", {"text": FB_RAW})
    expect_view(b, "static_form")
    b.post("/form", {"summary": DFB_SUMMARY})
    expect_view(b, "confirm_summary")
    assert 'id="public-notice"' not in b.last
    b.post("/confirm", {"action": "confirm"})
    expect_view(b, "ticket_issued")
    return ticket_of(b.last)


def queued_feedback(data_dir: Path) -> list[dict[str, Any]]:
    """The public-feedback queue items (JSON), oldest name first."""
    return [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted((data_dir / FEEDBACK_QUEUE_DIR).glob("*.json"))
    ]


def degraded_flow(b: Browser, lang: str = "ja") -> str:
    """Needs an LLM that fails (or none): the member writes the summary."""
    b.start("opinion", lang)
    b.post("/message", {"text": STATIC_RAW})
    expect_view(b, "static_form")
    b.post("/form", {"summary": STATIC_SUMMARY, "category": "hours"})
    expect_view(b, "confirm_summary")
    b.post("/confirm", {"action": "confirm"})
    expect_view(b, "ticket_issued")
    return ticket_of(b.last)


def status_lookup(b: Browser, ticket: str, lang: str = "ja") -> None:
    b.start("status", lang)
    expect_view(b, "ask_ticket")
    b.post("/ticket", {"ticket": ticket})
    expect_view(b, "status_result")


def files_under(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file())


def leaked(blob: str | bytes, needles: Sequence[str]) -> list[str]:
    if isinstance(blob, bytes):
        return [n for n in needles if n.encode("utf-8") in blob]
    return [n for n in needles if n in blob]

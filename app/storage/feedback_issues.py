"""Member feedback about the system -> public GitHub issue (owner decision 2026-12-16).

Flow: the member's feedback is anonymised by the local LLM, the member reads
the summary next to a notice that it will be public and confirms it; then
:meth:`FeedbackIssuePublisher.enqueue` writes **only that text and its
language** to a local queue, and a background task in the app
(:meth:`FeedbackIssuePublisher.run`) publishes the queue as issues in batches.

* The issue holds the confirmed text and its language, nothing else: a
  server-generated title with the JST date of publishing, no ticket, no
  session, no time of day, no IP, no user agent.
* The text is neutralised before it goes into the issue body
  (:func:`render_issue`): no @mention pings anyone, no #123 / GH-123 /
  owner/repo#123 cross-references, no live links, no markdown or HTML can
  escape the code block it sits in.
* Nothing is lost: without a token, with GitHub down or failing, or over the
  daily cap, the item stays queued and is retried every ``interval_s``. The
  member always sees the same "received" page.
* The queue (``<data dir>/feedback-issues/``, dir 0700, files 0600) holds
  only ``{"lang", "text"}`` per item. It is the one place where a
  confirmed summary is on disk in plaintext; it is anonymised, confirmed and
  about to be public anyway. Raw conversation never reaches it.
* Logs: event type, duration and error code only.

Degraded feedback (written by the member in the static form, without LLM
anonymisation) does not come here: it keeps the encrypted path with a ticket.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

from app.config import FEEDBACK_ISSUE_LABEL, SUPPORTED_LANGS, FeedbackIssueSettings
from app.logs import log_event
from app.storage.github_issues import GitHubIssueClient, valid_repo, valid_token

logger = logging.getLogger("app.storage.feedback_issues")

QUEUE_DIRNAME = "feedback-issues"
JST = timezone(timedelta(hours=9), "JST")
TITLE_PREFIX = "member feedback: "
LANG_NAMES = {"ja": "日本語", "zh": "中文"}
# Queue item keys. Nothing else may be written (tests/privacy).
ITEM_KEYS = frozenset({"lang", "text"})
MAX_TEXT_CHARS = 4000


def today_jst() -> date:
    return datetime.now(JST).date()


# ---------------------------------------------------------------- rendering


# Invisible / direction-changing characters: they could hide text from a
# reviewer or reorder what is displayed ("trojan source").
# Removed besides every format character (category Cf: zero-width and direction
# characters, soft hyphen, tag characters): combining grapheme joiner, Hangul
# fillers, Khmer inherent vowels, braille blank, variation selectors, and all of
# U+2060-206F / U+E0000-E0FFF, assigned or not. Without its joiners a composed
# emoji shows as its parts.
_INVISIBLE_RE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2060-\u206f\u2800\u3164"
    "\ufe00-\ufe0f\uffa0\U000e0000-\U000e0fff]"
)
_GH_REF_RE = re.compile(r"\b(GH)-(?=\d)", re.I)
_SCHEME_RE = re.compile(r"://")
_WWW_RE = re.compile(r"\bwww\.", re.I)


def neutralise(text: str) -> str:
    """The member's (anonymised) text, made inert for a GitHub issue body.

    Inside a code block GitHub renders nothing, but this does not rely on it:
    ``@`` and ``#`` become their full-width forms (no mention, no issue
    reference, also not ``owner/repo#1``), ``GH-1`` gets a non-breaking
    hyphen, URLs lose their ``://`` and ``www.`` (no autolink), control and
    invisible characters are removed, and line breaks are normalised.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(
        ch
        for ch in text
        if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co")
    )
    text = _INVISIBLE_RE.sub("", text)
    text = text.replace("@", "＠").replace("#", "＃")
    text = _GH_REF_RE.sub(lambda m: m.group(1) + "‑", text)
    text = _SCHEME_RE.sub("[:]//", text)
    text = _WWW_RE.sub(lambda m: m.group(0)[:-1] + "[.]", text)
    return text.strip()[:MAX_TEXT_CHARS]


def code_fence(text: str) -> str:
    """A backtick fence longer than any backtick run in ``text`` (min 3)."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


@dataclass(frozen=True)
class IssueDraft:
    title: str
    body: str = field(repr=False)
    labels: tuple[str, ...] = (FEEDBACK_ISSUE_LABEL,)


def render_issue(text: str, lang: str, day: date) -> IssueDraft:
    """Fixed title (JST date only, never member text) and an inert body."""
    lang = lang if lang in SUPPORTED_LANGS else "ja"
    safe = neutralise(text)
    fence = code_fence(safe)
    body = (
        f"Language: {lang} ({LANG_NAMES.get(lang, lang)})\n"
        "\n"
        f"{fence}text\n"
        f"{safe}\n"
        f"{fence}\n"
        "\n"
        "Anonymised by the local model and confirmed by the member before "
        "publishing. Posted automatically by the フェニ酱 server; replies here "
        "do not reach the member.\n"
    )
    return IssueDraft(title=f"{TITLE_PREFIX}{day.isoformat()}", body=body)


def issue_list_url(repo: str) -> str | None:
    """Public list of published member feedback in ``repo`` (None if invalid)."""
    if not valid_repo(repo):
        return None
    return f"https://github.com/{repo}/issues?q=label%3A{FEEDBACK_ISSUE_LABEL}"


# ---------------------------------------------------------------- queue


@dataclass(frozen=True)
class QueuedFeedback:
    path: Path
    text: str = field(repr=False)
    lang: str


class FeedbackIssueQueue:
    """``<data dir>/feedback-issues/<uuid>.json``: {"lang", "text"} only, 0600."""

    def __init__(self, dir: Path) -> None:
        self._dir = Path(dir)
        self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self._dir, 0o700)

    @property
    def dir(self) -> Path:
        return self._dir

    def put(self, text: str, lang: str) -> Path:
        payload = json.dumps({"lang": lang, "text": text}, ensure_ascii=False, sort_keys=True)
        # mkstemp creates the file 0600; the rename keeps it.
        fd, tmp_name = tempfile.mkstemp(dir=self._dir, suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            final = self._dir / f"{uuid.uuid4().hex}.json"
            os.replace(tmp_name, final)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return final

    def pending(self) -> list[QueuedFeedback]:
        """Queued items, oldest first. Unreadable files are skipped (kept)."""
        items: list[tuple[int, QueuedFeedback]] = []
        for path in self._dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                mtime = path.stat().st_mtime_ns
            except (OSError, ValueError):
                log_event(logger, "feedback_issue.unreadable", error_code="QUEUE_UNREADABLE")
                continue
            if not (
                isinstance(data, dict)
                and isinstance(data.get("text"), str)
                and isinstance(data.get("lang"), str)
            ):
                log_event(logger, "feedback_issue.unreadable", error_code="QUEUE_BAD_ITEM")
                continue
            items.append((mtime, QueuedFeedback(path, data["text"], data["lang"])))
        return [item for _, item in sorted(items, key=lambda x: (x[0], x[1].path.name))]

    def remove(self, item: QueuedFeedback) -> None:
        item.path.unlink(missing_ok=True)

    def __len__(self) -> int:
        return sum(1 for _ in self._dir.glob("*.json"))


# ---------------------------------------------------------------- publisher

# GitHub refused this one issue (invalid, too large): the next may be fine.
# Anything else (token, rate limit, network, server) would fail for all.
_ITEM_REJECTED = frozenset({"GITHUB_HTTP_413", "GITHUB_HTTP_422"})
# Stop a pass after this many refusals: then it is probably not the items.
MAX_REJECTED_PER_PASS = 5


class IssueClient(Protocol):
    async def create_issue(self, title: str, body: str, labels: tuple[str, ...]) -> None: ...

    async def aclose(self) -> None: ...


@dataclass
class DrainResult:
    published: int = 0
    left: int = 0
    rejected: int = 0  # refused by GitHub on their own account; kept
    held_by: str | None = None  # error code that stopped the run, if any


class FeedbackIssuePublisher:
    """The ``feedback_sink`` of the task engine, and the retry loop.

    ``enqueue`` only writes the queue (fast, no network). ``run`` publishes
    the queue at start-up and then every ``interval_s``; ``drain`` is one
    such pass. At most ``daily_cap`` issues per JST day (counted in memory,
    so a restart starts the day's count again). A failure keeps the item for
    the next pass. It also stops the pass, unless GitHub refused just that item:
    then the pass goes on, and later passes try that item after the others.
    """

    def __init__(
        self,
        queue: FeedbackIssueQueue,
        client: IssueClient | None,
        *,
        daily_cap: int,
        interval_s: float,
        hold_code: str = "GITHUB_NO_TOKEN",
        today: Callable[[], date] = today_jst,
    ) -> None:
        self.queue = queue
        self._client = client
        self._hold_code = hold_code
        self.daily_cap = daily_cap
        self.interval_s = interval_s
        self._today = today
        self._day: date | None = None
        self._published_today = 0
        # File names (random) of items GitHub refused; memory only.
        self._rejected: set[str] = set()
        self._lock = asyncio.Lock()

    def __repr__(self) -> str:
        return f"FeedbackIssuePublisher(client={'yes' if self._client else 'no'})"

    async def enqueue(self, text: str, lang: str) -> None:
        """Queue one confirmed text. Raises only if it cannot be written."""
        await asyncio.to_thread(self.queue.put, text, lang)
        log_event(logger, "feedback_issue.queued")

    def _room_today(self) -> int:
        day = self._today()
        if day != self._day:
            self._day = day
            self._published_today = 0
        return self.daily_cap - self._published_today

    async def drain(self) -> DrainResult:
        async with self._lock:
            return await self._drain()

    async def _drain(self) -> DrainResult:
        items = await asyncio.to_thread(self.queue.pending)
        result = DrainResult(left=len(items))
        if not items:
            return result
        if self._client is None:
            result.held_by = self._hold_code
            log_event(logger, "feedback_issue.held", error_code=self._hold_code)
            return result
        self._rejected &= {item.path.name for item in items}
        # Stable sort: still oldest first within each group.
        items.sort(key=lambda item: item.path.name in self._rejected)
        for item in items:
            if self._room_today() <= 0:
                result.held_by = "DAILY_CAP"
                log_event(logger, "feedback_issue.held", error_code="DAILY_CAP")
                break
            draft = render_issue(item.text, item.lang, self._today())
            started = time.monotonic()
            try:
                await self._client.create_issue(draft.title, draft.body, draft.labels)
            except Exception as e:  # noqa: BLE001 - kept for the next pass
                code = getattr(e, "code", None) or "GITHUB_ERROR"
                log_event(
                    logger,
                    "feedback_issue.failed",
                    duration_ms=(time.monotonic() - started) * 1000,
                    error_code=code,
                    level=logging.WARNING,
                )
                if code in _ITEM_REJECTED:
                    self._rejected.add(item.path.name)
                    result.rejected += 1
                    if result.rejected < MAX_REJECTED_PER_PASS:
                        continue
                result.held_by = code
                break
            await asyncio.to_thread(self.queue.remove, item)
            self._published_today += 1
            result.published += 1
            result.left -= 1
            log_event(
                logger,
                "feedback_issue.published",
                duration_ms=(time.monotonic() - started) * 1000,
            )
        return result

    async def run(self) -> None:
        """Background loop for the app's lifespan; never raises (but cancels)."""
        while True:
            try:
                await self.drain()
            except Exception as e:  # noqa: BLE001 - keep the loop alive
                log_event(
                    logger,
                    "feedback_issue.drain_error",
                    error_code=type(e).__name__,
                    level=logging.WARNING,
                )
            await asyncio.sleep(self.interval_s)

    async def aclose(self) -> None:
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.aclose()


class InMemoryFeedbackSink:
    """Dev / test fake: keeps (text, lang) in a list; nothing is published."""

    def __init__(self) -> None:
        self.items: list[tuple[str, str]] = []
        self.fail_next = 0

    async def enqueue(self, text: str, lang: str) -> None:
        if self.fail_next > 0:
            self.fail_next -= 1
            raise RuntimeError("enqueue failed")
        self.items.append((text, lang))

    def __repr__(self) -> str:
        return f"InMemoryFeedbackSink(items={len(self.items)})"


def build_publisher(data_dir: Path, settings: FeedbackIssueSettings) -> FeedbackIssuePublisher:
    """Queue under ``data_dir``; a GitHub client only with a usable token."""
    queue = FeedbackIssueQueue(data_dir / QUEUE_DIRNAME)
    client: IssueClient | None = None
    hold_code = "GITHUB_NO_TOKEN"
    if not valid_repo(settings.repo):
        hold_code = "GITHUB_BAD_REPO"
    elif settings.token and not valid_token(settings.token):
        hold_code = "GITHUB_BAD_TOKEN"
    elif settings.token:
        client = GitHubIssueClient(settings.token, settings.repo)
    if client is None:
        log_event(logger, "feedback_issue.disabled", error_code=hold_code, level=logging.WARNING)
    return FeedbackIssuePublisher(
        queue,
        client,
        daily_cap=settings.daily_cap,
        interval_s=settings.interval_s,
        hold_code=hold_code,
    )

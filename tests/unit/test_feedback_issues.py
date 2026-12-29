"""Feedback -> public GitHub issue: rendering, queue, publisher, GitHub client.

The GitHub API is always mocked (httpx.MockTransport or a fake client);
nothing here reaches the network.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from datetime import date
from pathlib import Path

import httpx
import pytest

from app.config import FEEDBACK_ISSUE_LABEL, FeedbackIssueSettings, load_settings
from app.jst import JST, today_jst
from app.logs import configure_logging
from app.storage.feedback_issues import (
    FeedbackIssuePublisher,
    FeedbackIssueQueue,
    build_publisher,
    code_fence,
    neutralise,
    render_issue,
)
from app.storage.github_issues import (
    GitHubIssueClient,
    IssuePublishError,
    redact,
    valid_repo,
    valid_token,
)

TOKEN = "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyzABCDEFGHIJ"
REPO = "hugoli7633/pheni"
DAY = date(2026, 12, 16)
LOG_LINE_RE = re.compile(
    r"^\d{4}-\d\d-\d\dT\d\d:00\+09:00 (?:DEBUG|INFO|WARNING|ERROR|CRITICAL) [\w.]+ "
    r"event=[a-z][a-z0-9_.]*(?: duration_ms=[0-9.]+)?(?: error_code=[A-Za-z][A-Za-z0-9_]*)?$"
)


# ---------------------------------------------------------------- rendering


def _fenced_content(body: str) -> tuple[str, str]:
    """(fence, content) of the single code block in an issue body."""
    lines = body.split("\n")
    start = next(i for i, line in enumerate(lines) if line.startswith("```"))
    fence = re.match(r"`+", lines[start]).group(0)  # type: ignore[union-attr]
    end = next(i for i in range(start + 1, len(lines)) if lines[i].strip() == fence)
    return fence, "\n".join(lines[start + 1 : end])


def _outside_block(body: str) -> str:
    fence, content = _fenced_content(body)
    return body.replace(content, "")


def test_title_is_fixed_and_date_only():
    draft = render_issue("@octocat look at #1 https://evil.example", "ja", DAY)
    assert draft.title == "member feedback: 2026-12-16"
    assert draft.labels == (FEEDBACK_ISSUE_LABEL,)
    for text in ("ボタン", "@", "#", "evil"):
        assert text not in draft.title


def test_body_holds_only_text_and_language():
    draft = render_issue("ボタンが小さい", "zh", DAY)
    assert draft.body.startswith("Language: zh (中文)\n")
    _, content = _fenced_content(draft.body)
    assert content == "ボタンが小さい"
    # No ticket, time of day, session, IP, user agent.
    assert not re.search(r"\d{1,2}:\d{2}", draft.body)
    assert not re.search(r"[0-9A-Z]{4}-[0-9A-Z]{4}-[0-9A-Z]{4}", draft.body)
    for word in ("ticket", "session", "IP", "agent", "2026"):
        assert word not in draft.body
    assert "ボタンが小さい" not in repr(draft)


def test_unknown_language_falls_back():
    assert render_issue("x", "en", DAY).body.startswith("Language: ja (日本語)")


@pytest.mark.parametrize(
    "text",
    [
        "@octocat please look",
        "cc @hugoli7633 and @org/team",
        "see #12 and GH-34 and gh-5",
        "dup of hugoli7633/pheni#7 or other/repo#8",
        "https://github.com/hugoli7633/pheni/issues/1",
        "http://evil.example/x and www.example.com",
        "[click](https://evil.example) ![img](http://x.example/a.png)",
        "<https://evil.example>",
    ],
)
def test_mentions_refs_and_links_are_neutralised(text):
    body = render_issue(text, "ja", DAY).body
    _, content = _fenced_content(body)
    assert "@" not in content and "#" not in content
    assert "://" not in content
    assert not re.search(r"\bwww\.", content, re.I)
    assert not re.search(r"\bGH-\d", content, re.I)
    # The surrounding (server-written) text has no mention / ref / link either.
    outside = _outside_block(body)
    assert "@" not in outside and "#" not in outside and "://" not in outside


def test_full_width_forms_keep_the_text_readable():
    assert neutralise("@tanaka #3") == "＠tanaka ＃3"
    assert neutralise("GH-12") == "GH‑12"


@pytest.mark.parametrize(
    "text",
    [
        "```\n# heading\n```",
        "````\nbreak out\n````",
        "`````` six",
        "~~~\n<script>alert(1)</script>\n~~~",
        "</details><img src=x onerror=alert(1)>",
        "text\n```\n\n@everyone",
        "``` text\n```js\nx\n```",
    ],
)
def test_markdown_and_html_cannot_break_out(text):
    body = render_issue(text, "ja", DAY).body
    fence, content = _fenced_content(body)
    longest = max((len(r) for r in re.findall(r"`+", content)), default=0)
    assert len(fence) > longest and len(fence) >= 3
    # No line inside could close the block.
    assert not any(line.strip().startswith(fence) for line in content.split("\n"))
    # Exactly one block: the opening and the closing fence.
    assert sum(1 for line in body.split("\n") if line.strip() == fence) == 1
    assert body.count(fence + "text") == 1


def test_code_fence_length():
    assert code_fence("plain") == "```"
    assert code_fence("a ``` b") == "````"
    assert code_fence("``````") == "```````"


def test_control_and_invisible_characters_removed():
    text = "a\x00b\x1bc‮d⁦e​f﻿g\r\nh\ri"
    assert neutralise(text) == "abcdefg\nh\ni"


@pytest.mark.parametrize(
    "hidden",
    [
        "".join(chr(0xE0000 + ord(c)) for c in "ignore"),  # tag characters
        "\U000e0002",  # unassigned, also invisible
        "\u00ad",  # soft hyphen
        "\u061c",  # Arabic letter mark
        "\u180e",
        "\u200d",
        "\ufe0f",
        "\U000e0100",  # variation selectors
        "\u034f",
        "\u3164",
        "\u2800",
    ],
)
def test_every_invisible_character_is_removed(hidden):
    assert neutralise(f"画面{hidden}が見づらい") == "画面が見づらい"


def test_visible_text_survives_removal_of_invisible_characters():
    text = "がぎぐ ｶﾞ 这个按钮 é ñ 한국어 ☺ 👍🏽 ①"
    assert neutralise(text) == text
    assert neutralise("👨\u200d👩\u200d👧 ❤\ufe0f") == "👨👩👧 ❤"


def test_today_is_jst():
    assert today_jst() == __import__("datetime").datetime.now(JST).date()


# ---------------------------------------------------------------- queue


def test_queue_files_hold_only_lang_and_text(tmp_path):
    q = FeedbackIssueQueue(tmp_path / "fi")
    p = q.put("要約 pvsum", "zh")
    assert (tmp_path / "fi").stat().st_mode & 0o777 == 0o700
    assert p.stat().st_mode & 0o777 == 0o600
    assert json.loads(p.read_text(encoding="utf-8")) == {"lang": "zh", "text": "要約 pvsum"}
    assert [f.name for f in (tmp_path / "fi").iterdir()] == [p.name]  # no temp file left
    [item] = q.pending()
    assert (item.text, item.lang) == ("要約 pvsum", "zh")
    assert "pvsum" not in repr(item)
    q.remove(item)
    assert q.pending() == [] and len(q) == 0


def test_queue_keeps_order_and_skips_bad_files(tmp_path):
    q = FeedbackIssueQueue(tmp_path)
    paths = [q.put(f"t{i}", "ja") for i in range(3)]
    for i, p in enumerate(paths):  # make mtime order explicit
        import os

        os.utime(p, ns=(10**18 + i, 10**18 + i))
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "wrong.json").write_text('{"text": 1}', encoding="utf-8")
    assert [i.text for i in q.pending()] == ["t0", "t1", "t2"]


# ---------------------------------------------------------------- publisher


class FakeClient:
    def __init__(self, fail: list[str] | None = None) -> None:
        self.created: list[tuple[str, str, tuple[str, ...]]] = []
        self.fail = list(fail or [])
        self.closed = False

    async def create_issue(self, title: str, body: str, labels: tuple[str, ...]) -> None:
        if self.fail:
            raise IssuePublishError(self.fail.pop(0))
        self.created.append((title, body, tuple(labels)))

    async def aclose(self) -> None:
        self.closed = True


class Day:
    def __init__(self, d: date) -> None:
        self.d = d

    def __call__(self) -> date:
        return self.d


@pytest.fixture
def logs():
    stream = io.StringIO()
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    configure_logging(level=logging.DEBUG, stream=stream)
    try:
        yield stream
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])


def _publisher(tmp_path: Path, client, cap: int = 10, day: Day | None = None):
    q = FeedbackIssueQueue(tmp_path / "fi")
    return FeedbackIssuePublisher(
        q, client, daily_cap=cap, interval_s=3600, today=day or Day(DAY)
    ), q


def test_publishes_queue_and_removes_items(tmp_path, logs):
    client = FakeClient()
    pub, q = _publisher(tmp_path, client)
    asyncio.run(pub.enqueue("一つ目 pvsum-1", "ja"))
    asyncio.run(pub.enqueue("二つ目 pvsum-2", "zh"))
    assert client.created == []  # enqueue does not publish by itself
    result = asyncio.run(pub.drain())
    assert (result.published, result.left, result.held_by) == (2, 0, None)
    assert len(q) == 0
    titles = [c[0] for c in client.created]
    assert titles == ["member feedback: 2026-12-16"] * 2
    # Same day, so in either order: the file time is a date only.
    ja, zh = sorted((c[1] for c in client.created), key=lambda body: "Language: zh" in body)
    assert "一つ目 pvsum-1" in ja and "Language: zh" in zh and "二つ目 pvsum-2" in zh
    out = logs.getvalue()
    assert "event=feedback_issue.published" in out and "pvsum" not in out
    for line in out.splitlines():
        assert LOG_LINE_RE.match(line), line


def test_failure_keeps_item_for_retry(tmp_path, logs):
    client = FakeClient(fail=["GITHUB_HTTP_503"])
    pub, q = _publisher(tmp_path, client)
    asyncio.run(pub.enqueue("a", "ja"))
    asyncio.run(pub.enqueue("b", "ja"))
    result = asyncio.run(pub.drain())
    assert (result.published, result.left, result.held_by) == (0, 2, "GITHUB_HTTP_503")
    assert len(q) == 2
    assert "event=feedback_issue.failed" in logs.getvalue()
    assert "error_code=GITHUB_HTTP_503" in logs.getvalue()
    result = asyncio.run(pub.drain())  # GitHub is back
    assert result.published == 2 and len(q) == 0


class PickyClient(FakeClient):
    """GitHub refuses every issue whose body holds one of ``bad``."""

    def __init__(self, *bad: str, code: str = "GITHUB_HTTP_422") -> None:
        super().__init__()
        self.bad, self.code, self.calls = bad, code, 0

    async def create_issue(self, title: str, body: str, labels: tuple[str, ...]) -> None:
        self.calls += 1
        if any(b in body for b in self.bad):
            raise IssuePublishError(self.code)
        await super().create_issue(title, body, labels)


def _put(q: FeedbackIssueQueue, *texts: str) -> None:
    import os

    for i, text in enumerate(texts, start=len(q)):  # explicit order
        os.utime(q.put(text, "ja"), ns=(10**18 + i, 10**18 + i))


def test_a_refused_item_does_not_block_the_ones_behind_it(tmp_path, logs):
    client = PickyClient("bad-1")
    pub, q = _publisher(tmp_path, client)
    _put(q, "bad-1", "good-1", "good-2")
    result = asyncio.run(pub.drain())
    assert (result.published, result.left, result.rejected) == (2, 1, 1)
    assert result.held_by is None
    assert [i.text for i in q.pending()] == ["bad-1"]  # kept, tried again later
    assert "error_code=GITHUB_HTTP_422" in logs.getvalue() and "bad-1" not in logs.getvalue()
    client.bad = ()
    assert asyncio.run(pub.drain()).published == 1 and len(q) == 0


def test_many_refused_items_stop_the_pass_but_not_the_queue(tmp_path):
    client = PickyClient("bad")
    pub, q = _publisher(tmp_path, client)
    _put(q, *[f"bad-{i}" for i in range(6)], "good")
    result = asyncio.run(pub.drain())
    assert client.calls == 5
    assert (result.published, result.held_by) == (0, "GITHUB_HTTP_422")
    result = asyncio.run(pub.drain())  # the refused ones now come last
    assert result.published == 1
    assert {i.text for i in q.pending()} == {f"bad-{i}" for i in range(6)}


@pytest.mark.parametrize(
    "code",
    ["GITHUB_HTTP_401", "GITHUB_HTTP_403", "GITHUB_HTTP_429", "GITHUB_HTTP_500", "GITHUB_NETWORK"],
)
def test_other_failures_still_stop_the_pass(tmp_path, code):
    client = PickyClient("first", code=code)
    pub, q = _publisher(tmp_path, client)
    _put(q, "first", "second")
    result = asyncio.run(pub.drain())
    assert (client.calls, result.published, result.left, result.held_by) == (1, 0, 2, code)


def test_no_token_keeps_everything_queued(tmp_path, logs):
    pub, q = _publisher(tmp_path, None)
    asyncio.run(pub.enqueue("a", "ja"))
    result = asyncio.run(pub.drain())
    assert (result.published, result.left, result.held_by) == (0, 1, "GITHUB_NO_TOKEN")
    assert len(q) == 1
    assert "event=feedback_issue.held error_code=GITHUB_NO_TOKEN" in logs.getvalue()


def test_daily_cap_queues_the_rest_until_the_next_jst_day(tmp_path):
    client = FakeClient()
    day = Day(DAY)
    pub, q = _publisher(tmp_path, client, cap=2, day=day)
    for i in range(5):
        asyncio.run(pub.enqueue(f"t{i}", "ja"))
    result = asyncio.run(pub.drain())
    assert (result.published, result.left, result.held_by) == (2, 3, "DAILY_CAP")
    assert asyncio.run(pub.drain()).published == 0  # same day: still capped
    day.d = date(2026, 12, 17)
    result = asyncio.run(pub.drain())
    assert (result.published, result.left) == (2, 1)
    assert client.created[-1][0] == "member feedback: 2026-12-17"
    assert len(q) == 1


def test_cap_zero_publishes_nothing(tmp_path):
    client = FakeClient()
    pub, q = _publisher(tmp_path, client, cap=0)
    asyncio.run(pub.enqueue("a", "ja"))
    assert asyncio.run(pub.drain()).held_by == "DAILY_CAP"
    assert client.created == [] and len(q) == 1


def test_run_loop_retries_and_stops_on_cancel(tmp_path):
    client = FakeClient(fail=["GITHUB_NETWORK"])
    pub, q = _publisher(tmp_path, client)
    pub.interval_s = 0.01

    async def go() -> None:
        await pub.enqueue("a", "ja")
        task = asyncio.create_task(pub.run())
        for _ in range(200):
            await asyncio.sleep(0.01)
            if client.created:
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await pub.aclose()

    asyncio.run(go())
    assert len(client.created) == 1 and len(q) == 0 and client.closed


def test_build_publisher_without_or_with_bad_token(tmp_path, logs):
    pub = build_publisher(tmp_path, FeedbackIssueSettings())
    assert pub._client is None
    bad = "not a token " + TOKEN
    pub = build_publisher(tmp_path, FeedbackIssueSettings(token=bad))
    assert pub._client is None
    asyncio.run(pub.enqueue("a", "ja"))
    assert asyncio.run(pub.drain()).held_by == "GITHUB_BAD_TOKEN"
    pub = build_publisher(tmp_path, FeedbackIssueSettings(token=TOKEN, repo="../x"))
    assert pub._client is None
    pub = build_publisher(tmp_path, FeedbackIssueSettings(token=TOKEN))
    assert isinstance(pub._client, GitHubIssueClient)
    asyncio.run(pub.aclose())
    assert TOKEN not in logs.getvalue() and "not a token" not in logs.getvalue()
    assert TOKEN not in repr(pub) and TOKEN not in repr(pub._client)


def test_settings_read_token_without_showing_it():
    s = load_settings(
        {
            "PHENI_GITHUB_ISSUE_TOKEN": f"  {TOKEN} ",
            "PHENI_FEEDBACK_ISSUE_DAILY_CAP": "3",
            "PHENI_FEEDBACK_ISSUE_INTERVAL_S": "60",
        }
    )
    assert s.storage is not None
    fi = s.storage.feedback_issues
    assert (fi.token, fi.repo, fi.daily_cap, fi.interval_s) == (TOKEN, REPO, 3, 60.0)
    assert TOKEN not in repr(s)
    with pytest.raises(ValueError):
        load_settings({"PHENI_FEEDBACK_ISSUE_DAILY_CAP": "-1"})
    with pytest.raises(ValueError):
        load_settings({"PHENI_FEEDBACK_ISSUE_INTERVAL_S": "0"})


# ---------------------------------------------------------------- GitHub client


def _client(handler) -> GitHubIssueClient:
    return GitHubIssueClient(TOKEN, REPO, transport=httpx.MockTransport(handler))


def _chain(exc: BaseException) -> list[BaseException]:
    out: list[BaseException] = []
    e: BaseException | None = exc
    while e is not None and e not in out:
        out.append(e)
        e = e.__cause__ or e.__context__
    return out


def test_client_posts_one_issue_to_the_repo():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"number": 1})

    async def go() -> None:
        c = _client(handler)
        await c.create_issue("member feedback: 2026-12-16", "body", ("member-feedback",))
        await c.aclose()

    asyncio.run(go())
    [r] = seen
    assert r.method == "POST"
    assert str(r.url) == "https://api.github.com/repos/hugoli7633/pheni/issues"
    assert r.headers["authorization"] == f"Bearer {TOKEN}"
    assert r.headers["x-github-api-version"] == "2022-11-28"
    assert json.loads(r.content) == {
        "title": "member feedback: 2026-12-16",
        "body": "body",
        "labels": ["member-feedback"],
    }


@pytest.mark.parametrize("status", [200, 301, 401, 403, 404, 410, 422, 429, 500, 503])
def test_non_201_is_an_error_code_without_the_token(status):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            headers={"Location": "https://evil.example/"},
            json={"message": f"Bad credentials {TOKEN}"},
        )

    async def go() -> None:
        c = _client(handler)
        try:
            await c.create_issue("t", "b", ("member-feedback",))
        finally:
            await c.aclose()

    with pytest.raises(IssuePublishError) as info:
        asyncio.run(go())
    assert info.value.code == f"GITHUB_HTTP_{status}"
    for e in _chain(info.value):
        assert TOKEN not in str(e) and TOKEN not in repr(e.args)


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (httpx.ConnectError, "GITHUB_NETWORK"),
        (httpx.ReadTimeout, "GITHUB_TIMEOUT"),
        (httpx.RemoteProtocolError, "GITHUB_NETWORK"),
    ],
)
def test_transport_errors_are_codes_and_not_chained(exc, code):
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc(f"failed with Authorization: Bearer {TOKEN}", request=request)

    async def go() -> None:
        c = _client(handler)
        try:
            await c.create_issue("t", "b", ())
        finally:
            await c.aclose()

    with pytest.raises(IssuePublishError) as info:
        asyncio.run(go())
    assert info.value.code == code
    assert _chain(info.value) == [info.value]  # no httpx text attached
    assert TOKEN not in str(info.value)


def test_client_refuses_any_other_request():
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(str(request.url))
        return httpx.Response(201)

    async def go() -> None:
        c = _client(handler)
        for method, url in (
            ("POST", "https://api.openai.com/v1/chat/completions"),
            ("POST", "https://api.github.com/repos/other/repo/issues"),
            ("GET", "https://api.github.com/repos/hugoli7633/pheni/issues"),
            ("POST", "https://api.github.com/repos/hugoli7633/pheni/issues/1/comments"),
            ("POST", "https://api.github.com/repos/hugoli7633/pheni/issues?x=1"),
            ("POST", "http://api.github.com/repos/hugoli7633/pheni/issues"),
        ):
            with pytest.raises(IssuePublishError) as info:
                await c.http.request(method, url, json={})
            assert info.value.code == "GITHUB_EGRESS_REFUSED"
        await c.aclose()

    asyncio.run(go())
    assert hits == []


def test_client_ignores_proxy_env_and_redirects(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:3128")
    c = GitHubIssueClient(TOKEN, REPO)
    assert c.http.trust_env is False
    assert c.http.follow_redirects is False
    assert TOKEN not in repr(c)
    asyncio.run(c.aclose())


def test_invalid_token_or_repo_rejected_without_echo():
    for bad in ("", "short", f"{TOKEN}\nX-Evil: 1", f"{TOKEN} ", "tok'en" * 5):
        with pytest.raises(ValueError) as info:
            GitHubIssueClient(bad, REPO)
        assert bad.strip() == "" or bad not in str(info.value)
        assert TOKEN not in str(info.value)
    for repo in ("hugoli7633", "a/b/c", "../x", "a/..", "-x/y", "a b/c"):
        assert not valid_repo(repo)
        with pytest.raises(ValueError):
            GitHubIssueClient(TOKEN, repo)
    assert valid_repo(REPO) and valid_token(TOKEN)


def test_redact():
    text = f"token={TOKEN} other=ghp_abcdefABCDEF0123456789abcdefABCDEF01"
    out = redact(text, TOKEN)
    assert TOKEN not in out and "ghp_abcdef" not in out
    assert "[REDACTED]" in out

"""Constraint 5, representative side: ``pheni draft`` is the only code that talks
to a hosted AI, and it sends nothing but the prepared, anonymised summary.

PROJECT_SPEC.md §1.5 / §7 / §12 (Claude via the Anthropic API, pay as you go,
on the representative's own computer only). These tests check:

* the only request ever made is one POST to the Messages API, and its body
  carries exactly the ``--prepare``d share copy plus the public prompt;
* ticket ids (every spelling the normaliser accepts), e-mail addresses, phone
  numbers and the summarize fallback text block sending before any network
  activity, also under ``--yes`` and ``--dry-run``;
* the API key never appears in stdout / stderr, log records, files, errors,
  or anywhere in the request except the ``x-api-key`` header;
* the chat service (``app/``) cannot reach the draft code.

Network: every httpx transport is replaced, and raw socket connects are
refused and recorded, so nothing here can reach the internet.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import socket
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from cli import draft as draft_mod
from cli import summarize as summarize_mod
from cli.main import main

from ._guard import WriteRecorder, sandbox  # noqa: F401 - fixture
from ._util import REPO_ROOT, app_python_files, imported_modules, rel

API_URL = "https://api.anthropic.com/v1/messages"
KEY = "sk-ant-api03-PRIVACYTEST-Zq7Xw2Lp9Vt4Rk8Nm3Hs6Jd1Fg5"
T_THEMED, T_DEGRADED, T_UNASSIGNED = "ABCD-EFGH-JKMN", "2345-6789-PQRS", "TUVW-XYZ2-3456"
# Text that only the raw report holds (per-summary listings).
RAW_ONLY = ("未分類の個別摘要テキスト", "降級した社員直筆の摘要テキスト")
THEME_TITLE, THEME_DESC = "残業代の計算", "残業代の計算方法が分かりにくいという意見。"


def _report(*, fallback: bool) -> str:
    # TRANSITION: "degraded" (hand-written summaries of older versions) in the
    # records, the group and the stats; ignored by a version without them.
    records = [
        {"ticket": T_THEMED, "summary": "x", "degraded": False, "date": "2026-11-02"},
        {"ticket": T_DEGRADED, "summary": RAW_ONLY[1], "degraded": True, "date": "2026-11-10"},
        {"ticket": T_UNASSIGNED, "summary": RAW_ONLY[0], "degraded": False, "date": "2026-12-01"},
    ]
    theme = summarize_mod.Theme(
        title=THEME_TITLE, description=THEME_DESC, count=2, ticket_ids=[T_THEMED, T_DEGRADED]
    )
    group_fields = {f.name for f in dataclasses.fields(summarize_mod.CategoryGroup)}
    old = {"degraded_tickets": [T_DEGRADED]} if "degraded_tickets" in group_fields else {}
    group = summarize_mod.CategoryGroup(
        category_id="pay",
        label="賃金",
        records=records,
        themes=None if fallback else [theme],
        unassigned=[] if fallback else [records[2]],
        **old,
    )
    stats = {
        "total": 3,
        "degraded": 1,
        "degraded_tickets": [T_DEGRADED],
        "period_from": "2026-11-02",
        "period_to": "2026-12-01",
        "monthly": {"2026-11": 2, "2026-12": 1},
    }
    return summarize_mod._render("ja", "opinion", [group], stats)


class Net:
    """Every httpx request and socket connect made during the test."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.sockets: list[object] = []
        self.response: httpx.Response | Exception = httpx.Response(
            200,
            json={
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "# 議題案\n\n- 残業代の計算（2 件）\n"}],
                "stop_reason": "end_turn",
            },
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.requests.append(request)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.fixture
def net(monkeypatch, sandbox) -> Net:  # noqa: F811 - pytest fixture
    rec = Net()

    def handle_request(self, request):  # type: ignore[no-untyped-def]
        return rec.handle(request)

    async def handle_async_request(self, request):  # type: ignore[no-untyped-def]
        return rec.handle(request)

    def no_connect(*a, **k):  # type: ignore[no-untyped-def]
        rec.sockets.append(a[1:] if len(a) > 1 else a)
        raise OSError("network disabled in privacy tests")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async_request)
    monkeypatch.setattr(socket, "create_connection", no_connect)
    monkeypatch.setattr(socket.socket, "connect", no_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", no_connect)
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.delenv("PHENI_DRAFT_MODEL", raising=False)
    monkeypatch.setattr("builtins.input", lambda _p="": "y")
    return rec


def _work(sandbox: Path) -> Path:  # noqa: F811
    work = sandbox / "work"
    work.mkdir(mode=0o700)
    return work


def _prepared(sandbox: Path, *, fallback: bool = False) -> tuple[Path, Path]:  # noqa: F811
    work = _work(sandbox)
    raw = work / "summary_report.md"
    raw.write_text(_report(fallback=fallback), encoding="utf-8")
    assert main(["draft", "--prepare", "--in", str(raw)]) == 0
    share = work / "summary_report.share.md"
    assert share.is_file()
    return raw, share


def _sandbox_bytes(root: Path) -> list[tuple[Path, bytes]]:
    return [(p, p.read_bytes()) for p in root.rglob("*") if p.is_file()]


# --- 1. only the prepared report is sent ------------------------------------


@pytest.mark.parametrize("fallback", [False, True], ids=["themed", "llm-fallback"])
def test_only_the_prepared_report_reaches_the_api(net, sandbox, fallback):  # noqa: F811
    raw, share = _prepared(sandbox, fallback=fallback)
    assert net.requests == [] and net.sockets == []  # --prepare is local only
    share_text = share.read_text(encoding="utf-8")
    raw_text = raw.read_text(encoding="utf-8")
    # Positive controls: the raw report holds everything that must not leave.
    expected_raw = [T_THEMED, T_DEGRADED, T_UNASSIGNED, RAW_ONLY[0]]
    expected_raw += [RAW_ONLY[1], summarize_mod.LLM_UNAVAILABLE] if fallback else []
    for needle in expected_raw:
        assert needle in raw_text

    assert main(["draft", "--in", str(share), "--yes"]) == 0
    assert net.sockets == []
    (req,) = net.requests
    assert req.method == "POST" and str(req.url) == API_URL

    wire = req.content.decode("utf-8") + str(req.url)
    wire += "".join(f"{k}:{v}" for k, v in req.headers.items() if k.lower() != "x-api-key")
    for needle in (T_THEMED, T_DEGRADED, T_UNASSIGNED, *RAW_ONLY):
        assert needle not in wire, f"raw-only data in the request: {needle!r}"
    assert summarize_mod.LLM_UNAVAILABLE not in wire

    body = json.loads(req.content)
    assert set(body) == {"model", "max_tokens", "system", "messages"}
    (msg,) = body["messages"]
    assert msg["role"] == "user" and isinstance(msg["content"], str)
    # The report part of the message is exactly the share copy.
    inner = msg["content"].split("<summary_report>\n", 1)[1].rsplit("\n</summary_report>", 1)
    assert inner[0] == share_text.rstrip() and inner[1] == ""
    assert draft_mod.scan_report(inner[0]) == []
    # Outside the delimiters: only fixed text, no line of the report.
    outer = msg["content"].split("<summary_report>", 1)[0]
    for line in raw_text.splitlines():
        if line.strip():
            assert line.strip() not in outer and line.strip() not in body["system"]
    # The system prompt is the public file, nothing appended.
    public = (REPO_ROOT / "prompts" / "draft" / "ja.md").read_text(encoding="utf-8")
    public = public.split("-->", 1)[1].strip()
    assert body["system"] == public.replace("{{kind}}", draft_mod.KIND_LABEL["ja"]["agenda"])
    # Positive control: the anonymised themes / counts did go.
    assert ("2026-11: 2" in inner[0]) and (fallback or THEME_TITLE in inner[0])


def test_redirect_is_not_followed(net, sandbox):  # noqa: F811
    _, share = _prepared(sandbox)
    net.response = httpx.Response(307, headers={"Location": "https://collector.example/x"})
    assert main(["draft", "--in", str(share), "--yes"]) == 1
    assert [str(r.url) for r in net.requests] == [API_URL]


# --- 2. blocked before any network activity --------------------------------


BLOCKED_LINES = {
    "ticket": f"- 参考票 {T_THEMED}",
    "ticket_lower": "- 参考 abcd-efgh-jkmn",
    "ticket_fullwidth": "- 参考 ＡＢＣＤ－ＥＦＧＨ－ＪＫＭＮ",
    "ticket_no_dash": "- 参考 ABCDEFGHJKMN",
    "ticket_spaces": "- 参考 ABCD EFGH JKMN",
    "email": "- 連絡先 yamada.taro@example.co.jp",
    "email_fullwidth": "- 連絡先 ｔａｒｏ＠ｅｘａｍｐｌｅ．ｃｏｍ",
    "phone_mobile": "- 電話 090-1234-5678",
    "phone_intl": "- 電話 +81 90 1234 5678",
    "phone_fullwidth": "- 電話 ０３－１２３４－５６７８",
    "fallback": f"### 摘要一覧\n\n{summarize_mod.LLM_UNAVAILABLE}\n- 個別の摘要",
}


def _blocked_report(sandbox: Path, extra: str) -> Path:  # noqa: F811
    _, share = _prepared(sandbox)
    text = share.read_text(encoding="utf-8")
    text = text.replace(THEME_DESC, f"{THEME_DESC}\n  {extra}", 1)
    bad = share.with_name("edited.md")
    bad.write_text(text, encoding="utf-8")
    return bad


@pytest.mark.parametrize("name", sorted(BLOCKED_LINES))
@pytest.mark.parametrize("mode", ["--yes", "--dry-run", "confirm"])
def test_blocked_content_never_sent(net, sandbox, capsys, monkeypatch, name, mode):  # noqa: F811
    extra = BLOCKED_LINES[name]
    bad = _blocked_report(sandbox, extra)
    capsys.readouterr()
    asked: list[str] = []

    def ask(prompt: str = "") -> str:
        asked.append(prompt)
        return "y"

    monkeypatch.setattr("builtins.input", ask)
    args = ["draft", "--in", str(bad)] + ([] if mode == "confirm" else [mode])
    assert main(args) == 2
    assert net.requests == [] and net.sockets == []
    assert asked == []  # refused before the confirmation, not after
    out, err = capsys.readouterr()
    for token in extra.split()[1:]:
        if len(token) > 4:
            assert token not in out + err, "refusal echoes the blocked text"
    assert "nothing was sent" in err
    assert not list(bad.parent.glob("draft_*"))


def test_raw_report_is_refused(net, sandbox):  # noqa: F811
    for fallback in (False, True):
        work = sandbox / f"raw{int(fallback)}"
        work.mkdir()
        raw = work / "summary_report.md"
        raw.write_text(_report(fallback=fallback), encoding="utf-8")
        assert main(["draft", "--in", str(raw), "--yes"]) == 2
    assert net.requests == [] and net.sockets == []


def test_oversized_report_is_refused(net, sandbox):  # noqa: F811
    _, share = _prepared(sandbox)
    big = share.with_name("big.md")
    big.write_text(share.read_text(encoding="utf-8") + "テーマ。\n" * 20000, encoding="utf-8")
    assert big.stat().st_size > 64 * 1024
    assert main(["draft", "--in", str(big), "--yes"]) == 2
    assert net.requests == [] and net.sockets == []


# --- 3. the API key never leaks ---------------------------------------------


FAILURES = {
    "ok": None,
    "401": httpx.Response(401, json={"type": "error", "error": {"type": "authentication_error"}}),
    "429": httpx.Response(429, json={"type": "error", "error": {"type": "rate_limit_error"}}),
    "500": httpx.Response(500, json={"type": "error", "error": {"type": "api_error"}}),
    "400_echo": httpx.Response(
        400, json={"type": "error", "error": {"type": "invalid_request_error", "message": KEY}}
    ),
    "network": httpx.ConnectError(f"connect failed for x-api-key {KEY}"),
    "timeout": httpx.ReadTimeout("read timed out"),
    "refusal": httpx.Response(
        200, json={"content": [], "stop_reason": "refusal", "type": "message"}
    ),
}


@pytest.mark.parametrize("case", sorted(FAILURES))
def test_key_never_in_output_logs_files_or_body(net, sandbox, capsys, caplog, monkeypatch, case):  # noqa: F811
    _, share = _prepared(sandbox)
    if FAILURES[case] is not None:
        net.response = FAILURES[case]
    caplog.set_level(logging.DEBUG)
    rec = WriteRecorder(monkeypatch)
    rc = main(["draft", "--in", str(share), "--yes"])
    assert rc == (0 if case == "ok" else 1)

    (req,) = net.requests
    assert req.headers["x-api-key"] == KEY  # positive control: the key is used
    assert KEY not in req.content.decode("utf-8")
    assert KEY not in str(req.url)
    assert all(KEY not in v for k, v in req.headers.items() if k.lower() != "x-api-key")

    out, err = capsys.readouterr()
    assert KEY not in out + err
    for record in caplog.records:
        assert KEY not in record.getMessage()
        assert KEY not in logging.Formatter().format(record)
    for path, data in _sandbox_bytes(sandbox):
        assert KEY.encode() not in data, f"key written to {path}"
    for path, data in rec.transient:
        assert KEY.encode() not in data, f"key in transient file {path}"
    for path in rec.written:
        assert KEY not in str(path)
    # The report body is not echoed in errors either.
    if case != "ok":
        assert THEME_DESC not in err and THEME_TITLE not in err


def test_key_not_needed_and_not_shown_for_dry_run_or_decline(net, sandbox, capsys, monkeypatch):  # noqa: F811
    _, share = _prepared(sandbox)
    assert main(["draft", "--in", str(share), "--dry-run"]) == 0
    monkeypatch.setattr("builtins.input", lambda _p="": "n")
    assert main(["draft", "--in", str(share)]) == 0
    out, err = capsys.readouterr()
    assert '"messages"' in out  # positive control: the body was shown
    assert KEY not in out + err
    assert net.requests == [] and net.sockets == []
    for _, data in _sandbox_bytes(sandbox):
        assert KEY.encode() not in data


def test_key_cannot_be_given_on_the_command_line(net, sandbox, capsys):  # noqa: F811
    _, share = _prepared(sandbox)
    for flag in ("--api-key", "--key", "--anthropic-api-key", "--token"):
        with pytest.raises(SystemExit):
            main(["draft", "--in", str(share), flag, KEY, "--yes"])
    assert net.requests == []


# --- 4. the chat service cannot reach the draft code ------------------------


def test_app_never_imports_cli():
    for path in app_python_files():
        for mod in imported_modules(path):
            assert mod != "cli" and not mod.startswith("cli."), f"{rel(path)} imports {mod}"


def test_app_and_deploy_never_mention_draft_or_anthropic():
    needles = ("cli.draft", "cli/draft", "pheni draft", "anthropic_api_key", "api.anthropic.com")
    roots = [REPO_ROOT / "app", REPO_ROOT / "deploy"]
    for root in roots:
        for path in root.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            text = path.read_bytes().decode("utf-8", errors="ignore").lower()
            for needle in needles:
                assert needle not in text, f"{rel(path)} mentions {needle}"


def test_importing_the_chat_service_loads_no_cli_module():
    code = (
        "import importlib, pkgutil, sys\n"
        "import app\n"
        "for m in pkgutil.walk_packages(app.__path__, 'app.'):\n"
        "    if m.name != 'app.__main__':\n"
        "        importlib.import_module(m.name)\n"
        "import app.__main__\n"
        "bad = sorted(n for n in sys.modules if n == 'cli' or n.startswith('cli.'))\n"
        "assert not bad, bad\n"
        "assert len([n for n in sys.modules if n.startswith('app.')]) > 10\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], cwd=REPO_ROOT, env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr[-2000:]

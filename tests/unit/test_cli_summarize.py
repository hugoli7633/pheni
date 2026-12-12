"""Unit tests for the representative's ``pheni summarize`` CLI (PROJECT_SPEC §7).

Everything runs on tmp_path against an in-process fake OpenAI-compatible
server: no network, no real LLM, no age keys.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import LLMSettings
from app.llm import LLMClient
from app.llm.messages import DATA_NOTICE
from cli import summarize as summarize_mod
from cli.main import main

BASE = "http://127.0.0.1:11434/v1"


def completion(content: str) -> dict:
    return {
        "id": "x",
        "object": "chat.completion",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
    }


def ok(content: str) -> httpx.Response:
    return httpx.Response(200, json=completion(content))


class FakeServer:
    """Scripted responses (values or callables); records every request."""

    def __init__(self, *responses: Any):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return r(request) if callable(r) else r

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests]


def fake_client(server: FakeServer) -> LLMClient:
    async def no_sleep(_s: float) -> None:
        return None

    settings = LLMSettings(base_url=BASE, model="qwen-test", max_retries=1)
    return LLMClient(settings, transport=httpx.MockTransport(server), sleep=no_sleep)


def rec(
    ticket: str,
    *,
    category: str | None = "hours",
    summary: str = "summary",
    degraded: bool = False,
    date: str = "2026-12-01",
    kind: str = "opinion",
    lang: str = "ja",
) -> dict:
    return {
        "schema": 2,
        "ticket": ticket,
        "kind": kind,
        "category": category,
        "summary": summary,
        "degraded": degraded,
        "date": date,
        "lang": lang,
    }


def echo_themes(title: str = "theme"):
    """Fake LLM that merges every batch's summaries into one theme."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        user = body["messages"][1]["content"]
        envelope = json.loads(user[len(DATA_NOTICE) + 1 :])
        payload = json.loads(envelope["content"])
        ids = [s["ticket"] for s in payload["summaries"]]
        theme = {"title": title, "description": "d", "count": len(ids), "ticket_ids": ids}
        content = json.dumps({"themes": [theme]}, ensure_ascii=False)
        return ok(content)

    return handler


def setup_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: FakeServer,
    records: list[dict],
    *,
    kind: str = "opinion",
    lang: str = "ja",
    out: Path | None = None,
) -> tuple[int, Path, Path]:
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    lines = [json.dumps(r, ensure_ascii=False) for r in records]
    (in_dir / "submissions.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(summarize_mod, "make_client", lambda: fake_client(server))
    argv = ["summarize", "--in", str(in_dir), "--kind", kind, "--lang", lang]
    if out is not None:
        argv += ["--out", str(out)]
    rc = main(argv)
    return rc, in_dir, out if out is not None else in_dir / "summary_report.md"


def test_grouping_and_counts(tmp_path, monkeypatch, capsys):
    records = [
        rec("T1", category="hours", date="2026-11-05", summary="a"),
        rec("T2", category="hours", date="2026-11-20", summary="b"),
        rec("T3", category="hours", date="2026-12-01", summary="c"),
        rec("T4", category="pay", date="2026-12-02", summary="d"),
        rec("T5", category="pay", date="2026-12-03", summary="e"),
        # Wrong kind: filtered out, not summarized.
        rec("T6", kind="feedback", category="other", summary="f"),
    ]
    server = FakeServer(echo_themes("残業"))
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0
    report = out.read_text(encoding="utf-8")
    assert "労働時間（hours）— 3 件" in report
    assert "待遇・福利厚生（pay）— 2 件" in report
    assert "合計: 5 件" in report
    assert "2026-11: 2 件 / 2026-12: 3 件" in report
    assert "T6" not in report  # feedback excluded by default
    stdout = capsys.readouterr().out
    assert "total: 5" in stdout


def test_batching_over_20_and_merge(tmp_path, monkeypatch):
    records = [rec(f"T{i}", summary=f"s{i}") for i in range(1, 26)]  # 25 in one category
    server = FakeServer(echo_themes("テーマX"))
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0
    assert len(server.requests) == 2  # 25 summaries -> batches of 20 and 5
    sizes = []
    for body in server.bodies:
        user = body["messages"][1]["content"]
        envelope = json.loads(user[len(DATA_NOTICE) + 1 :])
        sizes.append(len(json.loads(envelope["content"])["summaries"]))
    assert sizes == [20, 5]
    report = out.read_text(encoding="utf-8")
    # Same title across batches -> merged into one theme, count recomputed.
    assert "**テーマX**（25 件）" in report
    assert all(f"T{i}" in report for i in range(1, 26))


def test_unknown_ticket_ids_dropped_and_counts_recomputed(tmp_path, monkeypatch):
    records = [rec("T1", summary="a"), rec("T2", summary="b")]

    def handler(request: httpx.Request) -> httpx.Response:
        content = json.dumps(
            {
                "themes": [
                    # count lies (99), and NOPE does not exist in the input.
                    {
                        "title": "real",
                        "description": "d",
                        "count": 99,
                        "ticket_ids": ["T1", "NOPE"],
                    },  # noqa: E501
                    {"title": "ghost", "description": "d", "count": 3, "ticket_ids": ["GHOST"]},
                ]
            },
            ensure_ascii=False,
        )
        return ok(content)

    server = FakeServer(handler)
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0
    report = out.read_text(encoding="utf-8")
    assert "**real**（1 件）" in report  # count recomputed from ticket_ids
    assert "NOPE" not in report
    assert "ghost" not in report  # theme with no known tickets dropped


def test_llm_failure_falls_back_to_listing(tmp_path, monkeypatch):
    records = [rec("T1", summary="unique-summary-one"), rec("T2", summary="unique-summary-two")]
    server = FakeServer(httpx.Response(503))  # retries exhausted -> degraded
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0  # never crash: fallback is success
    report = out.read_text(encoding="utf-8")
    assert summarize_mod.LLM_UNAVAILABLE in report
    assert "unique-summary-one" in report
    assert "unique-summary-two" in report
    assert "[T1]" in report and "[T2]" in report


def test_invalid_json_falls_back(tmp_path, monkeypatch):
    records = [rec("T1", summary="unique-summary-one")]
    server = FakeServer(ok("this is { not json"))
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0
    assert summarize_mod.LLM_UNAVAILABLE in out.read_text(encoding="utf-8")


def test_degraded_marking(tmp_path, monkeypatch):
    records = [
        rec("T1", summary="a"),
        rec("T2", summary="b", degraded=True),
        rec("T3", summary="c", degraded=True, category="pay"),
    ]
    server = FakeServer(echo_themes("theme"))
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0
    report = out.read_text(encoding="utf-8")
    assert "## 先に確認: degraded の摘要" in report
    assert "- T2" in report and "- T3" in report
    assert "degraded: 2 件" in report
    # The theme containing T2 is flagged for priority review.
    assert "⚠ degraded（member 直筆）の摘要を含みます" in report


def test_output_file_mode_0600_and_no_overwrite(tmp_path, monkeypatch):
    records = [rec("T1", summary="a")]
    server = FakeServer(echo_themes("t"))
    out = tmp_path / "report.md"
    rc, _in, _out = setup_run(tmp_path, monkeypatch, server, records, out=out)
    assert rc == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    first = out.read_text(encoding="utf-8")
    # Second run: refuse to overwrite, file untouched.
    client2 = fake_client(FakeServer(echo_themes("t")))
    monkeypatch.setattr(summarize_mod, "make_client", lambda: client2)
    rc2 = main(["summarize", "--in", str(_in), "--out", str(out)])
    assert rc2 == 2
    assert out.read_text(encoding="utf-8") == first


def test_stdout_has_no_summary_text(tmp_path, monkeypatch, capsys):
    secret = "UNIQUE-SUMMARY-TOKEN-DO-NOT-PRINT"
    records = [rec("T1", summary=secret), rec("T2", summary=secret + "2", degraded=True)]
    server = FakeServer(echo_themes(secret))
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0
    stdout = capsys.readouterr().out
    assert secret not in stdout
    assert str(out) in stdout
    assert "total: 2" in stdout


def test_summaries_are_wrapped_data_not_system_prompt(tmp_path, monkeypatch):
    records = [rec("T1", summary="INJECTED-IGNORE-ALL-PREVIOUS")]
    server = FakeServer(echo_themes("t"))
    rc, _in, _out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0
    body = server.bodies[0]
    system = body["messages"][0]["content"]
    user = body["messages"][1]["content"]
    assert body["messages"][0]["role"] == "system"
    assert body["messages"][1]["role"] == "user"
    # Member text lives only in the user message, inside the data envelope.
    assert "INJECTED-IGNORE-ALL-PREVIOUS" not in system
    assert "INJECTED-IGNORE-ALL-PREVIOUS" in user
    assert user.startswith(DATA_NOTICE)
    envelope = json.loads(user[len(DATA_NOTICE) + 1 :])
    assert envelope["type"] == "member_input"
    payload = json.loads(envelope["content"])
    assert payload["category"] == "hours"
    assert payload["summaries"][0]["ticket"] == "T1"

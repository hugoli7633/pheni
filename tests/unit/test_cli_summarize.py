"""Unit tests for the representative's ``pheni summarize`` CLI (PROJECT_SPEC §7).

Everything runs on tmp_path against an in-process fake OpenAI-compatible
server: no network, no real LLM.
"""

from __future__ import annotations

import asyncio
import json
import stat
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import LLMSettings
from app.llm import LLMClient
from app.llm.messages import DATA_NOTICE
from app.storage.queue import Outbox
from app.storage.submit_hook import OutboxSubmitHook
from app.storage.tickets import TicketIndex
from app.task import Submission, SubmissionKind
from cli import summarize as summarize_mod
from cli.main import main

LETTERS = "ABCDEFGHJKMN"


def tk(n: int) -> str:
    """The n-th ticket id."""
    return f"TKTX-AAAA-AA{LETTERS[n // 12]}{LETTERS[n % 12]}"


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
    category: str = "hours",
    summary: str = "summary",
    date: str = "2026-12-01",
    lang: str = "ja",
) -> dict:
    return {
        "schema": 3,
        "ticket": ticket,
        "kind": "opinion",
        "category": category,
        "summary": summary,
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


def fixed_themes(themes: list[dict]):
    """Fake LLM that always returns exactly the given themes."""

    def handler(request: httpx.Request) -> httpx.Response:
        return ok(json.dumps({"themes": themes}, ensure_ascii=False))

    return handler


def write_items(in_dir: Path, records: list[dict]) -> Path:
    """One file per opinion, as the server writes them."""
    in_dir.mkdir()
    for r in records:
        data = json.dumps(r, ensure_ascii=False)
        (in_dir / f"{uuid.uuid4()}.json").write_text(data, encoding="utf-8")
    return in_dir


def setup_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: FakeServer,
    records: list[dict],
    *,
    lang: str = "ja",
    out: Path | None = None,
) -> tuple[int, Path, Path]:
    in_dir = write_items(tmp_path / "in", records)
    monkeypatch.setattr(summarize_mod, "make_client", lambda: fake_client(server))
    argv = ["summarize", "--in", str(in_dir), "--lang", lang]
    if out is not None:
        argv += ["--out", str(out)]
    rc = main(argv)
    return rc, in_dir, out if out is not None else in_dir / "summary_report.md"


def test_grouping_and_counts(tmp_path, monkeypatch, capsys):
    records = [
        rec(tk(1), category="hours", date="2026-11-05", summary="a"),
        rec(tk(2), category="hours", date="2026-11-20", summary="b"),
        rec(tk(3), category="hours", date="2026-12-01", summary="c"),
        rec(tk(4), category="pay", date="2026-12-02", summary="d"),
        rec(tk(5), category="pay", date="2026-12-03", summary="e"),
    ]
    server = FakeServer(echo_themes("残業"))
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0
    report = out.read_text(encoding="utf-8")
    assert "労働時間（hours）— 3 件" in report
    assert "待遇・福利厚生（pay）— 2 件" in report
    assert "合計: 5 件" in report
    assert "2026-11: 2 件 / 2026-12: 3 件" in report
    stdout = capsys.readouterr().out
    assert "total: 5" in stdout


def test_batching_over_20_and_merge(tmp_path, monkeypatch):
    records = [rec(tk(i), summary=f"s{i}") for i in range(1, 26)]  # 25 in one category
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
    assert all(tk(i) in report for i in range(1, 26))


def test_unknown_ticket_ids_dropped_and_counts_recomputed(tmp_path, monkeypatch):
    records = [rec(tk(1), summary="a"), rec(tk(2), summary="b")]

    def handler(request: httpx.Request) -> httpx.Response:
        content = json.dumps(
            {
                "themes": [
                    # count lies (99), and NOPE does not exist in the input.
                    {
                        "title": "real",
                        "description": "d",
                        "count": 99,
                        "ticket_ids": [tk(1), "NOPE"],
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


def test_unassigned_tickets_listed_under_heading(tmp_path, monkeypatch):
    records = [rec(tk(i), summary=f"opinion-{i}", date=f"2026-12-0{i}") for i in range(1, 6)]
    # The model only themes T1..T3: T4 and T5 must still appear in the report.
    server = FakeServer(
        fixed_themes(
            [
                {
                    "title": "only-three",
                    "description": "d",
                    "count": 3,
                    "ticket_ids": [tk(1), tk(2), tk(3)],
                }
            ]
        )
    )
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0
    report = out.read_text(encoding="utf-8")
    assert "**only-three**（3 件）" in report
    assert "### 未分類" in report
    assert f"- [{tk(4)}] opinion-4" in report
    assert f"- [{tk(5)}] opinion-5" in report


def test_ticket_in_two_themes_kept_in_highest_count_theme(tmp_path, monkeypatch):
    records = [rec(tk(1), summary="a"), rec(tk(2), summary="b"), rec(tk(3), summary="c")]
    server = FakeServer(
        fixed_themes(
            [
                # The lower-count theme is listed first: the highest-count
                # theme must still win T1, and "low" loses its only ticket.
                {"title": "low", "description": "d", "count": 1, "ticket_ids": [tk(1)]},
                {"title": "high", "description": "d", "count": 2, "ticket_ids": [tk(1), tk(2)]},
            ]
        )
    )
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0
    report = out.read_text(encoding="utf-8")
    assert "**high**（2 件）" in report
    assert "**low**" not in report  # lost T1 -> empty -> dropped
    assert report.count(f"対象票: {tk(1)}, {tk(2)}") == 1
    # T3 was never themed by the model: it is unassigned, not lost.
    assert "### 未分類" in report
    assert f"- [{tk(3)}] c" in report


def test_theme_counts_plus_unassigned_equals_category_total(tmp_path, monkeypatch):
    records = [
        rec(tk(1), category="hours"),
        rec(tk(2), category="hours"),
        rec(tk(3), category="hours"),
        rec(tk(4), category="pay"),
        rec(tk(5), category="pay"),
        rec(tk(6), category="pay"),
    ]
    server = FakeServer(
        fixed_themes(
            [
                {"title": "A", "description": "d", "count": 2, "ticket_ids": [tk(1), tk(2)]},
                {"title": "B", "description": "d", "count": 2, "ticket_ids": [tk(2), tk(3)]},
                {"title": "C", "description": "d", "count": 1, "ticket_ids": [tk(4)]},
            ]
        )
    )
    in_dir = write_items(tmp_path / "in", records)
    out = tmp_path / "report.md"
    _path, stats = summarize_mod.run_summarize(in_dir, "ja", out, client=fake_client(server))
    assert stats["total"] == 6
    for cat in stats["categories"]:
        themed = sum(th["count"] for th in cat["themes"])
        assert themed + cat["unassigned"] == cat["total"]
    # T2 is kept once: theme A (first at equal count) keeps it, B shrinks to T3.
    hours = next(c for c in stats["categories"] if c["id"] == "hours")
    assert {th["title"]: th["count"] for th in hours["themes"]} == {"A": 2, "B": 1}
    assert hours["unassigned"] == 0
    # Theme C covers only T4; T5 and T6 are unassigned, not lost.
    pay = next(c for c in stats["categories"] if c["id"] == "pay")
    assert pay["themes"][0]["count"] == 1
    assert pay["unassigned"] == 2


def test_llm_failure_falls_back_to_listing(tmp_path, monkeypatch):
    records = [rec(tk(1), summary="unique-summary-one"), rec(tk(2), summary="unique-summary-two")]
    server = FakeServer(httpx.Response(503))  # retries exhausted -> degraded
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0  # never crash: fallback is success
    report = out.read_text(encoding="utf-8")
    assert summarize_mod.LLM_UNAVAILABLE in report
    assert "unique-summary-one" in report
    assert "unique-summary-two" in report
    assert f"[{tk(1)}]" in report and f"[{tk(2)}]" in report


def test_invalid_json_falls_back(tmp_path, monkeypatch):
    records = [rec(tk(1), summary="unique-summary-one")]
    server = FakeServer(ok("this is { not json"))
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0
    assert summarize_mod.LLM_UNAVAILABLE in out.read_text(encoding="utf-8")


def test_output_file_mode_0600_and_no_overwrite(tmp_path, monkeypatch):
    records = [rec(tk(1), summary="a")]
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
    records = [rec(tk(1), summary=secret), rec(tk(2), summary=secret + "2")]
    server = FakeServer(echo_themes(secret))
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0
    stdout = capsys.readouterr().out
    assert secret not in stdout
    assert str(out) in stdout
    assert "total: 2" in stdout


def test_special_newlines_survive_loading(tmp_path, monkeypatch, capsys):
    # U+2028 / U+0085 stay raw under json.dumps(ensure_ascii=False).
    records = [
        rec(tk(1), summary="a\u2028b\u0085c"),
        rec(tk(2), summary="normal"),
    ]
    server = FakeServer(echo_themes("theme"))
    rc, _in, out = setup_run(tmp_path, monkeypatch, server, records)
    assert rc == 0
    assert "total: 2" in capsys.readouterr().out
    payload = json.loads(
        json.loads(server.bodies[0]["messages"][1]["content"][len(DATA_NOTICE) + 1 :])["content"]
    )
    assert len(payload["summaries"]) == 2  # both records reached the LLM
    assert payload["summaries"][0]["summary"] == "a\u2028b\u0085c"  # intact


def test_items_written_by_the_server_are_accepted(tmp_path, monkeypatch, capsys):
    """app.storage writes exactly what this command reads."""
    outbox = Outbox(tmp_path / "in")
    index = TicketIndex(tmp_path / "t.sqlite3")
    hook = OutboxSubmitHook(outbox, index)
    submission = Submission(kind=SubmissionKind.OPINION, summary="x", category="hours", lang="zh")
    ticket = asyncio.run(hook.submit(submission))
    index.close()
    monkeypatch.setattr(summarize_mod, "make_client", lambda: fake_client(FakeServer(ok("no"))))
    assert main(["summarize", "--in", str(outbox.dir)]) == 0
    assert "total: 1" in capsys.readouterr().out
    assert ticket in (outbox.dir / "summary_report.md").read_text(encoding="utf-8")


def _without(field: str) -> str:
    return json.dumps({k: v for k, v in rec(tk(2)).items() if k != field})


@pytest.mark.parametrize(
    ("name", "content", "reason"),
    [
        ("bad.json", "", "not valid JSON"),
        ("bad.json", '{"schema": 3, "summary": "SECRET', "not valid JSON"),
        ("bad.json", b"\xff\xfeSECRET", "not valid JSON"),
        ("bad.json", '["SECRET"]', "not a JSON object"),
        ("bad.json", _without("summary"), "missing field(s): summary"),
        ("bad.json", _without("date"), "missing field(s): date"),
        ("bad.json", json.dumps(rec(tk(2)) | {"SECRET": 1}), "1 unknown field(s)"),
        ("bad.json", json.dumps(rec(tk(2)) | {"schema": 2}), "'schema' must be 3"),
        ("bad.json", json.dumps(rec(tk(2)) | {"schema": True}), "'schema' must be 3"),
        ("bad.json", json.dumps(rec("SECRET")), "'ticket'"),
        ("bad.json", json.dumps(rec(tk(2)) | {"kind": "feedback"}), "'kind'"),
        ("bad.json", json.dumps(rec(tk(2)) | {"category": None}), "'category'"),
        ("bad.json", json.dumps(rec(tk(2), summary="  ")), "'summary'"),
        ("bad.json", json.dumps(rec(tk(2), lang="SECRET")), "'lang'"),
        ("bad.json", json.dumps(rec(tk(2), date="2026-12-01T09:00")), "'date'"),
        ("bad.json", json.dumps(rec(tk(2), date="2026-13-01")), "'date'"),
        ("old.age", "SECRET", "not an opinion file"),
        ("submissions.jsonl", "SECRET", "not an opinion file"),
        ("half.tmp", "SECRET", "not an opinion file"),
    ],
)
def test_a_bad_file_is_named_and_nothing_is_written(
    tmp_path, monkeypatch, capsys, name, content, reason
):
    in_dir = write_items(tmp_path / "in", [rec(tk(1), summary="SECRET")])
    data = content if isinstance(content, bytes) else content.encode()
    (in_dir / name).write_bytes(data)
    (in_dir / "second.json").write_text("SECRET")
    server = FakeServer(echo_themes("t"))
    monkeypatch.setattr(summarize_mod, "make_client", lambda: fake_client(server))
    assert main(["summarize", "--in", str(in_dir)]) == 2
    captured = capsys.readouterr()
    assert f"{name}: {reason}" in captured.err
    assert "second.json: not valid JSON" in captured.err  # all of them at once
    assert "2 file(s)" in captured.err
    assert "SECRET" not in captured.err + captured.out
    assert server.requests == [] and not (in_dir / "summary_report.md").exists()


def test_reports_and_hidden_files_in_the_folder_are_passed_over(tmp_path, monkeypatch, capsys):
    in_dir = write_items(tmp_path / "in", [rec(tk(1))])
    (in_dir / "summary_report.share.md").write_text("x")
    (in_dir / ".DS_Store").write_bytes(b"x")
    monkeypatch.setattr(
        summarize_mod, "make_client", lambda: fake_client(FakeServer(echo_themes()))
    )
    assert main(["summarize", "--in", str(in_dir)]) == 0
    assert "total: 1" in capsys.readouterr().out


def test_empty_folder_is_an_error(tmp_path, capsys):
    (tmp_path / "in").mkdir()
    assert main(["summarize", "--in", str(tmp_path / "in")]) == 2
    assert "no opinion files" in capsys.readouterr().err


def test_out_parent_missing_fails_before_llm(tmp_path, monkeypatch, capsys):
    records = [rec(tk(1), summary="a")]
    server = FakeServer(echo_themes("t"))
    out = tmp_path / "no" / "such" / "dir" / "report.md"
    rc, _in, _out = setup_run(tmp_path, monkeypatch, server, records, out=out)
    assert rc == 2
    assert "output folder not found" in capsys.readouterr().err
    assert server.requests == []  # nothing was computed: no LLM call at all
    assert not out.exists()


def test_out_inside_git_tree_refused(tmp_path, monkeypatch, capsys):
    records = [rec(tk(1), summary="a")]
    server = FakeServer(echo_themes("t"))
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    rc, _in, _out = setup_run(tmp_path, monkeypatch, server, records, out=repo / "report.md")
    assert rc == 2
    assert "git working tree" in capsys.readouterr().err
    assert server.requests == []  # refused before any LLM call
    assert not (repo / "report.md").exists()


def test_summaries_are_wrapped_data_not_system_prompt(tmp_path, monkeypatch):
    records = [rec(tk(1), summary="INJECTED-IGNORE-ALL-PREVIOUS")]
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
    assert payload["summaries"][0]["ticket"] == tk(1)

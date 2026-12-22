"""Unit tests for ``pheni feedback`` list / brief / done (PROJECT_SPEC §8).

Runs on tmp_path with a hand-written submissions.jsonl: no keys, no network.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from cli import feedback as fb
from cli.main import main

OPINION_TEXT = "opinion-text-must-not-appear"
FEEDBACK_TEXT = "The status page is hard to find on mobile.\nSecond line here."


def _record(**over) -> dict:
    record = {
        "schema": 2,
        "ticket": "ABCD-EFGH-JKMN",
        "kind": "feedback",
        "category": None,
        "summary": FEEDBACK_TEXT,
        "degraded": False,
        "date": "2026-12-01",
        "lang": "zh",
    }
    record.update(over)
    return record


@pytest.fixture
def ddir(tmp_path: Path) -> Path:
    d = tmp_path / "decrypted"
    d.mkdir(mode=0o700)
    records = [
        _record(),
        _record(kind="opinion", summary=OPINION_TEXT, ticket="OPIN-IONX-XXXX"),
        _record(
            ticket="ZZZZ-YYYY-XXXX", date="2026-12-05", summary="Use ``` fences", degraded=True
        ),
    ]
    (d / "submissions.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in records)
        + "not json\n",
        encoding="utf-8",
    )
    return d


def _ids(ddir: Path) -> list[str]:
    records, _ = fb.load_submissions(ddir / "submissions.jsonl", "feedback")
    return [fb.local_id(r) for r in records]


def test_list_shows_only_feedback(ddir, capsys):
    assert main(["feedback", "list", str(ddir)]) == 0
    out = capsys.readouterr().out
    first, second = _ids(ddir)
    assert f"{first}  2026-12-01  The status page is hard to find on mobile." in out
    assert f"{second}  2026-12-05 [degraded]  Use ``` fences" in out
    assert "Second line" not in out
    assert OPINION_TEXT not in out
    assert "ABCD-EFGH" not in out  # tickets are never shown
    assert "2 feedback record(s)" in out


def test_list_missing_dir(tmp_path, capsys):
    assert main(["feedback", "list", str(tmp_path)]) == 2
    assert "submissions.jsonl not found" in capsys.readouterr().err


def test_ids_are_stable_and_short(ddir):
    first = _ids(ddir)
    assert first == _ids(ddir)
    assert all(len(i) == 8 and int(i, 16) >= 0 for i in first)
    assert len(set(first)) == 2


def test_brief_writes_private_file_with_rules_and_template(ddir, capsys):
    fid = _ids(ddir)[0]
    assert main(["feedback", "brief", str(ddir), fid]) == 0
    path = fb.default_brief_path(ddir, fid)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text(encoding="utf-8")
    assert FEEDBACK_TEXT in text
    assert OPINION_TEXT not in text
    assert "ABCD-EFGH-JKMN" not in text  # the ticket never goes into a brief
    assert "tests/privacy/" in text
    assert "不要部署" in text
    assert "member feedback" in text
    assert "## Privacy checklist" in text
    assert "degraded" not in text.split("## 2.")[0]
    out = capsys.readouterr().out
    assert str(path) in out
    assert FEEDBACK_TEXT.splitlines()[0] not in out


def test_brief_degraded_warning_and_fence(ddir):
    fid = _ids(ddir)[1]
    out = ddir.parent / "b.md"
    assert main(["feedback", "brief", str(ddir), fid, "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "⚠ degraded" in text
    # The quoted block uses a fence longer than the ``` inside the summary.
    assert "````text\nUse ``` fences\n````" in text


def test_brief_never_overwrites(ddir, capsys):
    fid = _ids(ddir)[0]
    out = ddir.parent / "b.md"
    out.write_text("keep", encoding="utf-8")
    assert main(["feedback", "brief", str(ddir), fid, "--out", str(out)]) == 2
    assert out.read_text(encoding="utf-8") == "keep"
    assert "never overwritten" in capsys.readouterr().err


def test_brief_refuses_git_working_tree(ddir, capsys):
    fid = _ids(ddir)[0]
    (ddir.parent / ".git").mkdir()
    assert main(["feedback", "brief", str(ddir), fid]) == 2
    assert not fb.default_brief_path(ddir, fid).exists()
    assert "git working tree" in capsys.readouterr().err


def test_brief_unknown_id(ddir, capsys):
    assert main(["feedback", "brief", str(ddir), "00000000"]) == 2
    err = capsys.readouterr().err
    assert "no feedback record" in err
    assert FEEDBACK_TEXT.splitlines()[0] not in err


def test_brief_rejects_opinion_id(ddir):
    records, _ = fb.load_submissions(ddir / "submissions.jsonl", "opinion")
    assert main(["feedback", "brief", str(ddir), fb.local_id(records[0])]) == 2


def test_done_with_yes_removes_record_and_brief(ddir, capsys):
    fid, other = _ids(ddir)
    assert main(["feedback", "brief", str(ddir), fid]) == 0
    assert main(["feedback", "done", str(ddir), fid, "--yes"]) == 0
    path = ddir / "submissions.jsonl"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text(encoding="utf-8")
    assert "The status page" not in text
    assert OPINION_TEXT in text  # opinions untouched
    assert "not json" in text  # unparseable lines kept as they were
    assert _ids(ddir) == [other]
    assert not fb.default_brief_path(ddir, fid).exists()
    assert not list(ddir.glob(".*.tmp"))
    out = capsys.readouterr().out
    assert "no sources.json entry" in out  # decrypt output without a sources map


def test_done_prints_age_file_from_sources_map(ddir, capsys):
    fid, other = _ids(ddir)
    (ddir / "sources.json").write_text(
        json.dumps({fid: ["0123abcd.age"], other: ["ffff.age"]}), encoding="utf-8"
    )
    assert main(["feedback", "done", str(ddir), fid, "--yes"]) == 0
    out = capsys.readouterr().out
    assert "Google Drive" in out
    assert "  0123abcd.age" in out
    assert "ffff.age" not in out


def test_done_with_corrupt_sources_map_still_works(ddir, capsys):
    fid = _ids(ddir)[0]
    (ddir / "sources.json").write_text("{not json", encoding="utf-8")
    assert main(["feedback", "done", str(ddir), fid, "--yes"]) == 0
    assert "no sources.json entry" in capsys.readouterr().out


def test_ids_match_decrypt_record_id():
    from cli.decrypt import record_id

    record = _record()
    assert fb.local_id(record) == record_id(record)


def test_done_asks_and_can_be_cancelled(ddir, monkeypatch, capsys):
    fid = _ids(ddir)[0]
    before = (ddir / "submissions.jsonl").read_text(encoding="utf-8")
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert main(["feedback", "done", str(ddir), fid]) == 1
    assert (ddir / "submissions.jsonl").read_text(encoding="utf-8") == before

    prompts: list[str] = []

    def answer(prompt: str) -> str:
        prompts.append(prompt)
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    assert main(["feedback", "done", str(ddir), fid]) == 0
    assert fid in prompts[0]
    assert "The status page" not in prompts[0]  # the prompt shows no content
    assert fid not in _ids(ddir)


def test_done_eof_cancels(ddir, monkeypatch):
    def eof(_prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    assert main(["feedback", "done", str(ddir), _ids(ddir)[0]]) == 1


def test_done_unknown_id(ddir):
    assert main(["feedback", "done", str(ddir), "ffffffff", "--yes"]) == 2


def test_bad_line_count_reported_on_stderr(ddir, capsys):
    capsys.readouterr()
    assert main(["feedback", "list", str(ddir)]) == 0
    err = capsys.readouterr().err
    # The fixture holds exactly one unparseable line ("not json").
    assert "1" in err
    assert "not json" not in err  # the count only, never the line's content


def test_special_newlines_roundtrip_and_done_keeps_file_valid(tmp_path, capsys):
    # json.dumps(ensure_ascii=False) leaves U+2028 / U+0085 raw, and
    # str.splitlines() would break a record at them; records must survive.
    d = tmp_path / "decrypted"
    d.mkdir(mode=0o700)
    weird = "first\u2028second\u0085third"
    records = [
        _record(ticket="AAAA-0000-0001", summary=weird),
        _record(ticket="BBBB-0000-0002", summary="plain", date="2026-12-02"),
    ]
    text = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in records)
    (d / "submissions.jsonl").write_text(text, encoding="utf-8")
    assert "\u2028" in text  # the raw characters really are in the file

    found, bad = fb.load_submissions(d / "submissions.jsonl", "feedback")
    assert bad == 0
    assert [r["ticket"] for r in found] == ["AAAA-0000-0001", "BBBB-0000-0002"]

    fid = fb.local_id(found[0])
    assert main(["feedback", "done", str(d), fid, "--yes"]) == 0
    after = (d / "submissions.jsonl").read_text(encoding="utf-8")
    rest, bad2 = fb.load_submissions(d / "submissions.jsonl", "feedback")
    assert bad2 == 0  # done must not leave broken lines behind
    assert [r["ticket"] for r in rest] == ["BBBB-0000-0002"]
    assert "plain" in after
    assert after.count("\n") == 1  # one record, one trailing newline, no fragments

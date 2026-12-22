"""Unit tests for the representative's ``pheni decrypt`` CLI (PROJECT_SPEC §7).

Everything runs on tmp_path with throwaway age identities: no server, no
network, no real keys.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pyrage
from pyrage import x25519

from app.storage.crypto import encrypt
from app.storage.submit_hook import serialize_submission
from app.task.submit import Submission, SubmissionKind
from cli.main import main

SUMMARY = "unique-summary-token-do-not-leak"


def _identity_file(tmp_path: Path, mode: int = 0o600) -> tuple[Path, x25519.Identity]:
    identity = x25519.Identity.generate()
    path = tmp_path / "identity.key"
    path.write_text(str(identity) + "\n", encoding="utf-8")
    path.chmod(mode)
    return path, identity


def _payload(*, schema: int = 2, ticket: str = "ABCD-EFGH-JKMN", lang: str = "ja") -> dict:
    payload = {
        "schema": schema,
        "ticket": ticket,
        "kind": "opinion",
        "category": "labor_hours",
        "summary": SUMMARY,
        "degraded": False,
        "date": "2026-12-01",
    }
    if schema >= 2:
        payload["lang"] = lang
    return payload


def _encrypt(payload: dict, identity: x25519.Identity) -> bytes:
    recipient = str(identity.to_public())
    return encrypt(json.dumps(payload, ensure_ascii=False).encode("utf-8"), [recipient])


def _in_dir(tmp_path: Path, name: str, data: bytes) -> Path:
    src = tmp_path / "in"
    src.mkdir(exist_ok=True)
    (src / name).write_bytes(data)
    return src


def _run(identity: Path, in_dir: Path, out: Path | None = None) -> int:
    argv = ["decrypt", "--in", str(in_dir), "--identity", str(identity)]
    if out is not None:
        argv += ["--out", str(out)]
    return main(argv)


def test_happy_path_v2(tmp_path, capsys):
    id_path, identity = _identity_file(tmp_path)
    in_dir = _in_dir(tmp_path, "a.age", _encrypt(_payload(), identity))
    out = tmp_path / "out"
    assert _run(id_path, in_dir, out) == 0
    record = json.loads((out / "submissions.jsonl").read_text(encoding="utf-8"))
    assert record == _payload()
    summary = (out / "summary.txt").read_text(encoding="utf-8")
    assert "total: 1" in summary
    assert "kind:" in summary and "opinion: 1" in summary
    assert "category:" in summary and "labor_hours: 1" in summary
    assert "lang:" in summary and "ja: 1" in summary
    assert "degraded:" in summary and "false: 1" in summary


def test_happy_path_v1(tmp_path, capsys):
    id_path, identity = _identity_file(tmp_path)
    in_dir = _in_dir(tmp_path, "old.age", _encrypt(_payload(schema=1), identity))
    out = tmp_path / "out"
    assert _run(id_path, in_dir, out) == 0
    record = json.loads((out / "submissions.jsonl").read_text(encoding="utf-8"))
    assert record["schema"] == 1
    assert "lang" not in record


def test_wrong_key_counts_as_failed(tmp_path, capsys):
    id_path, _ = _identity_file(tmp_path)
    other = x25519.Identity.generate()
    in_dir = _in_dir(tmp_path, "locked.age", _encrypt(_payload(), other))
    out = tmp_path / "out"
    assert _run(id_path, in_dir, out) == 1
    assert "locked.age" in capsys.readouterr().err
    assert (out / "submissions.jsonl").read_text(encoding="utf-8") == ""
    assert "failed: 1" in (out / "summary.txt").read_text(encoding="utf-8")


def test_corrupt_file_counts_as_failed(tmp_path, capsys):
    id_path, identity = _identity_file(tmp_path)
    in_dir = _in_dir(tmp_path, "corrupt.age", _encrypt(_payload(), identity))
    (in_dir / "broken.age").write_bytes(b"not an age file at all")
    out = tmp_path / "out"
    assert _run(id_path, in_dir, out) == 1
    err = capsys.readouterr().err
    assert "broken.age" in err
    assert "corrupt.age" not in err


def test_unknown_schema_version_counts_as_failed(tmp_path, capsys):
    id_path, identity = _identity_file(tmp_path)
    in_dir = _in_dir(tmp_path, "future.age", _encrypt(_payload(schema=3), identity))
    out = tmp_path / "out"
    assert _run(id_path, in_dir, out) == 1
    assert "future.age" in capsys.readouterr().err


def test_v2_requires_lang(tmp_path, capsys):
    id_path, identity = _identity_file(tmp_path)
    payload = _payload(schema=2)
    del payload["lang"]
    in_dir = _in_dir(tmp_path, "nolang.age", _encrypt(payload, identity))
    out = tmp_path / "out"
    assert _run(id_path, in_dir, out) == 1
    assert "nolang.age" in capsys.readouterr().err


def test_jsonl_sorted_by_date_then_ticket(tmp_path):
    id_path, identity = _identity_file(tmp_path)
    src = tmp_path / "in"
    src.mkdir()
    for ticket, day in (("ZZZZ-YYYY-XXXX", "2026-12-02"), ("ABCD-EFGH-JKMN", "2026-12-01")):
        data = _encrypt(_payload(ticket=ticket), identity)
        payload = json.loads(pyrage.decrypt(data, [identity]))
        payload["date"] = day
        (src / f"{ticket}.age").write_bytes(_encrypt(payload, identity))
    out = tmp_path / "out"
    assert _run(id_path, src, out) == 0
    lines = (out / "submissions.jsonl").read_text(encoding="utf-8").splitlines()
    tickets = [json.loads(line)["ticket"] for line in lines]
    assert tickets == ["ABCD-EFGH-JKMN", "ZZZZ-YYYY-XXXX"]


def test_identity_mode_0644_is_usage_error(tmp_path, capsys):
    id_path, identity = _identity_file(tmp_path, mode=0o644)
    in_dir = _in_dir(tmp_path, "a.age", _encrypt(_payload(), identity))
    assert _run(id_path, in_dir, tmp_path / "out") == 2
    err = capsys.readouterr().err
    assert "chmod 600" in err
    assert str(id_path) in err
    assert "AGE-SECRET-KEY" not in err  # never the identity contents


def test_agekeygen_format_identity_file(tmp_path):
    """age-keygen writes comment lines before the key; they must be skipped."""
    id_path, identity = _identity_file(tmp_path)
    key_line = id_path.read_text(encoding="utf-8").strip()
    formatted = tmp_path / "agekeygen.key"
    formatted.write_text(
        f"# created: 2026-12-01T00:00:00Z\n# public key: {identity.to_public()}\n{key_line}\n",
        encoding="utf-8",
    )
    formatted.chmod(0o600)
    in_dir = _in_dir(tmp_path, "a.age", _encrypt(_payload(), identity))
    out = tmp_path / "out"
    assert _run(formatted, in_dir, out) == 0
    record = json.loads((out / "submissions.jsonl").read_text(encoding="utf-8"))
    assert record["summary"] == SUMMARY


def test_identity_file_with_two_keys_second_matches(tmp_path):
    """A file may hold several keys; every one is offered to pyrage."""
    first = x25519.Identity.generate()
    second = x25519.Identity.generate()
    id_path = tmp_path / "two-keys.key"
    id_path.write_text(f"{first}\n{second}\n", encoding="utf-8")
    id_path.chmod(0o600)
    in_dir = _in_dir(tmp_path, "a.age", _encrypt(_payload(), second))
    out = tmp_path / "out"
    assert _run(id_path, in_dir, out) == 0
    record = json.loads((out / "submissions.jsonl").read_text(encoding="utf-8"))
    assert record["summary"] == SUMMARY


def test_identity_file_without_valid_keys_is_usage_error(tmp_path, capsys):
    identity = x25519.Identity.generate()
    id_path = tmp_path / "garbage.key"
    id_path.write_text("# created: 2026-12-01T00:00:00Z\n\nnot-a-key-line\n", encoding="utf-8")
    id_path.chmod(0o600)
    in_dir = _in_dir(tmp_path, "a.age", _encrypt(_payload(), identity))
    assert _run(id_path, in_dir, tmp_path / "out") == 2
    err = capsys.readouterr().err
    assert "no valid age identity" in err
    assert "not-a-key-line" not in err  # never echo the file's lines


def test_out_not_empty_is_usage_error(tmp_path, capsys):
    id_path, identity = _identity_file(tmp_path)
    in_dir = _in_dir(tmp_path, "a.age", _encrypt(_payload(), identity))
    out = tmp_path / "out"
    out.mkdir()
    (out / "stale.txt").write_text("x", encoding="utf-8")
    assert _run(id_path, in_dir, out) == 2
    assert "not empty" in capsys.readouterr().err


def test_default_out_is_private_temp_dir(tmp_path, capsys):
    id_path, identity = _identity_file(tmp_path)
    in_dir = _in_dir(tmp_path, "a.age", _encrypt(_payload(), identity))
    assert _run(id_path, in_dir) == 0
    printed = capsys.readouterr().out.splitlines()
    out_line = next(line for line in printed if line.startswith("output folder: "))
    out = Path(out_line.removeprefix("output folder: "))
    assert out.stat().st_mode & 0o777 == 0o700
    assert (out / "submissions.jsonl").is_file()


def test_output_file_modes(tmp_path):
    id_path, identity = _identity_file(tmp_path)
    in_dir = _in_dir(tmp_path, "a.age", _encrypt(_payload(), identity))
    out = tmp_path / "out"
    assert _run(id_path, in_dir, out) == 0
    assert out.stat().st_mode & 0o777 == 0o700
    assert (out / "submissions.jsonl").stat().st_mode & 0o777 == 0o600
    assert (out / "summary.txt").stat().st_mode & 0o777 == 0o600


def test_no_summary_text_on_stdout_or_stderr(tmp_path, capsys):
    id_path, identity = _identity_file(tmp_path)
    in_dir = _in_dir(tmp_path, "a.age", _encrypt(_payload(), identity))
    out = tmp_path / "out"
    assert _run(id_path, in_dir, out) == 0
    captured = capsys.readouterr()
    assert SUMMARY not in captured.out
    assert SUMMARY not in captured.err
    # Category and ticket values stay in the files, not in the console.
    assert "labor_hours" not in captured.out + captured.err
    assert "ABCD-EFGH-JKMN" not in captured.out + captured.err


def test_reminder_languages(tmp_path, capsys):
    id_path, identity = _identity_file(tmp_path)
    in_dir = _in_dir(tmp_path, "a.age", _encrypt(_payload(), identity))
    assert _run(id_path, in_dir, tmp_path / "out") == 0
    out = capsys.readouterr().out
    assert "delete this output folder" in out
    assert "削除" in out
    assert "删除" in out


def test_missing_input_folder_is_usage_error(tmp_path, capsys):
    id_path, identity = _identity_file(tmp_path)
    assert _run(id_path, tmp_path / "nope", tmp_path / "out") == 2
    assert "input folder not found" in capsys.readouterr().err


def test_serialize_submission_fixture_roundtrip(tmp_path):
    """The test fixtures must match what the server actually writes."""
    identity = x25519.Identity.generate()
    submission = Submission(
        kind=SubmissionKind.OPINION,
        summary=SUMMARY,
        category="labor_hours",
        degraded=True,
        lang="zh",
    )
    plaintext = serialize_submission(
        submission, ticket_id="ABCD-EFGH-JKMN", today=date(2026, 12, 1)
    )
    id_path = tmp_path / "identity.key"
    id_path.write_text(str(identity) + "\n", encoding="utf-8")
    id_path.chmod(0o600)
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "real.age").write_bytes(encrypt(plaintext, [str(identity.to_public())]))
    out = tmp_path / "out"
    assert _run(id_path, in_dir, out) == 0
    record = json.loads((out / "submissions.jsonl").read_text(encoding="utf-8"))
    assert record["lang"] == "zh"
    assert record["degraded"] is True
    assert record["summary"] == SUMMARY


def test_out_inside_git_working_tree_is_refused(tmp_path, capsys):
    id_path, identity = _identity_file(tmp_path)
    in_dir = _in_dir(tmp_path, "a.age", _encrypt(_payload(), identity))
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    out = repo / "sub" / "decrypted"
    assert _run(id_path, in_dir, out) == 2
    assert not out.exists()
    assert "git working tree" in capsys.readouterr().err


def test_sources_map_names_age_files_by_record_id(tmp_path):
    from cli.decrypt import record_id

    id_path, identity = _identity_file(tmp_path)
    p1, p2 = _payload(ticket="AAAA-AAAA-AAAA"), _payload(ticket="BBBB-BBBB-BBBB")
    in_dir = _in_dir(tmp_path, "one.age", _encrypt(p1, identity))
    _in_dir(tmp_path, "two.age", _encrypt(p2, identity))
    _in_dir(tmp_path, "dup.age", _encrypt(p2, identity))
    out = tmp_path / "out"
    assert _run(id_path, in_dir, out) == 0
    sources = out / "sources.json"
    assert sources.stat().st_mode & 0o777 == 0o600
    assert json.loads(sources.read_text(encoding="utf-8")) == {
        record_id(p1): ["one.age"],
        record_id(p2): ["dup.age", "two.age"],
    }
    # File names stay out of the shareable outputs.
    for name in ("submissions.jsonl", "summary.txt"):
        assert ".age" not in (out / name).read_text(encoding="utf-8")
    assert SUMMARY not in sources.read_text(encoding="utf-8")


def test_out_parent_missing_exits_2(tmp_path, capsys):
    id_path, identity = _identity_file(tmp_path)
    in_dir = _in_dir(tmp_path, "a.age", _encrypt(_payload(), identity))
    out = tmp_path / "no" / "such" / "dir"
    assert _run(id_path, in_dir, out) == 2
    err = capsys.readouterr().err
    assert "output folder not found" in err
    assert not out.exists()  # nothing was created


def test_no_age_files_warns_clearly(tmp_path, capsys):
    # An empty inbox must not look like "0 of 0 = no new opinions".
    id_path, identity = _identity_file(tmp_path)
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "readme.txt").write_text("no .age here", encoding="utf-8")
    out = tmp_path / "out"
    assert _run(id_path, in_dir, out) == 0
    captured = capsys.readouterr()
    assert ".age" in captured.err
    assert "sync" in captured.err.lower()  # points at the likely cause: a wrong sync path
    assert "0 of 0" in captured.out

"""``pheni decrypt`` — the representative's offline decryption tool.

PROJECT_SPEC.md §1.4 / §7: this is the only place the age *private* key
exists (the representative's own computer; the server only ever saw public
keys). The representative syncs the ``.age`` files from their Google Drive
with rclone themselves; this command never calls rclone.

Privacy rules this module follows:

* The identity file must be private (``mode & 0o077 == 0``); refuse otherwise.
* File contents are only ever echoed through validated payloads. Error
  messages name *files*, never their contents, and never the identity's.
* Outputs (``submissions.jsonl`` + ``summary.txt`` + ``sources.json``) are
  written mode 0600 into a mode 0700 folder, never inside a git working tree
  (plaintext must not land in a repository).
* ``sources.json`` maps each record's local id (:func:`record_id`) to the
  ``.age`` file name(s) it came from, so ``pheni feedback done`` can name the
  ciphertext to delete from Drive. It is a separate file so the shared-able
  outputs (``submissions.jsonl``, reports) never carry file names.

Exit codes: 0 all files ok, 1 at least one file failed to decrypt/validate,
2 usage/data error (bad identity mode, missing input, non-empty --out).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any, TextIO

import pyrage
from pyrage import x25519

from app.task.submit import SubmissionKind

# Known submission layouts (app.storage.submit_hook.SCHEMA_VERSION history):
# 1: initial; 2: adds "lang". Anything else is rejected.
SCHEMA_V1_FIELDS = ("schema", "ticket", "kind", "category", "summary", "degraded", "date")
SCHEMA_V2_EXTRA = ("lang",)
KINDS = {kind.value for kind in SubmissionKind}
LANGS = {"ja", "zh"}

DIR_MODE = 0o700
FILE_MODE = 0o600
SOURCES = "sources.json"
RECORD_ID_LEN = 8


def record_id(record: dict[str, Any]) -> str:
    """Stable short local id for one record (hash prefix; reveals nothing)."""
    canonical = json.dumps(record, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:RECORD_ID_LEN]


def inside_git_tree(path: Path) -> bool:
    """True when ``path`` (or any parent) sits in a git working tree."""
    return any((parent / ".git").exists() for parent in path.resolve().parents)


def _fail(msg: str) -> int:
    print(msg, file=sys.stderr, flush=True)
    return 2


def _load_identities(path: Path) -> list[x25519.Identity] | None:
    """Parse every key line of an age identity file (age-keygen format).

    Empty lines and ``# comment`` lines are skipped, and a file may hold
    several keys; unparseable key lines are skipped too. Returns None after
    printing a usage error when the file holds no valid identity. Messages
    never echo the file's lines or contents; only its path may appear.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        print(
            f"cannot read age identity file {path} ({type(e).__name__})",
            file=sys.stderr,
            flush=True,
        )
        return None
    identities: list[x25519.Identity] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            identities.append(x25519.Identity.from_str(stripped))
        except Exception:  # noqa: BLE001, S112 - an unparseable line is skipped, never echoed
            continue
    if not identities:
        print(
            f"no valid age identity in {path}: expected lines like "
            "'AGE-SECRET-KEY-1...' ('# comment' lines are ignored)",
            file=sys.stderr,
            flush=True,
        )
        return None
    return identities


def _check_identity(args: argparse.Namespace) -> list[x25519.Identity] | None:
    """Load the identity file's keys, or None after printing a usage error."""
    path = Path(args.identity)
    if not path.is_file():
        print(f"identity file not found: {path}", file=sys.stderr, flush=True)
        return None
    if path.stat().st_mode & 0o077:
        print(
            f"identity file is group- or world-readable: {path}\nfix with: chmod 600 {path}",
            file=sys.stderr,
            flush=True,
        )
        return None
    return _load_identities(path)


def _validate(payload: Any) -> str | None:
    """Validate a decrypted payload; return a field-level problem or None.

    Messages name fields and types only — never values (no content leaks).
    """
    if not isinstance(payload, dict):
        return "not a JSON object"
    schema = payload.get("schema")
    if not isinstance(schema, int) or schema not in (1, 2):
        return "'schema' must be the int 1 or 2"
    for field in SCHEMA_V1_FIELDS:
        if field not in payload:
            return f"missing field '{field}'"
    if schema == 2:
        for field in SCHEMA_V2_EXTRA:
            if field not in payload:
                return f"missing field '{field}'"
    if not isinstance(payload["ticket"], str):
        return "'ticket' must be a string"
    if payload["kind"] not in KINDS:
        return "'kind' must be a known submission kind"
    if payload["category"] is not None and not isinstance(payload["category"], str):
        return "'category' must be a string or null"
    if not isinstance(payload["summary"], str):
        return "'summary' must be a string"
    if not isinstance(payload["degraded"], bool):
        return "'degraded' must be a bool"
    try:
        date.fromisoformat(payload["date"])
    except (TypeError, ValueError):
        return "'date' must be an ISO date (YYYY-MM-DD)"
    if schema == 2 and payload["lang"] not in LANGS:
        return "'lang' must be one of: ja, zh"
    return None


def _decrypt_file(path: Path, identities: list[x25519.Identity]) -> dict[str, Any]:
    """Decrypt + parse + validate one file. Raises ValueError with a
    field-level reason (never the content) on failure."""
    plaintext = pyrage.decrypt(path.read_bytes(), identities)
    try:
        payload = json.loads(plaintext)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ValueError("not valid JSON") from e
    problem = _validate(payload)
    if problem is not None:
        raise ValueError(problem)
    return payload


def _prepare_out_dir(raw: str | None) -> Path:
    """The --out folder (must not exist or be empty) or a fresh 0700 temp dir."""
    if raw is None:
        return Path(tempfile.mkdtemp(prefix="pheni-decrypt-", dir=None))
    out = Path(raw).expanduser()
    if inside_git_tree(out):
        raise ValueError(
            f"refusing --out inside a git working tree: {out}\n"
            "plaintext summaries must stay outside any repository"
        )
    if not out.parent.is_dir():
        raise ValueError(f"output folder not found: {out.parent}")
    if out.exists():
        if not out.is_dir():
            raise ValueError(f"--out exists and is not a directory: {out}")
        if any(out.iterdir()):
            raise ValueError(f"--out is not empty: {out}")
    else:
        out.mkdir(mode=DIR_MODE)
        out.chmod(DIR_MODE)  # umask-proof
    return out


def _create_private(path: Path) -> TextIO:
    """Create ``path`` 0600 from the first byte (umask-proof, never truncates
    an existing file: the output folder is fresh or empty by contract)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    return os.fdopen(fd, "w", encoding="utf-8")


def _write_outputs(
    out_dir: Path, records: list[dict[str, Any]], failed: list[str], sources: list[str]
) -> None:
    source_map: dict[str, list[str]] = {}
    for record, name in zip(records, sources, strict=True):
        source_map.setdefault(record_id(record), []).append(name)
    with _create_private(out_dir / SOURCES) as f:
        json.dump({k: sorted(v) for k, v in sorted(source_map.items())}, f, indent=1)
        f.write("\n")

    records.sort(key=lambda r: (r["date"], r["ticket"]))
    jsonl = out_dir / "submissions.jsonl"
    with _create_private(jsonl) as f:
        for record in records:
            f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")

    counts = {
        "kind": Counter(r["kind"] for r in records),
        "category": Counter(str(r["category"]) for r in records),
        "lang": Counter(r.get("lang", "(v1: unset)") for r in records),
        "degraded": Counter("true" if r["degraded"] else "false" for r in records),
    }
    lines = [f"total: {len(records)}", f"failed: {len(failed)}"]
    for name, counter in counts.items():
        lines.append(f"{name}:")
        for key in sorted(counter):
            lines.append(f"  {key}: {counter[key]}")
    summary = out_dir / "summary.txt"
    with _create_private(summary) as f:
        f.write("\n".join(lines) + "\n")


def _cmd_decrypt(args: argparse.Namespace) -> int:
    identities = _check_identity(args)
    if identities is None:
        return 2
    in_dir = Path(args.in_dir)
    if not in_dir.is_dir():
        return _fail(f"input folder not found: {in_dir}")
    try:
        out_dir = _prepare_out_dir(args.out)
    except ValueError as e:
        return _fail(str(e))

    files = sorted(in_dir.glob("*.age"))
    if not files:
        # An empty inbox is easy to confuse with "no new opinions": say so.
        print(
            f"warning: no .age files found in {in_dir} — check that the rclone "
            "sync path is right; this is not the same as 'no new opinions'",
            file=sys.stderr,
            flush=True,
        )
    records: list[dict[str, Any]] = []
    sources: list[str] = []
    failed: list[str] = []
    for path in files:
        try:
            records.append(_decrypt_file(path, identities))
            sources.append(path.name)
        except Exception as e:  # noqa: BLE001 - any per-file failure is "skip and count"
            # Report by file name only: the reason is a category, never content.
            reason = str(e) if isinstance(e, ValueError) else type(e).__name__
            failed.append(path.name)
            print(f"failed: {path.name} ({reason})", file=sys.stderr, flush=True)

    _write_outputs(out_dir, records, failed, sources)
    print(f"decrypted {len(records)} of {len(files)} file(s)", flush=True)
    print(f"output folder: {out_dir}", flush=True)
    print("Reminder: delete this output folder when you are done.", flush=True)
    print("注意：作業が終わったらこの出力フォルダを削除してください。", flush=True)
    print("提醒：工作完成后请删除此输出文件夹。", flush=True)
    return 1 if failed else 0


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Add the ``decrypt`` subcommand (same structure as ``ticket``)."""
    parser = subparsers.add_parser(
        "decrypt", help="decrypt synced .age files with the offline private key (PROJECT_SPEC §7)"
    )
    parser.add_argument(
        "--in",
        dest="in_dir",
        required=True,
        help="folder holding .age files (sync it from Google Drive with rclone yourself)",
    )
    parser.add_argument(
        "--identity",
        required=True,
        help="age identity file (private key); must be mode 0600; never read from env",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="output folder outside any git working tree; must not exist or be empty "
        "(default: a fresh private temp dir)",
    )
    parser.set_defaults(func=_cmd_decrypt)

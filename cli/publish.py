"""``pheni publish`` — the monthly public progress report (PROJECT_SPEC §7).

Generates the Markdown report the representative posts for **all** members.
Everything in it is public, so it must not help anyone identify a member:

* only counts and the representative's own topic list are rendered — never
  ticket ids, ticket hashes, summaries or dates finer than the month;
* counts of 1 or 2 are hidden behind ``3件未満 / 少于3件`` so a small number
  can never single out one member (0 is shown as 0);
* the ticket index is opened read-only (``mode=ro``), like ``ticket stats``,
  so publishing can never modify the database.

No LLM call is made. The report is one Markdown file: a Japanese section
built from ``config/publish_template_ja.md`` followed by a Chinese section
built from ``config/publish_template_zh.md``.

Exit codes: 0 ok, 2 usage/data error (bad month/commit, missing or malformed
``--topics`` file, ``--out`` already exists).
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path
from string import Template

import yaml
from pydantic import BaseModel, Field, ValidationError

from app.storage.submit_hook import TICKET_DB_NAME
from cli.ticket import DATA_DIR_ENV, STATUS_ORDER, _db_path, _resolve_status, _status_labels

FILE_MODE = 0o600

# Small-count suppression: any count from 1 to SUPPRESS_THRESHOLD - 1 is shown
# as "3件未満 / 少于3件" instead of the number, so the public report can never
# single out the member behind one or two tickets. 0 is shown as 0.
SUPPRESS_THRESHOLD = 3

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"

SUPPRESSED_LABEL = {"ja": "3件未満", "zh": "少于3件"}

# Fixed notes rendered when the index cannot tell which month a ticket was
# created in (it stores updated_at as a date only; see app/storage/tickets.py).
CREATED_NOTE = {
    "ja": "※ 索引は更新日（日付のみ）を保持するだけのため、{month} に新規受付された"
    "件数は特定できません。上の件数はすべて現在までの累計です。",
    "zh": "※ 索引只保存更新日期（仅到日期），因此无法确定 {month} 新受理的件数。"
    "上面的数字均为截至当前的累计数。",
}
NO_TOPICS_NOTE = {"ja": "（今月特別なテーマはありません）", "zh": "（本月没有特别议题）"}
COMMIT_LINE = {
    "ja": "現在のデプロイコミット: {commit}",
    "zh": "当前部署 commit: {commit}",
}
TOPICS_HEADING = {"ja": "会社と取り進めているテーマ", "zh": "与公司正在推进的议题"}
STATUS_HEADING = {"ja": "現在の状況（{month} 時点）", "zh": "当前状况（截至 {month}）"}


class Topic(BaseModel):
    """One topic the representative takes up with the company (hand-written)."""

    title_ja: str = Field(min_length=1)
    title_zh: str = Field(min_length=1)
    status: str = Field(min_length=1)
    note_ja: str = ""
    note_zh: str = ""


class TopicFile(BaseModel):
    topics: list[Topic] = Field(default_factory=list)


def _fail(msg: str) -> int:
    print(msg, file=sys.stderr, flush=True)
    return 2


def _format_count(n: int, lang: str) -> str:
    """0 -> "0"; 1..SUPPRESS_THRESHOLD-1 -> the suppression label; else the number."""
    if n == 0:
        return "0"
    if n < SUPPRESS_THRESHOLD:
        return SUPPRESSED_LABEL[lang]
    return str(n)


def _status_counts(db_path: Path) -> tuple[dict[str, int], bool]:
    """(counts per status, whether the index knows a created_at column).

    Read-only: opens with mode=ro so nothing can be created or modified.
    Raises sqlite3.Error on a damaged database (the caller turns it into one
    line and exit code 2)."""
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        counts = dict(conn.execute("SELECT status, COUNT(*) FROM tickets GROUP BY status"))
        columns = {row[1] for row in conn.execute("PRAGMA table_info(tickets)")}
    finally:
        conn.close()
    return counts, "created_at" in columns


def _created_count(db_path: Path, month: str) -> int | None:
    """Tickets created in ``month``, or None when the index cannot tell."""
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM tickets WHERE created_at LIKE ?", (f"{month}%",)
        ).fetchone()
        return int(row[0])
    finally:
        conn.close()


def load_topics(path: Path) -> tuple[list[Topic] | None, str | None]:
    """Validate the hand-written topics YAML; return (topics, error message).

    Both shapes are accepted: a top-level list of topics, or a mapping with a
    ``topics:`` key."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as e:
        return None, f"cannot read topics file {path}: {e}"
    except yaml.YAMLError as e:
        return None, f"malformed YAML in {path}: {e}"
    if isinstance(raw, list):
        data: object = {"topics": raw}
    elif isinstance(raw, dict):
        data = raw
    else:
        return (
            None,
            f"invalid topics file {path}: expected a list of topics "
            "or a mapping with a 'topics:' key",
        )
    try:
        model = TopicFile.model_validate(data)
    except ValidationError as e:
        err = e.errors()[0]
        loc = ".".join(str(part) for part in err["loc"]) or "(root)"
        return None, f"invalid topics file {path}: {loc}: {err['msg']}"
    return model.topics, None


def _render_topics(topics: list[Topic], lang: str) -> str:
    if not topics:
        return NO_TOPICS_NOTE[lang]
    labels = _status_labels()[lang]
    lines: list[str] = []
    for topic in topics:
        title = topic.title_ja if lang == "ja" else topic.title_zh
        note = topic.note_ja if lang == "ja" else topic.note_zh
        # A status code (or a ja/zh label) renders as this language's label;
        # free text that matches nothing is kept as written.
        code = _resolve_status(topic.status)
        status = labels[code] if code is not None else topic.status
        line = f"- **{title}**（{status}）"
        if note:
            line += f": {note}"
        lines.append(line)
    return "\n".join(lines)


def _render(
    lang: str,
    month: str,
    counts: dict[str, int],
    created: int | None,
    topics: list[Topic],
    commit: str | None,
    generated_month: str,
) -> str:
    labels = _status_labels()[lang]
    rows = "\n".join(
        f"- {labels[code]}: {_format_count(counts.get(code, 0), lang)}" for code in STATUS_ORDER
    )
    if created is None:
        created_block = CREATED_NOTE[lang].format(month=month)
    else:
        created_block = (
            f"- {month} 新規受付" if lang == "ja" else f"- {month} 新受理"
        ) + f": {_format_count(created, lang)}"
    template = Template((CONFIG_DIR / f"publish_template_{lang}.md").read_text(encoding="utf-8"))
    text = template.substitute(
        month=month,
        # The counts are cumulative up to the run date, so the "as of"
        # heading names the month the report was actually generated in.
        status_heading=STATUS_HEADING[lang].format(month=generated_month),
        status_rows=rows,
        created_note=created_block,
        topics_heading=TOPICS_HEADING[lang],
        topics_list=_render_topics(topics, lang),
        commit_line=COMMIT_LINE[lang].format(commit=commit) if commit else "",
    )
    # Collapse blank lines left by an omitted --commit line.
    return re.sub(r"\n{3,}", "\n\n", text)


def _cmd_publish(args: argparse.Namespace) -> int:
    month = args.month
    if not _MONTH_RE.match(month):
        return _fail(f"invalid --month: expected YYYY-MM, got {month!r}")
    commit = args.commit
    if commit is not None and not _COMMIT_RE.match(commit):
        return _fail(f"invalid --commit: expected 7-40 hex characters, got {commit!r}")

    # Check the output path before doing any work. The report is public, so
    # unlike the other commands it MAY live inside a git working tree (the
    # docs write it to the current folder); only the folder has to exist.
    out_path = Path(args.out) if args.out else Path(f"publish-{month}.md")
    if out_path.exists():
        return _fail(f"refusing to overwrite existing file: {out_path}")
    if not out_path.parent.is_dir():
        return _fail(f"output folder not found: {out_path.parent}")

    db_path = _db_path(args)
    if not db_path.is_file():
        return _fail(f"ticket database not found: {db_path}")

    topics: list[Topic] = []
    if args.topics:
        topics_path = Path(args.topics)
        if not topics_path.is_file():
            return _fail(f"topics file not found: {topics_path}")
        topics, error = load_topics(topics_path)
        if error is not None:
            return _fail(error)

    try:
        counts, has_created = _status_counts(db_path)
        created = _created_count(db_path, month) if has_created else None
    except sqlite3.Error as e:
        return _fail(f"ticket database error ({type(e).__name__}): {e}")

    generated_month = date.today().strftime("%Y-%m")
    report = _render("ja", month, counts, created, topics, commit, generated_month)
    report += "\n\n" + _render("zh", month, counts, created, topics, commit, generated_month)

    try:
        fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    except FileExistsError:
        return _fail(f"refusing to overwrite existing file: {out_path}")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(report)
    print(f"report: {out_path}", flush=True)
    return 0


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Add the ``publish`` subcommand (same structure as the other commands)."""
    parser = subparsers.add_parser(
        "publish", help="generate the monthly public progress report (PROJECT_SPEC §7)"
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help=f"data directory holding {TICKET_DB_NAME} (default: ${DATA_DIR_ENV} or ./data)",
    )
    parser.add_argument("--month", required=True, help="report month, YYYY-MM")
    parser.add_argument(
        "--topics",
        default=None,
        help="hand-written YAML of topics taken up with the company (optional): "
        "a top-level list or a mapping with a 'topics:' key",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="output Markdown file (default: publish-YYYY-MM.md); never overwritten",
    )
    parser.add_argument(
        "--commit",
        default=None,
        help="deployed commit hash to show in the report (optional; omitted otherwise)",
    )
    parser.set_defaults(func=_cmd_publish)

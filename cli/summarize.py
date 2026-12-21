"""``pheni summarize`` — cluster and summarize decrypted submissions locally.

PROJECT_SPEC.md §7: runs on the representative's own computer, reads the
``submissions.jsonl`` that ``pheni decrypt`` produced, groups the anonymised
summaries by category and asks the **local** LLM (same configuration as the
chat service: ``PHENI_LLM_BASE_URL`` / ``PHENI_LLM_MODEL`` /
``PHENI_LLM_API_KEY`` plus the egress allowlist of :mod:`app.llm.egress`) to
merge near-duplicate opinions into themes.

Privacy rules this module follows:

* No hosted AI: the only LLM call goes through :class:`app.llm.LLMClient`,
  so the endpoint must be loopback / private / tailnet (or explicitly
  allowed) and known hosted-AI providers are refused.
* The summaries are member-confirmed, anonymised data (PROJECT_SPEC §1.4 /
  §1.5). They are passed to the LLM as a JSON data envelope in the *user*
  message (:func:`app.llm.messages.build_messages`), never concatenated into
  the system prompt.
* The report is written mode 0600 with ``O_EXCL`` (never overwrites), like
  the ``decrypt`` outputs; stdout carries only the output path and totals,
  never summary text.

Exit codes: 0 ok (including the LLM-unavailable fallback), 2 usage/data
error (missing input, ``--out`` exists, no valid submissions).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.config import load_settings
from app.llm import LLMClient, build_messages
from app.task.categories import CategoryConfigError, load_categories
from cli.decrypt import inside_git_tree

# At most this many summaries per LLM call; larger categories are batched
# and the themes merged afterwards.
BATCH_SIZE = 20
FILE_MODE = 0o600

# The fallback marker is part of the report contract (and of the tests);
# keep it in English in every report language.
LLM_UNAVAILABLE = "(LLM unavailable: themes not generated)"

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
_HEADER = re.compile(r"\A\s*<!--.*?-->\s*", re.DOTALL)

# Report strings, by language ("ja" is the base language).
TEXT: dict[str, dict[str, str]] = {
    "ja": {
        "title_opinion": "意見サマリーレポート",
        "title_feedback": "システムフィードバック サマリーレポート",
        "kind": "対象種別",
        "period": "対象期間",
        "total": "合計",
        "monthly": "月別",
        "items": "件",
        "degraded_total": "degraded: {n} 件",
        "priority": "先に確認: degraded の摘要（member 直筆・未匿名化）",
        "priority_note": "degraded の摘要は LLM の匿名化を通っていないため、"
        "テーマに含める前に、原文に近い形で先に確認してください。",
        "category": "{label}（{id}）— {n} 件",
        "themes": "テーマ（件数の多い順）",
        "no_themes": "（テーマが見つかりませんでした）",
        "unassigned": "未分類",
        "tickets": "対象票",
        "theme_degraded": "⚠ degraded（member 直筆）の摘要を含みます — 先に確認してください",
        "fallback_list": "摘要一覧（LLM なし）",
        "degraded_tag": "degraded",
    },
    "zh": {
        "title_opinion": "意见汇总报告",
        "title_feedback": "系统反馈汇总报告",
        "kind": "对象类别",
        "period": "覆盖期间",
        "total": "合计",
        "monthly": "按月",
        "items": "条",
        "degraded_total": "degraded: {n} 条",
        "priority": "请先确认: degraded 摘要（成员直笔、未匿名化）",
        "priority_note": "degraded 摘要没有经过 LLM 匿名化，请在主题之外先以接近原文的形式确认。",
        "category": "{label}（{id}）— {n} 条",
        "themes": "主题（按件数降序）",
        "no_themes": "（未找到主题）",
        "unassigned": "未归类",
        "tickets": "目标票",
        "theme_degraded": "⚠ 包含 degraded（成员直笔）摘要 — 请先确认",
        "fallback_list": "摘要列表（无 LLM）",
        "degraded_tag": "degraded",
    },
}
UNCATEGORIZED_LABEL = {"ja": "（未分類）", "zh": "（未分类）"}


class Theme(BaseModel):
    """One theme the LLM merged near-duplicate opinions into."""

    title: str = Field(min_length=1)
    description: str
    count: int = Field(ge=0)
    ticket_ids: list[str] = Field(default_factory=list)


class ThemeList(BaseModel):
    themes: list[Theme]


@dataclass(frozen=True)
class CategoryGroup:
    category_id: str
    label: str
    records: list[dict[str, Any]]
    themes: list[Theme] | None  # None = LLM unavailable for this category
    unassigned: list[dict[str, Any]]  # input tickets in no theme (None themes: unused)
    degraded_tickets: list[str]


def _fail(msg: str) -> int:
    print(msg, file=sys.stderr, flush=True)
    return 2


def _load_prompt(lang: str) -> str:
    """The summarize system prompt for ``lang`` (comment header stripped)."""
    path = PROMPTS_DIR / lang / "summarize.md" if lang != "ja" else PROMPTS_DIR / "summarize.md"
    text = _HEADER.sub("", path.read_text(encoding="utf-8"), count=1).strip()
    if not text:
        raise ValueError(f"empty prompt: {path}")
    return text


def _valid_record(payload: Any) -> bool:
    return (
        isinstance(payload, dict)
        and isinstance(payload.get("ticket"), str)
        and payload["ticket"]
        and payload.get("kind") in ("opinion", "feedback")
        and (payload.get("category") is None or isinstance(payload["category"], str))
        and isinstance(payload.get("summary"), str)
        and isinstance(payload.get("degraded"), bool)
        and _is_iso_date(payload.get("date"))
    )


def _is_iso_date(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def load_submissions(path: Path, kind: str) -> tuple[list[dict[str, Any]], int]:
    """Read ``submissions.jsonl``; return (records of ``kind``, bad lines).

    Lines are split on ``\n`` only: ``str.splitlines()`` would also break a
    record at U+2028 / U+0085, which ``json.dumps(ensure_ascii=False)`` leaves
    unescaped. Malformed lines are skipped and counted, never echoed
    (privacy); the count is reported on stderr."""
    records: list[dict[str, Any]] = []
    bad = 0
    for line in path.read_text(encoding="utf-8").split("\n"):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if not _valid_record(payload) or payload["kind"] != kind:
            if _valid_record(payload):
                continue  # valid record of another kind: filtered out, not "bad"
            bad += 1
            continue
        records.append(payload)
    if bad:
        print(
            f"warning: skipped {bad} bad line(s) in {path.name}",
            file=sys.stderr,
            flush=True,
        )
    records.sort(key=lambda r: (str(r["date"]), r["ticket"]))
    return records, bad


def _category_label(category_id: str | None, labels: dict[str, str], lang: str) -> str:
    if category_id is None:
        return UNCATEGORIZED_LABEL[lang]
    return labels.get(category_id, category_id)


def _group(records: Sequence[dict[str, Any]], lang: str) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        cid = record["category"] if record["category"] is not None else "(uncategorized)"
        groups.setdefault(cid, []).append(record)
    return groups


async def _themes_for_category(
    client: LLMClient, system_prompt: str, category_id: str, records: Sequence[dict[str, Any]]
) -> list[Theme] | None:
    """Themes for one category, or None when the LLM failed for any batch.

    Ticket ids are validated against the input (unknown ones dropped) and the
    count is recomputed from the ticket ids, never trusted from the model.
    Themes with the same title from different batches are merged, and a ticket
    appearing in several themes is kept only in the highest-count one."""
    known = {r["ticket"] for r in records}
    merged: dict[str, Theme] = {}
    order: list[str] = []
    for start in range(0, len(records), BATCH_SIZE):
        batch = records[start : start + BATCH_SIZE]
        payload = {
            "category": category_id,
            "summaries": [
                {"ticket": r["ticket"], "summary": r["summary"], "degraded": r["degraded"]}
                for r in batch
            ],
        }
        messages = build_messages(system_prompt, json.dumps(payload, ensure_ascii=False))
        result = await client.complete_json(messages, ThemeList, schema_name="ThemeList")
        if result.degraded or result.value is None:
            return None
        for theme in result.value.themes:
            ids: list[str] = []
            for ticket_id in theme.ticket_ids:
                if ticket_id in known and ticket_id not in ids:
                    ids.append(ticket_id)
            if not ids:
                continue  # nothing left after dropping unknown tickets
            key = theme.title.strip().casefold()
            if key in merged:
                existing = merged[key]
                combined = list(existing.ticket_ids)
                combined += [i for i in ids if i not in existing.ticket_ids]
                merged[key] = Theme(
                    title=existing.title,
                    description=existing.description,
                    count=len(combined),
                    ticket_ids=combined,
                )
            else:
                order.append(key)
                merged[key] = Theme(
                    title=theme.title.strip(),
                    description=theme.description,
                    count=len(ids),
                    ticket_ids=ids,
                )
    themes = [merged[key] for key in order]
    # A ticket belongs to at most one theme: keep it in the first theme when
    # sorted by count descending (the highest-count theme wins), so the
    # per-category theme counts never add up to more than the category total.
    themes.sort(key=lambda th: -th.count)
    seen: set[str] = set()
    deduped: list[Theme] = []
    for theme in themes:
        ids = [i for i in theme.ticket_ids if i not in seen]
        seen.update(ids)
        if ids:
            deduped.append(
                Theme(
                    title=theme.title,
                    description=theme.description,
                    count=len(ids),
                    ticket_ids=ids,
                )
            )
    return deduped


def _render(report_lang: str, kind: str, groups: list[CategoryGroup], stats: dict[str, Any]) -> str:
    t = TEXT[report_lang]
    lines: list[str] = []
    title = t["title_feedback"] if kind == "feedback" else t["title_opinion"]
    lines.append(f"# {title}")
    lines.append("")
    lines.append(f"- {t['kind']}: {kind}")
    lines.append(f"- {t['period']}: {stats['period_from']} 〜 {stats['period_to']}")
    degraded_line = t["degraded_total"].format(n=stats["degraded"])
    lines.append(f"- {t['total']}: {stats['total']} {t['items']}（{degraded_line}）")
    monthly = " / ".join(
        f"{month}: {count} {t['items']}" for month, count in stats["monthly"].items()
    )
    lines.append(f"- {t['monthly']}: {monthly}")
    lines.append("")
    degraded_all = stats["degraded_tickets"]
    if degraded_all:
        lines.append(f"## {t['priority']}")
        lines.append("")
        lines.append(t["priority_note"])
        lines.append("")
        for ticket_id in degraded_all:
            lines.append(f"- {ticket_id}")
        lines.append("")
    for group in groups:
        n = len(group.records)
        lines.append(f"## {t['category'].format(label=group.label, id=group.category_id, n=n)}")
        lines.append("")
        degraded_here = [r["ticket"] for r in group.records if r["degraded"]]
        if group.themes is None:
            lines.append(f"### {t['fallback_list']}")
            lines.append("")
            lines.append(LLM_UNAVAILABLE)
            lines.append("")
            for record in group.records:
                tag = f"（{t['degraded_tag']}）" if record["degraded"] else ""
                lines.append(f"- [{record['ticket']}]{tag} {record['summary']}")
        elif not group.themes:
            lines.append(t["no_themes"])
            if group.unassigned:
                lines.append("")
                lines.append(f"### {t['unassigned']}")
                lines.append("")
                for record in group.unassigned:
                    tag = f"（{t['degraded_tag']}）" if record["degraded"] else ""
                    lines.append(f"- [{record['ticket']}]{tag} {record['summary']}")
        else:
            lines.append(f"### {t['themes']}")
            lines.append("")
            for theme in sorted(group.themes, key=lambda th: -th.count):
                lines.append(f"- **{theme.title}**（{theme.count} {t['items']}）")
                lines.append(f"  {theme.description}")
                lines.append(f"  {t['tickets']}: {', '.join(theme.ticket_ids)}")
                touched = [i for i in theme.ticket_ids if i in set(degraded_here)]
                if touched:
                    lines.append(f"  {t['theme_degraded']}: {', '.join(touched)}")
            if group.unassigned:
                lines.append("")
                lines.append(f"### {t['unassigned']}")
                lines.append("")
                for record in group.unassigned:
                    tag = f"（{t['degraded_tag']}）" if record["degraded"] else ""
                    lines.append(f"- [{record['ticket']}]{tag} {record['summary']}")
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def _write_report(path: Path, text: str) -> None:
    """Create ``path`` mode 0600, refusing to overwrite (O_EXCL)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def make_client() -> LLMClient:
    """The LLM client for the current environment (tests replace this)."""
    return LLMClient(load_settings().llm)


async def _run_async(
    in_dir: Path, kind: str, lang: str, out_path: Path, client: LLMClient
) -> tuple[Path, dict[str, Any]]:
    records, _bad = load_submissions(in_dir / "submissions.jsonl", kind)
    if not records:
        raise ValueError("no valid submissions of the requested kind in submissions.jsonl")
    system_prompt = _load_prompt(lang)
    try:
        categories = load_categories(lang=lang)
        labels = {c.id: c.label for c in categories.items}
    except CategoryConfigError:
        labels = {}  # unknown category ids are printed as-is

    groups = _group(records, lang)
    monthly = Counter(str(r["date"])[:7] for r in records)
    degraded_tickets = [r["ticket"] for r in records if r["degraded"]]
    stats: dict[str, Any] = {
        "total": len(records),
        "degraded": len(degraded_tickets),
        "degraded_tickets": degraded_tickets,
        "period_from": min(str(r["date"]) for r in records),
        "period_to": max(str(r["date"]) for r in records),
        "monthly": dict(sorted(monthly.items())),
    }

    rendered: list[CategoryGroup] = []
    for category_id in sorted(groups, key=lambda cid: (-len(groups[cid]), cid)):
        category_records = groups[category_id]
        themes = await _themes_for_category(client, system_prompt, category_id, category_records)
        assigned: set[str] = set()
        if themes:
            for theme in themes:
                assigned.update(theme.ticket_ids)
        unassigned = (
            [r for r in category_records if r["ticket"] not in assigned]
            if themes is not None
            else []
        )
        rendered.append(
            CategoryGroup(
                category_id=category_id,
                label=_category_label(
                    None if category_id == "(uncategorized)" else category_id, labels, lang
                ),
                records=category_records,
                themes=themes,
                unassigned=unassigned,
                degraded_tickets=[r["ticket"] for r in category_records if r["degraded"]],
            )
        )
    report = _render(lang, kind, rendered, stats)
    _write_report(out_path, report)
    per_category = {g.category_id: len(g.records) for g in rendered}
    category_details = [
        {
            "id": g.category_id,
            "total": len(g.records),
            "themes": [{"title": th.title, "count": th.count} for th in (g.themes or [])],
            "unassigned": len(g.unassigned),
        }
        for g in rendered
    ]
    return out_path, {**stats, "per_category": per_category, "categories": category_details}


def run_summarize(
    in_dir: Path, kind: str, lang: str, out_path: Path, *, client: LLMClient | None = None
) -> tuple[Path, dict[str, Any]]:
    """Summarize ``in_dir/submissions.jsonl`` into ``out_path``; never crashes
    on LLM failure (that category falls back to a plain listing)."""
    llm = client if client is not None else make_client()
    return asyncio.run(_run_async(in_dir, kind, lang, out_path, llm))


def _cmd_summarize(args: argparse.Namespace) -> int:
    in_dir = Path(args.in_dir)
    if not in_dir.is_dir():
        return _fail(f"input folder not found: {in_dir}")
    if not (in_dir / "submissions.jsonl").is_file():
        return _fail(f"submissions.jsonl not found in {in_dir} (run `pheni decrypt` first)")
    out_path = Path(args.out) if args.out else in_dir / "summary_report.md"
    if out_path.exists():
        return _fail(f"refusing to overwrite existing file: {out_path}")
    # Check the output path before any LLM call: a late failure here would
    # throw away every completed call.
    if inside_git_tree(out_path):
        return _fail(
            f"refusing --out inside a git working tree: {out_path}\n"
            "the report may hold degraded (un-anonymised) summaries; "
            "keep it outside any repository (use --out)"
        )
    if not out_path.parent.is_dir():
        return _fail(f"output folder not found: {out_path.parent}")
    try:
        path, stats = run_summarize(in_dir, args.kind, args.lang, out_path)
    except (ValueError, OSError) as e:
        return _fail(str(e))
    # stdout: the output path and totals only — never summary text.
    print(f"report: {path}", flush=True)
    print(f"total: {stats['total']} (degraded: {stats['degraded']})", flush=True)
    per_category = ", ".join(f"{k}={v}" for k, v in stats["per_category"].items())
    print(f"per category: {per_category}", flush=True)
    if stats["degraded"]:
        print("note: degraded submissions are marked in the report; review them first", flush=True)
    return 0


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Add the ``summarize`` subcommand (same structure as ``decrypt``)."""
    parser = subparsers.add_parser(
        "summarize",
        help="cluster anonymised summaries into themes with the local LLM (PROJECT_SPEC §7)",
    )
    parser.add_argument(
        "--in",
        dest="in_dir",
        required=True,
        help="folder produced by `pheni decrypt` (reads its submissions.jsonl)",
    )
    parser.add_argument(
        "--kind",
        choices=("opinion", "feedback"),
        default="opinion",
        help="submission kind to summarize (default: opinion)",
    )
    parser.add_argument(
        "--lang",
        choices=("ja", "zh"),
        default="ja",
        help="report language and prompt language (default: ja)",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="output Markdown file (default: <in>/summary_report.md); never overwritten",
    )
    parser.set_defaults(func=_cmd_summarize)

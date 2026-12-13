"""Code-side check after ANONYMIZE: departments and job titles the member wrote.

The prompt asks the model to replace department names and job titles, and it
mostly does. The 2026-12 eval still found two failure shapes:

* a title the model treats as generic and keeps (e.g. 主管 / マネージャー);
* a department reworded instead of generalised (财务科 -> 财务部门,
  購買課 -> 購買部門): the business function still points at one team.

This module catches exactly those, and only when the member wrote the word
themselves, so it cannot invent a problem. It is deliberately narrow (low
false-positive risk over recall):

* departments: a known business-function word (経理, 物流, 财务, 采购 ...)
  or an ordinal (第二 / 三课 / 二组) directly followed by a department suffix
  (部, 課, チーム, 科, 组, 车间 ...) in the member's text. In the summary, the
  same function word followed by any department suffix (incl. 部門 / 部门 /
  担当), or the same ordinal token, is replaced by 「ある部署」/「某部门」.
* titles: a closed list (課長, リーダー, 主管, 经理 ...). If the member used
  one and the summary still has it, it is replaced by the prompt's own
  neutral phrase (「ある立場の人」/「某个职位的人」). Words that merely contain
  a title (リーダーシップ, 主任务, 主管部门) are left alone.

Names, dates and health details stay with the prompt: code cannot recognise
them reliably. The result is shown to the member on the confirm screen like
any summary. Nothing is logged.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

GENERIC_DEPT = {"ja": "ある部署", "zh": "某部门"}
GENERIC_TITLE = {"ja": "ある立場の人", "zh": "某个职位的人"}

# Business functions that name a team. Only matched next to a department
# suffix, so 「人事の担当者」 or 「物流の仕事」 alone is not touched.
FUNCTION_WORDS: tuple[str, ...] = (
    # ja
    "経理",
    "総務",
    "人事",
    "営業",
    "物流",
    "製造",
    "品質管理",
    "品質保証",
    "品質",
    "品管",
    "開発",
    "設計",
    "生産",
    "購買",
    "資材",
    "出荷",
    "入荷",
    "検品",
    "企画",
    "広報",
    "法務",
    "財務",
    "調達",
    "配送",
    "梱包",
    "保守",
    "情報システム",
    "カスタマーサポート",
    "サポート",
    # zh
    "财务",
    "行政",
    "人力资源",
    "销售",
    "营业",
    "市场",
    "生产",
    "质检",
    "质量",
    "采购",
    "仓储",
    "研发",
    "客服",
    "售后",
    "运营",
    "后勤",
    "安保",
    "装配",
    "组装",
    "包装",
    "维修",
)

# Suffixes that make a team name in the member's text. Not ライン: 「製造ライン」
# is the kind of work, and 「同じある部署の同僚」 would distort the text; a
# numbered line (第3ライン / 2ライン) is caught by the ordinal rule.
_DEPT_SUFFIXES = (
    "部門",
    "部署",
    "事業部",
    "チーム",
    "グループ",
    "センター",
    "工場",
    "支店",
    "営業所",
    "部",
    "課",
    "係",
    "部门",
    "车间",
    "中心",
    "团队",
    "小组",
    "工厂",
    "分公司",
    "科",
    "课",
    "处",
    "组",
)
# In the summary a reworded team may also be 「◯◯担当」/「◯◯方面」.
_SUMMARY_DEPT_SUFFIXES = (*_DEPT_SUFFIXES, "担当", "方面")

_NUM = "一二三四五六七八九十〇0-9"
# 第二出荷チーム / 第一工場 / 製造二課 / 营业三课 / 仓储二组 / 第二组装车间
_ORDINAL_RE = re.compile(
    rf"第[{_NUM}]{{1,3}}[一-鿿゠-ヿ]{{0,4}}?(?:{'|'.join((*_DEPT_SUFFIXES, 'ライン'))})"
    rf"|[{_NUM}]{{1,3}}(?:課|课|组|組|科|チーム|ライン|车间|工場|工厂)"
)
# Ordinal tokens that are ordinary words, never teams.
_ORDINAL_STOP = frozenset({"一部", "全部", "一组", "一課"})

# Job titles, longest first within each family so 车间主任 wins over 主任.
TITLE_WORDS: tuple[str, ...] = (
    # ja
    "センター長",
    "工場長",
    "支店長",
    "営業所長",
    "所長",
    "室長",
    "部長",
    "次長",
    "課長",
    "係長",
    "店長",
    "班長",
    "主任",
    "主管",
    "シフトリーダー",
    "リーダー",
    "マネージャー",
    "マネジャー",
    "チーフ",
    # zh
    "车间主任",
    "总经理",
    "经理",
    "主管",
    "总监",
    "厂长",
    "处长",
    "科长",
    "课长",
    "组长",
    "班长",
    "店长",
    "部长",
    "领班",
    "主任",
)
# A title is not a title when the word goes on: リーダーシップ, 主任务,
# 主管部门, 店长会议 is still the title (left alone only for the listed cases).
_TITLE_CONTINUES = {
    "リーダー": re.compile(r"[゠-ヿ]"),
    "シフトリーダー": re.compile(r"[゠-ヿ]"),
    "マネージャー": re.compile(r"[゠-ヿ]"),
    "マネジャー": re.compile(r"[゠-ヿ]"),
    "チーフ": re.compile(r"[゠-ヿ]"),
    "主任": re.compile(r"务|務"),
    "主管": re.compile(r"部门|部門|单位|機関|机关|官庁"),
}
_KATAKANA = re.compile(r"[゠-ヿ]")


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def _member_functions(member: str) -> set[str]:
    """Function words the member used as (part of) a team name."""
    found: set[str] = set()
    suffix = "|".join(_DEPT_SUFFIXES)
    for word in FUNCTION_WORDS:
        if re.search(rf"{re.escape(word)}(?:第?[{_NUM}]{{0,3}})(?:{suffix})", member):
            found.add(word)
    return found


def _member_ordinals(member: str) -> set[str]:
    return {m for m in _ORDINAL_RE.findall(member) if m not in _ORDINAL_STOP}


def _title_spans(text: str, title: str) -> list[tuple[int, int]]:
    spans = []
    for m in re.finditer(re.escape(title), text):
        start, end = m.start(), m.end()
        after = text[end : end + 4]
        cont = _TITLE_CONTINUES.get(title)
        if cont is not None and cont.match(after):
            continue
        # A katakana title inside a longer katakana word (…リーダー is fine
        # only as the whole word): skip if katakana precedes it.
        if _KATAKANA.match(title) and start > 0 and _KATAKANA.match(text[start - 1]):
            continue
        # Optional leading 副 / 总 / 代理 belong to the title.
        for lead in ("代理", "副", "总", "総"):
            if text[max(0, start - len(lead)) : start] == lead:
                start -= len(lead)
                break
        spans.append((start, end))
    return spans


def find_identifiers(summary: str, member_texts: Iterable[str]) -> list[tuple[str, str]]:
    """(kind, span text) for every department / title the code would replace."""
    member = _norm("\n".join(member_texts))
    return [(k, summary[s:e]) for k, s, e in _spans(summary, member)]


def _spans(summary: str, member: str) -> list[tuple[str, int, int]]:
    spans: list[tuple[str, int, int]] = []
    suffix = "|".join(sorted(_SUMMARY_DEPT_SUFFIXES, key=len, reverse=True))
    for word in sorted(_member_functions(member), key=len, reverse=True):
        for m in re.finditer(rf"{re.escape(word)}(?:第?[{_NUM}]{{0,3}})(?:{suffix})", summary):
            spans.append(("dept", m.start(), m.end()))
    norm_summary = _norm(summary)
    if len(norm_summary) == len(summary):  # NFKC kept offsets: safe to map back
        for token in sorted(_member_ordinals(member), key=len, reverse=True):
            for m in re.finditer(re.escape(token), norm_summary):
                spans.append(("dept", m.start(), m.end()))
    used = [t for t in TITLE_WORDS if t in member]
    for title in sorted(set(used), key=len, reverse=True):
        for s, e in _title_spans(summary, title):
            if not any(s < e2 and s2 < e for k, s2, e2 in spans if k == "dept"):
                spans.append(("title", s, e))
    return spans


def scrub(summary: str, member_texts: Iterable[str], lang: str) -> str:
    """``summary`` with the member's own department / title words generalised."""
    member = _norm("\n".join(member_texts))
    spans = _spans(summary, member)
    if not spans:
        return summary
    dept = [(s, e) for k, s, e in spans if k == "dept"]
    title = [(s, e) for k, s, e in spans if k == "title" and not _inside(s, e, dept)]
    generic_dept = GENERIC_DEPT.get(lang, GENERIC_DEPT["ja"])
    generic_title = GENERIC_TITLE.get(lang, GENERIC_TITLE["ja"])
    # Replace right to left so offsets stay valid.
    marked = sorted(
        [(s, e, generic_dept) for s, e in dept] + [(s, e, generic_title) for s, e in title]
    )
    merged: list[tuple[int, int, str]] = []
    for s, e, r in marked:
        if merged and s < merged[-1][1]:
            ps, pe, pr = merged[-1]
            merged[-1] = (ps, max(pe, e), pr)
        else:
            merged.append((s, e, r))
    out = summary
    for s, e, r in reversed(merged):
        out = out[:s] + r + out[e:]
    return out


def _inside(s: int, e: int, spans: list[tuple[int, int]]) -> bool:
    return any(s < e2 and s2 < e for s2, e2 in spans)

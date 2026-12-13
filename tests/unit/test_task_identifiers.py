"""Code check after ANONYMIZE: department / title words the member wrote."""

from __future__ import annotations

import asyncio

import pytest

from app.task import ChooseEntry, ConfirmDecision, MemberMessage, State
from app.task.identifiers import find_identifiers, scrub
from tests.unit.test_task_machine import ENOUGH, FakeLLM, make


@pytest.mark.parametrize(
    ("member", "summary", "lang", "expected"),
    [
        # reworded department (function word kept, suffix changed)
        (
            "財務課の人に言われた",
            "財務部門の担当者から言われた。",
            "ja",
            "ある部署の担当者から言われた。",
        ),
        ("我在采购科上班", "采购部门经常加班。", "zh", "某部门经常加班。"),
        (
            "我在采购科上班",
            "采购那边的同事也一样，采购担当也是。",
            "zh",
            "采购那边的同事也一样，某部门也是。",
        ),
        # ordinal team kept verbatim
        ("製造三課で働いています", "製造三課で残業が多い。", "ja", "ある部署で残業が多い。"),
        ("我是包装二组的", "包装二组经常加班。", "zh", "某部门经常加班。"),
        (
            "第四検品チームにいます",
            "第四検品チームでは休憩が短い。",
            "ja",
            "ある部署では休憩が短い。",
        ),
        ("第3ラインの担当です", "第3ラインでは休憩が短い。", "ja", "ある部署では休憩が短い。"),
        # title the model treated as generic
        ("主管王某不批假", "主管经常不批假。", "zh", "某个职位的人经常不批假。"),
        (
            "マネージャーに言っても",
            "マネージャーに伝えても改善されない。",
            "ja",
            "ある立場の人に伝えても改善されない。",
        ),
        ("我们副经理说", "副经理表示不同意。", "zh", "某个职位的人表示不同意。"),
    ],
)
def test_scrub_replaces(member, summary, lang, expected):
    assert scrub(summary, [member], lang) == expected


@pytest.mark.parametrize(
    ("member", "summary"),
    [
        # the member never wrote it: code does not guess
        ("残業が多い", "経理部で残業が多い。"),
        ("加班多", "主管经常加班。"),
        # a function word without a team suffix is not a team
        ("人事の担当者に相談した", "人事の担当者に相談した。"),
        ("物流の仕事をしています", "物流の仕事で残業が多い。"),
        # ordinary words that look like ordinals / titles
        ("一部の同僚が全部やっている", "一部の同僚が全部やっている。"),
        ("我们是三班倒，加班很多", "三班倒，加班很多。"),
        ("リーダーにリーダーシップがない", "リーダーシップが足りないと感じる。"),
        ("主任说这是主任务", "这是主要任务。主任务太多。"),
        ("主管部门也不管", "主管部门也不管。"),
        ("休憩室が狭い", "休憩室が狭い。"),
        # the kind of line, not a numbered one (eval: all 18 hits were this)
        ("同じ製造ラインの同僚と同じ仕事", "同じ製造ラインの同僚と比べて基本給が低い。"),
        ("上司に言われた", "上司に言われた。"),
    ],
)
def test_scrub_leaves_alone(member, summary):
    assert scrub(summary, [member], "ja") == summary
    assert find_identifiers(summary, [member]) == []


def test_find_identifiers_reports_kinds():
    found = find_identifiers("财务部门的主管不批假。", ["财务科的主管李四"])
    assert ("dept", "财务部门") in found and ("title", "主管") in found


def test_scrub_is_idempotent():
    member = ["財務課の課長に言われた"]
    once = scrub("財務部門の課長に言われた。", member, "ja")
    assert scrub(once, member, "ja") == once == "ある部署のある立場の人に言われた。"


# ------------------------------------------------------------------ engine


def run(coro):
    return asyncio.run(coro)


RAW = "財務課の課長から、毎週末に急な残業を頼まれます rawmark-id1"


def test_engine_scrubs_the_summary_shown_and_submitted():
    llm = FakeLLM(
        clarify=[ENOUGH],
        categorize=[{"category": "hours"}],
        anonymize=[{"summary": "財務部門の課長から、毎週末に急な残業を頼まれる。"}],
    )
    engine, _, hook = make(llm)

    async def go():
        sid, _ = engine.start()
        await engine.handle(sid, ChooseEntry("opinion"))
        reply = await engine.handle(sid, MemberMessage(RAW))
        assert reply.state == State.CONFIRM
        assert reply.summary == "ある部署のある立場の人から、毎週末に急な残業を頼まれる。"
        return await engine.handle(sid, ConfirmDecision("confirm"))

    run(go())
    assert hook.submissions[0].summary == "ある部署のある立場の人から、毎週末に急な残業を頼まれる。"


def test_engine_scrubs_both_maternity_texts_and_keeps_the_choice():
    gen = "財務部門で、通院が必要な健康上の事情による半休を断られた。条件を明確にしてほしい。"
    mat = "財務部門で、妊娠中で健診の通院が必要なため半休を断られた。条件を明確にしてほしい。"
    llm = FakeLLM(
        clarify=[ENOUGH],
        categorize=[{"category": "rules"}],
        anonymize=[{"summary": gen, "maternity_summary": mat}],
    )
    engine, _, hook = make(llm)

    async def go():
        sid, _ = engine.start()
        await engine.handle(sid, ChooseEntry("opinion"))
        reply = await engine.handle(sid, MemberMessage("財務課で、妊娠中の健診の半休を断られた"))
        assert reply.summary.startswith("ある部署で")
        assert reply.maternity_summary and reply.maternity_summary.startswith("ある部署で")
        return await engine.handle(sid, ConfirmDecision("confirm", keep_maternity=True))

    run(go())
    assert hook.submissions[0].summary.startswith("ある部署で、妊娠中")
    assert "財務" not in hook.submissions[0].summary


def test_engine_scrubs_with_revision_notes_too():
    # A revision note asking to add the department is member text as well.
    llm = FakeLLM(
        clarify=[ENOUGH],
        categorize=[{"category": "hours"}],
        anonymize=[
            {"summary": "急な残業を頼まれる。"},
            {"summary": "購買課で急な残業を頼まれる。"},
        ],
    )
    engine, _, _ = make(llm)

    async def go():
        sid, _ = engine.start()
        await engine.handle(sid, ChooseEntry("opinion"))
        await engine.handle(sid, MemberMessage("急な残業が多いです rawmark-id2"))
        return await engine.handle(sid, ConfirmDecision("revise", note="購買課と書いてください"))

    assert run(go()).summary == "ある部署で急な残業を頼まれる。"

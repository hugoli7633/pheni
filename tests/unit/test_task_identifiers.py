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


@pytest.mark.parametrize(
    "text",
    [
        # 长 / 長 starts the next word
        "每天加班长达四小时，没有加班费。",
        "每天加班长达3-4个小时。",
        "加班长达数小时，希望改善。",
        "上班长达十几个小时。",
        "最近增加加班长达四小时。",
        "夜班长期没人替换。",
        "公司内部长期缺人。",
        "小组长期加班。",
        "加班长时间得不到补偿。",
        "工場長期休業の説明がない。",
        "工場長時間労働が続いている。",
        # 已经 / 曾经 + 理…
        "我们已经理解了新规定。",
        "流程已经理顺了。",
        # 处 / 部 / 課 / 组 starts the next word
        "售后处理流程混乱。",
        "财务处理报销太慢。",
        "质量处理不及时。",
        "人事处分不公平。",
        "行政处罚太多。",
        "製造部品の置き場が危ない。",
        "人事課題が放置されている。",
        "生产组织混乱。",
    ],
)
def test_scrub_leaves_ordinary_words_alone(text):
    # Worst case: the member also names real titles / teams elsewhere.
    others = "班长、部长、组长和经理都这么说。工場長も部長も。财务处、人事处、製造部、人事課。"
    for lang in ("ja", "zh"):
        assert scrub(text, [text], lang) == text
        assert scrub(text, [text, others], lang) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # looks like the ordinary words above, but is a title
        ("班长期望我们加班。", "某个职位的人期望我们加班。"),
        ("班长长期不批假。", "某个职位的人长期不批假。"),
        ("夜班长说不行。", "夜某个职位的人说不行。"),
        ("班长达成了目标。", "某个职位的人达成了目标。"),
        ("班长达三人。", "某个职位的人达三人。"),
        ("班长时间安排不合理。", "某个职位的人时间安排不合理。"),
        ("希望增加班长时间。", "希望增加某个职位的人时间。"),
        ("增加班长期数。", "增加某个职位的人期数。"),
        ("经理解释过了。", "某个职位的人解释过了。"),
        ("经理理解我们。", "某个职位的人理解我们。"),
        ("已经理解雇了他。", "已某个职位的人解雇了他。"),
        ("部長期待の新人。", "某个职位的人期待の新人。"),
        ("工場長が決めた。", "某个职位的人が決めた。"),
        # ... or a department
        ("财务处不处理。", "某部门不处理。"),
        ("财务处理由不充分。", "某部门理由不充分。"),
        ("人事处理都不理我。", "某部门理都不理我。"),
        ("人事处分配任务。", "某部门分配任务。"),
        ("人事处分管排班。", "某部门分管排班。"),
        ("行政处罚款太多。", "某部门罚款太多。"),
        ("製造部品質が悪い。", "某部门品質が悪い。"),
        ("市场部品牌活动太多。", "某部门品牌活动太多。"),
        ("人事課の対応。", "某部门の対応。"),
        ("生产组加班。", "某部门加班。"),
        ("售后处理组长期加班。", "售后处理组长期加班。"),
        # ambiguous: still replaced on purpose
        ("生产部分员工加班。", "某部门分员工加班。"),
        ("設計部分の作業。", "某部门分の作業。"),
        ("财务处理账很慢。", "某部门理账很慢。"),
        ("夜班长时间站立。", "夜某个职位的人时间站立。"),
    ],
)
def test_scrub_keeps_replacing_real_or_ambiguous_identifiers(text, expected):
    assert scrub(text, [text], "zh") == expected


def test_scrub_real_title_next_to_ordinary_word():
    text = "班长让我们加班长达四小时，经理已经理解情况，财务处处理很慢。"
    assert scrub(text, [text], "zh") == (
        "某个职位的人让我们加班长达四小时，某个职位的人已经理解情况，某部门处理很慢。"
    )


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

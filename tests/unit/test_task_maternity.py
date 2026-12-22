"""Pregnancy / maternity choice on the confirm step (app/task/maternity.py).

The member chooses between the generalised summary (default) and a variant
that keeps the maternity context. Code decides whether the choice is offered
and which single text is submitted; the session holds both only in memory.
"""

from __future__ import annotations

import io
import logging

import pytest
from pydantic import ValidationError

from app.logs import configure_logging
from app.task import (
    ChooseEntry,
    ConfirmDecision,
    ErrorCode,
    MemberMessage,
    PromptLoader,
    SessionNotFound,
    State,
    StaticFormInput,
    TaskLimits,
)
from app.task.maternity import accept_variant, mentions_maternity, variant_problem
from app.task.schemas import MAX_SUMMARY_CHARS, AnonymizeOutput
from tests.unit.test_task_machine import ENOUGH, Fail, FakeLLM, make, run, strings

RAW_PREG = "妊娠7か月で、妊婦健診のための半休を山田課長に断られました mat-raw-1"
GEN = "通院が必要な健康上の事情で半休を申請したが、前例がないと断られた。"
MAT = "妊娠中で健診のための通院が必要なため半休を申請したが、前例がないと断られた。"
GEN2 = "通院が必要な健康上の事情で半休が取れない。取得条件を明確にしてほしい。"
MAT2 = "妊娠中の健診のための半休が取れない。取得条件を明確にしてほしい。"
NOTE = "もう少し短く mat-note"

ZH_RAW = "我怀孕六个月了，需要定期产检，但请半天假总被拒绝 mat-raw-zh"
ZH_GEN = "因为需要定期就医的健康原因申请半天假，但总被拒绝。希望明确请假条件。"
ZH_MAT = "因为怀孕期间需要定期去做检查而申请半天假，但总被拒绝。希望明确请假条件。"

CAT = {"category": "rules"}


def both(gen: str = GEN, mat: str | None = MAT) -> dict:
    out: dict = {"summary": gen}
    if mat is not None:
        out["maternity_summary"] = mat
    return out


def preg_llm(*anon: dict | Fail) -> FakeLLM:
    return FakeLLM(clarify=[ENOUGH], categorize=[CAT], anonymize=list(anon) or [both()])


async def to_confirm(engine, text: str = RAW_PREG, lang: str | None = None):
    sid, _ = engine.start(lang)
    await engine.handle(sid, ChooseEntry("opinion"))
    reply = await engine.handle(sid, MemberMessage(text))
    return sid, reply


# ------------------------------------------------------------------ schema


def test_schema_is_backward_compatible():
    old = AnonymizeOutput.model_validate({"summary": " x "})
    assert old.summary == "x" and old.maternity_summary is None
    new = AnonymizeOutput.model_validate({"summary": "x", "maternity_summary": " y "})
    assert new.maternity_summary == "y"
    for blank in ("", "   ", None):
        out = AnonymizeOutput.model_validate({"summary": "x", "maternity_summary": blank})
        assert out.maternity_summary is None
    schema = AnonymizeOutput.model_json_schema()
    assert schema["required"] == ["summary"]
    assert "maternity_summary" in schema["properties"]


def test_schema_still_rejects_extra_fields_and_long_variant():
    with pytest.raises(ValidationError):
        AnonymizeOutput.model_validate({"summary": "x", "raw": "y"})
    with pytest.raises(ValidationError):
        AnonymizeOutput.model_validate({"summary": "x", "maternity_summary": "y" * 1201})


# ------------------------------------------------------------------ the code gate


def accept(variant: str | None, *, summary: str = GEN, member: tuple[str, ...] = (RAW_PREG,)):
    return accept_variant(
        summary=summary, variant=variant, member_texts=member, max_chars=MAX_SUMMARY_CHARS
    )


def test_gate_accepts_a_clean_variant():
    assert accept(MAT) == MAT
    assert accept(f"  {MAT}  ") == MAT
    assert accept(ZH_MAT, summary=ZH_GEN, member=(ZH_RAW,)) == ZH_MAT


@pytest.mark.parametrize(
    ("variant", "summary", "member"),
    [
        (None, GEN, (RAW_PREG,)),  # nothing proposed
        ("", GEN, (RAW_PREG,)),
        (GEN, GEN, (RAW_PREG,)),  # identical: nothing to choose
        (MAT, GEN, ("残業が多くて困っています",)),  # member never mentioned it
        (MAT, "妊娠中の通院で半休が取れない。", (RAW_PREG,)),  # summary not generalised
        ("通院のため半休を申請したが断られた。", GEN, (RAW_PREG,)),  # variant lacks the context
        ("妊娠7か月で半休を申請したが断られた。", GEN, (RAW_PREG,)),  # new number
        ("妊娠七か月で半休を申請したが断られた。", GEN, (RAW_PREG,)),  # stage in words
        ("妊娠後期で半休を申請したが断られた。", GEN, (RAW_PREG,)),  # stage
        ("出産予定日が近く半休を申請したが断られた。", GEN, (RAW_PREG,)),  # due date
        ("妊娠中で3月に半休を申請したが断られた。", GEN, (RAW_PREG,)),  # date
        ("怀孕七个月，申请半天假被拒绝。", ZH_GEN, (ZH_RAW,)),  # zh stage
        ("预产期快到了，申请半天假被拒绝。", ZH_GEN, (ZH_RAW,)),  # zh due date
        ("妊娠中で" + "あ" * 200 + GEN, GEN, (RAW_PREG,)),  # grew into another text
        # rewritten from the member's words: a department slips through
        (
            "妊娠中で、物流課の上司に半休を断られたので、条件をはっきりさせてほしい。",
            GEN,
            (RAW_PREG,),
        ),
        ("妊娠中" + "あ" * MAX_SUMMARY_CHARS, GEN, (RAW_PREG,)),  # too long
    ],
)
def test_gate_rejects(variant, summary, member):
    assert accept(variant, summary=summary, member=member) is None


@pytest.mark.parametrize(
    ("variant", "summary", "member", "code"),
    [
        (None, GEN, (RAW_PREG,), "absent"),
        (GEN, GEN, (RAW_PREG,), "same_as_summary"),
        (MAT, GEN, ("残業",), "not_in_member_text"),
        (MAT, "妊娠中の通院", (RAW_PREG,), "summary_not_generalised"),
        ("通院のため断られた。", GEN, (RAW_PREG,), "variant_without_context"),
        ("妊娠後期で断られた。", GEN, (RAW_PREG,), "stage_or_due_date"),
        ("妊娠中で3月に断られた。", GEN, (RAW_PREG,), "new_number"),
        (
            "妊娠中で、物流課の上司に断られたのではっきりさせてほしい。",
            GEN,
            (RAW_PREG,),
            "not_an_edit_of_summary",
        ),
        (MAT, GEN, (RAW_PREG,), None),
    ],
)
def test_gate_reason_codes(variant, summary, member, code):
    got = variant_problem(
        summary=summary, variant=variant, member_texts=member, max_chars=MAX_SUMMARY_CHARS
    )
    assert got == code


def test_gate_numbers_are_relative_to_the_summary():
    # A frequency that is in the generalised summary too is not maternity detail.
    gen = "月に2回の通院が必要な健康上の事情で半休を申請したが断られた。"
    mat = "妊娠中で月に2回の健診が必要なため半休を申請したが断られた。"
    assert accept(mat, summary=gen) == mat
    zgen = "一周两次需要就医，申请半天假被拒绝。"
    zmat = "怀孕期间一周两次需要检查，申请半天假被拒绝。"
    assert accept(zmat, summary=zgen, member=(ZH_RAW,)) == zmat


def test_word_list_covers_both_languages_and_skips_production():
    for text in ("つわりがひどい", "産休明け", "授乳のための時間", "产检", "孕吐", "产假", "哺乳"):
        assert mentions_maternity([text]), text
    for text in ("生産ラインの残業", "生产线加班", "早期に対応してほしい", "通院のため"):
        assert not mentions_maternity([text]), text


# ------------------------------------------------------------------ engine


def test_choice_offered_default_generalised_is_submitted():
    engine, store, hook = make(preg_llm())

    async def go():
        sid, reply = await to_confirm(engine)
        assert reply.state == State.CONFIRM
        assert (reply.summary, reply.maternity_summary, reply.keep_maternity) == (GEN, MAT, False)
        return await engine.handle(sid, ConfirmDecision("confirm"))

    reply = run(go())
    assert reply.ticket_id and reply.ended
    (sub,) = hook.submissions
    assert sub.summary == GEN and sub.category == "rules"
    assert len(store) == 0


def test_member_keeps_maternity_context():
    engine, _, hook = make(preg_llm())

    async def go():
        sid, _ = await to_confirm(engine)
        return await engine.handle(sid, ConfirmDecision("confirm", keep_maternity=True))

    assert run(go()).ticket_id
    (sub,) = hook.submissions
    assert sub.summary == MAT
    # The unchosen text is not in the submission in any field.
    assert GEN not in strings(sub)


def test_submission_carries_one_text_only():
    engine, _, hook = make(preg_llm())

    async def go():
        sid, _ = await to_confirm(engine)
        await engine.handle(sid, ConfirmDecision("confirm"))

    run(go())
    found = strings(hook.submissions[0])
    assert GEN in found and MAT not in found
    assert not any("mat-raw" in s for s in found)


def test_no_variant_without_maternity_context():
    # The LLM proposes a variant although the member never mentioned it.
    engine, _, hook = make(preg_llm(both(GEN, MAT)))

    async def go():
        sid, reply = await to_confirm(engine, "残業が多くて困っています mat-raw-2")
        assert reply.maternity_summary is None
        return await engine.handle(sid, ConfirmDecision("confirm", keep_maternity=True))

    reply = run(go())
    assert reply.error == ErrorCode.CHOICE_UNAVAILABLE and reply.state == State.CONFIRM
    assert hook.submissions == []


@pytest.mark.parametrize(
    "anon",
    [
        both(GEN, None),  # the model gave no variant
        both(GEN, "妊娠7か月で" + GEN),  # variant with a stage: rejected by code
        both("妊娠中の通院で半休が取れない。", MAT),  # summary not generalised
    ],
    ids=["absent", "invalid_variant", "summary_not_generalised"],
)
def test_invalid_variant_falls_back_to_generalised_only(anon):
    engine, _, hook = make(preg_llm(anon))

    async def go():
        sid, reply = await to_confirm(engine)
        assert reply.state == State.CONFIRM and not reply.degraded
        assert reply.maternity_summary is None
        stale = await engine.handle(sid, ConfirmDecision("confirm", keep_maternity=True))
        assert stale.error == ErrorCode.CHOICE_UNAVAILABLE
        return await engine.handle(sid, ConfirmDecision("confirm"))

    assert run(go()).ticket_id
    assert hook.submissions[0].summary == anon["summary"]


def test_revise_recomputes_both_and_resets_the_choice():
    llm = preg_llm(both(GEN, MAT), both(GEN2, MAT2))
    engine, store, hook = make(llm)

    async def go():
        sid, _ = await to_confirm(engine)
        # The member chose "keep", but saving failed: the choice is remembered.
        hook.fail_next = 1
        failed = await engine.handle(sid, ConfirmDecision("confirm", keep_maternity=True))
        assert failed.error == ErrorCode.SUBMIT_FAILED and failed.keep_maternity
        reply = await engine.handle(sid, ConfirmDecision("revise", note=NOTE))
        assert (reply.summary, reply.maternity_summary) == (GEN2, MAT2)
        assert reply.keep_maternity is False  # new texts: back to the default
        assert reply.revisions_left == 2
        # previous_summary given to the LLM is the generalised one
        _, messages = llm.calls[-1]
        assert GEN in messages[-1]["content"] and MAT not in messages[-1]["content"]
        return await engine.handle(sid, ConfirmDecision("confirm", keep_maternity=True))

    assert run(go()).ticket_id
    assert [s.summary for s in hook.submissions] == [MAT2]


def test_revision_that_drops_the_variant_removes_the_choice():
    engine, _, hook = make(preg_llm(both(GEN, MAT), both(GEN2, None)))

    async def go():
        sid, _ = await to_confirm(engine)
        reply = await engine.handle(sid, ConfirmDecision("revise", note=NOTE))
        assert reply.maternity_summary is None
        stale = await engine.handle(sid, ConfirmDecision("confirm", keep_maternity=True))
        assert stale.error == ErrorCode.CHOICE_UNAVAILABLE
        return await engine.handle(sid, ConfirmDecision("confirm"))

    run(go())
    assert [s.summary for s in hook.submissions] == [GEN2]


def test_revision_limit_unchanged():
    engine, _, _ = make(preg_llm(), limits=TaskLimits(max_revisions=3))

    async def go():
        sid, _ = await to_confirm(engine)
        for _ in range(3):
            reply = await engine.handle(sid, ConfirmDecision("revise", note=NOTE))
            assert reply.maternity_summary == MAT
        return await engine.handle(sid, ConfirmDecision("revise", note=NOTE))

    assert run(go()).error == ErrorCode.REVISION_LIMIT


def test_degrade_on_revision_clears_the_variant():
    engine, _, hook = make(preg_llm(both(), Fail()))

    async def go():
        sid, _ = await to_confirm(engine)
        reply = await engine.handle(sid, ConfirmDecision("revise", note=NOTE))
        assert reply.degraded and reply.state == State.ANONYMIZE
        reply = await engine.handle(sid, StaticFormInput("自分で書いた要約", "rules"))
        assert reply.maternity_summary is None and reply.keep_maternity is False
        return await engine.handle(sid, ConfirmDecision("confirm"))

    run(go())
    assert hook.submissions[0].summary == "自分で書いた要約"
    assert hook.submissions[0].degraded


def test_feedback_flow_never_offers_the_choice():
    engine, _, hook = make(FakeLLM(anonymize=[both()]))

    async def go():
        sid, _ = engine.start()
        await engine.handle(sid, ChooseEntry("feedback"))
        reply = await engine.handle(sid, MemberMessage(RAW_PREG))
        assert reply.maternity_summary is None
        return await engine.handle(sid, ConfirmDecision("confirm"))

    run(go())
    assert hook.submissions[0].summary == GEN


def test_chinese_session():
    engine, _, hook = make(preg_llm(both(ZH_GEN, ZH_MAT)))

    async def go():
        sid, reply = await to_confirm(engine, ZH_RAW)
        assert reply.maternity_summary == ZH_MAT
        return await engine.handle(sid, ConfirmDecision("confirm", keep_maternity=True))

    run(go())
    assert hook.submissions[0].summary == ZH_MAT


def test_both_texts_and_the_choice_are_wiped_with_the_session():
    engine, store, _ = make(preg_llm())

    async def go():
        sid, _ = await to_confirm(engine)
        st = store.attachment(sid)
        st.keep_maternity = True
        assert MAT in strings(st) and GEN in strings(st)
        await engine.handle(sid, ConfirmDecision("abandon"))
        return sid, st

    sid, st = run(go())
    assert st.wiped and st.maternity_summary is None and st.summary is None
    assert st.keep_maternity is False
    assert MAT not in strings(st) and GEN not in strings(st)
    with pytest.raises(SessionNotFound):
        engine.view(sid)


def test_variant_not_in_reprs():
    engine, store, _ = make(preg_llm())

    async def go():
        sid, reply = await to_confirm(engine)
        return reply, store.attachment(sid)

    reply, st = run(go())
    for obj in (reply, st, ConfirmDecision("confirm", keep_maternity=True)):
        assert MAT not in repr(obj) and GEN not in repr(obj)


def test_nothing_about_the_choice_is_logged():
    stream = io.StringIO()
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    configure_logging(level=logging.DEBUG, stream=stream)
    try:
        for keep in (False, True):
            engine, _, _ = make(preg_llm())

            async def go(engine=engine, keep=keep):
                sid, _ = await to_confirm(engine)
                await engine.handle(sid, ConfirmDecision("confirm", keep_maternity=keep))

            run(go())
        out = stream.getvalue()
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in saved[0]:
            root.addHandler(h)
        root.setLevel(saved[1])
    assert "event=task.submitted" in out
    lowered = out.lower()
    for needle in ("maternity", "variant", "妊", "mat-raw", GEN, MAT):
        assert needle not in lowered, needle
    # Both sessions produce the same event sequence: logs cannot tell them apart.
    lines = [line.split(" ", 2)[-1] for line in out.splitlines()]
    half = len(lines) // 2
    assert lines[:half] == lines[half:]


# ------------------------------------------------------------------ prompts


@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_prompts_describe_the_variant(lang):
    text = PromptLoader().load("anonymize", lang)
    assert '"maternity_summary"' in text
    assert '{"summary": "' in text  # the plain form is still documented

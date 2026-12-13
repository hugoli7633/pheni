"""The default token budget fits a full opinion flow (config/limits.yaml).

Runs the real task engine with the real prompt files (ja and zh) through
:class:`GuardedLLM`, counting every call with the guard's own estimate
(system prompt included): 3 clarify turns, categorize, anonymize and 3
revisions, at typical (~150 characters) and long (~300 characters)
member turns, and at the maximum: every member turn and revision note
``input.max_message_chars`` long, with a maternity variant in every
anonymize answer. The maximum must leave at least 25% of the budget
unused: the estimate is approximate and a real member may write more
than the summary sizes assumed here.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from typing import Any

import pytest
from pydantic import BaseModel

from app.config import Settings
from app.guard.breaker import CircuitBreaker
from app.guard.budget import SessionBudget, current_budget
from app.guard.limits import DEFAULT_LIMITS_PATH, BreakerLimits, load_limits
from app.guard.llm import GuardedLLM
from app.llm.client import LLMResult
from app.task import (
    ChooseEntry,
    ConfirmDecision,
    InMemorySessionStore,
    InMemorySubmitHook,
    MemberMessage,
    State,
    build_engine,
)

# Typical sizes: ~150 characters per member turn (4 turns: the description
# and 3 answers), ~40 per revision note and follow-up question, a ~250
# character summary. System prompts (~1-1.7k characters each) dominate: the
# same flow costs about 11k estimated tokens with near-empty member turns.
SENTENCE = {
    "ja": "上司から毎週金曜日の夕方に急な残業を頼まれ、断りにくい雰囲気があります。",
    "zh": "领导每周五傍晚都会临时要求加班，大家都不好意思拒绝，已经持续了好几个月。",
}
# Sentence repeats per member turn: 4 -> ~144 characters, 8 -> ~288.
NOTE = {
    "ja": "日付や部署がわからないように、もう少しぼかして短くしてください。",
    "zh": "请把日期和部门写得更模糊一些，再稍微写短一点，谢谢你的帮忙。",
}
QUESTION = {
    "ja": "それはどのくらいの頻度で起きていますか？毎週ですか、それとも時々ですか？",
    "zh": "这种情况多久发生一次？是每周都有，还是偶尔才有？请简单说明一下。",
}
SUMMARY = {
    "ja": "ある部署で、定時後の残業を断りにくい状況が続いている。" * 9,
    "zh": "某部门长期存在难以拒绝的临时加班要求，员工感到压力很大。" * 9,
}


MAX_HEADROOM = 0.25


def fill(text: str, n: int) -> str:
    return (text * (n // len(text) + 1))[:n]


class CountingLLM:
    """Answers each schema plausibly; records what it was sent."""

    def __init__(self, lang: str, maternity: bool = False) -> None:
        self.lang = lang
        self.maternity = maternity
        self.calls: list[str] = []
        self.clarify_left = 3

    async def complete_json[T: BaseModel](
        self, messages: Sequence[dict[str, str]], schema: type[T], **kw: Any
    ) -> LLMResult[T]:
        name = kw.get("schema_name") or schema.__name__
        self.calls.append(name)
        if name == "clarify":
            data: dict[str, Any] = {"missing": ["frequency"], "question": QUESTION[self.lang]}
        elif name == "categorize":
            data = {"category": "hours"}
        else:
            data = {"summary": SUMMARY[self.lang]}
            if self.maternity:
                data["maternity_summary"] = SUMMARY[self.lang]
        return LLMResult(schema.model_validate(data), None, 1, 1.0)


@pytest.mark.parametrize("repeats", [4, 8, None], ids=["typical_150", "long_300", "max_chars"])
@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_full_opinion_flow_fits_default_token_budget(lang, repeats):
    limits = load_limits(DEFAULT_LIMITS_PATH, env={})
    if repeats is None:
        n = limits.input.max_message_chars
        turn, note = fill(SENTENCE[lang], n), fill(NOTE[lang], n)
    else:
        turn, note = SENTENCE[lang] * repeats, NOTE[lang]
    inner = CountingLLM(lang, maternity=repeats is None)
    llm = GuardedLLM(inner, CircuitBreaker(BreakerLimits()))
    engine = build_engine(
        Settings(lang=lang),
        InMemorySessionStore(),
        llm=llm,
        submit_hook=InMemorySubmitHook(),
    )
    budget = SessionBudget(limits.session_budget, started_at=time.monotonic())

    async def flow() -> None:
        token = current_budget.set(budget)
        try:
            sid, _ = engine.start(lang)
            await engine.handle(sid, ChooseEntry("opinion"))
            reply = await engine.handle(sid, MemberMessage(turn))
            for _ in range(3):  # answers to the 3 follow-up questions
                assert reply.state == State.CLARIFY
                reply = await engine.handle(sid, MemberMessage(turn))
            assert reply.state == State.CONFIRM
            for _ in range(3):
                reply = await engine.handle(sid, ConfirmDecision("revise", note))
                assert reply.state == State.CONFIRM and not reply.degraded
            reply = await engine.handle(sid, ConfirmDecision("confirm"))
            assert reply.ended
        finally:
            current_budget.reset(token)

    asyncio.run(flow())
    assert inner.calls == [
        "clarify",
        "clarify",
        "clarify",
        "categorize",
        "anonymize",
        "anonymize",
        "anonymize",
        "anonymize",
    ]
    # No usage reported: every call was charged with the char-based
    # estimate of its full messages (system prompt included) and output.
    limit = limits.session_budget.max_tokens
    if repeats is None:
        limit = int(limit * (1 - MAX_HEADROOM))
    assert budget.tokens < limit, f"{lang}: full flow used {budget.tokens} estimated tokens"
    assert limits.session_budget.max_tokens == 56000

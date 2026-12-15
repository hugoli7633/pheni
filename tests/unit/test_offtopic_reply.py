"""Off-topic replies and no verbatim repeats (ja + zh).

* Rule path (guard): a fixed localized reply per strike that says the
  topic is not answered here, what フェニ酱 is for, and points back to where
  the member is; the strike before the last warns that the next one ends
  the session.
* LLM path: ``ClarifyOutput.off_topic`` -> a fixed localized notice above
  the next question; never a strike.
* A follow-up question equal to an earlier one gets a short lead-in.
"""

from __future__ import annotations

import asyncio
import html
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from pydantic import ValidationError

from app.config import LLMSettings, Settings
from app.llm import LLMClient, build_messages
from app.task import (
    ChooseEntry,
    InMemorySessionStore,
    InMemorySubmitHook,
    MemberMessage,
    State,
    build_engine,
)
from app.task.repeat import LEAD_INS, avoid_verbatim_repeat, is_repeat, normalize
from app.task.schemas import ClarifyOutput
from tests.unit.test_guard_web import make, view_of  # noqa: F401 - fixture
from tests.unit.test_llm_client import BASE, FakeServer, ok
from tests.unit.test_task_machine import FakeLLM as ScriptedLLM
from tests.unit.test_web_flow import RAW, FakeLLM

LOCALES = Path(__file__).resolve().parents[2] / "app" / "web" / "locales"
LANGS = ("ja", "zh")
OFF_RULE = {"ja": "Pythonでソートのコードを書いてください", "zh": "帮我写一个Python脚本"}
QUESTION = {
    "ja": "この状況について、会社にどのように改善してほしいと考えていますか？",
    "zh": "对于这种情况，你有什么具体的希望或诉求吗？",
}


def locale(lang: str) -> dict[str, Any]:
    return yaml.safe_load((LOCALES / f"{lang}.yaml").read_text(encoding="utf-8"))


def expected(lang: str, code: str, back: str | None) -> str:
    t = locale(lang)
    text = t["errors"][code]
    return text.replace("{back}", t["off_topic"][back] if back else "").strip()


def page_has(text: str, needle: str) -> bool:
    return needle in html.unescape(text)


# ---------------------------------------------------------------- locale constants


@pytest.mark.parametrize("lang", LANGS)
def test_rule_path_texts_say_not_answered_and_warn_before_end(lang):
    t = locale(lang)
    first, last = t["errors"]["GUARD_OFF_TOPIC"], t["errors"]["GUARD_OFF_TOPIC_LAST"]
    assert "{back}" in first and "{back}" in last
    not_answered = {"ja": "お答えしていません", "zh": "不作回答"}[lang]
    assert not_answered in first and not_answered in last
    warn = {"ja": "もう一度あると、会話はそこで終了", "zh": "再收到一次"}[lang]
    erased = {"ja": "消去", "zh": "清除"}[lang]
    assert warn not in first
    assert warn in last and erased in last
    for key in ("back_question", "back_opinion", "back_feedback", "llm_notice"):
        assert t["off_topic"][key].strip()
    assert not_answered in t["off_topic"]["llm_notice"]


def test_locales_have_the_same_off_topic_keys():
    ja, zh = locale("ja"), locale("zh")
    assert set(ja["off_topic"]) == set(zh["off_topic"])
    for code in ("GUARD_OFF_TOPIC", "GUARD_OFF_TOPIC_LAST", "GUARD_OFF_TOPIC_END"):
        assert code in ja["errors"] and code in zh["errors"]


# ---------------------------------------------------------------- rule path (web)


def clarify_llm(off_topic: bool = False, n: int = 1) -> FakeLLM:
    """Asks a different question each turn (n of them), then is satisfied."""
    asks = [
        {"missing": ["frequency"], "question": f"質問{i}はどうですか？", "off_topic": off_topic}
        for i in range(n)
    ]
    return FakeLLM(
        clarify=[*asks, {"missing": [], "question": ""}],
        categorize=[{"category": "hours"}],
        anonymize=[{"summary": "ある部署で残業が多い。"}],
    )


@pytest.mark.parametrize("lang", LANGS)
def test_rule_path_reply_per_strike_points_back_to_open_question(make, lang):  # noqa: F811
    b, guard, _ = make(clarify_llm(n=3))
    b.get("/")
    b.post("/start", {"entry": "opinion", "lang": lang})
    r = b.post("/message", {"text": RAW})
    assert view_of(r.text) == "answer_question"

    r = b.post("/message", {"text": OFF_RULE[lang]})
    assert view_of(r.text) == "answer_question"
    assert page_has(r.text, expected(lang, "GUARD_OFF_TOPIC", "back_question"))
    assert "{back}" not in r.text
    assert "質問0はどうですか？" in r.text  # the open question is still shown

    r = b.post("/message", {"text": OFF_RULE[lang]})
    assert view_of(r.text) == "answer_question"
    assert page_has(r.text, expected(lang, "GUARD_OFF_TOPIC_LAST", "back_question"))

    r = b.post("/message", {"text": OFF_RULE[lang]})
    assert view_of(r.text) == "ended"
    assert page_has(r.text, expected(lang, "GUARD_OFF_TOPIC_END", None))
    assert guard._sessions == {}


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("entry,back", [("opinion", "back_opinion"), ("feedback", "back_feedback")])
def test_rule_path_before_any_question_points_to_the_description(make, lang, entry, back):  # noqa: F811
    b, _, _ = make(clarify_llm())
    b.get("/")
    b.post("/start", {"entry": entry, "lang": lang})
    r = b.post("/message", {"text": OFF_RULE[lang]})
    assert view_of(r.text) == "describe"
    assert page_has(r.text, expected(lang, "GUARD_OFF_TOPIC", back))


# ---------------------------------------------------------------- schema / parser


def test_clarify_schema_off_topic_flag():
    assert ClarifyOutput.model_validate({"missing": [], "question": ""}).off_topic is False
    out = ClarifyOutput.model_validate(
        {"missing": ["what"], "question": "職場で困っていることは？", "off_topic": True}
    )
    assert out.off_topic is True
    assert "off_topic" in ClarifyOutput.model_json_schema()["properties"]
    with pytest.raises(ValidationError):
        ClarifyOutput.model_validate(
            {"missing": [], "question": "", "off_topic": False, "reply": "晴れです"}
        )


def run_client(server: FakeServer, mode: str = "json_schema"):  # type: ignore[no-untyped-def]
    settings = LLMSettings(base_url=BASE, model="m", max_retries=2, response_format=mode)

    async def no_sleep(_: float) -> None:
        return None

    async def go():  # type: ignore[no-untyped-def]
        async with LLMClient(settings, transport=httpx.MockTransport(server), sleep=no_sleep) as c:
            return await c.complete_json(
                build_messages("clarify", "今日の天気は？"), ClarifyOutput, schema_name="clarify"
            )

    return asyncio.run(go())


def test_parser_reads_off_topic_and_schema_is_sent():
    server = FakeServer(
        ok('{"missing": ["what"], "question": "職場で困っていることは？", "off_topic": true}')
    )
    result = run_client(server)
    assert result.ok and result.value.off_topic is True
    sent = server.bodies[0]["response_format"]["json_schema"]["schema"]
    assert sent["properties"]["off_topic"]["type"] == "boolean"


def test_parser_invalid_json_then_valid_retries():
    server = FakeServer(
        ok("晴れです"),
        ok('{"missing": ["what"], "question": "Q", "off_topic": true}'),
    )
    result = run_client(server)
    assert result.ok and result.attempts == 2 and result.value.off_topic is True


def test_parser_output_without_flag_still_valid():
    result = run_client(FakeServer(ok('{"missing": ["what"], "question": "Q"}')))
    assert result.ok and result.value.off_topic is False


# ---------------------------------------------------------------- LLM path (engine + web)


def engine_for(lang: str, llm: Any):  # type: ignore[no-untyped-def]
    return build_engine(
        Settings(lang=lang), InMemorySessionStore(), llm=llm, submit_hook=InMemorySubmitHook()
    )


@pytest.mark.parametrize("lang", LANGS)
def test_engine_carries_off_topic_flag_for_one_turn(lang):
    llm = ScriptedLLM(
        clarify=[
            {"missing": ["what"], "question": "Q1", "off_topic": True},
            {"missing": ["impact"], "question": "Q2"},
            {"missing": [], "question": ""},
        ],
        categorize=[{"category": "hours"}],
        anonymize=[{"summary": "S"}],
    )
    engine = engine_for(lang, llm)

    async def flow() -> list[Any]:
        sid, _ = engine.start(lang)
        await engine.handle(sid, ChooseEntry("opinion"))
        r1 = await engine.handle(sid, MemberMessage("今日の天気は？"))
        v1 = engine.view(sid)
        r2 = await engine.handle(sid, MemberMessage(RAW))
        r3 = await engine.handle(sid, MemberMessage(RAW))
        return [r1, v1, r2, r3]

    r1, v1, r2, r3 = asyncio.run(flow())
    assert r1.state == State.CLARIFY and r1.off_topic and r1.question == "Q1"
    assert v1.off_topic  # a reload still shows the notice
    assert r2.state == State.CLARIFY and not r2.off_topic
    assert r3.state == State.CONFIRM and not r3.off_topic


@pytest.mark.parametrize("lang", LANGS)
def test_llm_off_topic_shows_notice_and_never_strikes(make, lang):  # noqa: F811
    b, guard, _ = make(clarify_llm(off_topic=True, n=3))
    b.get("/")
    b.post("/start", {"entry": "opinion", "lang": lang})
    notice = locale(lang)["off_topic"]["llm_notice"]
    for i in range(3):
        r = b.post("/message", {"text": f"{RAW} {i}"})
        assert view_of(r.text) == "answer_question"
        assert page_has(r.text, notice)
        assert r.text.index('class="notice"') < r.text.index(f"質問{i}はどうですか？")
    assert [s.off_topic_strikes for s in guard._sessions.values()] == [0]
    r = b.post("/message", {"text": RAW})
    assert view_of(r.text) == "confirm_summary"
    assert not page_has(r.text, notice)


def test_on_topic_clarify_shows_no_notice(make):  # noqa: F811
    b, _, _ = make(clarify_llm(n=1))
    b.get("/")
    b.post("/start", {"entry": "opinion", "lang": "ja"})
    r = b.post("/message", {"text": RAW})
    assert view_of(r.text) == "answer_question"
    assert not page_has(r.text, locale("ja")["off_topic"]["llm_notice"])


# ---------------------------------------------------------------- verbatim repeats


@pytest.mark.parametrize("lang", LANGS)
def test_repeat_guard_prefixes_lead_in(lang):
    q = QUESTION[lang]
    assert avoid_verbatim_repeat(q, [], lang) == q
    assert avoid_verbatim_repeat(q, ["別の質問ですか？"], lang) == q
    again = avoid_verbatim_repeat(q, [q], lang)
    assert again == LEAD_INS[lang] + q
    # Already prefixed earlier: still one lead-in, not two.
    assert avoid_verbatim_repeat(q, [again], lang) == again


def test_repeat_normalisation_ignores_spacing_punctuation_and_width():
    assert normalize("この状況について、会社に？") == normalize("この状況について 会社に?")
    assert is_repeat("对于这种情况，你有什么诉求吗？", ["对于这种情况,你有什么诉求吗?"])
    assert is_repeat("ＡＢＣですか？", ["abcですか"])
    assert not is_repeat("どのくらいの頻度ですか？", ["どんな影響がありますか？"])
    assert not is_repeat("？", ["?"])  # nothing left after normalising


@pytest.mark.parametrize("lang", LANGS)
def test_engine_never_repeats_previous_question_verbatim(lang):
    q = QUESTION[lang]
    llm = ScriptedLLM(
        clarify=[{"missing": ["expectation"], "question": q}],
        categorize=[{"category": "hours"}],
        anonymize=[{"summary": "S"}],
    )
    engine = engine_for(lang, llm)

    async def flow() -> list[str | None]:
        sid, _ = engine.start(lang)
        await engine.handle(sid, ChooseEntry("opinion"))
        shown = []
        for _ in range(3):
            shown.append((await engine.handle(sid, MemberMessage(RAW))).question)
        return shown

    shown = asyncio.run(flow())
    assert shown == [q, LEAD_INS[lang] + q, LEAD_INS[lang] + q]


def test_lead_ins_cover_supported_languages():
    from app.config import SUPPORTED_LANGS

    assert set(SUPPORTED_LANGS) <= set(LEAD_INS)

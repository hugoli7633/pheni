"""Confirm screen with the pregnancy / maternity choice (web layer).

Plain form posts (no JavaScript) and HTMX partials, real age storage.
"""

# Fixtures are imported from test_web_flow and used as test arguments.
# ruff: noqa: F811

from __future__ import annotations

import re

import pytest

from tests.unit.test_web_flow import (  # noqa: F401 - fixtures
    FakeLLM,
    assert_clean_logs,
    browser_factory,
    decrypt,
    identity,
    logs,
    outbox_files,
    start,
)

RAW = "妊娠7か月で、妊婦健診のための半休を山田課長に断られました rawmark-preg"
GEN = "通院が必要な健康上の事情で半休を申請したが断られた。条件を明確にしてほしい。"
MAT = "妊娠中で健診のための通院が必要なため半休を申請したが断られた。条件を明確にしてほしい。"
GEN2 = "通院が必要な健康上の事情で半休が取れない。取得条件を明確にしてほしい。"
MAT2 = "妊娠中で健診のための通院が必要で半休が取れない。取得条件を明確にしてほしい。"
ZH_RAW = "我怀孕六个月了，需要定期产检，但请半天假总被拒绝 rawmark-zh"
ZH_GEN = "因为需要定期就医的健康原因申请半天假，但总被拒绝。"
ZH_MAT = "因为怀孕期间需要定期就医的健康原因申请半天假，但总被拒绝。"

RADIO_RE = re.compile(r'<input type="radio" name="variant" value="(general|maternity)"( checked)?>')


def preg_llm(*anon: dict) -> FakeLLM:
    return FakeLLM(
        clarify=[{"missing": [], "question": ""}],
        categorize=[{"category": "rules"}],
        anonymize=list(anon) or [{"summary": GEN, "maternity_summary": MAT}],
    )


def to_confirm(b, text: str = RAW, lang: str = "ja"):  # type: ignore[no-untyped-def]
    b.get("/")
    b.post("/start", {"entry": "opinion", "lang": lang})
    r = b.post("/message", {"text": text})
    assert 'data-view="confirm_summary"' in r.text
    return r


def radios(html: str) -> dict[str, bool]:
    return {v: bool(c) for v, c in RADIO_RE.findall(html)}


def test_choice_is_shown_with_generalised_default(browser_factory, identity):
    b = browser_factory(preg_llm())
    r = to_confirm(b)
    assert radios(r.text) == {"general": True, "maternity": False}
    assert GEN in r.text and MAT in r.text
    assert "一般的な表現にする" in r.text and "妊娠・出産のことを残す" in r.text
    assert "母性保護" in r.text  # the trade-off line
    assert "送信されるのは、選んだほうの文章だけです" in r.text
    # Both radios belong to the confirm form, so a plain post carries the choice.
    form = r.text.split('value="confirm"')[0].rsplit("<form", 1)[1]
    assert 'name="variant" value="general"' in form and 'name="variant" value="maternity"' in form
    assert 'name="csrf"' in form
    assert "<script" not in r.text.split("<main", 1)[1].split("</main>")[0]
    assert "style=" not in r.text and "onclick" not in r.text.lower()
    assert "script-src 'self'" in r.headers["content-security-policy"]


def test_plain_post_default_saves_generalised(browser_factory, identity, tmp_path, logs):
    b = browser_factory(preg_llm())
    to_confirm(b)
    r = b.post("/confirm", {"action": "confirm", "variant": "general"})
    assert 'data-view="ticket_issued"' in r.text
    (f,) = outbox_files(tmp_path)
    payload = decrypt(f, identity)
    assert payload["summary"] == GEN
    assert MAT.encode() not in f.read_bytes()
    assert_clean_logs(logs.getvalue(), GEN, MAT, "妊")


def test_plain_post_without_variant_field_saves_generalised(browser_factory, identity, tmp_path):
    b = browser_factory(preg_llm())
    to_confirm(b)
    b.post("/confirm", {"action": "confirm"})
    assert decrypt(outbox_files(tmp_path)[0], identity)["summary"] == GEN


def test_plain_post_keep_saves_only_the_variant(browser_factory, identity, tmp_path, logs):
    b = browser_factory(preg_llm())
    to_confirm(b)
    r = b.post("/confirm", {"action": "confirm", "variant": "maternity"})
    assert 'data-view="ticket_issued"' in r.text
    files = outbox_files(tmp_path)
    assert len(files) == 1
    payload = decrypt(files[0], identity)
    assert payload["summary"] == MAT
    assert GEN not in str(payload)
    assert len(b.c.app.state.sessions) == 0
    assert_clean_logs(logs.getvalue(), GEN, MAT, "妊", "maternity")


def test_htmx_partial_keeps_the_choice(browser_factory, identity, tmp_path):
    b = browser_factory(preg_llm())
    b.get("/")
    b.post("/start", {"entry": "opinion"})
    r = b.post("/message", {"text": RAW}, headers={"HX-Request": "true"})
    assert r.text.lstrip().startswith("<main")
    assert radios(r.text) == {"general": True, "maternity": False}
    r = b.post(
        "/confirm", {"action": "confirm", "variant": "maternity"}, headers={"HX-Request": "true"}
    )
    assert 'data-view="ticket_issued"' in r.text
    assert decrypt(outbox_files(tmp_path)[0], identity)["summary"] == MAT


def test_bogus_variant_is_rejected(browser_factory, identity, tmp_path):
    b = browser_factory(preg_llm())
    to_confirm(b)
    r = b.post("/confirm", {"action": "confirm", "variant": "both"})
    assert r.status_code == 400 and 'data-view="confirm_summary"' in r.text
    assert outbox_files(tmp_path) == []


def test_choice_needs_csrf(browser_factory, identity, tmp_path):
    b = browser_factory(preg_llm())
    to_confirm(b)
    r = b.post("/confirm", {"action": "confirm", "variant": "maternity", "csrf": "forged"})
    assert r.status_code == 403
    assert outbox_files(tmp_path) == []


def test_no_choice_without_variant(browser_factory, identity, tmp_path):
    b = browser_factory(preg_llm({"summary": GEN}))
    r = to_confirm(b)
    assert radios(r.text) == {}
    assert "母性保護" not in r.text and GEN in r.text
    # A stale / forged "keep" cannot save something the member was not shown.
    r = b.post("/confirm", {"action": "confirm", "variant": "maternity"})
    assert 'data-view="confirm_summary"' in r.text
    assert "表示されていた内容が古くなっていました" in r.text
    assert outbox_files(tmp_path) == []
    b.post("/confirm", {"action": "confirm"})
    assert decrypt(outbox_files(tmp_path)[0], identity)["summary"] == GEN


def test_revise_recomputes_both(browser_factory, identity, tmp_path):
    b = browser_factory(
        preg_llm(
            {"summary": GEN, "maternity_summary": MAT},
            {"summary": GEN2, "maternity_summary": MAT2},
        )
    )
    to_confirm(b)
    r = b.post("/confirm", {"action": "revise", "note": "短くして"})
    assert GEN2 in r.text and MAT2 in r.text and MAT not in r.text
    assert radios(r.text) == {"general": True, "maternity": False}
    assert "あと 2 回修正できます" in r.text
    b.post("/confirm", {"action": "confirm", "variant": "maternity"})
    assert decrypt(outbox_files(tmp_path)[0], identity)["summary"] == MAT2


@pytest.mark.parametrize("keep", [False, True])
def test_chinese_confirm_screen(browser_factory, identity, tmp_path, keep):
    b = browser_factory(preg_llm({"summary": ZH_GEN, "maternity_summary": ZH_MAT}))
    r = to_confirm(b, ZH_RAW, lang="zh")
    assert "改成一般说法" in r.text and "保留怀孕、生育的内容" in r.text
    assert "母性保护" in r.text and "只会提交你选中的那一份" in r.text
    b.post("/confirm", {"action": "confirm", "variant": "maternity" if keep else "general"})
    payload = decrypt(outbox_files(tmp_path)[0], identity)
    assert payload["summary"] == (ZH_MAT if keep else ZH_GEN)
    assert payload["lang"] == "zh"

"""Prompt loader, category loader, LLM output schemas, PHENI_LANG."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import SUPPORTED_LANGS, load_settings
from app.task.categories import CategoryConfigError, load_categories
from app.task.prompts import PROMPT_NAMES, PromptLoader, PromptNotFound
from app.task.schemas import AnonymizeOutput, ClarifyOutput, categorize_schema


def test_default_prompts_exist_and_strip_reader_comment():
    loader = PromptLoader()
    loader.preload()
    for name in PROMPT_NAMES:
        text = loader.load(name)
        assert text and not text.startswith("<!--")
        assert "JSON" in text
    assert "{{categories}}" in loader.load("categorize")


def test_repo_has_every_prompt_in_every_language():
    loader = PromptLoader()
    loader.preload(SUPPORTED_LANGS)
    for name in PROMPT_NAMES:
        ja, zh = loader.load(name, "ja"), loader.load(name, "zh")
        assert loader.path_for(name, "zh").parent.name == "zh"
        for text in (ja, zh):
            assert text and not text.startswith("<!--") and "JSON" in text
        assert ja != zh
    assert "{{categories}}" in loader.load("categorize", "zh")
    # The summary is written in the member's language.
    assert "日本語" in loader.load("anonymize", "ja")
    assert "简体中文" in loader.load("anonymize", "zh")


def test_anonymize_prompts_cover_personal_circumstances_in_both_languages():
    # Presence of the rule only; prompt quality is evaluated separately.
    loader = PromptLoader()
    ja, zh = loader.load("anonymize", "ja"), loader.load("anonymize", "zh")
    for needle in ("家庭の事情で", "月に数回", "健康状態", "役職名", "曜日"):
        assert needle in ja
    for needle in ("因为家庭原因", "一个月几次", "健康状况", "职务", "星期"):
        assert needle in zh


def test_per_language_lookup_without_cross_language_fallback(tmp_path):
    (tmp_path / "zh").mkdir()
    for name in PROMPT_NAMES:
        (tmp_path / f"{name}.md").write_text(f"<!-- note -->\nja {name}", encoding="utf-8")
    (tmp_path / "zh" / "clarify.md").write_text("zh clarify", encoding="utf-8")
    loader = PromptLoader(tmp_path)
    assert loader.load("clarify") == "ja clarify"  # default language
    assert loader.load("clarify", "ja") == "ja clarify"
    assert loader.load("clarify", "zh") == "zh clarify"
    with pytest.raises(PromptNotFound):
        loader.load("anonymize", "zh")  # never a Japanese prompt for a zh session
    with pytest.raises(PromptNotFound):
        loader.preload(["ja", "zh"])
    assert PromptLoader(tmp_path, lang="zh").load("clarify") == "zh clarify"
    # prompts/ja/<s>.md wins over prompts/<s>.md for Japanese.
    (tmp_path / "ja").mkdir()
    (tmp_path / "ja" / "clarify.md").write_text("ja dir clarify", encoding="utf-8")
    assert PromptLoader(tmp_path).load("clarify") == "ja dir clarify"


def test_prompts_are_read_once_per_language(tmp_path):
    (tmp_path / "zh").mkdir()
    for name in PROMPT_NAMES:
        (tmp_path / f"{name}.md").write_text(f"ja {name}", encoding="utf-8")
        (tmp_path / "zh" / f"{name}.md").write_text(f"zh {name}", encoding="utf-8")
    loader = PromptLoader(tmp_path)
    loader.preload(["ja", "zh"])
    for name in PROMPT_NAMES:
        (tmp_path / f"{name}.md").write_text("changed", encoding="utf-8")
        (tmp_path / "zh" / f"{name}.md").unlink()
    for name in PROMPT_NAMES:  # served from the cache, per language
        assert loader.load(name, "ja") == f"ja {name}"
        assert loader.load(name, "zh") == f"zh {name}"


@pytest.mark.parametrize("lang", ["../etc", "ja/../..", "JA", "j"])
def test_load_lang_must_be_a_tag(lang):
    with pytest.raises(ValueError):
        PromptLoader().load("clarify", lang)


@pytest.mark.parametrize("lang", ["../etc", "ja/../..", "", "JA", "j"])
def test_lang_must_be_a_tag(lang):
    with pytest.raises(ValueError):
        PromptLoader(lang=lang)


def test_unknown_or_missing_prompt(tmp_path):
    with pytest.raises(PromptNotFound):
        PromptLoader().load("../README")
    with pytest.raises(PromptNotFound):
        PromptLoader(tmp_path).load("clarify")


def test_settings_lang():
    assert load_settings({}).lang == "ja"
    assert load_settings({"PHENI_LANG": "zh"}).lang == "zh"
    for bad in ("../x", "en", "zh-TW"):
        with pytest.raises(ValueError):
            load_settings({"PHENI_LANG": bad})


def test_categories_from_config():
    ja = load_categories()
    assert ja.ids == ("hours", "pay", "environment", "rules", "people", "other")
    assert ja.label("people") == "人間関係"
    zh = load_categories(lang="zh")
    assert zh.ids == ja.ids
    assert zh.label("people") == "人际关系"
    assert load_categories(lang="en").label("people") == "人际"  # default label


@pytest.mark.parametrize(
    "body",
    [
        "categories: []",
        "nope: 1",
        "categories:\n  - id: hours\n    label: x",  # no 'other'
        "categories:\n  - id: other\n    label: x\n  - id: other\n    label: y",
        "categories:\n  - id: Bad Id\n    label: x",
        "categories:\n  - id: other",
        ": : :",
    ],
)
def test_bad_category_config(tmp_path, body):
    p = tmp_path / "c.yaml"
    p.write_text(body, encoding="utf-8")
    with pytest.raises(CategoryConfigError):
        load_categories(p)


def test_clarify_schema():
    assert ClarifyOutput.model_validate({"missing": [], "question": ""}).question == ""
    for bad in (
        {"missing": ["impact"], "question": "  "},
        {"missing": ["name"], "question": "q"},
        {"missing": [], "question": "", "next_state": "SUBMIT"},
        {"missing": [], "question": "x" * 301},
    ):
        with pytest.raises(ValidationError):
            ClarifyOutput.model_validate(bad)


def test_categorize_schema_is_enum_of_config_ids():
    schema = categorize_schema(load_categories().ids)
    assert schema.model_validate({"category": "pay"}).category == "pay"
    with pytest.raises(ValidationError):
        schema.model_validate({"category": "salary"})
    assert schema.model_json_schema()["properties"]["category"]["enum"][-1] == "other"


def test_anonymize_schema():
    assert AnonymizeOutput.model_validate({"summary": " s "}).summary == "s"
    for bad in ({"summary": "   "}, {"summary": "x" * 1201}, {}):
        with pytest.raises(ValidationError):
            AnonymizeOutput.model_validate(bad)

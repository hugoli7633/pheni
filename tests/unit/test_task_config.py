"""Prompt loader, category loader, LLM output schemas, PHENI_LANG."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import load_settings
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


def test_lang_override_and_fallback(tmp_path):
    (tmp_path / "zh").mkdir()
    for name in PROMPT_NAMES:
        (tmp_path / f"{name}.md").write_text(f"<!-- note -->\nja {name}", encoding="utf-8")
    (tmp_path / "zh" / "clarify.md").write_text("zh clarify", encoding="utf-8")
    zh = PromptLoader(tmp_path, lang="zh")
    assert zh.load("clarify") == "zh clarify"
    assert zh.load("anonymize") == "ja anonymize"  # falls back
    assert PromptLoader(tmp_path, lang="ja").load("clarify") == "ja clarify"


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
    with pytest.raises(ValueError):
        load_settings({"PHENI_LANG": "../x"})


def test_categories_from_config():
    ja = load_categories()
    assert ja.ids == ("hours", "pay", "environment", "rules", "people", "other")
    assert ja.label("people") == "人間関係"
    zh = load_categories(lang="zh")
    assert zh.label("people") == "人际"  # default label when no translation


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

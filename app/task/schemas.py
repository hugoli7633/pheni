"""Output schemas of the LLM sub-tasks. The LLM fills these and nothing else;
it never chooses a state. Anything that does not validate counts as an LLM
failure (retried by the client, then degraded)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, create_model, field_validator, model_validator

Element = Literal["what", "impact", "frequency", "expectation"]

MAX_QUESTION_CHARS = 300
MAX_SUMMARY_CHARS = 1200


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ClarifyOutput(_Strict):
    """Which of the four elements are still missing, and one follow-up question."""

    missing: list[Element] = Field(max_length=4)
    question: str = Field(max_length=MAX_QUESTION_CHARS)

    @field_validator("question")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @model_validator(mode="after")
    def _question_when_missing(self) -> ClarifyOutput:
        if self.missing and not self.question:
            raise ValueError("a question is required when elements are missing")
        return self


class AnonymizeOutput(_Strict):
    summary: str = Field(min_length=1, max_length=MAX_SUMMARY_CHARS)

    @field_validator("summary")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("empty summary")
        return v


class CategorizeOutput(_Strict):
    """Base for the per-config model built by :func:`categorize_schema`."""

    category: str


def categorize_schema(ids: tuple[str, ...]) -> type[CategorizeOutput]:
    """A model whose ``category`` is an enum of the configured ids."""
    allowed = Literal[ids]  # type: ignore[valid-type]
    return create_model(  # type: ignore[call-overload,no-any-return]
        "CategorizeOutput",
        __base__=CategorizeOutput,
        category=(allowed, ...),
    )

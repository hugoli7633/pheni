"""One handler per LLM-using state.

Each handler builds messages from a code-owned system prompt plus the member
text wrapped as a JSON data envelope (:func:`app.llm.build_messages`), asks
the LLM for one schema, and returns the client's :class:`LLMResult`. Handlers
never decide transitions; :mod:`app.task.machine` does.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol

from pydantic import BaseModel

from app.llm.client import LLMResult
from app.llm.messages import build_messages
from app.task.categories import Categories
from app.task.prompts import PromptLoader
from app.task.schemas import (
    AnonymizeOutput,
    CategorizeOutput,
    ClarifyOutput,
    categorize_schema,
)

TURN_SEPARATOR = "\n---\n"


class JsonLLM(Protocol):
    """What the handlers need from :class:`app.llm.LLMClient`."""

    async def complete_json[T: BaseModel](
        self,
        messages: Sequence[dict[str, str]],
        schema: type[T],
        *,
        schema_name: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResult[T]: ...


class Handlers:
    """Handlers for one conversation language.

    ``categories`` must carry that language's labels; prompts are taken from
    ``prompts`` in ``lang`` (default: the loader's default language).
    """

    def __init__(
        self,
        llm: JsonLLM,
        prompts: PromptLoader,
        categories: Categories,
        lang: str | None = None,
    ) -> None:
        self._llm = llm
        self.lang = lang or prompts.lang
        self._clarify_prompt = prompts.load("clarify", self.lang)
        self._anonymize_prompt = prompts.load("anonymize", self.lang)
        self._categorize_schema = categorize_schema(categories.ids)
        table = "\n".join(f"- {c.id}: {c.label}" for c in categories.items)
        self._categorize_prompt = prompts.load("categorize", self.lang).replace(
            "{{categories}}", table
        )

    async def _ask[T: BaseModel](
        self, system: str, member_text: str, context: dict[str, Any], schema: type[T], name: str
    ) -> LLMResult[T]:
        messages = build_messages(system, member_text, context)
        return await self._llm.complete_json(messages, schema, schema_name=name)

    async def clarify(
        self, member_turns: Sequence[str], questions_asked: Sequence[str], remaining: int
    ) -> LLMResult[ClarifyOutput]:
        context = {"questions_already_asked": list(questions_asked), "follow_ups_left": remaining}
        return await self._ask(
            self._clarify_prompt,
            TURN_SEPARATOR.join(member_turns),
            context,
            ClarifyOutput,
            "clarify",
        )

    async def categorize(self, member_turns: Sequence[str]) -> LLMResult[CategorizeOutput]:
        return await self._ask(
            self._categorize_prompt,
            TURN_SEPARATOR.join(member_turns),
            {},
            self._categorize_schema,
            "categorize",
        )

    async def anonymize(
        self,
        member_turns: Sequence[str],
        *,
        kind: str,
        previous_summary: str | None = None,
        revision_request: str | None = None,
    ) -> LLMResult[AnonymizeOutput]:
        context: dict[str, Any] = {"kind": kind}
        if previous_summary is not None:
            context["previous_summary"] = previous_summary
        if revision_request is not None:
            context["revision_request"] = revision_request
        return await self._ask(
            self._anonymize_prompt,
            TURN_SEPARATOR.join(member_turns),
            context,
            AnonymizeOutput,
            "anonymize",
        )

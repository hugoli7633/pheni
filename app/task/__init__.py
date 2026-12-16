"""Task harness: conversation state machine (P1) and in-memory session store.

Public interface for the web layer::

    engine = build_engine(settings, store, llm=client, submit_hook=hook, status_lookup=index)
    sid, reply = engine.start()
    reply = await engine.handle(sid, ChooseEntry("opinion"))
    reply = await engine.handle(sid, MemberMessage(text))
    ...
    # SessionNotFound: unknown / ended / expired session -> start over.
"""

from __future__ import annotations

from app.config import SUPPORTED_LANGS, Settings
from app.task.categories import Categories, Category, load_categories
from app.task.handlers import JsonLLM
from app.task.machine import (
    Abandon,
    ChooseEntry,
    ConfirmDecision,
    ErrorCode,
    Event,
    Flow,
    MemberMessage,
    Reply,
    State,
    StaticFormInput,
    TaskEngine,
    TaskLimits,
    TicketQuery,
    View,
)
from app.task.prompts import PromptLoader
from app.task.session_store import InMemorySessionStore, SessionNotFound
from app.task.submit import (
    FeedbackSink,
    InMemorySubmitHook,
    Submission,
    SubmissionKind,
    SubmitHook,
    TicketStatusLookup,
)


def build_engine(
    settings: Settings,
    store: InMemorySessionStore,
    *,
    llm: JsonLLM | None,
    submit_hook: SubmitHook,
    status_lookup: TicketStatusLookup | None = None,
    limits: TaskLimits | None = None,
    feedback_sink: FeedbackSink | None = None,
) -> TaskEngine:
    """Engine for every supported language; ``settings.lang`` is the default."""
    return TaskEngine(
        store,
        llm=llm,
        prompts=PromptLoader(lang=settings.lang),
        categories={lang: load_categories(lang=lang) for lang in SUPPORTED_LANGS},
        submit_hook=submit_hook,
        status_lookup=status_lookup,
        limits=limits,
        feedback_sink=feedback_sink,
    )


__all__ = [
    "Abandon",
    "Categories",
    "Category",
    "ChooseEntry",
    "ConfirmDecision",
    "ErrorCode",
    "Event",
    "FeedbackSink",
    "Flow",
    "InMemorySessionStore",
    "InMemorySubmitHook",
    "JsonLLM",
    "MemberMessage",
    "PromptLoader",
    "Reply",
    "SessionNotFound",
    "State",
    "StaticFormInput",
    "Submission",
    "SubmissionKind",
    "SubmitHook",
    "TaskEngine",
    "TaskLimits",
    "TicketQuery",
    "TicketStatusLookup",
    "View",
    "build_engine",
    "load_categories",
]

"""Boundary between the state machine and storage.

:class:`Submission` is the *only* thing that leaves a session: the summary the
member confirmed, its category, and flags. It has no field for raw text, and
the engine builds it from nothing but the confirmed summary.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol


class SubmissionKind(StrEnum):
    OPINION = "opinion"  # goes to the opinion store
    FEEDBACK = "feedback"  # system feedback: improvement queue, not the opinion store


@dataclass(frozen=True)
class Submission:
    kind: SubmissionKind
    summary: str = field(repr=False)  # anonymised and confirmed by the member
    category: str | None  # category id (None for feedback)
    # True when the summary came from the static form (written by the member
    # without LLM anonymisation): the representative should review it first.
    degraded: bool = False
    # Conversation language the member chose ("ja" / "zh"); the summary is
    # written in it.
    lang: str = "ja"


class SubmitHook(Protocol):
    async def submit(self, submission: Submission) -> str:
        """Persist (encrypted) and return a new random ticket id. Raise on failure."""
        ...


class FeedbackSink(Protocol):
    """Where confirmed, LLM-anonymised system feedback goes when it is to be
    published (a public GitHub issue, app.storage.feedback_issues). Gets only
    the text and its language; no ticket is issued."""

    async def enqueue(self, text: str, lang: str) -> None:
        """Queue it for publishing. Raise only if it could not be kept."""
        ...


def is_public_feedback(kind: SubmissionKind, degraded: bool) -> bool:
    """Feedback anonymised by the LLM is published; member-written (degraded)
    feedback keeps the encrypted path, since nothing anonymised it."""
    return kind == SubmissionKind.FEEDBACK and not degraded


class TicketStatusLookup(Protocol):
    async def status(self, ticket_id: str) -> str | None:
        """Status code for a ticket id, or None if unknown. No LLM involved."""
        ...


class InMemorySubmitHook:
    """Test / dev fake: keeps submissions in a list."""

    def __init__(self) -> None:
        self.submissions: list[Submission] = []
        self.tickets: dict[str, str] = {}
        self.fail_next = 0

    async def submit(self, submission: Submission) -> str:
        if self.fail_next > 0:
            self.fail_next -= 1
            raise RuntimeError("submit failed")
        self.submissions.append(submission)
        ticket = secrets.token_urlsafe(12)
        self.tickets[ticket] = "received"
        return ticket

    async def status(self, ticket_id: str) -> str | None:
        return self.tickets.get(ticket_id)

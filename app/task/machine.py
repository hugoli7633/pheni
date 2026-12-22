"""Task harness: the conversation state machine (PROJECT_SPEC.md section 4).

Transitions are decided here, in code, from the current state, the event the
member sent, counters and limits, and whether an LLM call succeeded. The LLM
only fills a schema inside a state (:mod:`app.task.handlers`).

::

    START ─ opinion ─> INTAKE ─> CLARIFY (≤3 follow-ups) ─> CATEGORIZE ─> ANONYMIZE ─> CONFIRM
          ─ status ──> STATUS ─> END                                       ^            │
          ─ feedback > FEEDBACK ─────────────────────────────────────────> │            │
                                                     revise (≤3) ──────────┘            │
                                         confirm ─> SUBMIT ─> END      abandon ─> END ──┘

Degrade: if an LLM call fails (after the client's own retries) or there is no
LLM, the session is marked ``degraded`` and parks in ANONYMIZE with a static
form: the member writes the summary (and picks a category) themselves; the
rest of the flow (CONFIRM, SUBMIT, END) is unchanged. It never raises.

Maternity choice (:mod:`app.task.maternity`): when the member's opinion
involves pregnancy or prenatal / postnatal care, ANONYMIZE may also propose a
variant that keeps that context in generic words. Code decides whether it is
offered; CONFIRM then shows both texts with the generalised one selected, and
``ConfirmDecision.keep_maternity`` picks the one that is submitted. Both texts
and the choice live only in :class:`TaskState` (session memory); the
:class:`Submission` carries exactly one summary, and every revision recomputes
both and resets the choice to the default. Nothing about the choice is logged.

Language: each session has its own conversation language (``TaskState.lang``,
"ja" or "zh"), picked by the member before the session starts. It selects the
prompts (and so the language of the anonymised summary) and category labels,
and travels with the confirmed :class:`Submission`. It is not identifying and
is never persisted on its own.

Raw conversation lives only in the session store (process memory). The
per-session :class:`TaskState` is attached to the store's session, so every
path that wipes a session (END, abandon, idle timeout, max age, shutdown)
wipes it too. The submit hook only ever sees a :class:`Submission`.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

from app.llm.client import LLMResult
from app.logs import log_event
from app.task.categories import Categories
from app.task.handlers import Handlers, JsonLLM
from app.task.identifiers import scrub
from app.task.maternity import accept_variant
from app.task.prompts import PromptLoader
from app.task.repeat import avoid_verbatim_repeat
from app.task.schemas import MAX_SUMMARY_CHARS
from app.task.session_store import InMemorySessionStore, SessionNotFound
from app.task.submit import (
    FeedbackSink,
    Submission,
    SubmissionKind,
    SubmitHook,
    TicketStatusLookup,
    is_public_feedback,
)

logger = logging.getLogger("app.task")

# Session-store roles. Only MEMBER turns are the member's description.
ROLE_MEMBER = "member"
ROLE_ASSISTANT = "assistant"
ROLE_REVISION = "revision"


class State(StrEnum):
    START = "START"
    INTAKE = "INTAKE"
    CLARIFY = "CLARIFY"
    CATEGORIZE = "CATEGORIZE"
    ANONYMIZE = "ANONYMIZE"
    CONFIRM = "CONFIRM"
    SUBMIT = "SUBMIT"
    END = "END"
    STATUS = "STATUS"
    FEEDBACK = "FEEDBACK"


class Flow(StrEnum):
    OPINION = "opinion"
    FEEDBACK = "feedback"
    STATUS = "status"


class View(StrEnum):
    """What the web layer should render next (it owns the wording)."""

    CHOOSE_ENTRY = "choose_entry"  # 反映意见 / 查询进度 / 系统反馈
    DESCRIBE = "describe"  # free text box (INTAKE / FEEDBACK)
    ANSWER_QUESTION = "answer_question"  # show Reply.question, free text box
    CONFIRM_SUMMARY = "confirm_summary"  # show Reply.summary: confirm / revise / abandon
    STATIC_FORM = "static_form"  # degraded: member writes summary (+ picks category)
    ASK_TICKET = "ask_ticket"  # ticket id input
    STATUS_RESULT = "status_result"  # Reply.ticket_status, or an error: ask again
    TICKET_ISSUED = "ticket_issued"  # show Reply.ticket_id: "save it, it cannot be recovered"
    FEEDBACK_SENT = "feedback_sent"  # public feedback queued for a GitHub issue; no ticket
    ENDED = "ended"  # abandoned / finished; session memory is gone


class ErrorCode(StrEnum):
    INVALID_EVENT = "TASK_INVALID_EVENT"  # event not accepted in this state
    EMPTY_INPUT = "TASK_EMPTY_INPUT"
    INPUT_TOO_LONG = "TASK_INPUT_TOO_LONG"
    INVALID_CATEGORY = "TASK_INVALID_CATEGORY"
    REVISION_LIMIT = "TASK_REVISION_LIMIT"
    SUBMIT_FAILED = "TASK_SUBMIT_FAILED"
    # Status lookup; the member stays on the page and can try again.
    TICKET_NOT_FOUND = "TASK_TICKET_NOT_FOUND"
    STATUS_UNAVAILABLE = "TASK_STATUS_UNAVAILABLE"
    BUSY = "TASK_BUSY"  # another event for this session is still being processed
    # keep_maternity asked for, but the page on screen is stale: the current
    # summary has no maternity variant. Nothing is submitted.
    CHOICE_UNAVAILABLE = "TASK_CHOICE_UNAVAILABLE"


@dataclass(frozen=True)
class TaskLimits:
    max_clarify_questions: int = 3
    max_revisions: int = 3
    max_input_chars: int = 800
    max_summary_chars: int = MAX_SUMMARY_CHARS


# ---------------------------------------------------------------- events


@dataclass(frozen=True)
class ChooseEntry:
    entry: Literal["opinion", "status", "feedback"]


@dataclass(frozen=True)
class MemberMessage:
    text: str = field(repr=False)


@dataclass(frozen=True)
class ConfirmDecision:
    action: Literal["confirm", "revise", "abandon"]
    note: str = field(default="", repr=False)  # what to change (revise only)
    # confirm only: submit the maternity variant instead of the generalised
    # summary (default: generalised).
    keep_maternity: bool = False


@dataclass(frozen=True)
class StaticFormInput:
    summary: str = field(repr=False)
    category: str | None = None  # required for opinions, ignored for feedback


@dataclass(frozen=True)
class TicketQuery:
    ticket_id: str = field(repr=False)


@dataclass(frozen=True)
class Abandon:
    pass


Event = ChooseEntry | MemberMessage | ConfirmDecision | StaticFormInput | TicketQuery | Abandon


# ---------------------------------------------------------------- reply


@dataclass(frozen=True)
class Reply:
    state: State
    view: View
    flow: Flow | None = None
    lang: str = "ja"  # conversation language of the session
    question: str | None = field(default=None, repr=False)
    summary: str | None = field(default=None, repr=False)
    # CONFIRM only: the maternity variant on offer (None: no choice to show),
    # and which of the two is selected.
    maternity_summary: str | None = field(default=None, repr=False)
    keep_maternity: bool = False
    category: str | None = None
    ticket_id: str | None = field(default=None, repr=False)
    ticket_status: str | None = None
    degraded: bool = False
    revisions_left: int | None = None
    error: ErrorCode | None = None
    ended: bool = False
    # CLARIFY only: the model judged the member's last message unrelated;
    # the page shows a fixed "not answered here" notice above the question.
    off_topic: bool = False
    # FEEDBACK / CONFIRM: this feedback will be published as a public GitHub
    # issue (LLM-anonymised, not degraded), not encrypted; the page must say
    # so before the member submits.
    public_feedback: bool = False
    # Another event of this session is still being processed (LLM or storage
    # call under way): the page says so instead of offering a form.
    processing: bool = False


# ---------------------------------------------------------------- state


@dataclass(repr=False)
class TaskState:
    state: State = State.START
    flow: Flow | None = None
    lang: str = "ja"
    clarify_count: int = 0
    revision_count: int = 0
    question: str | None = None
    off_topic: bool = False  # the model judged the last message unrelated
    category: str | None = None
    summary: str | None = None  # the generalised summary
    maternity_summary: str | None = None  # accepted maternity variant, or None
    keep_maternity: bool = False  # the member's choice; default generalised
    degraded: bool = False
    degrade_code: str | None = None
    busy: bool = False
    wiped: bool = False

    def wipe(self) -> None:
        self.question = None
        self.off_topic = False
        self.category = None
        self.summary = None
        self.maternity_summary = None
        self.keep_maternity = False
        self.state = State.END
        self.wiped = True

    def __repr__(self) -> str:
        return f"TaskState(state={self.state}, lang={self.lang}, degraded={self.degraded})"


# ---------------------------------------------------------------- engine


class TaskEngine:
    """Drives one conversation per session id.

    Public API: :meth:`start`, :meth:`handle`, :meth:`view`, :meth:`end`.
    :meth:`handle` and :meth:`view` raise :class:`SessionNotFound` for an
    unknown, ended or expired session; nothing else escapes.

    ``categories`` maps each supported conversation language to the category
    table with that language's labels (a single table means: only the
    prompt loader's default language). The default language is
    ``prompts.lang``. Every language's prompts are loaded at construction.
    """

    def __init__(
        self,
        store: InMemorySessionStore,
        *,
        llm: JsonLLM | None,
        prompts: PromptLoader,
        categories: Categories | Mapping[str, Categories],
        submit_hook: SubmitHook,
        status_lookup: TicketStatusLookup | None = None,
        limits: TaskLimits | None = None,
        feedback_sink: FeedbackSink | None = None,
    ) -> None:
        self._store = store
        # None: all feedback takes the encrypted submit hook (ticket issued).
        self._feedback_sink = feedback_sink
        if isinstance(categories, Categories):
            categories = {prompts.lang: categories}
        self._categories: dict[str, Categories] = dict(categories)
        if prompts.lang not in self._categories:
            raise ValueError("no categories for the default language")
        if len({c.ids for c in self._categories.values()}) != 1:
            raise ValueError("category ids differ between languages")
        self.default_lang = prompts.lang
        self.languages: tuple[str, ...] = tuple(self._categories)
        self._submit_hook = submit_hook
        self._status_lookup = status_lookup
        self.limits = limits or TaskLimits()
        prompts.preload(self.languages)
        self._handlers: dict[str, Handlers] | None = (
            {lang: Handlers(llm, prompts, cats, lang) for lang, cats in self._categories.items()}
            if llm is not None
            else None
        )

    @property
    def categories(self) -> Categories:
        """Category table of the default language."""
        return self._categories[self.default_lang]

    def categories_for(self, lang: str) -> Categories:
        return self._categories.get(lang, self.categories)

    def pick_lang(self, lang: str | None) -> str:
        """``lang`` if it is a supported conversation language, else the default."""
        return lang if lang in self._categories else self.default_lang

    # -- lifecycle

    def start(self, lang: str | None = None) -> tuple[str, Reply]:
        st = TaskState(lang=self.pick_lang(lang))
        sid = self._store.create()
        self._store.attach(sid, st)
        log_event(logger, "task.started")
        return sid, self._reply(st)

    def end(self, sid: str) -> None:
        if self._store.end(sid):
            log_event(logger, "task.ended")

    def view(self, sid: str) -> Reply:
        """Current view of a session (e.g. on page reload)."""
        st = self._state(sid)
        return self._reply(st, processing=st.busy)

    async def handle(self, sid: str, event: Event) -> Reply:
        st = self._state(sid)
        if st.busy:
            return self._reply(st, error=ErrorCode.BUSY, processing=True)
        if isinstance(event, Abandon):
            return self._finish(sid, st)
        st.busy = True
        try:
            self._store.touch(sid)
            reply = await self._dispatch(sid, st, event)
        finally:
            st.busy = False
        if reply.ended:
            self.end(sid)
        return reply

    # -- internals

    def _state(self, sid: str) -> TaskState:
        st = self._store.attachment(sid)
        if not isinstance(st, TaskState) or st.wiped:
            raise SessionNotFound("session")
        return st

    def _ensure_live(self, sid: str, st: TaskState) -> None:
        """After an await: the session may have expired or ended meanwhile."""
        if self._state(sid) is not st:
            raise SessionNotFound("session")

    def _move(self, st: TaskState, to: State) -> None:
        st.state = to
        log_event(logger, f"task.state.{to.value.lower()}")

    def _reply(self, st: TaskState, *, error: ErrorCode | None = None, **kw: object) -> Reply:
        view = {
            State.START: View.CHOOSE_ENTRY,
            State.INTAKE: View.DESCRIBE,
            State.FEEDBACK: View.DESCRIBE,
            State.CLARIFY: View.ANSWER_QUESTION,
            State.ANONYMIZE: View.STATIC_FORM,  # only rests here when degraded
            State.CONFIRM: View.CONFIRM_SUMMARY,
            State.STATUS: View.ASK_TICKET,
            State.END: View.ENDED,
        }.get(st.state, View.ENDED)
        if error is not None:
            log_event(logger, "task.rejected", error_code=error.value)
        base: dict[str, object] = {
            "state": st.state,
            "view": view,
            "flow": st.flow,
            "lang": st.lang,
            "question": st.question if st.state == State.CLARIFY else None,
            "off_topic": st.off_topic and st.state == State.CLARIFY,
            "summary": st.summary if st.state in (State.CONFIRM, State.ANONYMIZE) else None,
            "maternity_summary": st.maternity_summary if st.state == State.CONFIRM else None,
            "keep_maternity": st.keep_maternity and st.state == State.CONFIRM,
            "category": st.category,
            "degraded": st.degraded,
            "revisions_left": (
                self.limits.max_revisions - st.revision_count
                if st.state in (State.CONFIRM, State.ANONYMIZE)
                else None
            ),
            "error": error,
            "public_feedback": self._goes_public(st)
            and st.state in (State.FEEDBACK, State.ANONYMIZE, State.CONFIRM),
        }
        base.update(kw)
        return Reply(**base)  # type: ignore[arg-type]

    def _goes_public(self, st: TaskState) -> bool:
        return (
            self._feedback_sink is not None
            and st.flow == Flow.FEEDBACK
            and is_public_feedback(SubmissionKind.FEEDBACK, st.degraded)
        )

    def _finish(self, sid: str, st: TaskState) -> Reply:
        self._move(st, State.END)
        reply = Reply(state=State.END, view=View.ENDED, flow=st.flow, lang=st.lang, ended=True)
        self.end(sid)
        return reply

    def _check_text(self, text: str, limit: int) -> ErrorCode | None:
        if not text.strip():
            return ErrorCode.EMPTY_INPUT
        if len(text) > limit:
            return ErrorCode.INPUT_TOO_LONG
        return None

    def _member_turns(self, sid: str) -> list[str]:
        return [m.text for m in self._store.messages(sid) if m.role == ROLE_MEMBER]

    def _description_texts(self, sid: str) -> list[str]:
        """What the member wrote about the issue: turns and revision notes."""
        return [m.text for m in self._store.messages(sid) if m.role in (ROLE_MEMBER, ROLE_REVISION)]

    def _clear_variant(self, st: TaskState) -> None:
        st.maternity_summary = None
        st.keep_maternity = False

    def _questions(self, sid: str) -> list[str]:
        return [m.text for m in self._store.messages(sid) if m.role == ROLE_ASSISTANT]

    def _handlers_for(self, st: TaskState) -> Handlers | None:
        if self._handlers is None:
            return None
        return self._handlers.get(st.lang) or self._handlers[self.default_lang]

    def _degrade(self, st: TaskState, code: str | None) -> Reply:
        st.degraded = True
        st.degrade_code = code or "LLM_UNAVAILABLE"
        st.question = None
        st.off_topic = False
        self._clear_variant(st)
        log_event(logger, "task.degraded", error_code=st.degrade_code)
        self._move(st, State.ANONYMIZE)
        return self._reply(st)

    async def _call[T](
        self, sid: str, st: TaskState, call: Awaitable[LLMResult[T]]
    ) -> tuple[T | None, str | None]:
        """Await one handler; any failure becomes (None, error code), never an exception."""
        try:
            result = await call
        except Exception as e:  # noqa: BLE001 - degrade rather than crash
            log_event(logger, "task.llm_exception", error_code=type(e).__name__)
            value, code = None, "LLM_EXCEPTION"
        else:
            value = result.value
            code = result.error_code.value if result.error_code else None
        self._ensure_live(sid, st)
        return value, code

    async def _dispatch(self, sid: str, st: TaskState, event: Event) -> Reply:
        s = st.state
        if s == State.START and isinstance(event, ChooseEntry):
            return self._on_choose(st, event)
        if s in (State.INTAKE, State.CLARIFY, State.FEEDBACK) and isinstance(event, MemberMessage):
            return await self._on_member_message(sid, st, event)
        if s == State.ANONYMIZE and st.degraded and isinstance(event, StaticFormInput):
            return self._on_static_form(st, event)
        if s == State.CONFIRM and isinstance(event, ConfirmDecision):
            return await self._on_confirm(sid, st, event)
        if s == State.STATUS and isinstance(event, TicketQuery):
            return await self._on_ticket(sid, st, event)
        return self._reply(st, error=ErrorCode.INVALID_EVENT)

    def _on_choose(self, st: TaskState, event: ChooseEntry) -> Reply:
        if event.entry == "opinion":
            st.flow = Flow.OPINION
            self._move(st, State.INTAKE)
        elif event.entry == "feedback":
            st.flow = Flow.FEEDBACK
            self._move(st, State.FEEDBACK)
        elif event.entry == "status":
            st.flow = Flow.STATUS
            self._move(st, State.STATUS)
        else:
            return self._reply(st, error=ErrorCode.INVALID_EVENT)
        return self._reply(st)

    async def _on_member_message(self, sid: str, st: TaskState, event: MemberMessage) -> Reply:
        err = self._check_text(event.text, self.limits.max_input_chars)
        if err:
            return self._reply(st, error=err)
        self._store.append(sid, ROLE_MEMBER, event.text)

        if st.state == State.FEEDBACK:
            return await self._anonymize(sid, st)

        # INTAKE or CLARIFY (an answer to a follow-up question).
        if st.state == State.INTAKE:
            self._move(st, State.CLARIFY)
        if st.clarify_count < self.limits.max_clarify_questions:
            handlers = self._handlers_for(st)
            if handlers is None:
                return self._degrade(st, None)
            clar, code = await self._call(
                sid,
                st,
                handlers.clarify(
                    self._member_turns(sid),
                    self._questions(sid),
                    self.limits.max_clarify_questions - st.clarify_count,
                ),
            )
            if clar is None:
                return self._degrade(st, code)
            if clar.missing:
                st.clarify_count += 1
                # Shown as a notice only; never a guard strike.
                st.off_topic = clar.off_topic
                st.question = avoid_verbatim_repeat(clar.question, self._questions(sid), st.lang)
                self._store.append(sid, ROLE_ASSISTANT, st.question)
                return self._reply(st)
        # Nothing missing, or follow-up limit reached: move on.
        st.question = None
        st.off_topic = False
        return await self._categorize(sid, st)

    async def _categorize(self, sid: str, st: TaskState) -> Reply:
        self._move(st, State.CATEGORIZE)
        handlers = self._handlers_for(st)
        if handlers is None:
            return self._degrade(st, None)
        cat, code = await self._call(sid, st, handlers.categorize(self._member_turns(sid)))
        if cat is None:
            return self._degrade(st, code)
        st.category = cat.category
        return await self._anonymize(sid, st)

    async def _anonymize(
        self, sid: str, st: TaskState, revision_request: str | None = None
    ) -> Reply:
        self._move(st, State.ANONYMIZE)
        handlers = self._handlers_for(st)
        if handlers is None:
            return self._degrade(st, None)
        anon, code = await self._call(
            sid,
            st,
            handlers.anonymize(
                self._member_turns(sid),
                kind=(st.flow or Flow.OPINION).value,
                previous_summary=st.summary if revision_request is not None else None,
                revision_request=revision_request,
            ),
        )
        if anon is None:
            return self._degrade(st, code)
        # Code check: department / title words the member wrote that the
        # model left in (app/task/identifiers.py). Same rule for both texts,
        # so the maternity variant stays a small edit of the summary.
        texts = self._description_texts(sid)
        summary = scrub(anon.summary, texts, st.lang)
        variant = (
            scrub(anon.maternity_summary, texts, st.lang)
            if anon.maternity_summary is not None
            else None
        )
        st.summary = summary
        self._clear_variant(st)  # recomputed on every (re)anonymisation
        if st.flow == Flow.OPINION:
            st.maternity_summary = accept_variant(
                summary=summary,
                variant=variant,
                member_texts=texts,
                max_chars=self.limits.max_summary_chars,
            )
        self._move(st, State.CONFIRM)
        return self._reply(st)

    def _on_static_form(self, st: TaskState, event: StaticFormInput) -> Reply:
        err = self._check_text(event.summary, self.limits.max_summary_chars)
        if err:
            return self._reply(st, error=err)
        if st.flow == Flow.OPINION:
            if event.category not in self.categories_for(st.lang):
                return self._reply(st, error=ErrorCode.INVALID_CATEGORY)
            st.category = event.category
        st.summary = event.summary.strip()
        self._clear_variant(st)  # the member wrote it: nothing to choose
        self._move(st, State.CONFIRM)
        return self._reply(st)

    async def _on_confirm(self, sid: str, st: TaskState, event: ConfirmDecision) -> Reply:
        if event.action == "abandon":
            return self._finish(sid, st)
        if event.action == "revise":
            if st.degraded:
                # The member edits their own text: the static form again,
                # prefilled. No model call, so no note and no limit.
                self._move(st, State.ANONYMIZE)
                return self._reply(st)
            if st.revision_count >= self.limits.max_revisions:
                return self._reply(st, error=ErrorCode.REVISION_LIMIT)
            note = event.note
            if note:
                err = self._check_text(note, self.limits.max_input_chars)
                if err:
                    return self._reply(st, error=err)
            st.revision_count += 1
            if note:
                self._store.append(sid, ROLE_REVISION, note)
            return await self._anonymize(sid, st, revision_request=note or "")
        if event.action == "confirm":
            if event.keep_maternity and st.maternity_summary is None:
                return self._reply(st, error=ErrorCode.CHOICE_UNAVAILABLE)
            st.keep_maternity = event.keep_maternity
            return await self._submit(sid, st)
        return self._reply(st, error=ErrorCode.INVALID_EVENT)

    async def _submit(self, sid: str, st: TaskState) -> Reply:
        if st.summary is None or st.flow not in (Flow.OPINION, Flow.FEEDBACK):
            return self._reply(st, error=ErrorCode.INVALID_EVENT)
        self._move(st, State.SUBMIT)
        # Exactly one text leaves the session: the one the member chose.
        chosen = st.maternity_summary if st.keep_maternity and st.maternity_summary else st.summary
        submission = Submission(
            kind=SubmissionKind(st.flow.value),
            summary=chosen,
            category=st.category if st.flow == Flow.OPINION else None,
            degraded=st.degraded,
            lang=st.lang,
        )
        try:
            if self._feedback_sink is not None and self._goes_public(st):
                # Only the confirmed text and its language leave the session.
                await self._feedback_sink.enqueue(submission.summary, submission.lang)
                ticket = None
            else:
                ticket = await self._submit_hook.submit(submission)
        except Exception as e:  # noqa: BLE001 - storage failure must not crash the session
            log_event(
                logger, "task.submit_failed", error_code=type(e).__name__, level=logging.WARNING
            )
            self._ensure_live(sid, st)
            self._move(st, State.CONFIRM)
            return self._reply(st, error=ErrorCode.SUBMIT_FAILED)
        log_event(logger, "task.submitted")
        flow = st.flow
        self._move(st, State.END)
        if ticket is None:
            return Reply(
                state=State.END, view=View.FEEDBACK_SENT, flow=flow, lang=st.lang, ended=True
            )
        return Reply(
            state=State.END,
            view=View.TICKET_ISSUED,
            flow=flow,
            lang=st.lang,
            ticket_id=ticket,
            ended=True,
        )

    async def _on_ticket(self, sid: str, st: TaskState, event: TicketQuery) -> Reply:
        """Unknown number or failed lookup: stay here, so that a typo does not
        cost the session (and the access code). Never repeats the number."""
        ticket = event.ticket_id.strip()
        if not ticket:
            return self._reply(st, error=ErrorCode.EMPTY_INPUT)
        if self._status_lookup is None:
            return self._reply(st, error=ErrorCode.STATUS_UNAVAILABLE)
        status: str | None = None
        if len(ticket) <= 128:
            try:
                status = await self._status_lookup.status(ticket)
            except Exception as e:  # noqa: BLE001
                log_event(
                    logger, "task.status_failed", error_code=type(e).__name__, level=logging.WARNING
                )
                self._ensure_live(sid, st)
                return self._reply(st, error=ErrorCode.STATUS_UNAVAILABLE, view=View.STATUS_RESULT)
        if status is None:
            self._ensure_live(sid, st)
            return self._reply(st, error=ErrorCode.TICKET_NOT_FOUND, view=View.STATUS_RESULT)
        self._move(st, State.END)
        return Reply(
            state=State.END,
            view=View.STATUS_RESULT,
            flow=Flow.STATUS,
            lang=st.lang,
            ticket_status=status,
            ended=True,
        )

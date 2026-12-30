"""FastAPI application: server-rendered pages (Jinja2) progressively enhanced with HTMX.

Routes (no conversation text ever goes into a URL, a cookie or a log):

    GET  /          current view of this browser's session, or the start page
                    (the access-code page first, when the guard asks for it)
    POST /access    the members' shared access code; on success creates the
                    session (marked admitted in the in-memory store) + cookie
    POST /lang      language switch on the start page (日本語 / 中文); sets the
                    language cookie ("ja"/"zh" only) and redirects to /
    POST /start     pick 意見 / 進捗 / フィードバック; creates the session + cookie
    POST /message   INTAKE / CLARIFY / FEEDBACK free text
    POST /confirm   confirm (with variant=general|maternity when offered) /
                    revise (with note) / abandon
    POST /ticket    ticket status lookup (no LLM)
    POST /abandon   end the session now and wipe it
    GET  /status    ok / busy / degraded / maintenance + commit hash (no counts)
    GET  /healthz   status + commit hash + app version

Every POST (and GET /) passes the Guard hook (:mod:`app.web.guard_hook`;
``python -m app`` passes :class:`app.guard.GuardChain`, tests default to
AllowAll), a same-origin check and a CSRF token before the task engine sees
it. After a submission or a shown status the session is wiped and, if it had
passed the access code and that code is still current, a new empty session takes
its place. A guard rejection re-renders the member's current view with a message,
or a busy / maintenance / intake-paused page, or ends the session (off-topic limit). Without
JavaScript the forms post normally and get a full page; with HTMX only
``<main>`` is swapped.

Language: a live session renders in its own language (``Reply.lang``, chosen
at /start). Without a session the page language is the language cookie if
the member pressed the switch, else the browser's Accept-Language (ja / zh),
else PHENI_LANG. The start form carries the shown language, so the session
gets the language the member was looking at.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from starlette.datastructures import FormData

from app.config import Settings, load_settings
from app.llm.client import LLMClient
from app.logs import log_event
from app.storage.feedback_issues import issue_list_url
from app.storage.submit_hook import StorageBackend, build_storage
from app.task import (
    Abandon,
    ChooseEntry,
    ConfirmDecision,
    Event,
    Flow,
    JsonLLM,
    MemberMessage,
    Reply,
    SessionNotFound,
    State,
    TaskLimits,
    TicketQuery,
    View,
    build_engine,
)
from app.task.machine import ROLE_ASSISTANT, ROLE_MEMBER
from app.task.session_store import InMemorySessionStore
from app.version import UNKNOWN, app_version, resolve_commit_hash, short
from app.web import announcements
from app.web.guard_hook import (
    Action,
    AllowAll,
    Guard,
    GuardDecision,
    GuardHarness,
    clean_draft,
    normalize_newlines,
)
from app.web.i18n import load_locale, negotiate_lang
from app.web.security import (
    CSRF_FIELD,
    LANG_COOKIE,
    SESSION_COOKIE,
    CsrfProtector,
    clear_session_cookie,
    same_origin,
    set_lang_cookie,
    set_session_cookie,
)

logger = logging.getLogger("app.web")

WEB_DIR = Path(__file__).resolve().parent
MAX_FORM_BYTES = 32 * 1024
_ENTRIES = ("opinion", "status", "feedback")
_CONFIRM_ACTIONS = ("confirm", "revise", "abandon")
VARIANT_GENERAL = "general"
VARIANT_MATERNITY = "maternity"
_VARIANTS = (VARIANT_GENERAL, VARIANT_MATERNITY)
ACCESS_VIEW = "access_code"
APP_PAGE_HEADER = "X-Pheni-Page"
# How a conversation ends normally: submitted, or a status was shown.
_FINISHED_VIEWS = frozenset({View.TICKET_ISSUED, View.FEEDBACK_SENT, View.STATUS_RESULT})
_START_VIEWS = frozenset({View.CHOOSE_ENTRY.value, ACCESS_VIEW})

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)

# Sentinel: "build the LLM client from settings" (None means: run without LLM).
_FROM_SETTINGS: Any = object()


def _public_source(source_url: str | None) -> str | None:
    """The public repository URL, only when it is a plain https URL."""
    if source_url and source_url.startswith("https://") and '"' not in source_url:
        return source_url.rstrip("/")
    return None


def _commit_html(commit: str, source_url: str | None) -> str:
    label = f"<code>{html.escape(short(commit))}</code>"
    source = _public_source(source_url)
    # resolve_commit_hash() only lets a hex sha through, else "unknown".
    if source and commit != UNKNOWN:
        href = html.escape(f"{source}/commit/{commit}", quote=True)
        return (
            f'<a href="{href}" rel="noopener noreferrer" title="{html.escape(commit)}">{label}</a>'
        )
    return label


def _version_label(version: str) -> str:
    return version if version == UNKNOWN else f"v{version}"


def _version_html(version: str, commit: str, source_url: str | None) -> str:
    """`v0.1.0 (<commit link>)`, or just `v0.1.0` when the commit is unknown."""
    label = f"<code>{html.escape(_version_label(version))}</code>"
    if commit == UNKNOWN:
        return label
    return f'{label} (<span id="commit">{_commit_html(commit, source_url)}</span>)'


def _site_urls(settings: Settings, host: str | None) -> dict[str, str] | None:
    """The two addresses (None: not configured), and which one to point out:
    the other one than the member is using. ``host`` is only compared."""
    primary, backup = settings.web.primary_url, settings.web.backup_url
    if not primary or not backup:
        return None
    on_backup = host == backup.removeprefix("https://")
    return {
        "primary": primary,
        "backup": backup,
        "other": primary if on_backup else backup,
        "other_kind": "primary" if on_backup else "backup",
    }


def _feedback_issues_url(settings: Settings) -> str | None:
    """Public list of published member feedback, or None (no link)."""
    if settings.storage is not None:
        return issue_list_url(settings.storage.feedback_issues.repo)
    source = _public_source(settings.source_url)
    prefix = "https://github.com/"
    if source and source.startswith(prefix):
        return issue_list_url(source[len(prefix) :])
    return None


def _view_of(reply: Reply) -> str:
    """The page for a session's state: while a request of this session is still
    being processed (reload, second submit), a page that says so."""
    if reply.processing or reply.state in (State.CATEGORIZE, State.ANONYMIZE, State.SUBMIT):
        return "processing"
    return reply.view.value


class _BadForm(Exception):
    def __init__(self, code: str, status: int = 400) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


def create_app(
    settings: Settings | None = None,
    session_store: InMemorySessionStore | None = None,
    *,
    llm: JsonLLM | None = _FROM_SETTINGS,
    storage: StorageBackend | None = None,
    guard: Guard | None = None,
    csrf: CsrfProtector | None = None,
) -> FastAPI:
    """Build the app. Raises StorageConfigError (fail fast) on unsafe storage config."""
    settings = settings or load_settings()
    commit = resolve_commit_hash(settings.commit_sha)
    version = app_version()
    # Not `session_store or ...`: an empty store is falsy (len 0).
    store = (
        session_store
        if session_store is not None
        else InMemorySessionStore(
            idle_ttl_s=settings.session_idle_ttl_s, max_age_s=settings.session_max_age_s
        )
    )
    storage = storage if storage is not None else build_storage(settings.storage)
    owned_llm: LLMClient | None = None
    if llm is _FROM_SETTINGS:
        owned_llm = LLMClient(settings.llm)
        llm = owned_llm
    guard = guard or AllowAll()
    harness = guard if isinstance(guard, GuardHarness) else None
    if harness is not None and llm is not None:
        # Circuit breaker + session budget around every LLM call.
        llm = harness.wrap_llm(llm)
    max_chars = getattr(guard, "max_message_chars", None)
    engine = build_engine(
        settings,
        store,
        llm=llm,
        submit_hook=storage.submit_hook,
        status_lookup=storage.status_lookup,
        limits=TaskLimits(max_input_chars=max_chars) if isinstance(max_chars, int) else None,
        feedback_sink=storage.feedback_sink,
    )
    csrf = csrf or CsrfProtector()
    secure = settings.web.cookie_secure
    languages = engine.languages
    locales = {lang: load_locale(lang) for lang in languages}
    lang_choices = [
        (lang, locales[lang]["lang_name"], locales[lang]["html_lang"]) for lang in languages
    ]
    templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))
    # Banner announcements for _announcements.html: the data dir's
    # announcements.yaml if there is one, else config/announcements.yaml.
    announcements.register(
        templates.env, settings.storage.data_dir if settings.storage is not None else None
    )
    common: dict[str, Any] = {
        "commit_html": Markup(_commit_html(commit, settings.source_url)),  # noqa: S704 - escaped above
        "version_html": Markup(  # noqa: S704 - escaped in _version_html
            _version_html(version, commit, settings.source_url)
        ),
        "source_url": _public_source(settings.source_url),
        # Where published member feedback can be read (feedback_sent page).
        "feedback_issues_url": _feedback_issues_url(settings),
        "dev_banner": storage.dev_fake,
        "limits": engine.limits,
        "lang_choices": lang_choices,
    }

    def request_lang(request: Request) -> str:
        """Page language when there is no live session."""
        cookie = request.cookies.get(LANG_COOKIE)
        if cookie in languages:
            return cookie
        return negotiate_lang(
            request.headers.get("accept-language"), languages, engine.default_lang
        )

    def current_lang(request: Request) -> str:
        """The live session's language, else :func:`request_lang`."""
        sid = request.cookies.get(SESSION_COOKIE)
        if sid:
            with contextlib.suppress(SessionNotFound):
                reply = engine.view(sid)
                if reply.state != State.START:
                    return reply.lang
        return request_lang(request)

    def errors(lang: str) -> dict[str, str]:
        return locales[engine.pick_lang(lang)]["errors"]

    def off_topic_text(lang: str, key: str) -> str:
        return str(locales[engine.pick_lang(lang)]["off_topic"][key])

    def with_back(message: str | None, lang: str, reply: Reply | None) -> str | None:
        """Fill ``{back}`` (off-topic replies): point to where the member is."""
        if message is None or "{back}" not in message:
            return message
        back = ""
        if reply is not None and not reply.ended:
            if reply.question:
                back = off_topic_text(lang, "back_question")
            elif reply.flow == Flow.FEEDBACK:
                back = off_topic_text(lang, "back_feedback")
            elif reply.flow == Flow.OPINION:
                back = off_topic_text(lang, "back_opinion")
        return message.replace("{back}", back).strip()

    def is_live(sid: str) -> bool:
        try:
            store.attachment(sid)
        except SessionNotFound:
            return False
        return True

    def end_session(sid: str) -> None:
        engine.end(sid)
        if harness is not None:
            harness.forget_session(sid)

    def code_is_current(admission: bytes | None) -> bool:
        may_renew = getattr(guard, "may_renew", None)
        return admission is not None and callable(may_renew) and may_renew(admission)

    def is_admitted(sid: str) -> bool:
        """A follow-up session (see fresh_admitted) counts only while its code
        is still current; a conversation that is under way is not cut off."""
        if not store.is_admitted(sid):
            return False
        return not store.is_follow_up(sid) or code_is_current(store.admission(sid))

    def fresh_admitted(admission: bytes | None, lang: str) -> str | None:
        """After a normal end: a new, empty session for the same browser, so
        that the next one needs no access code. It gets a new random id, the
        admission and the language, nothing else; the finished session is
        already wiped. None: the code is needed again (no access layer, or the
        code was changed since)."""
        if not code_is_current(admission):
            return None
        sid, _ = engine.start(lang)
        store.admit(sid, admission, follow_up=True)
        return sid

    def flow_of(sid: str) -> str | None:
        try:
            flow = engine.view(sid).flow
        except SessionNotFound:
            return None
        return flow.value if flow is not None else None

    if harness is not None:
        harness.bind_sessions(is_live, flow_of)
    bind_admission = getattr(guard, "bind_admission", None)
    if callable(bind_admission):
        bind_admission(is_admitted)

    def intake_paused() -> bool:
        """No model, or its circuit breaker is open: ticket lookups only."""
        llm_paused = getattr(guard, "llm_paused", None)
        return not engine.has_llm or (callable(llm_paused) and llm_paused())

    async def _llm_recovery() -> None:
        # Its own task: a slow probe must not delay the sweeper.
        recover = getattr(guard, "recover_llm", None)
        while callable(recover):
            await asyncio.sleep(settings.session_sweep_interval_s)
            try:
                await recover()
            except Exception as e:  # noqa: BLE001 - keep the loop alive
                log_event(logger, "web.llm_recovery_error", error_code=type(e).__name__)

    async def _sweeper() -> None:
        while True:
            await asyncio.sleep(settings.session_sweep_interval_s)
            n = store.sweep()
            if n:
                log_event(logger, "session.expired_swept")
            if harness is not None:
                harness.prune()

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        tasks = [asyncio.create_task(_sweeper()), asyncio.create_task(_llm_recovery())]
        # Feedback -> GitHub issue: publish / retry the local queue in the
        # background (app.storage.feedback_issues).
        publish_loop = getattr(storage.feedback_sink, "run", None)
        if callable(publish_loop):
            tasks.append(asyncio.create_task(publish_loop()))
        log_event(logger, "app.started")
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            store.wipe_all()
            close_sink = getattr(storage.feedback_sink, "aclose", None)
            if callable(close_sink):
                await close_sink()
            if owned_llm is not None:
                await owned_llm.aclose()
            storage.close()
            log_event(logger, "app.stopped")

    app = FastAPI(
        title="pheni",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.commit = commit
    app.state.version = version
    app.state.sessions = store
    app.state.engine = engine
    app.state.storage = storage
    app.state.guard = guard
    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")

    @app.middleware("http")
    async def security_headers(request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Tells app.js that a 5xx is a page of this app (busy, maintenance) and
        # not the reverse proxy's, which must not replace the member's text.
        response.headers[APP_PAGE_HEADER] = "1"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = CSP
        response.headers["Permissions-Policy"] = "interest-cohort=(), browsing-topics=()"
        return response

    # ------------------------------------------------------------ rendering

    def render(
        request: Request,
        view: str,
        *,
        lang: str,
        sid: str | None = None,
        reply: Reply | None = None,
        error: str | None = None,
        notice: str | None = None,
        status: int = 200,
        cookie: Callable[[Response], None] | None = None,
        draft: str | None = None,
        service_status: str | None = None,
        show_guide: bool = False,
    ) -> Response:
        transcript: list[tuple[str, str]] = []
        if sid is not None and reply is not None and reply.state == State.CLARIFY:
            with contextlib.suppress(SessionNotFound):
                transcript = [
                    (m.role, m.text)
                    for m in store.messages(sid)
                    if m.role in (ROLE_MEMBER, ROLE_ASSISTANT)
                ]
        lang = engine.pick_lang(lang)
        ctx = {
            **common,
            "t": locales[lang],
            "lang": lang,
            "categories": engine.categories_for(lang).items,
            "view": view,
            "reply": reply,
            "flow": reply.flow.value if reply is not None and reply.flow else None,
            "error": error,
            "notice": notice,
            "transcript": transcript,
            # Text the member typed, given back after a guard rejection.
            "draft": draft,
            "intake_paused": intake_paused(),
            "site_urls": _site_urls(settings, request.headers.get("host")),
            "service_status": service_status,
            # "How it works / your data" dialog over the entry choice: once
            # right after the access code, or when the member asks (?guide=1).
            "show_guide": show_guide and view == View.CHOOSE_ENTRY.value,
            "all_t": [locales[x] for x in languages],
            "csrf_field": CSRF_FIELD,
            # The start page (also with an admitted session behind it) posts
            # /start and /lang, which take the start token.
            "csrf": csrf.session_token(sid)
            if sid and view not in _START_VIEWS
            else csrf.start_token(),
        }
        partial = request.headers.get("hx-request") == "true"
        response = templates.TemplateResponse(
            request, "_main.html" if partial else "page.html", ctx, status_code=status
        )
        if cookie is not None:
            cookie(response)
        return response

    def render_start(
        request: Request,
        *,
        lang: str | None = None,
        notice: str | None = None,
        error: str | None = None,
        status: int = 200,
        clear_cookie: bool = False,
        draft: str | None = None,
        show_guide: bool = False,
    ) -> Response:
        clear = clear_cookie and request.cookies.get(SESSION_COOKIE) is not None
        return render(
            request,
            View.CHOOSE_ENTRY.value,
            lang=lang or request_lang(request),
            notice=notice,
            error=error,
            status=status,
            cookie=(lambda r: clear_session_cookie(r, secure=secure)) if clear else None,
            draft=draft,
            show_guide=show_guide,
        )

    def render_reply(
        request: Request,
        sid: str,
        reply: Reply,
        *,
        show_guide: bool = False,
        notice_code: str | None = None,
        form: FormData | None = None,
        next_sid: str | None = None,
    ) -> Response:
        """``notice_code``: a guard notice (paused / read-only) for the entry
        choice. ``form``: the form just posted, given back with an error.
        ``next_sid``: the session that follows an ended one."""
        error = errors(reply.lang).get(reply.error.value) if reply.error else None
        # The model gave no result: nothing was accepted, the text goes back.
        refused = reply.view == View.UNAVAILABLE
        if reply.state == State.START:
            # Admitted, entry not chosen yet: the page follows the language
            # switch; /start gives the session the language shown.
            lang = request_lang(request)
            return render(
                request,
                reply.view.value,
                lang=lang,
                sid=sid,
                reply=reply,
                notice=errors(lang).get(notice_code) if notice_code else None,
                show_guide=show_guide,
                status=503 if refused else 200,
            )
        if reply.ended:

            def replace_cookie(r: Response) -> None:
                if next_sid is not None:
                    set_session_cookie(r, next_sid, secure=secure)
                else:
                    clear_session_cookie(r, secure=secure)

            return render(
                request,
                reply.view.value,
                lang=reply.lang,
                reply=reply,
                error=error,
                cookie=replace_cookie,
                draft=typed_text(form) if form is not None and refused else None,
            )
        # The model judged the last message unrelated: say it is not answered
        # here, above the next question (a fixed text, not model output).
        notice = off_topic_text(reply.lang, "llm_notice") if reply.off_topic else None
        given_back = form if form is not None and (reply.error or refused) else None
        return render(
            request,
            _view_of(reply),
            lang=reply.lang,
            sid=sid,
            reply=reply,
            error=error,
            notice=notice,
            draft=typed_text(given_back) if given_back is not None else None,
            status=503 if refused and not reply.session_limit else 200,
        )

    def expired(request: Request, form: FormData | None = None) -> Response:
        """``form``: just posted into the dead session; its text goes back to
        the member in this response and nowhere else."""
        log_event(logger, "web.session_missing")
        lang = request_lang(request)
        return render_start(
            request,
            lang=lang,
            notice=locales[lang]["expired"]["notice"],
            clear_cookie=True,
            draft=typed_text(form) if form is not None else None,
        )

    # ------------------------------------------------------------ input

    async def read_form(request: Request) -> FormData:
        length = request.headers.get("content-length")
        if length is not None and (not length.isdigit() or int(length) > MAX_FORM_BYTES):
            raise _BadForm("WEB_TOO_LARGE", 413)
        try:
            form = await request.form(max_files=0, max_fields=16)
        except Exception as e:
            raise _BadForm("WEB_BAD_REQUEST") from e
        return form

    def field_str(form: FormData, name: str) -> str:
        value = form.get(name)
        return normalize_newlines(value) if isinstance(value, str) else ""

    def typed_text(form: FormData) -> str | None:
        """What the member typed (one of these per form), to give back."""
        for name in ("text", "note"):
            if value := clean_draft(field_str(form, name)):
                return value
        return None

    def guard_rejected(request: Request, decision: GuardDecision, form: FormData) -> Response:
        """Render a guard rejection: special page, ended session, or current view + message."""
        code = decision.error_code or "WEB_BAD_REQUEST"
        log_event(logger, "web.guard_rejected", error_code=code)
        sid = request.cookies.get(SESSION_COOKIE)
        lang = current_lang(request)
        message = errors(lang).get(code)
        if message is not None:
            message = message.replace("{max}", str(engine.limits.max_input_chars))
        draft = None
        if decision.keep_draft:
            draft = typed_text(form)
        if decision.view == ACCESS_VIEW:
            # Never the submitted code: POST /access passes an empty form here,
            # and typed_text() reads the conversation fields only. Those come
            # from a page whose session has expired or ended meanwhile.
            stale = bool(sid) and not is_live(sid or "")
            if stale or request.method == "GET":
                message = None  # first visit / expired session: no error, just the page
            return render(
                request,
                ACCESS_VIEW,
                lang=lang,
                error=message,
                notice=locales[engine.pick_lang(lang)]["expired"]["notice"] if stale else None,
                draft=typed_text(form),
                status=decision.status_code,
                cookie=(lambda r: clear_session_cookie(r, secure=secure)) if stale else None,
            )
        if decision.view is not None:
            return render(
                request, decision.view, lang=lang, draft=draft, status=decision.status_code
            )
        if sid and is_live(sid):
            if decision.end_session:
                end_session(sid)
                return render(
                    request,
                    View.ENDED.value,
                    lang=lang,
                    error=with_back(message, lang, None),
                    status=decision.status_code,
                    cookie=lambda r: clear_session_cookie(r, secure=secure),
                )
            with contextlib.suppress(SessionNotFound):
                reply = engine.view(sid)
                return render(
                    request,
                    _view_of(reply),
                    lang=reply.lang,
                    sid=sid,
                    reply=reply,
                    error=with_back(message, lang, reply),
                    draft=draft,
                    status=decision.status_code,
                )
        return render_start(
            request,
            error=with_back(message, lang, None),
            status=decision.status_code,
            draft=draft,
        )

    async def preflight(
        request: Request, action: Action
    ) -> tuple[FormData, Response | None, GuardDecision | None]:
        """Size, origin and guard checks shared by every POST.

        Origin first: a cross-site request must not move any guard counter.
        An allowed decision may carry a lease the caller must release.
        """
        form = await read_form(request)
        if not same_origin(request):
            log_event(logger, "web.csrf_rejected", error_code="WEB_CROSS_SITE")
            return (
                form,
                render_start(request, error=errors(current_lang(request))["WEB_CSRF"], status=403),
                None,
            )
        decision = await guard.check(request, action)
        if not decision.allowed:
            return form, guard_rejected(request, decision, form), None
        return form, None, decision

    def release(decision: GuardDecision | None) -> None:
        if decision is not None and decision.lease is not None:
            decision.lease.release()

    async def session_event(
        request: Request, action: Action, make_event: Callable[[FormData], Event | None]
    ) -> Response:
        try:
            form, rejected, decision = await preflight(request, action)
        except _BadForm as e:
            log_event(logger, "web.bad_form", error_code=e.code)
            return render_start(
                request, error=errors(current_lang(request))[e.code], status=e.status
            )
        if rejected is not None:
            return rejected
        try:
            return await _session_event(request, form, decision, make_event)
        finally:
            release(decision)

    async def _session_event(
        request: Request,
        form: FormData,
        decision: GuardDecision | None,
        make_event: Callable[[FormData], Event | None],
    ) -> Response:
        sid = request.cookies.get(SESSION_COOKIE)
        if not sid:
            return expired(request, form)
        try:
            if not csrf.check_session(sid, field_str(form, CSRF_FIELD)):
                log_event(logger, "web.csrf_rejected", error_code="WEB_CSRF")
                reply = engine.view(sid)
                return render(
                    request,
                    _view_of(reply),
                    lang=reply.lang,
                    sid=sid,
                    reply=reply,
                    error=errors(reply.lang)["WEB_CSRF"],
                    status=403,
                )
            event = make_event(form)
            if event is None:
                reply = engine.view(sid)
                return render(
                    request,
                    _view_of(reply),
                    lang=reply.lang,
                    sid=sid,
                    reply=reply,
                    error=errors(reply.lang)["WEB_BAD_REQUEST"],
                    status=400,
                )
            lease = decision.lease if decision is not None else None
            if lease is not None and not await lease.acquire():
                # Waited too long for an LLM slot.
                return render(
                    request,
                    "busy",
                    lang=current_lang(request),
                    draft=typed_text(form),
                    status=503,
                )
            admission = store.admission(sid)
            reply = await engine.handle(sid, event)
        except SessionNotFound:
            return expired(request, form)
        if reply.ended and harness is not None:
            harness.forget_session(sid)
        next_sid = None
        if reply.ended and reply.view in _FINISHED_VIEWS:
            next_sid = fresh_admitted(admission, reply.lang)
        return render_reply(request, sid, reply, form=form, next_sid=next_sid)

    # ------------------------------------------------------------ routes

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> Response:
        decision = await guard.check(request, "view")
        release(decision)
        if not decision.allowed:
            return guard_rejected(request, decision, FormData())
        # The "how it works / your data" link on the entry choice. A fixed
        # flag, never member text; any other value is ignored.
        show_guide = request.query_params.get("guide") == "1"
        sid = request.cookies.get(SESSION_COOKIE)
        if not sid:
            notice = None
            if decision.notice_code:
                notice = errors(request_lang(request)).get(decision.notice_code)
            return render_start(request, notice=notice, show_guide=show_guide)
        try:
            reply = engine.view(sid)
        except SessionNotFound:
            return expired(request)
        return render_reply(
            request, sid, reply, show_guide=show_guide, notice_code=decision.notice_code
        )

    @app.post("/start")
    async def start(request: Request) -> Response:
        try:
            form, rejected, decision = await preflight(request, "start")
        except _BadForm as e:
            log_event(logger, "web.bad_form", error_code=e.code)
            return render_start(
                request, error=errors(current_lang(request))[e.code], status=e.status
            )
        if rejected is not None:
            return rejected
        release(decision)  # starting a session never calls the LLM
        if not csrf.check_start(field_str(form, CSRF_FIELD)):
            log_event(logger, "web.csrf_rejected", error_code="WEB_CSRF")
            return render_start(
                request, error=errors(request_lang(request))["WEB_CSRF"], status=403
            )
        # The language the start page was shown in (hidden field), else the
        # same fallback the page itself used.
        lang = field_str(form, "lang")
        if lang not in languages:
            lang = request_lang(request)
        entry = field_str(form, "entry")
        if entry not in _ENTRIES:
            return render_start(
                request, lang=lang, error=errors(lang)["WEB_BAD_REQUEST"], status=400
            )
        old = request.cookies.get(SESSION_COOKIE)
        admitted = bool(old) and is_admitted(old or "")
        admission = store.admission(old or "")
        if old:
            end_session(old)  # one live session per browser
        sid, _ = engine.start(lang)
        if admitted:
            store.admit(sid, admission)  # a fresh session id; the admission carries over
        reply = await engine.handle(sid, ChooseEntry(entry))  # type: ignore[arg-type]
        response = render_reply(request, sid, reply)
        set_session_cookie(response, sid, secure=secure)
        return response

    @app.post("/access")
    async def access(request: Request) -> Response:
        """The shared access code. The guard checks it (POST field ``code``);
        this route never reads, logs or echoes it."""
        try:
            form = await read_form(request)
        except _BadForm as e:
            log_event(logger, "web.bad_form", error_code=e.code)
            return render(
                request,
                ACCESS_VIEW,
                lang=request_lang(request),
                error=errors(request_lang(request))[e.code],
                status=e.status,
            )
        lang = field_str(form, "lang")
        if lang not in languages:
            lang = request_lang(request)
        # Origin and CSRF before the guard: a forged post must not use up
        # the access-code attempt window.
        if not same_origin(request) or not csrf.check_start(field_str(form, CSRF_FIELD)):
            log_event(logger, "web.csrf_rejected", error_code="WEB_CSRF")
            return render(
                request, ACCESS_VIEW, lang=lang, error=errors(lang)["WEB_CSRF"], status=403
            )
        decision = await guard.check(request, "access")
        release(decision)
        if not decision.allowed:
            return guard_rejected(request, decision, FormData())
        old = request.cookies.get(SESSION_COOKIE)
        if old:
            end_session(old)
        sid, reply = engine.start(lang)
        store.admit(sid, decision.admission)
        # Admitted: the entry choice with the usage / data notice on top, this
        # once (a reload or the close button is a plain GET / without it).
        response = render(
            request,
            reply.view.value,
            lang=lang,
            sid=sid,
            reply=reply,
            notice=errors(lang).get(decision.notice_code) if decision.notice_code else None,
            show_guide=True,
        )
        set_session_cookie(response, sid, secure=secure)
        return response

    @app.post("/lang")
    async def switch_lang(request: Request) -> Response:
        try:
            form, rejected, decision = await preflight(request, "lang")
        except _BadForm as e:
            log_event(logger, "web.bad_form", error_code=e.code)
            return render_start(
                request, error=errors(request_lang(request))[e.code], status=e.status
            )
        if rejected is not None:
            return rejected
        release(decision)
        if not csrf.check_start(field_str(form, CSRF_FIELD)):
            log_event(logger, "web.csrf_rejected", error_code="WEB_CSRF")
            return render_start(
                request, error=errors(request_lang(request))["WEB_CSRF"], status=403
            )
        lang = field_str(form, "lang")
        if lang not in languages:
            return render_start(
                request, error=errors(request_lang(request))["WEB_BAD_REQUEST"], status=400
            )
        log_event(logger, "web.lang_switched")
        # Full page (not an htmx swap): <html lang>, header and footer change too.
        response = RedirectResponse("/", status_code=303)
        set_lang_cookie(response, lang, allowed=languages, secure=secure)
        return response

    @app.post("/message")
    async def message(request: Request) -> Response:
        return await session_event(
            request, "message", lambda f: MemberMessage(field_str(f, "text"))
        )

    def _confirm_event(form: FormData) -> Event | None:
        action = field_str(form, "action")
        if action not in _CONFIRM_ACTIONS:
            return None
        note = field_str(form, "note").strip() if action == "revise" else ""
        keep_maternity = False
        if action == "confirm":
            # Radio on the confirm form when a maternity variant is offered;
            # absent (no choice shown, or an old page) means generalised.
            variant = field_str(form, "variant") or VARIANT_GENERAL
            if variant not in _VARIANTS:
                return None
            keep_maternity = variant == VARIANT_MATERNITY
        return ConfirmDecision(
            action=action,  # type: ignore[arg-type]
            note=note,
            keep_maternity=keep_maternity,
        )

    @app.post("/confirm")
    async def confirm(request: Request) -> Response:
        return await session_event(request, "confirm", _confirm_event)

    @app.post("/ticket")
    async def ticket(request: Request) -> Response:
        return await session_event(request, "ticket", lambda f: TicketQuery(field_str(f, "ticket")))

    @app.post("/abandon")
    async def abandon(request: Request) -> Response:
        return await session_event(request, "abandon", lambda f: Abandon())

    @app.get("/status", response_class=HTMLResponse)
    async def status(request: Request) -> Response:
        """Service state for members; deliberately no counts of any kind."""
        state = harness.status() if harness is not None else "ok"
        lang = request_lang(request)
        if "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"status": state, "commit": commit})
        return render(
            request,
            "service_status",
            lang=lang,
            notice=None,
            status=200,
            service_status=state,
        )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "commit": commit, "version": version}

    @app.exception_handler(Exception)
    async def on_error(request: Request, exc: Exception) -> Response:
        log_event(logger, "web.unhandled", error_code=type(exc).__name__, level=logging.ERROR)
        lang = engine.default_lang
        with contextlib.suppress(Exception):
            lang = current_lang(request)
        return render(request, "error", lang=lang, error=errors(lang)["WEB_INTERNAL"], status=500)

    return app

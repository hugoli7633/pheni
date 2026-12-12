"""FastAPI application: server-rendered pages (Jinja2) progressively enhanced with HTMX.

Routes (no conversation text ever goes into a URL, a cookie or a log):

    GET  /          current view of this browser's session, or the start page
    POST /start     pick 意見 / 進捗 / フィードバック; creates the session + cookie
    POST /message   INTAKE / CLARIFY / FEEDBACK free text
    POST /form      degraded static form (member-written summary + category)
    POST /confirm   confirm / revise (with note) / abandon
    POST /ticket    ticket status lookup (no LLM)
    POST /abandon   end the session now and wipe it
    GET  /healthz

Every POST passes the Guard hook (:mod:`app.web.guard_hook`; P1 allows all),
a same-origin check and a CSRF token before the task engine sees it. Without
JavaScript the forms post normally and get a full page; with HTMX only
``<main>`` is swapped.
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
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from starlette.datastructures import FormData

from app.config import Settings, load_settings
from app.llm.client import LLMClient
from app.logs import log_event
from app.storage.submit_hook import StorageBackend, build_storage
from app.task import (
    Abandon,
    ChooseEntry,
    ConfirmDecision,
    Event,
    JsonLLM,
    MemberMessage,
    Reply,
    SessionNotFound,
    State,
    StaticFormInput,
    TicketQuery,
    View,
    build_engine,
)
from app.task.machine import ROLE_ASSISTANT, ROLE_MEMBER
from app.task.session_store import InMemorySessionStore
from app.version import resolve_commit_hash, short
from app.web.guard_hook import Action, AllowAll, Guard
from app.web.i18n import load_locale
from app.web.security import (
    CSRF_FIELD,
    SESSION_COOKIE,
    CsrfProtector,
    clear_session_cookie,
    same_origin,
    set_session_cookie,
)

logger = logging.getLogger("app.web")

WEB_DIR = Path(__file__).resolve().parent
MAX_FORM_BYTES = 32 * 1024
_ENTRIES = ("opinion", "status", "feedback")
_CONFIRM_ACTIONS = ("confirm", "revise", "abandon")

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)

# Sentinel: "build the LLM client from settings" (None means: run without LLM).
_FROM_SETTINGS: Any = object()


def _commit_html(commit: str, source_url: str | None) -> str:
    label = f"<code>{html.escape(short(commit))}</code>"
    if source_url and source_url.startswith("https://") and commit != "unknown":
        href = html.escape(f"{source_url.rstrip('/')}/commit/{commit}", quote=True)
        return f'<a href="{href}" title="{html.escape(commit)}">{label}</a>'
    return label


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
    engine = build_engine(
        settings,
        store,
        llm=llm,
        submit_hook=storage.submit_hook,
        status_lookup=storage.status_lookup,
    )
    guard = guard or AllowAll()
    csrf = csrf or CsrfProtector()
    secure = settings.web.cookie_secure
    t = load_locale(settings.lang)
    templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))
    common: dict[str, Any] = {
        "t": t,
        "commit_html": Markup(_commit_html(commit, settings.source_url)),  # noqa: S704 - escaped above
        "dev_banner": storage.dev_fake,
        "categories": engine.categories.items,
        "limits": engine.limits,
    }

    async def _sweeper() -> None:
        while True:
            await asyncio.sleep(settings.session_sweep_interval_s)
            n = store.sweep()
            if n:
                log_event(logger, "session.expired_swept")

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(_sweeper())
        log_event(logger, "app.started")
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            store.wipe_all()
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
    app.state.sessions = store
    app.state.engine = engine
    app.state.storage = storage
    app.state.guard = guard
    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")

    @app.middleware("http")
    async def security_headers(request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = CSP
        response.headers["Permissions-Policy"] = "interest-cohort=(), browsing-topics=()"
        return response

    # ------------------------------------------------------------ rendering

    def render(
        request: Request,
        view: str,
        *,
        sid: str | None = None,
        reply: Reply | None = None,
        error: str | None = None,
        notice: str | None = None,
        status: int = 200,
        cookie: Callable[[Response], None] | None = None,
    ) -> Response:
        transcript: list[tuple[str, str]] = []
        if sid is not None and reply is not None and reply.state == State.CLARIFY:
            with contextlib.suppress(SessionNotFound):
                transcript = [
                    (m.role, m.text)
                    for m in store.messages(sid)
                    if m.role in (ROLE_MEMBER, ROLE_ASSISTANT)
                ]
        ctx = {
            **common,
            "view": view,
            "reply": reply,
            "flow": reply.flow.value if reply is not None and reply.flow else None,
            "error": error,
            "notice": notice,
            "transcript": transcript,
            "csrf_field": CSRF_FIELD,
            "csrf": csrf.session_token(sid) if sid else csrf.start_token(),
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
        notice: str | None = None,
        error: str | None = None,
        status: int = 200,
        clear_cookie: bool = False,
    ) -> Response:
        clear = clear_cookie and request.cookies.get(SESSION_COOKIE) is not None
        return render(
            request,
            View.CHOOSE_ENTRY.value,
            notice=notice,
            error=error,
            status=status,
            cookie=(lambda r: clear_session_cookie(r, secure=secure)) if clear else None,
        )

    def render_reply(request: Request, sid: str, reply: Reply) -> Response:
        view = reply.view.value
        # Reloaded while another request of this session is mid-LLM-call.
        if reply.state in (State.CATEGORIZE, State.SUBMIT) or (
            reply.state == State.ANONYMIZE and not reply.degraded
        ):
            view = "processing"
        error = t["errors"].get(reply.error.value) if reply.error else None
        if reply.ended:
            return render(
                request,
                view,
                reply=reply,
                error=error,
                cookie=lambda r: clear_session_cookie(r, secure=secure),
            )
        return render(request, view, sid=sid, reply=reply, error=error)

    def expired(request: Request) -> Response:
        log_event(logger, "web.session_missing")
        return render_start(request, notice=t["expired"]["notice"], clear_cookie=True)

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
        return value if isinstance(value, str) else ""

    async def preflight(request: Request, action: Action) -> tuple[FormData, Response | None]:
        """Guard, origin and size checks shared by every POST."""
        form = await read_form(request)
        decision = await guard.check(request, action)
        if not decision.allowed:
            code = decision.error_code or "WEB_BAD_REQUEST"
            log_event(logger, "web.guard_rejected", error_code=code)
            return form, render_start(
                request, error=t["errors"].get(code), status=decision.status_code
            )
        if not same_origin(request):
            log_event(logger, "web.csrf_rejected", error_code="WEB_CROSS_SITE")
            return form, render_start(request, error=t["errors"]["WEB_CSRF"], status=403)
        return form, None

    async def session_event(
        request: Request, action: Action, make_event: Callable[[FormData], Event | None]
    ) -> Response:
        try:
            form, rejected = await preflight(request, action)
        except _BadForm as e:
            log_event(logger, "web.bad_form", error_code=e.code)
            return render_start(request, error=t["errors"][e.code], status=e.status)
        if rejected is not None:
            return rejected
        sid = request.cookies.get(SESSION_COOKIE)
        if not sid:
            return expired(request)
        try:
            if not csrf.check_session(sid, field_str(form, CSRF_FIELD)):
                log_event(logger, "web.csrf_rejected", error_code="WEB_CSRF")
                reply = engine.view(sid)
                return render(
                    request,
                    reply.view.value,
                    sid=sid,
                    reply=reply,
                    error=t["errors"]["WEB_CSRF"],
                    status=403,
                )
            event = make_event(form)
            if event is None:
                reply = engine.view(sid)
                return render(
                    request,
                    reply.view.value,
                    sid=sid,
                    reply=reply,
                    error=t["errors"]["WEB_BAD_REQUEST"],
                    status=400,
                )
            reply = await engine.handle(sid, event)
        except SessionNotFound:
            return expired(request)
        return render_reply(request, sid, reply)

    # ------------------------------------------------------------ routes

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> Response:
        sid = request.cookies.get(SESSION_COOKIE)
        if not sid:
            return render_start(request)
        try:
            reply = engine.view(sid)
        except SessionNotFound:
            return expired(request)
        return render_reply(request, sid, reply)

    @app.post("/start")
    async def start(request: Request) -> Response:
        try:
            form, rejected = await preflight(request, "start")
        except _BadForm as e:
            log_event(logger, "web.bad_form", error_code=e.code)
            return render_start(request, error=t["errors"][e.code], status=e.status)
        if rejected is not None:
            return rejected
        if not csrf.check_start(field_str(form, CSRF_FIELD)):
            log_event(logger, "web.csrf_rejected", error_code="WEB_CSRF")
            return render_start(request, error=t["errors"]["WEB_CSRF"], status=403)
        entry = field_str(form, "entry")
        if entry not in _ENTRIES:
            return render_start(request, error=t["errors"]["WEB_BAD_REQUEST"], status=400)
        old = request.cookies.get(SESSION_COOKIE)
        if old:
            engine.end(old)  # one live session per browser
        sid, _ = engine.start()
        reply = await engine.handle(sid, ChooseEntry(entry))  # type: ignore[arg-type]
        response = render_reply(request, sid, reply)
        set_session_cookie(response, sid, secure=secure)
        return response

    @app.post("/message")
    async def message(request: Request) -> Response:
        return await session_event(
            request, "message", lambda f: MemberMessage(field_str(f, "text"))
        )

    @app.post("/form")
    async def static_form(request: Request) -> Response:
        return await session_event(
            request,
            "static_form",
            lambda f: StaticFormInput(
                summary=field_str(f, "summary"), category=field_str(f, "category") or None
            ),
        )

    def _confirm_event(form: FormData) -> Event | None:
        action = field_str(form, "action")
        if action not in _CONFIRM_ACTIONS:
            return None
        note = field_str(form, "note").strip() if action == "revise" else ""
        return ConfirmDecision(action=action, note=note)  # type: ignore[arg-type]

    @app.post("/confirm")
    async def confirm(request: Request) -> Response:
        return await session_event(request, "confirm", _confirm_event)

    @app.post("/ticket")
    async def ticket(request: Request) -> Response:
        return await session_event(request, "ticket", lambda f: TicketQuery(field_str(f, "ticket")))

    @app.post("/abandon")
    async def abandon(request: Request) -> Response:
        return await session_event(request, "abandon", lambda f: Abandon())

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "commit": commit}

    @app.exception_handler(Exception)
    async def on_error(request: Request, exc: Exception) -> Response:
        log_event(logger, "web.unhandled", error_code=type(exc).__name__, level=logging.ERROR)
        return render(request, "error", error=t["errors"]["WEB_INTERNAL"], status=500)

    return app

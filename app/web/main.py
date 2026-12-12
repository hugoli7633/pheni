"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
from collections.abc import AsyncIterator

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from app.config import Settings, load_settings
from app.logs import log_event
from app.task.session_store import InMemorySessionStore
from app.version import resolve_commit_hash, short

logger = logging.getLogger("app.web")

_PAGE = """<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>フェニ酱</title>
<style>
body {{ font-family: system-ui, sans-serif; max-width: 40rem; margin: 2rem auto;
       padding: 0 1rem; line-height: 1.6; }}
footer {{ margin-top: 3rem; font-size: .85rem; color: #666; }}
code {{ font-family: ui-monospace, monospace; }}
</style>
</head>
<body>
<main>
<h1>フェニ酱</h1>
<p>劳动者过半数代表的意见收集助理。准备中（P0）。</p>
<p>不需要登录，不记录姓名、邮箱或 IP；对话只在内存中，结束即销毁。</p>
</main>
<footer>
<span id="commit">commit {commit_html}</span>
</footer>
</body>
</html>
"""


def _commit_html(commit: str, source_url: str | None) -> str:
    label = f"<code>{html.escape(short(commit))}</code>"
    if source_url and source_url.startswith("https://") and commit != "unknown":
        href = html.escape(f"{source_url.rstrip('/')}/commit/{commit}", quote=True)
        return f'<a href="{href}" title="{html.escape(commit)}">{label}</a>'
    return label


def create_app(
    settings: Settings | None = None,
    session_store: InMemorySessionStore | None = None,
) -> FastAPI:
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
    page = _PAGE.format(commit_html=_commit_html(commit, settings.source_url))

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

    @app.middleware("http")
    async def no_store(request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return page

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "commit": commit}

    return app

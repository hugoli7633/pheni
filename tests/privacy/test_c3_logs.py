"""Constraint 3 (and 1): logs hold only event type, duration, error code.

Never conversation content, never IPs, never request paths or headers.
"""

from __future__ import annotations

import io
import logging
import re

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.logs import PrivacyFilter, configure_logging, log_event
from app.web.main import create_app

from ._util import LOG_TIME_RE

SECRET = "上司の田中さんに毎日残業を強要されています secret-content-7f3a"
SECRET_ASCII = "my boss shouts at me secret-content-91be"
IPV4 = "203.0.113.77"
IPV6 = "2001:db8::beef"
LINE_RE = re.compile(
    rf"^{LOG_TIME_RE} (?:DEBUG|INFO|WARNING|ERROR|CRITICAL) [\w.]+ "
    r"event=[a-z][a-z0-9_.]*(?: duration_ms=[0-9.]+)?(?: error_code=[A-Za-z][A-Za-z0-9_]*)?$"
)


@pytest.fixture
def captured():
    stream = io.StringIO()
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    saved_access = logging.getLogger("uvicorn.access").disabled
    configure_logging(level=logging.DEBUG, stream=stream)
    try:
        yield stream
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in saved[0]:
            root.addHandler(h)
        root.setLevel(saved[1])
        logging.getLogger("uvicorn.access").disabled = saved_access


def assert_clean(output: str) -> None:
    assert output, "expected some log output"
    for needle in (SECRET, "secret-content", "田中", IPV4, IPV6, "beef", "/chat?"):
        assert needle not in output, f"{needle!r} leaked into logs"
    for line in output.splitlines():
        assert LINE_RE.match(line), f"log line has fields beyond event/duration/error: {line!r}"


def test_free_text_and_args_are_dropped(captured):
    lg = logging.getLogger("app.anything")
    lg.info("member said %s from %s", SECRET, IPV4)
    lg.warning(SECRET)
    lg.error("ip=%s", IPV6, extra={"client": IPV4, "body": SECRET})
    assert_clean(captured.getvalue())


def test_exceptions_reduced_to_error_code(captured):
    lg = logging.getLogger("app.anything")
    try:
        raise ValueError(SECRET + " " + IPV4)
    except ValueError:
        lg.exception("failed handling %s", SECRET)
    out = captured.getvalue()
    assert_clean(out)
    assert "error_code=ValueError" in out
    assert "Traceback" not in out


def test_structured_event_fields_are_validated(captured):
    lg = logging.getLogger("app.anything")
    log_event(lg, "llm.completion_ok", duration_ms=12.34)
    log_event(lg, SECRET, error_code=IPV4)  # misuse: content passed as event/code
    log_event(lg, IPV4, error_code=SECRET)
    log_event(lg, "x.y", duration_ms=SECRET)  # type: ignore[arg-type]
    out = captured.getvalue()
    assert_clean(out)
    assert "event=llm.completion_ok duration_ms=12.3" in out
    assert "event=log.invalid_event error_code=INVALID_CODE" in out


def test_third_party_loggers_are_filtered(captured):
    # uvicorn's access logger formats client address, method, path, status.
    logging.getLogger("uvicorn.access").disabled = False
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', f"{IPV4}:5555", "POST", "/chat?msg=" + SECRET, "1.1", 200
    )
    logging.getLogger("uvicorn.error").error("bad request from %s: %s", IPV6, SECRET)
    logging.getLogger("httpx").warning("HTTP Request: POST http://%s %s", IPV4, SECRET)
    assert_clean(captured.getvalue())


def test_configure_logging_filters_every_handler_and_disables_access_log(captured):
    root = logging.getLogger()
    assert root.handlers
    for h in root.handlers:
        if type(h).__module__.startswith("_pytest"):
            continue  # pytest's own capture handlers, not present in production
        assert any(isinstance(f, PrivacyFilter) for f in h.filters)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        assert lg.handlers == [], f"{name} has its own unfiltered handler"
        assert lg.propagate
    assert logging.getLogger("uvicorn.access").disabled


def test_http_requests_do_not_log_ip_or_content(captured):
    app = create_app(Settings(commit_sha="0123456789abcdef"))
    headers = {"X-Forwarded-For": IPV4, "X-Real-IP": IPV6, "User-Agent": SECRET_ASCII}
    with TestClient(app, client=(IPV4, 4242)) as client:
        client.get("/", headers=headers)
        client.get("/chat?msg=x", headers=headers)
        client.get("/healthz", headers=headers)
    assert_clean(captured.getvalue())


def test_app_entrypoint_disables_access_log():
    import inspect

    import app.__main__ as entry

    src = inspect.getsource(entry.main)
    assert "access_log=False" in src
    assert "log_config=None" in src
    assert "configure_logging()" in src

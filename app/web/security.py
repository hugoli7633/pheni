"""Session cookie and CSRF protection for the web layer.

* The session cookie carries only the random session id: HttpOnly,
  SameSite=Strict, Secure (configurable for plain-HTTP localhost), Path=/,
  no Max-Age (a browser-session cookie; the server forgets the session after
  idle / max-age anyway).
* The optional language cookie carries only "ja" or "zh": it is set when
  the member presses the language switch on the start page, so the choice
  survives a reload before a session exists. Same attributes as the session
  cookie (browser-session only, no Max-Age). It holds nothing else.
* Every POST must (a) not come from another site according to the browser's
  Origin / Sec-Fetch-Site headers, and (b) carry a CSRF token in the form:
  HMAC(process key, session id) for an existing session, or a short-lived
  HMAC(process key, issue time) for the first POST that starts a session.
  The key is random per process; sessions are in memory, so a restart ends
  both anyway.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections.abc import Callable

from fastapi import Request
from fastapi.responses import Response

SESSION_COOKIE = "pheni_sid"
LANG_COOKIE = "pheni_lang"
CSRF_FIELD = "csrf"
START_TOKEN_TTL_S = 2 * 60 * 60
_SAFE_FETCH_SITES = {"same-origin", "none"}


class CsrfProtector:
    def __init__(self, key: bytes | None = None, clock: Callable[[], float] = time.time) -> None:
        self._key = key or secrets.token_bytes(32)
        self._clock = clock

    def __repr__(self) -> str:
        return "CsrfProtector(<redacted>)"

    def _mac(self, msg: str) -> str:
        return hmac.new(self._key, msg.encode("utf-8"), hashlib.sha256).hexdigest()

    def session_token(self, sid: str) -> str:
        return self._mac("sid:" + sid)

    def start_token(self) -> str:
        issued = str(int(self._clock()))
        return f"{issued}.{self._mac('start:' + issued)}"

    def check_session(self, sid: str, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(self.session_token(sid), token or "")

    def check_start(self, token: str | None) -> bool:
        if not token or "." not in token:
            return False
        issued, mac = token.split(".", 1)
        if not issued.isdigit():
            return False
        if not hmac.compare_digest(self._mac("start:" + issued), mac):
            return False
        age = self._clock() - int(issued)
        return -60 <= age <= START_TOKEN_TTL_S


def same_origin(request: Request) -> bool:
    """Reject requests the browser marks as cross-site.

    Non-browser clients (and old browsers) send neither header; they are
    still subject to the CSRF token and the SameSite=Strict cookie.

    ``Origin: null`` is what a browser sends for a POST from a page with
    ``Referrer-Policy: no-referrer`` (the policy is ``same-origin`` now, but a
    page cached or still open from before may post that way), and also from
    sandboxed frames or ``data:`` pages. It is accepted only together with
    ``Sec-Fetch-Site: same-origin``, which the browser sets and no other site
    can forge.
    """
    site = request.headers.get("sec-fetch-site")
    if site is not None and site not in _SAFE_FETCH_SITES:
        return False
    origin = request.headers.get("origin")
    if origin is not None:
        if origin == "null":
            return site == "same-origin"
        host = request.headers.get("host", "")
        netloc = origin.split("://", 1)[-1]
        if netloc != host:
            return False
    return True


def set_session_cookie(response: Response, sid: str, *, secure: bool) -> None:
    response.set_cookie(
        SESSION_COOKIE, sid, httponly=True, secure=secure, samesite="strict", path="/"
    )


def clear_session_cookie(response: Response, *, secure: bool) -> None:
    response.delete_cookie(
        SESSION_COOKIE, httponly=True, secure=secure, samesite="strict", path="/"
    )


def set_lang_cookie(
    response: Response, lang: str, *, allowed: tuple[str, ...], secure: bool
) -> None:
    if lang not in allowed:  # never echo anything else into a cookie
        raise ValueError("unsupported language")
    response.set_cookie(
        LANG_COOKIE, lang, httponly=True, secure=secure, samesite="strict", path="/"
    )

"""GitHub REST client that can do exactly one thing: open an issue in one repo.

This is the chat service's only network egress besides the local LLM
endpoint (app/llm/). It is used for member feedback about the system, which
the owner decided on 2026-12-16 to publish as public issues after LLM
anonymisation and the member's confirmation. It never talks to an AI.

* Host is fixed to ``api.github.com``; the only request it lets through is
  ``POST /repos/<owner>/<repo>/issues`` for the configured repo (an event hook
  refuses anything else, also a direct absolute-URL request).
* No proxy environment (``trust_env=False``), no redirects.
* The token (a fine-grained PAT for this one repo, Issues read/write) lives
  only in this object. It is never part of a repr, a log line or an exception
  message: failures raise :class:`IssuePublishError`, which carries a fixed
  error code only and is raised outside the ``except`` block, so no httpx
  exception (whose text could mention a header) is chained to it.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

import httpx

API_HOST = "api.github.com"
API_BASE = f"https://{API_HOST}"
API_VERSION = "2022-11-28"
# owner/repo as GitHub allows them (no dots in owners, no "..").
REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9_.-]{1,100}$")
# Fine-grained PATs (github_pat_...) and classic tokens (ghp_...) are both
# plain [A-Za-z0-9_]; anything else (spaces, newlines, quotes) is a paste
# error that could also break the HTTP header.
TOKEN_RE = re.compile(r"^[A-Za-z0-9_]{20,255}$")
_CODE_RE = re.compile(r"^GITHUB_[A-Z0-9_]{1,40}$")


class IssuePublishError(Exception):
    """Creating the issue failed. ``code`` is a fixed constant, safe to log."""

    def __init__(self, code: str) -> None:
        if not _CODE_RE.match(code):
            code = "GITHUB_ERROR"
        super().__init__(code)
        self.code = code


class IssueEgressError(IssuePublishError):
    """A request to anything but the configured repo's issues endpoint."""

    def __init__(self) -> None:
        super().__init__("GITHUB_EGRESS_REFUSED")


def valid_repo(repo: str) -> bool:
    return bool(REPO_RE.match(repo)) and ".." not in repo


def valid_token(token: str) -> bool:
    return bool(TOKEN_RE.match(token))


def redact(text: str, secret: str) -> str:
    """``text`` with every occurrence of ``secret`` (and any GitHub token
    shape) replaced. For text that may have to be shown anyway."""
    if secret:
        text = text.replace(secret, "[REDACTED]")
    return re.sub(r"(github_pat_|gh[pousr]_)[A-Za-z0-9_]+", r"\1[REDACTED]", text)


class GitHubIssueClient:
    """``await create_issue(title, body, labels)``; raises IssuePublishError."""

    def __init__(
        self,
        token: str,
        repo: str,
        *,
        timeout_s: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not valid_repo(repo):
            raise ValueError("invalid repository name (expected owner/repo)")
        if not valid_token(token):
            # No detail: the value must not end up in a message.
            raise ValueError("invalid GitHub token format")
        self._token = token
        self._repo = repo
        self._path = f"/repos/{repo}/issues"
        self.http = httpx.AsyncClient(
            base_url=API_BASE,
            timeout=timeout_s,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": "pheni-feedback",
            },
            event_hooks={"request": [self._check_request]},
        )

    def __repr__(self) -> str:
        return f"GitHubIssueClient(repo={self._repo})"

    async def _check_request(self, request: httpx.Request) -> None:
        url = request.url
        if (
            url.scheme != "https"
            or url.host != API_HOST
            or url.port not in (None, 443)
            or request.method != "POST"
            or url.path != self._path
            or url.query
        ):
            raise IssueEgressError()

    async def create_issue(self, title: str, body: str, labels: Sequence[str]) -> None:
        code: str | None = None
        try:
            response = await self.http.post(
                self._path,
                json={"title": title, "body": body, "labels": list(labels)},
                headers={"Authorization": f"Bearer {self._token}"},
            )
        except IssuePublishError:
            raise
        except httpx.TimeoutException:
            code = "GITHUB_TIMEOUT"
        except httpx.HTTPError:
            code = "GITHUB_NETWORK"
        except Exception:  # noqa: BLE001 - reported as a code only
            code = "GITHUB_ERROR"
        if code is not None:
            # Outside the except block: no __context__ carrying httpx text.
            raise IssuePublishError(code)
        status = response.status_code
        if status != 201:
            raise IssuePublishError(f"GITHUB_HTTP_{status}")

    async def aclose(self) -> None:
        await self.http.aclose()

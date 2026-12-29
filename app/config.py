"""Settings, read from environment variables only (see .env.example).

Static, non-secret tables (limits, categories, announcements) live in config/.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

_TRUE = {"1", "true", "yes", "on"}
# Language tag for prompts/<lang>/ and category labels ("ja", "zh", "zh-TW"...).
LANG_RE = re.compile(r"^[a-z]{2,3}(?:-[A-Za-z]{2,4})?$")
# PHENI_PRIMARY_URL / PHENI_BACKUP_URL: an https origin with a DNS name.
SITE_URL_RE = re.compile(
    r"https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?(?::[1-9][0-9]{0,4})?/?"
)
# Conversation languages a member can pick (UI text, prompts, category labels).
# "zh" is Simplified Chinese.
SUPPORTED_LANGS: tuple[str, ...] = ("ja", "zh")


def _get(env: Mapping[str, str], name: str, default: str) -> str:
    value = env.get(name)
    return default if value is None or value.strip() == "" else value.strip()


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    return float(_get(env, name, str(default)))


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    return int(_get(env, name, str(default)))


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    return _get(env, name, "1" if default else "0").lower() in _TRUE


@dataclass(frozen=True)
class LLMSettings:
    base_url: str = "http://127.0.0.1:11434/v1"
    model: str = "local-model"
    api_key: str = field(default="", repr=False)
    timeout_s: float = 30.0
    max_retries: int = 2
    # "json_schema" (OpenAI structured outputs), "json_object", or "none".
    response_format: str = "json_schema"
    # The endpoint must be loopback / private / tailnet unless this is set.
    # Known hosted-AI providers are refused regardless.
    allow_remote: bool = False


# Member feedback about the system (kind=feedback) is published as a public
# GitHub issue in this repository (owner decision 2026-12-16). Overridable
# with PHENI_FEEDBACK_ISSUE_REPO (a fork).
DEFAULT_FEEDBACK_ISSUE_REPO = "hugoli7633/pheni"
FEEDBACK_ISSUE_LABEL = "member-feedback"


@dataclass(frozen=True)
class FeedbackIssueSettings:
    """Publishing confirmed, anonymised system feedback as GitHub issues.

    ``token`` is a fine-grained PAT for this one repository with Issues
    read/write (PHENI_GITHUB_ISSUE_TOKEN). It is never logged or shown;
    empty means: keep feedback queued locally until a token is configured.
    """

    token: str = field(default="", repr=False)
    repo: str = DEFAULT_FEEDBACK_ISSUE_REPO
    # Issues created per JST day at most; the rest waits in the queue.
    daily_cap: int = 10
    # How often the background task tries to publish the queue. Publishing
    # in batches (not right after the member confirms) also keeps the
    # issue's creation time from pointing at the moment of the visit.
    interval_s: float = 3600.0


@dataclass(frozen=True)
class StorageSettings:
    """Where confirmed summaries and the ticket index live."""

    data_dir: Path = Path("data")
    # Dev only: keep submissions in an in-memory fake instead of writing to
    # disk. The UI shows a DEV banner while this is on.
    dev_fake: bool = False
    feedback_issues: FeedbackIssueSettings = field(default_factory=FeedbackIssueSettings)


@dataclass(frozen=True)
class WebSettings:
    # Secure flag on the session cookie. Turn off only for plain-HTTP local
    # development (http://127.0.0.1); production is served over HTTPS.
    cookie_secure: bool = True
    # The two addresses members can use (deploy/edge/README.md), as origins:
    # the self-hosted entry and Tailscale Funnel. Both or neither; the pages
    # name them and describe the way through the entry server only when set.
    primary_url: str | None = None
    backup_url: str | None = None


# The public repository (code and prompts). Linked from the footer of every
# page, with the deployed commit; PHENI_SOURCE_URL overrides it (a fork).
DEFAULT_SOURCE_URL = "https://github.com/hugoli7633/pheni"


@dataclass(frozen=True)
class Settings:
    llm: LLMSettings = field(default_factory=LLMSettings)
    session_idle_ttl_s: float = 600.0
    session_max_age_s: float = 1800.0
    session_sweep_interval_s: float = 30.0
    commit_sha: str | None = None
    source_url: str | None = DEFAULT_SOURCE_URL
    # Default conversation language, used when the member has not picked one
    # and the browser's Accept-Language does not say ja or zh. Each session
    # carries its own language (TaskState.lang).
    lang: str = "ja"
    # None = storage not configured (only when Settings is built in code, e.g.
    # tests): the app then uses the in-memory fake and shows the DEV banner.
    # load_settings() always fills this in.
    storage: StorageSettings | None = None
    web: WebSettings = field(default_factory=WebSettings)


def _lang(env: Mapping[str, str]) -> str:
    lang = _get(env, "PHENI_LANG", "ja")
    if lang not in SUPPORTED_LANGS:
        raise ValueError(f"PHENI_LANG must be one of {', '.join(SUPPORTED_LANGS)}")
    return lang


def _feedback_issues(env: Mapping[str, str]) -> FeedbackIssueSettings:
    defaults = FeedbackIssueSettings()
    daily_cap = _int(env, "PHENI_FEEDBACK_ISSUE_DAILY_CAP", defaults.daily_cap)
    interval_s = _float(env, "PHENI_FEEDBACK_ISSUE_INTERVAL_S", defaults.interval_s)
    if daily_cap < 0:
        raise ValueError("PHENI_FEEDBACK_ISSUE_DAILY_CAP must be >= 0")
    if not interval_s > 0:
        raise ValueError("PHENI_FEEDBACK_ISSUE_INTERVAL_S must be > 0")
    return FeedbackIssueSettings(
        # Validated (and never echoed) by app.storage.feedback_issues.
        token=env.get("PHENI_GITHUB_ISSUE_TOKEN", "").strip(),
        repo=_get(env, "PHENI_FEEDBACK_ISSUE_REPO", defaults.repo),
        daily_cap=daily_cap,
        interval_s=interval_s,
    )


def _site_url(env: Mapping[str, str], name: str) -> str | None:
    """``https://host`` or ``https://host:port``, nothing else: it is shown on
    pages and used as a link."""
    value = _get(env, name, "")
    if not value:
        return None
    if not SITE_URL_RE.fullmatch(value):
        raise ValueError(f"{name} must look like https://name.example (lower case, no path)")
    return value.rstrip("/")


def _site_urls(env: Mapping[str, str]) -> tuple[str | None, str | None]:
    primary, backup = _site_url(env, "PHENI_PRIMARY_URL"), _site_url(env, "PHENI_BACKUP_URL")
    if (primary is None) != (backup is None) or (primary is not None and primary == backup):
        raise ValueError("set PHENI_PRIMARY_URL and PHENI_BACKUP_URL to two addresses, or neither")
    return primary, backup


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    defaults = LLMSettings()
    primary_url, backup_url = _site_urls(env)
    llm = LLMSettings(
        base_url=_get(env, "PHENI_LLM_BASE_URL", defaults.base_url),
        model=_get(env, "PHENI_LLM_MODEL", defaults.model),
        api_key=env.get("PHENI_LLM_API_KEY", ""),
        timeout_s=_float(env, "PHENI_LLM_TIMEOUT_S", defaults.timeout_s),
        max_retries=_int(env, "PHENI_LLM_MAX_RETRIES", defaults.max_retries),
        response_format=_get(env, "PHENI_LLM_RESPONSE_FORMAT", defaults.response_format),
        allow_remote=_bool(env, "PHENI_LLM_ALLOW_REMOTE", defaults.allow_remote),
    )
    return Settings(
        llm=llm,
        session_idle_ttl_s=_float(env, "PHENI_SESSION_IDLE_TTL_S", 600.0),
        session_max_age_s=_float(env, "PHENI_SESSION_MAX_AGE_S", 1800.0),
        session_sweep_interval_s=_float(env, "PHENI_SESSION_SWEEP_INTERVAL_S", 30.0),
        commit_sha=env.get("PHENI_COMMIT_SHA") or None,
        source_url=env.get("PHENI_SOURCE_URL") or DEFAULT_SOURCE_URL,
        lang=_lang(env),
        storage=StorageSettings(
            data_dir=Path(_get(env, "PHENI_DATA_DIR", "data")),
            dev_fake=_bool(env, "PHENI_DEV_FAKE_STORAGE", False),
            feedback_issues=_feedback_issues(env),
        ),
        web=WebSettings(
            cookie_secure=_bool(env, "PHENI_COOKIE_SECURE", True),
            primary_url=primary_url,
            backup_url=backup_url,
        ),
    )

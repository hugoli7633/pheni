"""Settings, read from environment variables only (see .env.example).

Static, non-secret tables (limits, categories, announcements) live in config/.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

_TRUE = {"1", "true", "yes", "on"}
# Language tag for prompts/<lang>/ and category labels ("ja", "zh", "zh-TW"...).
LANG_RE = re.compile(r"^[a-z]{2,3}(?:-[A-Za-z]{2,4})?$")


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


@dataclass(frozen=True)
class Settings:
    llm: LLMSettings = field(default_factory=LLMSettings)
    session_idle_ttl_s: float = 600.0
    session_max_age_s: float = 1800.0
    session_sweep_interval_s: float = 30.0
    commit_sha: str | None = None
    source_url: str | None = None
    # Conversation language: selects prompts/<lang>/<state>.md (falling back
    # to prompts/<state>.md, which is Japanese) and category labels.
    lang: str = "ja"


def _lang(env: Mapping[str, str]) -> str:
    lang = _get(env, "PHENI_LANG", "ja")
    if not LANG_RE.match(lang):
        raise ValueError("PHENI_LANG must be a language tag such as 'ja' or 'zh'")
    return lang


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    defaults = LLMSettings()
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
        source_url=env.get("PHENI_SOURCE_URL") or None,
        lang=_lang(env),
    )

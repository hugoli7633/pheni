"""Guard limits: config/limits.yaml, overridable per key from the environment.

Every leaf ``<section>.<key>`` of the YAML file can be overridden with
``PHENI_LIMIT_<SECTION>_<KEY>`` (upper case), e.g.
``PHENI_LIMIT_INPUT_MAX_MESSAGE_CHARS=600``. Values are numbers; a missing
file or key falls back to the spec defaults below, a malformed value fails
fast at startup (:class:`LimitsConfigError`).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

import yaml

DEFAULT_LIMITS_PATH = Path(__file__).resolve().parents[2] / "config" / "limits.yaml"
ENV_PREFIX = "PHENI_LIMIT_"


class LimitsConfigError(ValueError):
    """config/limits.yaml or a PHENI_LIMIT_* variable is malformed."""


@dataclass(frozen=True)
class RateLimits:
    per_session_seconds_between_messages: float = 3.0
    # New opinion / feedback sessions per client-address hash per JST day
    # (app.guard.ip_rate). 0 disables the per-IP quota.
    sessions_per_ip_hash_per_day: int = 20


@dataclass(frozen=True)
class InputLimits:
    max_message_chars: int = 800
    max_message_lines: int = 60


@dataclass(frozen=True)
class BudgetLimits:
    max_turns: int = 20
    max_tokens: int = 56000  # spec: 8k; see config/limits.yaml
    max_minutes: float = 30.0


@dataclass(frozen=True)
class ConcurrencyLimits:
    llm_parallel: int = 2
    queue_size: int = 10
    queue_wait_seconds: float = 60.0


@dataclass(frozen=True)
class BreakerLimits:
    p95_latency_seconds: float = 30.0
    consecutive_failures: int = 3
    latency_window: int = 20
    latency_min_samples: int = 5
    cooldown_seconds: float = 60.0


@dataclass(frozen=True)
class OffTopicLimits:
    max_strikes: int = 3


@dataclass(frozen=True)
class ControlLimits:
    reread_seconds: float = 5.0


@dataclass(frozen=True)
class AccessCodeLimits:
    # Failed (or in-flight) code attempts per minute, all members together;
    # beyond it every attempt is refused for a moment. 0 = no limit.
    max_failures_per_minute: int = 30
    # Same, per client-address hash (one person cannot block everyone).
    max_failures_per_ip_per_minute: int = 10
    # access_code.json is checked for changes at most this often.
    reread_seconds: float = 5.0
    # `set`: how long the previous code keeps working after a rotation.
    grace_hours: float = 24.0


@dataclass(frozen=True)
class GuardLimits:
    rate: RateLimits = field(default_factory=RateLimits)
    input: InputLimits = field(default_factory=InputLimits)
    session_budget: BudgetLimits = field(default_factory=BudgetLimits)
    concurrency: ConcurrencyLimits = field(default_factory=ConcurrencyLimits)
    circuit_breaker: BreakerLimits = field(default_factory=BreakerLimits)
    off_topic: OffTopicLimits = field(default_factory=OffTopicLimits)
    control: ControlLimits = field(default_factory=ControlLimits)
    access_code: AccessCodeLimits = field(default_factory=AccessCodeLimits)


def _coerce(section: str, key: str, value: Any, typ: type) -> int | float:
    where = f"{section}.{key}"
    if isinstance(value, bool):
        raise LimitsConfigError(f"{where}: must be a number")
    try:
        number = typ(value) if not isinstance(value, str) else typ(float(value.strip()))
    except (TypeError, ValueError) as e:
        raise LimitsConfigError(f"{where}: must be a number") from e
    if number < 0 or (typ is float and number != number):
        raise LimitsConfigError(f"{where}: must be >= 0")
    return number


def _types(section_cls: type) -> dict[str, type]:
    defaults = section_cls()
    return {f.name: type(getattr(defaults, f.name)) for f in fields(section_cls)}


def load_limits(path: Path | None = None, env: Mapping[str, str] | None = None) -> GuardLimits:
    env = os.environ if env is None else env
    path = path or DEFAULT_LIMITS_PATH
    raw: Any = {}
    if path.is_file():
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            raise LimitsConfigError(f"{path.name}: not valid YAML") from e
    if not isinstance(raw, dict):
        raise LimitsConfigError(f"{path.name}: top level must be a mapping")

    limits = GuardLimits()
    for section_field in fields(GuardLimits):
        section = section_field.name
        current = getattr(limits, section)
        types = _types(type(current))
        from_file = raw.get(section) or {}
        if not isinstance(from_file, dict):
            raise LimitsConfigError(f"{section}: must be a mapping")
        changes: dict[str, int | float] = {}
        for key, typ in types.items():
            if key in from_file:
                changes[key] = _coerce(section, key, from_file[key], typ)
            env_value = env.get(f"{ENV_PREFIX}{section.upper()}_{key.upper()}")
            if env_value is not None and env_value.strip() != "":
                changes[key] = _coerce(section, key, env_value, typ)
        limits = replace(limits, **{section: replace(current, **changes)})
    return limits

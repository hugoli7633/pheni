"""Guard harness (PROJECT_SPEC.md section 3): an ordered chain of checks in
front of the task engine, plus the circuit breaker / budget around the LLM.

See :mod:`app.guard.chain` for the layer order and the slots reserved for
the access code and the per-IP-hash rate limit (P2 step 2).

Exports are loaded lazily so ``python -m app.guard.control`` does not import
the control module twice.
"""

from __future__ import annotations

import importlib
from typing import Any

_EXPORTS = {
    "GuardChain": "app.guard.chain",
    "GuardContext": "app.guard.chain",
    "GuardLease": "app.guard.chain",
    "Layer": "app.guard.chain",
    "build_guard": "app.guard.chain",
    "default_layers": "app.guard.chain",
    "ControlFlags": "app.guard.control",
    "ControlSource": "app.guard.control",
    "StaticControl": "app.guard.control",
    "GuardLimits": "app.guard.limits",
    "LimitsConfigError": "app.guard.limits",
    "load_limits": "app.guard.limits",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module 'app.guard' has no attribute {name!r}")
    return getattr(importlib.import_module(module), name)

"""Placeholders for privacy checks that need later-phase code.

Each one is reported as PENDING on every run (see conftest.py) and fails
under PHENI_PRIVACY_STRICT=1. Replace the placeholder with a real test in the
PR that lands the feature; do not delete it without that.
"""

from __future__ import annotations

import pytest


@pytest.mark.pending(
    phase="P2",
    constraint=1,
    reason="rate limiter reads client IP from the proxy header, hashes it, never stores it",
)
def test_rate_limiter_uses_hashed_ip_only():
    raise NotImplementedError


@pytest.mark.pending(
    phase="P2",
    constraint=2,
    reason="degraded static form keeps input in memory only and wipes it like a session",
)
def test_degraded_form_no_persistence():
    raise NotImplementedError


@pytest.mark.pending(
    phase="P3",
    constraint=5,
    reason="CLI sends only decrypted anonymised summaries (never raw text) to external AI",
)
def test_cli_external_ai_gets_anonymised_only():
    raise NotImplementedError

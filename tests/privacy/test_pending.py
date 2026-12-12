"""Placeholders for privacy checks that need later-phase code.

Each one is reported as PENDING on every run (see conftest.py) and fails
under PHENI_PRIVACY_STRICT=1. Replace the placeholder with a real test in the
PR that lands the feature; do not delete it without that.
"""

from __future__ import annotations

import pytest


@pytest.mark.pending(
    phase="P1",
    constraint=4,
    reason="submitted summaries are age-encrypted (public key only) before any disk write",
)
def test_summary_encrypted_before_disk_write():
    raise NotImplementedError


@pytest.mark.pending(
    phase="P1",
    constraint=4,
    reason="only summaries the member confirmed (CONFIRM -> SUBMIT) are ever saved",
)
def test_only_confirmed_summaries_saved():
    raise NotImplementedError


@pytest.mark.pending(
    phase="P1",
    constraint=4,
    reason="server config loads an age recipient (public key) and refuses an identity file",
)
def test_server_holds_public_key_only():
    raise NotImplementedError


@pytest.mark.pending(
    phase="P1",
    constraint=2,
    reason="ticket index (SQLite) stores only ticket-hash -> status code + timestamp",
)
def test_ticket_index_has_no_content_columns():
    raise NotImplementedError


@pytest.mark.pending(
    phase="P1",
    constraint=2,
    reason="END state and abandon/timeout paths of the state machine wipe the session",
)
def test_state_machine_end_wipes_session():
    raise NotImplementedError


@pytest.mark.pending(
    phase="P1",
    constraint=3,
    reason="chat endpoints (incl. errors, SSE stream) log no content end-to-end",
)
def test_chat_endpoints_log_no_content():
    raise NotImplementedError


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

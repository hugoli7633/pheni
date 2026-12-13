"""Placeholders for privacy checks that need later-phase code.

Each one is reported as PENDING on every run (see conftest.py) and fails
under PHENI_PRIVACY_STRICT=1. Replace the placeholder with a real test in the
PR that lands the feature; do not delete it without that.
"""

from __future__ import annotations

# No pending placeholders right now. Add one with
# @pytest.mark.pending(phase=..., constraint=..., reason=...) when a privacy
# check needs code from a later phase.

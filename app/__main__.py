"""Run the chat service: `python -m app`.

Access logs are disabled and uvicorn's own log config is replaced by the
privacy filter (constraint 3).
"""

from __future__ import annotations

import os
import sys

import uvicorn

from app.config import load_settings
from app.guard import AccessCodeConfigError, LimitsConfigError, build_guard
from app.guard.ip_rate import TrustedProxyConfigError
from app.logs import configure_logging
from app.storage.submit_hook import StorageConfigError
from app.web.main import create_app


def main() -> None:
    configure_logging()
    try:
        # Fails fast without a valid PHENI_AGE_RECIPIENTS (unless
        # PHENI_DEV_FAKE_STORAGE=1): never start in a state that cannot
        # encrypt what members submit.
        settings = load_settings()
        # The Guard harness (PROJECT_SPEC.md section 3): limits from
        # config/limits.yaml + PHENI_LIMIT_*, switches from control.json, the
        # members' access code from access_code.json (fails fast without one
        # unless PHENI_DEV_FAKE_STORAGE=1).
        app = create_app(settings, guard=build_guard(settings))
    except (
        StorageConfigError,
        LimitsConfigError,
        AccessCodeConfigError,
        TrustedProxyConfigError,
    ) as e:
        sys.exit(f"pheni: {e}")
    uvicorn.run(
        app,
        host=os.environ.get("PHENI_HOST", "127.0.0.1"),
        port=int(os.environ.get("PHENI_PORT", "8000")),
        access_log=False,
        log_config=None,
        # The guard reads X-Forwarded-For itself, from trusted proxies only
        # (app.guard.ip_rate); uvicorn must not rewrite the peer address.
        proxy_headers=False,
        server_header=False,
        date_header=False,
    )


if __name__ == "__main__":
    main()

"""Run the chat service: `python -m app`.

Access logs are disabled and uvicorn's own log config is replaced by the
privacy filter (constraint 3).
"""

from __future__ import annotations

import os

import uvicorn

from app.logs import configure_logging
from app.web.main import create_app


def main() -> None:
    configure_logging()
    uvicorn.run(
        create_app(),
        host=os.environ.get("PHENI_HOST", "127.0.0.1"),
        port=int(os.environ.get("PHENI_PORT", "8000")),
        access_log=False,
        log_config=None,
        server_header=False,
        date_header=False,
    )


if __name__ == "__main__":
    main()

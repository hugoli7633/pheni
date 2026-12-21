"""Which data directory the operator commands of :mod:`app.guard` work on.

There is no default: a plain terminal does not load the app's env file, and a
fallback to ``./data`` reported success while the running app saw no change.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

NO_DATA_DIR = (
    "no data directory given, nothing changed: pass --data-dir DIR (before the command) "
    "or set PHENI_DATA_DIR. Use the running app's directory: PHENI_DATA_DIR in its env file."
)


def cli_data_dir(arg: Path | None) -> Path | None:
    """``--data-dir``, else PHENI_DATA_DIR, as an absolute path; else None
    after saying so on stderr."""
    value = arg or os.environ.get("PHENI_DATA_DIR")
    if not value:
        print(NO_DATA_DIR, file=sys.stderr)
        return None
    # expanduser: the shell leaves the ~ in --data-dir=~/x alone.
    path = Path(value).expanduser().resolve()
    if not path.is_dir():
        print(f"note: {path} does not exist yet; is it the app's directory?", file=sys.stderr)
    return path

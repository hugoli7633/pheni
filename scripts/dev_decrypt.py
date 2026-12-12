"""Decrypt queued files with the THROWAWAY dev identity, to check a local run.

    uv run python scripts/dev_decrypt.py                 # every file in $PHENI_DATA_DIR/outbox
    uv run python scripts/dev_decrypt.py path/to/x.age

Test keys only. Real summaries are decrypted by the representative's offline
tooling (cli/, P3), on a machine that is not the server.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pyrage
from pyrage import x25519

IDENTITY = Path(os.environ.get("PHENI_DEV_IDENTITY") or "data/dev-keys/age-identity.key")
OUTBOX = Path(os.environ.get("PHENI_DATA_DIR") or "data/dev") / "outbox"


def main() -> int:
    identity = x25519.Identity.from_str(IDENTITY.read_text(encoding="utf-8").strip())
    files = [Path(a) for a in sys.argv[1:]] or sorted(OUTBOX.glob("*.age"))
    if not files:
        print(f"no .age files in {OUTBOX}", file=sys.stderr)
        return 1
    for path in files:
        payload = json.loads(pyrage.decrypt(path.read_bytes(), [identity]))
        print(f"== {path.name}")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

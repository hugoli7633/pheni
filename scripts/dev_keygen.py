"""Generate a THROWAWAY age key pair for local testing.

Writes the private key to data/dev-keys/age-identity.key (git-ignored, mode
0600; override with PHENI_DEV_IDENTITY or an argument) and prints an
`export PHENI_AGE_RECIPIENTS=...` line for the public key:

    eval "$(uv run python scripts/dev_keygen.py)"

Never use this key for real submissions: the representative's real key pair
is generated offline and only its public half is configured on the server.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from pyrage import x25519

# Kept apart from PHENI_DATA_DIR on purpose: the app's data dir must never
# hold a private key, not even a throwaway one.
DEFAULT = Path(os.environ.get("PHENI_DEV_IDENTITY") or "data/dev-keys/age-identity.key")


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT
    if path.exists():
        identity = x25519.Identity.from_str(path.read_text(encoding="utf-8").strip())
        print(f"# reusing {path}", file=sys.stderr)
    else:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        identity = x25519.Identity.generate()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"{identity}\n")
        print(f"# wrote throwaway identity to {path} (test only)", file=sys.stderr)
    print(f"export PHENI_AGE_RECIPIENTS={identity.to_public()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

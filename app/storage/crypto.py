"""age encryption for confirmed, anonymised summaries (PROJECT_SPEC.md §1.4).

Only the representative's age *public* key lives on the server. There is
deliberately no decrypt() here: decryption happens in the representative's
offline tooling (cli/), which is the only place the private key exists.
"""

from __future__ import annotations

import os

import pyrage
from pyrage.x25519 import Recipient

ENV_RECIPIENTS = "PHENI_AGE_RECIPIENTS"

PUBLIC_KEY_PREFIX = "age1"
SECRET_KEY_PREFIX = "AGE-SECRET-KEY"  # noqa: S105 - not a password


def encrypt(plaintext: bytes, recipients: list[str]) -> bytes:
    """Encrypt ``plaintext`` for the given age public keys ("age1...")."""
    parsed = [Recipient.from_str(key) for key in recipients]
    return pyrage.encrypt(plaintext, parsed)


class RecipientConfigError(ValueError):
    """PHENI_AGE_RECIPIENTS is unusable.

    The message only ever names an entry's 1-based position, never its value:
    a misconfigured entry may be a private key, and exception messages end up
    in tracebacks and logs (PROJECT_SPEC.md §1.3 / §1.4).
    """


def _entry_problem(value: str) -> str | None:
    """Why ``value`` is not an acceptable recipient, or None if it is fine.

    Bech32 is case-insensitive, so both prefixes are compared casefolded.
    Final acceptance is delegated to pyrage, which also rejects mixed case.
    """
    folded = value.casefold()
    if folded.startswith(SECRET_KEY_PREFIX.casefold()):
        return "is an age private key; the server must only hold public keys"
    if not folded.startswith(PUBLIC_KEY_PREFIX):
        return "is not a valid age public key"
    try:
        Recipient.from_str(value)
    except Exception:  # noqa: BLE001 - any parse failure means "invalid"
        return "is not a valid age public key"
    return None


def load_recipients() -> list[str]:
    """Read age public keys from the PHENI_AGE_RECIPIENTS env var.

    The value is a comma-separated list of "age1..." public keys. A private
    key ("AGE-SECRET-KEY-1...", in any case) must never be configured on the
    server. Errors identify entries by 1-based position only.
    """
    raw = os.environ.get(ENV_RECIPIENTS, "")
    values = [item.strip() for item in raw.split(",") if item.strip()]
    if not values:
        raise RecipientConfigError(f"{ENV_RECIPIENTS} is empty; set at least one age public key")
    for position, value in enumerate(values, start=1):
        # Computed outside any except block, so the raised error carries no
        # __context__ that could reference the value.
        problem = _entry_problem(value)
        if problem is not None:
            raise RecipientConfigError(f"{ENV_RECIPIENTS} entry {position} {problem}")
    return values

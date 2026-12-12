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


def load_recipients() -> list[str]:
    """Read age public keys from the PHENI_AGE_RECIPIENTS env var.

    The value is a comma-separated list of "age1..." public keys. A private
    key ("AGE-SECRET-KEY-1...") must never be configured on the server.
    """
    raw = os.environ.get(ENV_RECIPIENTS, "")
    values = [item.strip() for item in raw.split(",") if item.strip()]
    if not values:
        raise ValueError(f"{ENV_RECIPIENTS} is empty; set at least one age public key")
    for value in values:
        if value.startswith(SECRET_KEY_PREFIX):
            raise ValueError(
                f"{ENV_RECIPIENTS} contains an age private key; "
                "the server must only hold public keys"
            )
        if not value.startswith(PUBLIC_KEY_PREFIX):
            raise ValueError(f"{ENV_RECIPIENTS} contains an invalid age recipient: {value!r}")
    return values

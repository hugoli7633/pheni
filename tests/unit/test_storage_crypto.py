"""Tests for app.storage.crypto (age encryption, public keys only)."""

from __future__ import annotations

import pytest
from pyrage import decrypt
from pyrage.x25519 import Identity, Recipient

from app.storage import crypto


@pytest.fixture
def identity() -> Identity:
    return Identity.generate()


def test_encrypt_roundtrip_with_test_only_decrypt(identity: Identity) -> None:
    public = str(identity.to_public())
    assert public.startswith("age1")
    plaintext = "確認済みの脱敏摘要".encode()

    ciphertext = crypto.encrypt(plaintext, [public])

    assert ciphertext.startswith(b"age-encryption.org/v1")
    # decrypt lives only in tests / the offline CLI, never in app/.
    assert decrypt(ciphertext, [identity]) == plaintext


def test_encrypt_accepts_multiple_recipients(identity: Identity) -> None:
    other = Identity.generate()
    ciphertext = crypto.encrypt(b"secret", [str(identity.to_public()), str(other.to_public())])
    assert decrypt(ciphertext, [identity]) == b"secret"
    assert decrypt(ciphertext, [other]) == b"secret"


def test_recipient_from_str_roundtrip(identity: Identity) -> None:
    public = str(identity.to_public())
    recipient = Recipient.from_str(public)
    assert recipient is not None


def test_load_recipients_reads_env(monkeypatch: pytest.MonkeyPatch, identity: Identity) -> None:
    public = str(identity.to_public())
    monkeypatch.setenv(crypto.ENV_RECIPIENTS, f"{public}, {public}")
    assert crypto.load_recipients() == [public, public]


def test_load_recipients_rejects_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(crypto.ENV_RECIPIENTS, raising=False)
    with pytest.raises(ValueError):
        crypto.load_recipients()

    monkeypatch.setenv(crypto.ENV_RECIPIENTS, "  ,  ")
    with pytest.raises(ValueError):
        crypto.load_recipients()


def test_load_recipients_rejects_private_key(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = str(Identity.generate())
    assert secret.startswith("AGE-SECRET-KEY")
    monkeypatch.setenv(crypto.ENV_RECIPIENTS, secret)
    with pytest.raises(ValueError):
        crypto.load_recipients()

    # A private key mixed in with public keys must also be rejected.
    public = str(Identity.generate().to_public())
    monkeypatch.setenv(crypto.ENV_RECIPIENTS, f"{public},{secret}")
    with pytest.raises(ValueError):
        crypto.load_recipients()


def test_load_recipients_rejects_garbage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(crypto.ENV_RECIPIENTS, "age1notakey, hello")
    with pytest.raises(ValueError):
        crypto.load_recipients()

"""Tests for app.storage.crypto (age encryption, public keys only)."""

from __future__ import annotations

from pathlib import Path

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


# --- Configured values must never be echoed in any exception ----------------


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        chain.append(current)
        pending.extend([current.__cause__, current.__context__])
    return chain


def _assert_not_echoed(exc: BaseException, *values: str) -> None:
    for link in _exception_chain(exc):
        rendered = f"{link!s} {link!r} {link.args!r}"
        for value in values:
            for variant in {value, value.upper(), value.lower()}:
                assert variant not in rendered, f"{type(link).__name__} echoes a configured value"
                # Also no meaningful fragment of the key body.
                assert variant[-20:] not in rendered


def _secret_variants() -> dict[str, str]:
    secret = str(Identity.generate())
    mixed = "".join(c.lower() if i % 2 else c for i, c in enumerate(secret))
    return {"upper": secret, "lower": secret.lower(), "mixed": mixed}


SECRET_CASES = ["upper", "lower", "mixed"]


@pytest.mark.parametrize("case", SECRET_CASES)
@pytest.mark.parametrize("with_public", [False, True])
def test_load_recipients_rejects_private_key_any_case_without_echo(
    monkeypatch: pytest.MonkeyPatch, case: str, with_public: bool
) -> None:
    secret = _secret_variants()[case]
    public = str(Identity.generate().to_public())
    configured = f"{public}, {secret}" if with_public else secret
    monkeypatch.setenv(crypto.ENV_RECIPIENTS, configured)

    with pytest.raises(ValueError) as info:
        crypto.load_recipients()

    position = 2 if with_public else 1
    assert f"entry {position}" in str(info.value)
    assert "private key" in str(info.value)
    _assert_not_echoed(info.value, secret, public)


def test_lower_case_private_key_is_accepted_by_pyrage() -> None:
    # The premise of the case-insensitive check: pyrage parses it.
    secret = str(Identity.generate())
    assert Identity.from_str(secret.lower()) is not None


@pytest.mark.parametrize("bad", ["age1notakey", "hello", "AGE1", "x25519-age1abc"])
def test_load_recipients_invalid_public_key_not_echoed(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    public = str(Identity.generate().to_public())
    monkeypatch.setenv(crypto.ENV_RECIPIENTS, f"{public},{bad}")
    with pytest.raises(ValueError) as info:
        crypto.load_recipients()
    assert "entry 2 is not a valid age public key" in str(info.value)
    for link in _exception_chain(info.value):
        assert bad not in f"{link!s} {link!r}"
        assert public not in f"{link!s} {link!r}"


def test_load_recipients_public_key_case_matches_pyrage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    public = str(Identity.generate().to_public())
    # All-upper bech32 is valid and pyrage accepts it.
    monkeypatch.setenv(crypto.ENV_RECIPIENTS, public.upper())
    assert crypto.load_recipients() == [public.upper()]
    # Mixed case is invalid bech32; pyrage rejects it, so must we.
    mixed = public[:4].upper() + public[4:]
    monkeypatch.setenv(crypto.ENV_RECIPIENTS, mixed)
    with pytest.raises(ValueError) as info:
        crypto.load_recipients()
    _assert_not_echoed(info.value, public)


@pytest.mark.parametrize("case", SECRET_CASES)
@pytest.mark.parametrize("with_public", [False, True])
def test_build_storage_never_chains_configured_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str, with_public: bool
) -> None:
    from app.config import StorageSettings
    from app.storage.submit_hook import StorageConfigError, build_storage

    secret = _secret_variants()[case]
    public = str(Identity.generate().to_public())
    configured = f"{public},{secret}" if with_public else secret
    monkeypatch.setenv(crypto.ENV_RECIPIENTS, configured)

    settings = StorageSettings(data_dir=tmp_path / "data")
    with pytest.raises(StorageConfigError) as info:
        build_storage(settings)

    assert info.value.__cause__ is None
    assert info.value.__context__ is None
    assert "private key" in str(info.value)
    _assert_not_echoed(info.value, secret, public)

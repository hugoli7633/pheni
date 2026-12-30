"""Register the ACME account of the self-hosted entry before the first certificate.

Why: the CAA record of the entry's domain names this account (``accounturi``),
so that nobody who controls the entry server can get a certificate for the
domain. The record has to exist before the first certificate, so the account
URI has to be known before Caddy asks for one.

What it does: creates an EC P-256 key, registers it with Let's Encrypt (RFC
8555 newAccount, no e-mail address) and writes key and registration to the
place where Caddy looks for the account of that CA. Caddy finds a registered
account there and uses it. (Caddy also has an ``account_key`` setting, but
only in its JSON config, where the key would be part of the config.)

    uv run python deploy/macos/acme_account.py --ca staging --agree-tos
    uv run python deploy/macos/acme_account.py --ca production --agree-tos --domain <domain>

Safe to run again: an existing key is used as it is, and the CA answers with
the same account. Run it as the user that runs Caddy. The private key is
written with mode 0600 and never printed. Needs only Python and ``openssl``.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DIRECTORIES = {
    "production": "https://acme-v02.api.letsencrypt.org/directory",
    "staging": "https://acme-staging-v02.api.letsencrypt.org/directory",
}
# As in run-caddy.sh (PHENI_EDGE_TLS_DIR).
DEFAULT_TLS_DIR = "~/.local/share/pheni-tls"
REPO_ROOT = Path(__file__).resolve().parents[2]
DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")


class AccountError(Exception):
    """Shown to the user as is; never carries key material."""


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def openssl(*args: str, stdin: bytes = b"") -> bytes:
    try:
        done = subprocess.run(  # noqa: S603
            ["openssl", *args],  # noqa: S607
            input=stdin,
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        # Not the output: it could quote the key.
        raise AccountError(f"openssl {args[0]} failed") from None
    return done.stdout


def account_dir(tls_dir: Path, directory: str) -> Path:
    """Where Caddy keeps the account of a CA when no e-mail address is set.

    certmagic v0.25.6 (Caddy v2.11.9): ``IssuerKey`` in acmeissuer.go,
    ``storageKeyUserReg`` / ``storageKeyUserPrivateKey`` in account.go,
    ``KeyBuilder.Safe`` in storage.go; Caddy's storage is
    ``$XDG_DATA_HOME/caddy``, and run-caddy.sh sets XDG_DATA_HOME.
    """
    url = urlsplit(directory)
    issuer = f"{url.netloc}-{url.path.replace('/', '-').strip('-')}".lower().replace(":", "-")
    return tls_dir / "caddy" / "acme" / issuer / "users" / "default"


def prepare_dir(tls_dir: Path) -> Path:
    tls_dir = tls_dir.expanduser().absolute()
    if tls_dir.resolve().is_relative_to(REPO_ROOT):
        raise AccountError("the directory must be outside the repository")
    tls_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if tls_dir.stat().st_mode & 0o077:
        raise AccountError(f"{tls_dir} is open to other users; run: chmod 700 on it")
    return tls_dir


def write_private(path: Path, data: bytes) -> None:
    """A new file, 0600 from the start; an existing one is never replaced."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


class Account:
    """An EC P-256 key file and the requests signed with it (RFC 8555 §6.2)."""

    def __init__(self, key_file: Path) -> None:
        self._key_file = key_file
        # The public half: SubjectPublicKeyInfo ends in 04 || x || y.
        der = openssl("ec", "-in", str(key_file), "-pubout", "-outform", "DER")
        if len(der) != 91 or der[26] != 4:
            raise AccountError(f"{key_file} is not an EC P-256 key")
        self.jwk = {"crv": "P-256", "kty": "EC", "x": b64(der[27:59]), "y": b64(der[59:91])}

    def sign(self, message: bytes) -> bytes:
        """ES256: r || s, 32 bytes each. openssl gives DER SEQUENCE(r, s)."""
        der = openssl("dgst", "-sha256", "-sign", str(self._key_file), stdin=message)
        out, pos = b"", 2
        for _ in range(2):
            size = der[pos + 1]
            out += int.from_bytes(der[pos + 2 : pos + 2 + size]).to_bytes(32)
            pos += 2 + size
        return out

    def jws(self, url: str, nonce: str, payload: dict[str, Any]) -> bytes:
        header = {"alg": "ES256", "jwk": self.jwk, "nonce": nonce, "url": url}
        protected, body = (b64(json.dumps(x).encode()) for x in (header, payload))
        signature = b64(self.sign(f"{protected}.{body}".encode("ascii")))
        return json.dumps(
            {"protected": protected, "payload": body, "signature": signature}
        ).encode()


class AcmeServer:
    def __init__(self, directory: str, ca_file: str | None = None) -> None:
        if not directory.startswith("https://"):
            raise AccountError("the ACME directory must be an https URL")
        self._tls = ssl.create_default_context(cafile=ca_file)
        self.urls = json.loads(self._open(directory)[1])

    def _open(
        self, url: str, data: bytes | None = None, method: str | None = None
    ) -> tuple[Any, bytes]:
        request = urllib.request.Request(url, data=data, method=method)  # noqa: S310 - https only
        request.add_header("User-Agent", "acme-account-setup")
        if data is not None:
            request.add_header("Content-Type", "application/jose+json")
        try:
            with urllib.request.urlopen(request, timeout=30, context=self._tls) as r:  # noqa: S310
                return r.headers, r.read()
        except urllib.error.HTTPError as e:
            try:
                problem = json.loads(e.read())
                detail = f"{problem.get('type', '')} {problem.get('detail', '')}".strip()
            except ValueError:
                detail = ""
            raise AccountError(f"the CA answered {e.code}: {detail}") from None
        except OSError as e:
            raise AccountError(f"cannot reach the CA: {getattr(e, 'reason', e)}") from None

    def register(self, account: Account) -> tuple[str, dict[str, Any]]:
        """newAccount; for a known key the CA returns the existing account."""
        url = self.urls["newAccount"]
        for attempt in range(3):
            nonce = self._open(self.urls["newNonce"], method="HEAD")[0]["Replay-Nonce"]
            try:
                headers, body = self._open(
                    url, account.jws(url, nonce, {"termsOfServiceAgreed": True})
                )
                break
            except AccountError as e:
                if "badNonce" not in str(e) or attempt == 2:
                    raise
        uri = headers["Location"]
        registration = json.loads(body)
        if not uri or registration.get("status") != "valid":
            raise AccountError("the CA did not return a valid account")
        return uri, registration


def ensure_account(tls_dir: Path, directory: str, ca_file: str | None = None) -> str:
    """The account URI; key and registration are in Caddy's storage afterwards."""
    os.umask(0o077)  # also for the folders in between
    server = AcmeServer(directory, ca_file)
    folder = account_dir(prepare_dir(tls_dir), directory)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    key_file, reg_file = folder / "default.key", folder / "default.json"
    if not key_file.exists():
        write_private(key_file, openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout"))
    key_file.chmod(0o600)
    uri, registration = server.register(Account(key_file))
    if reg_file.exists():
        if json.loads(reg_file.read_text(encoding="utf-8")).get("location") != uri:
            raise AccountError(f"{reg_file} names another account; look at it before going on")
    else:
        # acmez's Account as JSON: Caddy registers nothing when status is set.
        stored = {"status": "valid", "termsOfServiceAgreed": True, "location": uri}
        if registration.get("orders"):
            stored["orders"] = registration["orders"]
        write_private(reg_file, json.dumps(stored, indent=1).encode())
    return uri


def caa_records(domain: str, uri: str) -> list[str]:
    return [
        f'{domain}. CAA 0 issue "letsencrypt.org; validationmethods=tls-alpn-01; accounturi={uri}"',
        f'{domain}. CAA 0 issuewild ";"',
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--ca", required=True, choices=sorted(DIRECTORIES))
    parser.add_argument(
        "--tls-dir",
        type=Path,
        default=Path(os.environ.get("PHENI_EDGE_TLS_DIR") or DEFAULT_TLS_DIR),
        help=f"PHENI_EDGE_TLS_DIR of the env file (default: {DEFAULT_TLS_DIR})",
    )
    parser.add_argument("--domain", help="only to print the CAA records ready to copy")
    parser.add_argument(
        "--agree-tos",
        action="store_true",
        help="you agree to the subscriber agreement at https://letsencrypt.org/repository/",
    )
    args = parser.parse_args(argv)
    if not args.agree_tos:
        parser.error("read https://letsencrypt.org/repository/ and pass --agree-tos")
    if args.domain is not None and not DOMAIN.fullmatch(args.domain):
        parser.error("--domain must be a plain lower-case host name")
    try:
        uri = ensure_account(args.tls_dir, DIRECTORIES[args.ca])
    except AccountError as e:
        print(f"acme_account: {e}", file=sys.stderr)
        return 1
    print(f"account URI ({args.ca}): {uri}")
    if args.ca == "production":
        print("CAA records:")
        for record in caa_records(args.domain or "<domain>", uri):
            print(f"  {record}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

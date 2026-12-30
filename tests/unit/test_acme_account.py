"""deploy/macos/acme_account.py, and Caddy getting its certificate with that
account from a local ACME server (Pebble) over TLS-ALPN-01, through the PROXY
header check. No public CA is contacted."""

from __future__ import annotations

import importlib.util
import json
import re
import socket
import ssl
import subprocess  # noqa: S404
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from ._edge import (
    DOMAIN,
    REPO_ROOT,
    Caddy,
    FakeApp,
    binary,
    free_port,
    https_get,
    proxy_v2,
    tls_context,
    wait_until,
)

SCRIPT = REPO_ROOT / "deploy" / "macos" / "acme_account.py"
VALIDATOR = "198.51.100.99"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("acme_account", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


acme = _load()


class Entry:
    """Stands in for the entry server: port `tls` of the domain -> Caddy, with
    a PROXY header, as HAProxy does it."""

    def __init__(self) -> None:
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port = self._server.getsockname()[1]
        self.target = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            try:
                caddy = socket.create_connection(("127.0.0.1", self.target))
            except OSError:
                client.close()
                continue
            caddy.sendall(proxy_v2(VALIDATOR))
            for a, b in ((client, caddy), (caddy, client)):
                threading.Thread(target=self._copy, args=(a, b), daemon=True).start()

    @staticmethod
    def _copy(a: socket.socket, b: socket.socket) -> None:
        try:
            while data := a.recv(65536):
                b.sendall(data)
            b.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def close(self) -> None:
        self._server.close()


class Pebble:
    def __init__(self, tmp: Path, tls_port: int) -> None:
        self.ca = tmp / "pebble-ca.pem"
        key = tmp / "pebble-key.pem"
        subprocess.run(  # noqa: S603
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]  # noqa: S607
            + ["-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"]
            + ["-keyout", str(key), "-out", str(self.ca)],
            check=True,
            capture_output=True,
        )
        port, dns = free_port(), free_port()
        self.directory = f"https://localhost:{port}/dir"
        config = tmp / "pebble.json"
        config.write_text(
            json.dumps(
                {
                    "pebble": {
                        "listenAddress": f"127.0.0.1:{port}",
                        "certificate": str(self.ca),
                        "privateKey": str(key),
                        "httpPort": free_port(),
                        "tlsPort": tls_port,
                    }
                }
            )
        )
        self._procs = []
        self._log = tmp / "pebble.log"
        with self._log.open("wb") as log:
            for argv in (
                [binary("pebble-challtestsrv"), "-defaultIPv4", "127.0.0.1", "-defaultIPv6", ""]
                + ["-dnsserver", f"127.0.0.1:{dns}", "-management", f"127.0.0.1:{free_port()}"]
                + ["-http01", "", "-https01", "", "-tlsalpn01", "", "-doh", ""],
                [binary("pebble"), "-config", str(config), "-dnsserver", f"127.0.0.1:{dns}"],
            ):
                self._procs.append(
                    subprocess.Popen(  # noqa: S603
                        argv,
                        stdout=log,
                        stderr=log,
                        env={"PEBBLE_VA_NOSLEEP": "1", "PEBBLE_WFE_NONCEREJECT": "0"},
                    )
                )
        wait_until(lambda: acme.AcmeServer(self.directory, str(self.ca)), self.log)

    def log(self) -> str:
        return self._log.read_text("utf-8")

    def stop(self) -> None:
        for proc in self._procs:
            proc.kill()
            proc.wait()


@pytest.fixture
def entry() -> Iterator[Entry]:
    e = Entry()
    yield e
    e.close()


@pytest.fixture
def pebble(tmp_path: Path, entry: Entry, monkeypatch: pytest.MonkeyPatch) -> Iterator[Pebble]:
    binary("pebble"), binary("pebble-challtestsrv")
    original = acme.AcmeServer.__init__

    def patient(self: Any, *args: Any) -> None:
        try:
            original(self, *args)
        except acme.AccountError as e:  # not listening yet
            raise ConnectionError from e

    monkeypatch.setattr(acme.AcmeServer, "__init__", patient)
    p = Pebble(tmp_path, entry.port)
    yield p
    p.stop()


def _account_of(pebble: Pebble, tls_dir: Path) -> str:
    return acme.ensure_account(tls_dir, pebble.directory, str(pebble.ca))


def test_register_twice_gives_one_account_and_private_files(tmp_path: Path, pebble: Pebble) -> None:
    tls_dir = tmp_path / "tls"
    uri = _account_of(pebble, tls_dir)
    folder = acme.account_dir(tls_dir, pebble.directory)
    key = (folder / "default.key").read_bytes()
    assert _account_of(pebble, tls_dir) == uri
    assert (folder / "default.key").read_bytes() == key
    # Interrupted after the key was written: the same key, so the same account.
    (folder / "default.json").unlink()
    assert _account_of(pebble, tls_dir) == uri
    assert json.loads((folder / "default.json").read_text())["location"] == uri
    for path in (tls_dir, *tls_dir.rglob("*")):
        assert path.stat().st_mode & 0o777 == (0o700 if path.is_dir() else 0o600), path


def test_caddy_gets_its_certificate_with_the_registered_account(
    tmp_path: Path, pebble: Pebble, entry: Entry
) -> None:
    uri = _account_of(pebble, tmp_path / "tls")
    folder = acme.account_dir(tmp_path / "tls", pebble.directory)
    before = {p.name: p.read_bytes() for p in folder.iterdir()}

    def use_pebble(config: dict[str, Any]) -> dict[str, Any]:
        (policy,) = config["apps"]["tls"]["automation"]["policies"]
        (issuer,) = policy["issuers"]  # everything else as in the Caddyfile
        issuer |= {"ca": pebble.directory, "trusted_roots_pem_files": [str(pebble.ca)]}
        # Caddy numbers its servers by address, so not a fixed name.
        servers = config["apps"]["http"]["servers"].values()
        (listen,) = [s["listen"][0] for s in servers if "listener_wrappers" in s]
        entry.target = int(listen.rsplit(":", 1)[1])
        return config

    app = FakeApp()
    caddy = Caddy(tmp_path, app.port, use_pebble)
    try:
        wait_until(lambda: https_get(entry.port)[0], lambda: caddy.log() + pebble.log())
        assert app.forwarded[-1] == [VALIDATOR]
        raw = socket.create_connection(("127.0.0.1", entry.port))
        with tls_context().wrap_socket(raw, server_hostname=DOMAIN) as s:
            der = s.getpeercert(binary_form=True)
        assert der is not None
        text = subprocess.run(  # noqa: S603
            ["openssl", "x509", "-noout", "-text"],  # noqa: S607
            input=ssl.DER_cert_to_PEM_cert(der).encode(),
            capture_output=True,
            check=True,
        ).stdout.decode()
        assert "Pebble" in text and DOMAIN in text
        # The account that a CAA record would name, and no other.
        log = caddy.log()
        assert set(re.findall(r'"account_id":"([^"]+)"', log)) == {uri}
        assert '"challenge_type":"tls-alpn-01"' in log and "http-01" not in log
        assert "new ACME account registered" not in log
        assert {p.name: p.read_bytes() for p in folder.iterdir()} == before
        assert [p.name for p in folder.parent.iterdir()] == ["default"]
    finally:
        caddy.stop()
        app.close()
    for path in (tmp_path / "tls").rglob("*"):
        assert path.stat().st_mode & 0o077 == 0, path


# ---------------------------------------------------------------- without a server


def test_account_folder_is_the_one_run_caddy_looks_for() -> None:
    wrapper = (REPO_ROOT / "deploy" / "macos" / "run-caddy.sh").read_text("utf-8")
    assert '"$tls_dir/caddy/acme/$ca_host-directory/users/default/default.json"' in wrapper
    for ca, url in acme.DIRECTORIES.items():
        host = url.split("/")[2]
        assert f"{ca}) ca_host={host} ;;" in wrapper
        folder = acme.account_dir(Path("/x"), url)
        assert str(folder) == f"/x/caddy/acme/{host}-directory/users/default"
    assert "$HOME/.local/share/pheni-tls" in wrapper
    assert acme.DEFAULT_TLS_DIR == "~/.local/share/pheni-tls"


def test_signature_is_valid_es256(tmp_path: Path) -> None:
    key = tmp_path / "k"
    acme.write_private(key, acme.openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout"))
    assert key.stat().st_mode & 0o777 == 0o600
    pub = tmp_path / "pub"
    pub.write_bytes(acme.openssl("ec", "-in", str(key), "-pubout"))
    account = acme.Account(key)

    def der_int(raw: bytes) -> bytes:
        raw = raw.lstrip(b"\0") or b"\0"
        raw = b"\0" + raw if raw[0] & 0x80 else raw
        return bytes([2, len(raw)]) + raw

    for i in range(20):  # r or s with leading zeros are rare
        message = f"m{i}".encode()
        raw = account.sign(message)
        assert len(raw) == 64
        body = der_int(raw[:32]) + der_int(raw[32:])
        signature = tmp_path / "sig"
        signature.write_bytes(bytes([0x30, len(body)]) + body)
        acme.openssl(
            "dgst", "-sha256", "-verify", str(pub), "-signature", str(signature), stdin=message
        )


def test_refusals(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(acme.AccountError, match="outside the repository"):
        acme.prepare_dir(REPO_ROOT / "tls")
    (tmp_path / "open").mkdir()
    (tmp_path / "open").chmod(0o755)
    with pytest.raises(acme.AccountError, match="chmod 700"):
        acme.prepare_dir(tmp_path / "open")
    (tmp_path / "bad").write_text("not a key SECRET")
    with pytest.raises(acme.AccountError) as e:
        acme.Account(tmp_path / "bad")
    assert "SECRET" not in str(e.value)
    for argv in (["--ca", "production"], ["--ca", "staging", "--agree-tos", "--domain", "a b"]):
        with pytest.raises(SystemExit):
            acme.main(argv)
    assert "--agree-tos" in capsys.readouterr().err


def test_caa_records() -> None:
    assert acme.caa_records(DOMAIN, "https://ca.example/acct/1") == [
        f'{DOMAIN}. CAA 0 issue "letsencrypt.org; validationmethods=tls-alpn-01; '
        'accounturi=https://ca.example/acct/1"',
        f'{DOMAIN}. CAA 0 issuewild ";"',
    ]

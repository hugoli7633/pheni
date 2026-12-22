"""Access code (PROJECT_SPEC.md section 3, entry layer): one code shared by
all members, changed by the representative from time to time.

The server never stores the code, only a salted scrypt hash of it, in
``access_code.json`` in PHENI_DATA_DIR (mode 0600)::

    {
      "version": 1,
      "current":  {"kdf": "scrypt", "n": 16384, "r": 8, "p": 1,
                   "salt": "<base64>", "hash": "<base64>",
                   "set_at": "2026-12-13T09:00:00Z"},
      "previous": {... same fields ..., "expires_at": "2026-12-14T09:00:00Z"}
    }

``previous`` is the code before the last rotation; it keeps working until
``expires_at`` (grace period, default ``access_code.grace_hours`` = 24 h) so
members who got the old code a moment ago are not locked out. It is optional.

The app re-reads the file when its mtime / size / inode change (checked at
most every ``access_code.reread_seconds``). A file that becomes unreadable or
malformed while the app runs keeps the last good code (fail closed: never
"no code") and logs ``guard.access_code_malformed`` with an error code. At
startup a missing or malformed file refuses to start, except in dev mode
(PHENI_DEV_FAKE_STORAGE=1), where the layer is disabled with a warning.

Rotation is a manual representative action (there is no schedule)::

    python -m app.guard.access_code generate   # print a random code (only here)
    python -m app.guard.access_code set        # read the new code from a prompt / stdin
    python -m app.guard.access_code show       # is a code set, since when, grace status

``set`` never takes the code from argv (argv shows up in ``ps`` and shell
history) and never prints it. ``set`` and ``show`` need the app's data directory:
``--data-dir DIR`` (before the command), else PHENI_DATA_DIR; there is no default.

Members type the code with whatever keyboard / IME they have, so codes are
normalised before hashing: NFKC (full-width -> ASCII), case-folded, spaces and
hyphens removed. ``ABCD-efgh`` and ``ａｂｃｄ ＥＦＧＨ`` are the same code.

Privacy: the submitted code is never logged, stored or echoed; logs carry
only ``guard.access_granted`` / ``guard.access_denied`` / ``guard.access_throttled``
with a duration and an error code.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import contextlib
import getpass
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
import tempfile
import time
import unicodedata
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.guard.data_dir import cli_data_dir
from app.logs import log_event
from app.web.guard_hook import GuardDecision

logger = logging.getLogger("app.guard")

ACCESS_FILE = "access_code.json"
FILE_VERSION = 1
MAX_FILE_BYTES = 8192
MIN_CODE_CHARS = 8  # after normalisation
MAX_CODE_CHARS = 128  # longer input is rejected without hashing
DEFAULT_GRACE_HOURS = 24.0
# Per-IP-hash attempt windows kept before stale ones are pruned.
_MAX_IP_WINDOWS = 10_000

# scrypt: 16 MiB, ~50 ms per hash. Stored per entry so it can be raised later.
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
_DKLEN = 32
_SALT_BYTES = 16
_MAXMEM = 64 * 1024 * 1024

# generate: 12 symbols, no look-alikes (0/o, 1/l/i), grouped 4-4-4; ~59 bits.
_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
_GROUPS = (4, 4, 4)
_SEPARATORS = frozenset("-_‐‑‒–—―−ー")


class AccessCodeFileError(ValueError):
    """access_code.json is missing or malformed; ``code`` is safe to log."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class AccessCodeConfigError(RuntimeError):
    """No usable access code at startup in production (refuse to start)."""


# ---------------------------------------------------------------- hashing


def normalize_code(code: str) -> str:
    text = unicodedata.normalize("NFKC", code).casefold()
    return "".join(ch for ch in text if not ch.isspace() and ch not in _SEPARATORS)


def _scrypt(normalized: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        normalized.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=_MAXMEM, dklen=_DKLEN
    )


@dataclass(frozen=True, repr=False)
class CodeHash:
    salt: bytes
    digest: bytes
    n: int = SCRYPT_N
    r: int = SCRYPT_R
    p: int = SCRYPT_P
    set_at: datetime | None = None
    expires_at: datetime | None = None

    @classmethod
    def create(cls, code: str, *, now: datetime) -> CodeHash:
        normalized = normalize_code(code)
        salt = secrets.token_bytes(_SALT_BYTES)
        digest = _scrypt(normalized, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
        return cls(salt=salt, digest=digest, set_at=now)

    def matches(self, normalized: str) -> bool:
        candidate = _scrypt(normalized, self.salt, self.n, self.r, self.p)
        return hmac.compare_digest(candidate, self.digest)

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "kdf": "scrypt",
            "n": self.n,
            "r": self.r,
            "p": self.p,
            "salt": base64.b64encode(self.salt).decode("ascii"),
            "hash": base64.b64encode(self.digest).decode("ascii"),
        }
        if self.set_at is not None:
            out["set_at"] = _iso(self.set_at)
        if self.expires_at is not None:
            out["expires_at"] = _iso(self.expires_at)
        return out

    def __repr__(self) -> str:
        return "CodeHash(<redacted>)"


@dataclass(frozen=True, repr=False)
class AccessCodeConfig:
    current: CodeHash
    previous: CodeHash | None = None

    def previous_valid(self, now: datetime) -> bool:
        p = self.previous
        return p is not None and p.expires_at is not None and now < p.expires_at

    def match(self, code: str, now: datetime) -> CodeHash | None:
        """The entry ``code`` matches: the current code, or the previous one in
        its grace period; else None."""
        if not code or len(code) > MAX_CODE_CHARS:
            return None
        normalized = normalize_code(code)
        if not normalized:
            return None
        if self.current.matches(normalized):
            return self.current
        if self.previous_valid(now) and self.previous.matches(normalized):  # type: ignore[union-attr]
            return self.previous
        return None

    def verify(self, code: str, now: datetime) -> bool:
        return self.match(code, now) is not None

    def to_json(self) -> dict[str, Any]:
        return {
            "version": FILE_VERSION,
            "current": self.current.to_json(),
            "previous": self.previous.to_json() if self.previous is not None else None,
        }

    def __repr__(self) -> str:
        return "AccessCodeConfig(<redacted>)"


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_time(value: Any, code: str) -> datetime:
    if not isinstance(value, str):
        raise AccessCodeFileError(code)
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as e:
        raise AccessCodeFileError(code) from e
    if dt.tzinfo is None:
        raise AccessCodeFileError(code)
    return dt


def _b64(value: Any, code: str) -> bytes:
    if not isinstance(value, str):
        raise AccessCodeFileError(code)
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as e:
        raise AccessCodeFileError(code) from e


def _int_in(value: Any, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise AccessCodeFileError("ACCESS_BAD_KDF_PARAMS")
    return value


def _parse_entry(raw: Any, *, needs_expiry: bool) -> CodeHash:
    if not isinstance(raw, dict):
        raise AccessCodeFileError("ACCESS_BAD_ENTRY")
    allowed = {"kdf", "n", "r", "p", "salt", "hash", "set_at", "expires_at"}
    if set(raw) - allowed:
        raise AccessCodeFileError("ACCESS_UNKNOWN_KEY")
    if raw.get("kdf") != "scrypt":
        raise AccessCodeFileError("ACCESS_BAD_KDF")
    n = _int_in(raw.get("n"), 2**10, 2**20)
    if n & (n - 1):
        raise AccessCodeFileError("ACCESS_BAD_KDF_PARAMS")
    r = _int_in(raw.get("r"), 1, 32)
    p = _int_in(raw.get("p"), 1, 16)
    if 128 * r * n > _MAXMEM // 2:
        raise AccessCodeFileError("ACCESS_BAD_KDF_PARAMS")
    salt = _b64(raw.get("salt"), "ACCESS_BAD_SALT")
    digest = _b64(raw.get("hash"), "ACCESS_BAD_HASH")
    if len(salt) < 16:
        raise AccessCodeFileError("ACCESS_BAD_SALT")
    if len(digest) != _DKLEN:
        raise AccessCodeFileError("ACCESS_BAD_HASH")
    set_at = _parse_time(raw["set_at"], "ACCESS_BAD_TIME") if "set_at" in raw else None
    expires_at = None
    if "expires_at" in raw:
        expires_at = _parse_time(raw["expires_at"], "ACCESS_BAD_TIME")
    elif needs_expiry:
        raise AccessCodeFileError("ACCESS_PREVIOUS_NO_EXPIRY")
    return CodeHash(salt, digest, n, r, p, set_at, expires_at)


def parse_access_file(data: bytes) -> AccessCodeConfig:
    """Strict parse; raises :class:`AccessCodeFileError` with a code on any problem."""
    if len(data) > MAX_FILE_BYTES:
        raise AccessCodeFileError("ACCESS_TOO_LARGE")
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise AccessCodeFileError("ACCESS_INVALID_JSON") from e
    if not isinstance(raw, dict):
        raise AccessCodeFileError("ACCESS_NOT_OBJECT")
    if set(raw) - {"version", "current", "previous"}:
        raise AccessCodeFileError("ACCESS_UNKNOWN_KEY")
    if raw.get("version") != FILE_VERSION:
        raise AccessCodeFileError("ACCESS_BAD_VERSION")
    current = _parse_entry(raw.get("current"), needs_expiry=False)
    prev_raw = raw.get("previous")
    previous = _parse_entry(prev_raw, needs_expiry=True) if prev_raw is not None else None
    return AccessCodeConfig(current, previous)


def read_access_file(data_dir: Path) -> AccessCodeConfig:
    path = Path(data_dir) / ACCESS_FILE
    try:
        with path.open("rb") as f:
            data = f.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError as e:
        raise AccessCodeFileError("ACCESS_MISSING") from e
    except OSError as e:
        raise AccessCodeFileError(f"ACCESS_{type(e).__name__.upper()}"[:64]) from e
    return parse_access_file(data)


# ---------------------------------------------------------------- source


class AccessCodeSource:
    """Cached reader of access_code.json; re-parses when the file changes.

    Never raises from :meth:`config`. A problem after a good load keeps the
    last good code (the gate stays closed to wrong codes either way)."""

    def __init__(
        self,
        data_dir: Path,
        *,
        reread_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / ACCESS_FILE
        self._reread_s = reread_s
        self._clock = clock
        self._config: AccessCodeConfig | None = None
        self._stamp: tuple[int, int, int] | None = None
        self._checked_at: float | None = None
        self._last_problem: str | None = None

    def load_strict(self) -> AccessCodeConfig:
        """Startup: load now or raise :class:`AccessCodeFileError`."""
        stamp = self._stat()
        config = read_access_file(self.data_dir)
        self._config, self._stamp, self._checked_at = config, stamp, self._clock()
        return config

    def _stat(self) -> tuple[int, int, int] | None:
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def _note(self, problem: str | None) -> None:
        if problem != self._last_problem and problem is not None:
            log_event(
                logger, "guard.access_code_malformed", error_code=problem, level=logging.ERROR
            )
        self._last_problem = problem

    def _refresh(self) -> None:
        stamp = self._stat()
        if stamp is not None and stamp == self._stamp:
            return
        self._stamp = stamp
        try:
            config = read_access_file(self.data_dir)
        except AccessCodeFileError as e:
            self._note(e.code)
            return
        if self._config is not None:
            log_event(logger, "guard.access_code_changed")
        self._config = config
        self._note(None)

    def config(self) -> AccessCodeConfig | None:
        now = self._clock()
        if self._checked_at is None or now - self._checked_at >= self._reread_s:
            self._checked_at = now
            try:
                self._refresh()
            except Exception as e:  # noqa: BLE001 - keep the last good code
                self._note(f"ACCESS_{type(e).__name__.upper()}"[:64])
        return self._config


class StaticAccessCode:
    """A fixed code configuration (tests)."""

    def __init__(self, config: AccessCodeConfig) -> None:
        self.value = config

    def config(self) -> AccessCodeConfig | None:
        return self.value


# ---------------------------------------------------------------- layer


def _reject(code: str, status: int, **kw: Any) -> GuardDecision:
    return GuardDecision(allowed=False, error_code=code, status_code=status, **kw)


class AccessCodeLayer:
    """Slot 1 of the guard chain.

    * ``access`` (POST /access): check the submitted code. Wrong -> generic
      message on the access page; correct -> pass (the web layer creates the
      session and marks it admitted in the in-memory session store).
    * ``lang`` / ``abandon``: always pass (switching language on the access
      page; leaving).
    * everything else: only for a session cookie the store marks as
      admitted; otherwise the access page.

    Wrong codes are counted in sliding one-minute windows (memory only):

    * per client-address hash (``ctx.client_hash``, see
      :mod:`app.guard.ip_rate`): more than ``max_failures_per_ip_per_minute``
      failed or in-flight attempts from one hash and further attempts from
      that hash are refused without checking. One person typing wrong codes
      no longer blocks everyone. The windows are keyed by the hash only and
      are cleared when the daily salt rotates.
    * globally, as a higher backstop (``max_failures_per_minute``) against
      guesses spread over many addresses, and for requests without a usable
      client address.
    """

    name = "access_code"

    def __init__(
        self,
        source: AccessCodeSource | StaticAccessCode,
        *,
        is_admitted: Callable[[str], bool],
        max_failures_per_minute: int = 30,
        max_failures_per_ip_per_minute: int = 10,
        ip_day: Callable[[], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.source = source
        self.is_admitted = is_admitted
        self.max_failures_per_minute = max_failures_per_minute
        self.max_failures_per_ip_per_minute = max_failures_per_ip_per_minute
        # The IP hasher's current salt day: windows are dropped when it changes.
        self.ip_day = ip_day
        self.clock = clock
        self.wall_clock = wall_clock
        self._attempts: deque[float] = deque()
        self._per_ip: dict[str, deque[float]] = {}
        self._per_ip_day: Any = None

    @staticmethod
    def _prune_window(window: deque[float], now: float) -> None:
        while window and now - window[0] >= 60.0:
            window.popleft()

    def _prune(self, now: float) -> None:
        self._prune_window(self._attempts, now)

    def _ip_window(self, key: str | None, now: float) -> deque[float] | None:
        if key is None or not self.max_failures_per_ip_per_minute:
            return None
        day = self.ip_day() if self.ip_day is not None else None
        if day != self._per_ip_day:
            self._per_ip.clear()  # new salt: yesterday's hashes mean nothing
            self._per_ip_day = day
        if len(self._per_ip) > _MAX_IP_WINDOWS:
            for k in list(self._per_ip):
                self._prune_window(self._per_ip[k], now)
                if not self._per_ip[k]:
                    del self._per_ip[k]
        window = self._per_ip.setdefault(key, deque())
        self._prune_window(window, now)
        return window

    async def check(self, ctx: Any) -> GuardDecision | None:
        action = ctx.action
        if action in ("lang", "abandon"):
            return None
        if action == "access":
            result = await self._verify(ctx.value("code"), getattr(ctx, "client_hash", None))
            if isinstance(result, GuardDecision):
                return result
            ctx.admission = result.salt
            return None
        sid = getattr(ctx, "cookie_sid", None)
        if sid and self.is_admitted(sid):
            return None
        return _reject(
            "GUARD_ACCESS_REQUIRED", 200 if action == "view" else 403, view="access_code"
        )

    def may_renew(self, admission: bytes) -> bool:
        """May a finished session's admission go on to a fresh session?

        Only while the code it was admitted with is still the current one. After
        a rotation the member enters a code again, so neither a replaced code
        nor its grace period is stretched by finishing one session after
        another."""
        config = self.source.config()
        return config is not None and hmac.compare_digest(admission, config.current.salt)

    async def _verify(self, code: str, client_hash: str | None = None) -> GuardDecision | CodeHash:
        """The rejection, or the entry of access_code.json the code matched."""
        config = self.source.config()
        if config is None:
            log_event(logger, "guard.access_denied", error_code="GUARD_ACCESS_UNAVAILABLE")
            return _reject("GUARD_ACCESS_UNAVAILABLE", 503, view="access_code")
        now = self.clock()
        self._prune(now)
        window = self._ip_window(client_hash, now)
        if window is not None and len(window) >= self.max_failures_per_ip_per_minute:
            log_event(logger, "guard.access_throttled_ip", error_code="GUARD_ACCESS_THROTTLED")
            return _reject("GUARD_ACCESS_THROTTLED", 429, view="access_code")
        limit = self.max_failures_per_minute
        if limit and len(self._attempts) >= limit:
            log_event(logger, "guard.access_throttled", error_code="GUARD_ACCESS_THROTTLED")
            return _reject("GUARD_ACCESS_THROTTLED", 429, view="access_code")
        # Counted while in flight; removed again on success.
        self._attempts.append(now)
        if window is not None:
            window.append(now)
        started = time.perf_counter()
        matched: CodeHash | None = None
        if code and len(code) <= MAX_CODE_CHARS:
            matched = await asyncio.to_thread(config.match, code, self.wall_clock())
        duration_ms = (time.perf_counter() - started) * 1000
        if matched is not None:
            with contextlib.suppress(ValueError):  # already pruned
                self._attempts.remove(now)
            if window is not None:
                with contextlib.suppress(ValueError):
                    window.remove(now)
            log_event(logger, "guard.access_granted", duration_ms=duration_ms)
            return matched
        log_event(
            logger, "guard.access_denied", duration_ms=duration_ms, error_code="GUARD_ACCESS_DENIED"
        )
        return _reject("GUARD_ACCESS_DENIED", 403, view="access_code")

    def __repr__(self) -> str:
        return "AccessCodeLayer(<redacted>)"


# ---------------------------------------------------------------- CLI


def generate_code() -> str:
    symbols = "".join(secrets.choice(_ALPHABET) for _ in range(sum(_GROUPS)))
    parts, i = [], 0
    for size in _GROUPS:
        parts.append(symbols[i : i + size])
        i += size
    return "-".join(parts)


def write_access_file(data_dir: Path, config: AccessCodeConfig) -> Path:
    """Atomically replace access_code.json (mode 0600: temp file, fsync, rename)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / ACCESS_FILE
    fd, tmp = tempfile.mkstemp(prefix=".access_code-", suffix=".json", dir=data_dir)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(config.to_json(), f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return target


def rotate(
    data_dir: Path, code: str, *, grace_hours: float, now: datetime | None = None
) -> AccessCodeConfig:
    """Make ``code`` the current code; the old current one stays valid for
    ``grace_hours`` (0 = immediately invalid). An unreadable old file is
    replaced without a grace entry."""
    if len(normalize_code(code)) < MIN_CODE_CHARS:
        raise ValueError(f"the code must have at least {MIN_CODE_CHARS} letters or digits")
    if len(code) > MAX_CODE_CHARS:
        raise ValueError(f"the code must be at most {MAX_CODE_CHARS} characters")
    now = now or datetime.now(UTC)
    previous = None
    try:
        old = read_access_file(data_dir)
    except AccessCodeFileError:
        old = None
    if old is not None and grace_hours > 0:
        if old.current.matches(normalize_code(code)):
            raise ValueError("that is already the current code")
        c = old.current
        previous = CodeHash(
            c.salt, c.digest, c.n, c.r, c.p, c.set_at, now + timedelta(hours=grace_hours)
        )
    config = AccessCodeConfig(CodeHash.create(code, now=now), previous)
    write_access_file(data_dir, config)
    return config


def _read_new_code() -> str:
    if sys.stdin.isatty():
        first = getpass.getpass("New access code: ")
        second = getpass.getpass("Repeat: ")
        if first != second:
            raise ValueError("the two entries differ")
        return first
    line = sys.stdin.readline()
    return line.rstrip("\r\n")


def _describe(config: AccessCodeConfig, now: datetime) -> list[str]:
    lines = ["access code: set"]
    if config.current.set_at is not None:
        lines.append(f"set at: {_iso(config.current.set_at)}")
    prev = config.previous
    if prev is None or prev.expires_at is None:
        lines.append("previous code: none")
    elif config.previous_valid(now):
        lines.append(f"previous code: still accepted until {_iso(prev.expires_at)} (grace period)")
    else:
        lines.append(f"previous code: expired at {_iso(prev.expires_at)}")
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    from app.guard.limits import LimitsConfigError, load_limits

    p = argparse.ArgumentParser(
        prog="python -m app.guard.access_code",
        description="The members' shared access code (only its hash is stored).",
    )
    p.add_argument("--data-dir", type=Path, default=None)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show", help="is a code set, since when, grace status (never the code)")
    s = sub.add_parser("set", help="set a new code, read from a hidden prompt or stdin")
    s.add_argument(
        "--grace-hours",
        type=float,
        default=None,
        help="how long the previous code keeps working (default: access_code.grace_hours)",
    )
    sub.add_parser("generate", help="print a random code to hand out (does not set it)")
    args = p.parse_args(argv)

    if args.cmd == "generate":
        print(generate_code())
        print(
            "Not set yet. To use it: python -m app.guard.access_code --data-dir DIR set "
            "(paste it at the prompt).",
            file=sys.stderr,
        )
        return 0

    data_dir = cli_data_dir(args.data_dir)
    if data_dir is None:
        return 2
    now = datetime.now(UTC)
    if args.cmd == "show":
        print(f"file: {data_dir / ACCESS_FILE}")
        try:
            config = read_access_file(data_dir)
        except AccessCodeFileError as e:
            if e.code == "ACCESS_MISSING":
                print("access code: not set")
            else:
                print(f"access code: unreadable ({e.code}); run `set` to replace it")
            return 1
        print("\n".join(_describe(config, now)))
        return 0

    grace = args.grace_hours
    if grace is None:
        try:
            grace = load_limits().access_code.grace_hours
        except LimitsConfigError:
            grace = DEFAULT_GRACE_HOURS
    if grace < 0:
        print("--grace-hours must be >= 0", file=sys.stderr)
        return 2
    try:
        code = _read_new_code()
        config = rotate(data_dir, code, grace_hours=grace, now=now)
    except ValueError as e:
        print(f"not changed: {e}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("not changed", file=sys.stderr)
        return 1
    print(f"written: {data_dir / ACCESS_FILE}")
    print("\n".join(_describe(config, now)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

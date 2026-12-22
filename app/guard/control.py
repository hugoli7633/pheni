"""Global switches: maintenance, read-only, pause new sessions.

The switches live in ``control.json`` in PHENI_DATA_DIR, the only file the
Guard ever touches::

    {"maintenance": false, "read_only": false, "pause_new_sessions": false}

The app re-reads it at most every ``control.reread_seconds``. A missing file
means normal mode. A malformed file also means normal mode (fail safe: the
app keeps running) and logs ``guard.control_malformed`` with an error code,
once per change of the problem, never the file content.

Change the switches with the CLI (atomic write)::

    python -m app.guard.control show
    python -m app.guard.control set maintenance on
    python -m app.guard.control set read_only off
    python -m app.guard.control set pause_new_sessions on
    python -m app.guard.control reset

They need the app's data directory: ``--data-dir DIR`` (before the command), else
PHENI_DATA_DIR; there is no default.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from app.guard.data_dir import cli_data_dir
from app.logs import log_event

logger = logging.getLogger("app.guard")

CONTROL_FILE = "control.json"
MAX_CONTROL_BYTES = 4096
SWITCHES = ("maintenance", "read_only", "pause_new_sessions")
_ALIASES = {"pause": "pause_new_sessions", "readonly": "read_only", "read-only": "read_only"}


@dataclass(frozen=True)
class ControlFlags:
    maintenance: bool = False
    read_only: bool = False
    pause_new_sessions: bool = False


NORMAL = ControlFlags()


class ControlFileError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def parse_control(data: bytes) -> ControlFlags:
    """Strict parse; raises :class:`ControlFileError` with a code on any problem."""
    if len(data) > MAX_CONTROL_BYTES:
        raise ControlFileError("CONTROL_TOO_LARGE")
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise ControlFileError("CONTROL_INVALID_JSON") from e
    if not isinstance(raw, dict):
        raise ControlFileError("CONTROL_NOT_OBJECT")
    unknown = set(raw) - set(SWITCHES)
    if unknown:
        raise ControlFileError("CONTROL_UNKNOWN_KEY")
    values: dict[str, bool] = {}
    for key, value in raw.items():
        if not isinstance(value, bool):
            raise ControlFileError("CONTROL_NOT_BOOL")
        values[key] = value
    return ControlFlags(**values)


class ControlSource:
    """Cached reader of control.json; never raises, falls back to normal mode."""

    def __init__(
        self,
        data_dir: Path,
        *,
        reread_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = Path(data_dir) / CONTROL_FILE
        self._reread_s = reread_s
        self._clock = clock
        self._flags = NORMAL
        self._read_at: float | None = None
        self._last_problem: str | None = None

    def _note(self, problem: str | None, flags: ControlFlags) -> None:
        if problem != self._last_problem and problem not in (None, "CONTROL_MISSING"):
            log_event(logger, "guard.control_malformed", error_code=problem, level=logging.ERROR)
        if flags != self._flags:
            log_event(logger, "guard.control_changed")
        self._last_problem = problem
        self._flags = flags

    def _read(self) -> None:
        try:
            with self.path.open("rb") as f:
                data = f.read(MAX_CONTROL_BYTES + 1)
        except FileNotFoundError:
            self._note("CONTROL_MISSING", NORMAL)
            return
        except OSError as e:
            self._note(f"CONTROL_{type(e).__name__.upper()}"[:64], NORMAL)
            return
        try:
            flags = parse_control(data)
        except ControlFileError as e:
            self._note(e.code, NORMAL)
            return
        self._note(None, flags)

    def flags(self) -> ControlFlags:
        now = self._clock()
        if self._read_at is None or now - self._read_at >= self._reread_s:
            self._read_at = now
            try:
                self._read()
            except Exception as e:  # noqa: BLE001 - fail safe: normal mode
                self._note(f"CONTROL_{type(e).__name__.upper()}"[:64], NORMAL)
        return self._flags


class StaticControl:
    """Fixed flags (tests, or a deployment without a data dir)."""

    def __init__(self, flags: ControlFlags = NORMAL) -> None:
        self.value = flags

    def flags(self) -> ControlFlags:
        return self.value


# ---------------------------------------------------------------- CLI


def write_control(data_dir: Path, flags: ControlFlags) -> Path:
    """Atomically replace control.json (write temp file, then rename)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / CONTROL_FILE
    fd, tmp = tempfile.mkstemp(prefix=".control-", suffix=".json", dir=data_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(asdict(flags), f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return target


def read_control_strict(data_dir: Path) -> ControlFlags:
    path = data_dir / CONTROL_FILE
    if not path.exists():
        return NORMAL
    return parse_control(path.read_bytes())


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m app.guard.control", description="Global switches of the chat service."
    )
    p.add_argument("--data-dir", type=Path, default=None)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show", help="print the current switches")
    s = sub.add_parser("set", help="turn one switch on or off")
    s.add_argument("switch", choices=[*SWITCHES, *_ALIASES])
    s.add_argument("value", choices=["on", "off"])
    sub.add_parser("reset", help="all switches off (normal mode)")
    args = p.parse_args(argv)

    data_dir = cli_data_dir(args.data_dir)
    if data_dir is None:
        return 2
    try:
        current = read_control_strict(data_dir)
    except ControlFileError as e:
        if args.cmd == "show":
            print(f"{data_dir / CONTROL_FILE} is malformed ({e.code}); the app runs in normal mode")
            return 1
        print(f"control.json was malformed ({e.code}); rewriting it", file=sys.stderr)
        current = NORMAL

    if args.cmd == "set":
        name = _ALIASES.get(args.switch, args.switch)
        current = ControlFlags(**{**asdict(current), name: args.value == "on"})
        write_control(data_dir, current)
    elif args.cmd == "reset":
        current = NORMAL
        write_control(data_dir, current)
    print(f"{'file' if args.cmd == 'show' else 'written'}: {data_dir / CONTROL_FILE}")
    for name in SWITCHES:
        print(f"{name}: {'on' if getattr(current, name) else 'off'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

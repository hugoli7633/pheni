"""``pheni`` entry point: dispatch to representative-side subcommands.

Currently ``decrypt``, ``summarize``, ``draft``, ``ticket``, ``publish`` and
``feedback`` (PROJECT_SPEC.md §7). Each lives in its own module under ``cli/``
and registers a subparser in :func:`_build_parser`.
Exit codes: 0 ok, 2 usage/data error (argparse's own error code is 2 too).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from cli import decrypt, draft, feedback, publish, summarize, ticket


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pheni",
        description="Representative's offline tools for フェニ酱 (PROJECT_SPEC §7).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    decrypt.register(subparsers)
    summarize.register(subparsers)
    draft.register(subparsers)
    ticket.register(subparsers)
    publish.register(subparsers)
    feedback.register(subparsers)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())

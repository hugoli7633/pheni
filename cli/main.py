"""``pheni`` entry point: dispatch to representative-side subcommands.

Currently ``summarize``, ``draft``, ``ticket`` and ``publish``
(PROJECT_SPEC.md §7). Each lives in its own module under ``cli/``
and registers a subparser in :func:`_build_parser`.
Exit codes: 0 ok, 2 usage/data error (argparse's own error code is 2 too).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from cli import draft, publish, summarize, ticket


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pheni",
        description="Representative's offline tools for フェニ酱 (PROJECT_SPEC §7).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    summarize.register(subparsers)
    draft.register(subparsers)
    ticket.register(subparsers)
    publish.register(subparsers)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())

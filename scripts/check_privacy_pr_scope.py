"""CI guard: a PR that touches ``tests/privacy/`` must touch nothing else.

PROJECT_SPEC.md §8 / CLAUDE.md: privacy tests may only change in a separate
PR with reasons, reviewed by the representative. Mixing them with other
changes would let a PR weaken a test and the code it guards at once.

    python3 scripts/check_privacy_pr_scope.py --base origin/main   # runs git diff
    git diff --name-only --no-renames A...B | python3 scripts/check_privacy_pr_scope.py -

Stdlib only. Exit codes: 0 ok, 1 mixed PR, 2 usage / git error.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Iterable, Sequence

PROTECTED = "tests/privacy/"


def is_protected(path: str) -> bool:
    return path.strip().removeprefix("./").startswith(PROTECTED)


def violations(paths: Iterable[str]) -> list[str]:
    """Files outside ``tests/privacy/`` that share a PR with privacy-test
    changes. Empty when the PR is fine (no privacy files, or only them)."""
    changed = [p.strip() for p in paths if p.strip()]
    if not any(is_protected(p) for p in changed):
        return []
    return sorted(p for p in changed if not is_protected(p))


def changed_files(base: str, head: str = "HEAD") -> list[str]:
    # --no-renames: a move out of / into tests/privacy/ shows both paths.
    out = subprocess.run(  # noqa: S603
        ["git", "diff", "--name-only", "--no-renames", f"{base}...{head}"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return out.splitlines()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", nargs="?", help="'-' to read file paths from stdin")
    parser.add_argument("--base", help="base ref; changed files come from git diff BASE...HEAD")
    parser.add_argument("--head", default="HEAD")
    args = parser.parse_args(argv)

    if args.source == "-":
        paths = sys.stdin.read().splitlines()
    elif args.base:
        try:
            paths = changed_files(args.base, args.head)
        except (OSError, subprocess.CalledProcessError) as e:
            print(f"git diff failed ({type(e).__name__})", file=sys.stderr)
            return 2
    else:
        parser.print_usage(sys.stderr)
        return 2

    bad = violations(paths)
    if not bad:
        print("privacy PR scope: ok")
        return 0
    print(
        "This PR changes tests/privacy/ together with other files.\n"
        "Privacy-test changes need a separate PR that changes ONLY tests/privacy/,\n"
        "with the reasons written in its description (PROJECT_SPEC §8, CLAUDE.md).\n"
        "Files outside tests/privacy/ in this PR:",
        file=sys.stderr,
    )
    for path in bad:
        print(f"  {path}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

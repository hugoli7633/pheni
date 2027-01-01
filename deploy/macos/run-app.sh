#!/bin/sh
# run-app.sh — wrapper for the com.pheni.app LaunchAgent (PROJECT_SPEC §9).
#
# launchd cannot source an env file, so this script sources the 0600 env file
# (default: ~/.config/pheni/pheni.env, override with PHENI_ENV_FILE), checks
# it, and execs "uv run python -m app" (uv path via PHENI_UV, set by the
# rendered plist; falls back to PATH). With PHENI_PYTHON set (Linux,
# deploy/linux/run.sh) it execs that interpreter instead, without uv.
#
# Privacy: nothing below ever prints an env value — only fixed messages and
# file paths. The app itself logs only event / duration / error code.
set -u
umask 077

REPO_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd) || exit 1
ENV_FILE=${PHENI_ENV_FILE:-${HOME:?HOME is not set}/.config/pheni/pheni.env}
UV=${PHENI_UV:-uv}
PYTHON=${PHENI_PYTHON:-}

die() {
	printf 'pheni run-app: %s\n' "$1" >&2
	exit 1
}

[ -f "$ENV_FILE" ] || die "env file not found: $ENV_FILE (copy deploy/macos/README.md's example, chmod 600 it)"

# The env file may hold tokens; refuse anything group/world readable so a
# stray chmod cannot leak it to other local users.
PERMS=$(stat -f '%Lp' "$ENV_FILE" 2>/dev/null) ||
	PERMS=$(stat -c '%a' "$ENV_FILE" 2>/dev/null) ||
	die "cannot stat $ENV_FILE"
PERM_DEC=$(printf '%d' "0$PERMS" 2>/dev/null) || die "cannot parse mode of $ENV_FILE"
if [ $((PERM_DEC & 0077)) -ne 0 ]; then
	die "$ENV_FILE is group/world readable (mode $PERMS); run: chmod 600 '$ENV_FILE'"
fi

set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

cd "$REPO_DIR" || die "cannot cd to $REPO_DIR"
[ -z "$PYTHON" ] || exec "$PYTHON" -m app
exec "$UV" run python -m app

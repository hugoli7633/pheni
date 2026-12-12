#!/bin/sh
# run-app.sh — wrapper for the com.pheni.app LaunchAgent (PROJECT_SPEC §9).
#
# launchd cannot source an env file, so this script sources the 0600 env file
# (default: ~/.config/pheni/pheni.env, override with PHENI_ENV_FILE), checks
# it, and execs "uv run python -m app" (uv path via PHENI_UV, set by the
# rendered plist; falls back to PATH).
#
# Privacy: nothing below ever prints an env value — only fixed messages and
# file paths. The app itself logs only event / duration / error code.
set -u
umask 077

REPO_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd) || exit 1
ENV_FILE=${PHENI_ENV_FILE:-${HOME:?HOME is not set}/.config/pheni/pheni.env}
UV=${PHENI_UV:-uv}

die() {
	printf 'pheni run-app: %s\n' "$1" >&2
	exit 1
}

[ -f "$ENV_FILE" ] || die "env file not found: $ENV_FILE (copy deploy/macos/README.md's example, chmod 600 it)"

# The env file may hold the age recipients and the LLM endpoint, but never a
# private key; refuse anything group/world readable so a stray chmod cannot
# leak it to other local users.
PERMS=$(stat -f '%Lp' "$ENV_FILE" 2>/dev/null) ||
	PERMS=$(stat -c '%a' "$ENV_FILE" 2>/dev/null) ||
	die "cannot stat $ENV_FILE"
PERM_DEC=$(printf '%d' "0$PERMS" 2>/dev/null) || die "cannot parse mode of $ENV_FILE"
if [ $((PERM_DEC & 0077)) -ne 0 ]; then
	die "$ENV_FILE is group/world readable (mode $PERMS); run: chmod 600 '$ENV_FILE'"
fi

# A private key anywhere in the file (any letter case) means the server would
# hold data it can decrypt by itself — against constraint 4.
if grep -qi 'AGE-SECRET-KEY' "$ENV_FILE"; then
	die "$ENV_FILE contains an AGE-SECRET-KEY (any case); the server must hold only age PUBLIC keys"
fi

set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

if [ -z "${PHENI_AGE_RECIPIENTS:-}" ]; then
	die "PHENI_AGE_RECIPIENTS is empty in $ENV_FILE; set the representative's age PUBLIC key(s) (age1...)"
fi

cd "$REPO_DIR" || die "cannot cd to $REPO_DIR"
exec "$UV" run python -m app

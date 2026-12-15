#!/bin/sh
# run-caddy.sh — wrapper for the com.pheni.caddy LaunchAgent (PROJECT_SPEC §9).
#
# launchd cannot source an env file, so this script sources the 0600 env file
# (default: ~/.config/pheni/pheni.env, override with PHENI_ENV_FILE) — the
# Caddyfile reads PHENI_HTTP_PORT / PHENI_HTTP_BIND / PHENI_DATA_DIR /
# PHENI_CADDY_ROOT / PHENI_APP_UPSTREAM / PHENI_COMMIT_SHA from it — and execs
# "caddy run --config deploy/caddy/Caddyfile --adapter caddyfile" (caddy path
# via PHENI_CADDY, set by the rendered plist; falls back to PATH).
#
# Same env-file checks as run-app.sh (the two services share one env file).
# Nothing below ever prints an env value — only fixed messages and paths.
set -u
umask 077

REPO_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd) || exit 1
ENV_FILE=${PHENI_ENV_FILE:-${HOME:?HOME is not set}/.config/pheni/pheni.env}
CADDY=${PHENI_CADDY:-caddy}

die() {
	printf 'pheni run-caddy: %s\n' "$1" >&2
	exit 1
}

[ -f "$ENV_FILE" ] || die "env file not found: $ENV_FILE (copy deploy/macos/README.md's example, chmod 600 it)"

# Refuse group/world readable files: the shared env file must not leak to
# other local users (see run-app.sh for the same check).
PERMS=$(stat -f '%Lp' "$ENV_FILE" 2>/dev/null) ||
	PERMS=$(stat -c '%a' "$ENV_FILE" 2>/dev/null) ||
	die "cannot stat $ENV_FILE"
PERM_DEC=$(printf '%d' "0$PERMS" 2>/dev/null) || die "cannot parse mode of $ENV_FILE"
if [ $((PERM_DEC & 0077)) -ne 0 ]; then
	die "$ENV_FILE is group/world readable (mode $PERMS); run: chmod 600 '$ENV_FILE'"
fi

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

# The macOS deploy is loopback-only by design: Tailscale Funnel is the only
# inbound door, so the LAN must not reach the app over plain HTTP (see
# deploy/macos/funnel.md and the lsof check in deploy/macos/checklist.md).
# The env file can widen it (e.g. PHENI_HTTP_BIND=0.0.0.0); nothing is echoed.
: "${PHENI_HTTP_BIND:=127.0.0.1}"
export PHENI_HTTP_BIND

cd "$REPO_DIR" || die "cannot cd to $REPO_DIR"
exec "$CADDY" run --config deploy/caddy/Caddyfile --adapter caddyfile

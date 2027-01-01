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
# PHENI_EDGE_DOMAIN set: Caddy also serves the self-hosted entry on
# 127.0.0.1:8444 (deploy/edge/README.md). Unset or empty: only :8088, as
# before. A mistake in the entry's settings switches off that entry only, with
# a message; the Funnel entry keeps running.
#
# Caddy's stderr goes through deploy/caddy/stderr-filter.awk, which leaves out
# client addresses (constraint 3).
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

set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

# The macOS deploy is loopback-only by design: Tailscale Funnel is the only
# inbound door, so the LAN must not reach the app over plain HTTP (see
# deploy/macos/funnel.md and the lsof check in deploy/macos/checklist.md).
# The env file can widen it (e.g. PHENI_HTTP_BIND=0.0.0.0); nothing is echoed.
: "${PHENI_HTTP_BIND:=127.0.0.1}"
export PHENI_HTTP_BIND

cd "$REPO_DIR" || die "cannot cd to $REPO_DIR"

# --- self-hosted entry (optional) ---------------------------------------------

# Set below, and only there: the Caddyfile must not see values from elsewhere.
unset PHENI_EDGE_SITE PHENI_EDGE_ACME_CA PHENI_EDGE_PORT

edge_off() {
	printf 'pheni run-caddy: self-hosted entry is OFF: %s\n' "$1" >&2
}

edge_setup() {
	domain=$PHENI_EDGE_DOMAIN
	# A plain lower-case host name; it becomes a site address in the Caddyfile.
	# The first pattern also refuses a line break, which grep would not see.
	case $domain in
	*[!a-z0-9.-]*) valid=0 ;;
	*) valid=1 ;;
	esac
	if [ "$valid" = 0 ] || ! printf '%s\n' "$domain" | LC_ALL=C grep -Eqx \
		'([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?'; then
		edge_off 'PHENI_EDGE_DOMAIN is not a plain lower-case host name'
		return
	fi
	case ${PHENI_EDGE_ACME:-production} in
	production) ca_host=acme-v02.api.letsencrypt.org ;;
	staging) ca_host=acme-staging-v02.api.letsencrypt.org ;;
	*)
		edge_off 'PHENI_EDGE_ACME must be production or staging'
		return
		;;
	esac
	# Certificates, their keys and the ACME account: owner-only, not in the repo.
	tls_dir=${PHENI_EDGE_TLS_DIR:-$HOME/.local/share/pheni-tls}
	if ! mkdir -p "$tls_dir" || ! tls_dir=$(CDPATH= cd -- "$tls_dir" && pwd -P); then
		edge_off 'cannot use PHENI_EDGE_TLS_DIR'
		return
	fi
	case $tls_dir/ in
	"$(pwd -P)"/*)
		edge_off 'PHENI_EDGE_TLS_DIR must be outside the repository'
		return
		;;
	esac
	mode=$(stat -f '%Lp' "$tls_dir" 2>/dev/null) || mode=$(stat -c '%a' "$tls_dir" 2>/dev/null)
	if [ "$mode" != 700 ]; then
		edge_off "PHENI_EDGE_TLS_DIR has mode $mode; run: chmod 700 on it"
		return
	fi
	# Without this file Caddy would register an account of its own, which the
	# CAA record does not name.
	if [ ! -s "$tls_dir/caddy/acme/$ca_host-directory/users/default/default.json" ]; then
		edge_off 'no registered ACME account; run deploy/macos/acme_account.py first'
		return
	fi
	# Caddy's storage is $XDG_DATA_HOME/caddy.
	XDG_DATA_HOME=$tls_dir
	PHENI_EDGE_ACME_CA=https://$ca_host/directory
	PHENI_EDGE_SITE=https://$domain:8444
	export XDG_DATA_HOME PHENI_EDGE_ACME_CA PHENI_EDGE_SITE
}

[ -z "${PHENI_EDGE_DOMAIN:-}" ] || edge_setup

# --- run ------------------------------------------------------------------------

# A named pipe, not `caddy | awk`: exec keeps Caddy as launchd's own process, so
# signals and exit codes are Caddy's. The filter ends when Caddy does.
PIPE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/pheni-caddy.XXXXXX") || die "cannot create a temp dir"
mkfifo -m 600 "$PIPE_DIR/stderr" || die "cannot create the log pipe"
# mawk (Debian's awk) would hold messages back until it has read 4 KB of them,
# and then give them the wrong hour.
case $(awk -W version 2>/dev/null </dev/null) in
mawk*) set -- -W interactive ;;
*) set -- ;;
esac
LC_ALL=C awk "$@" -f deploy/caddy/stderr-filter.awk <"$PIPE_DIR/stderr" >&2 &
exec 3>"$PIPE_DIR/stderr"
rm -rf "$PIPE_DIR"
exec "$CADDY" run --config deploy/caddy/Caddyfile --adapter caddyfile 2>&3 3>&-

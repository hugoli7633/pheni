#!/bin/sh
# run.sh — what the systemd units start, as the service user:
#
#   run.sh app | caddy | upload
#   run.sh upload --now      # by hand: everything in the outbox, errors on the
#                            # terminal (sudo -u pheni -H .../run.sh upload --now)
#
# It opens the log file and hands over to the same wrappers as on macOS
# (deploy/macos/run-*.sh), which check and read the env file. The log files are
# opened here and not by systemd (StandardError=append:...): systemd would open
# them as root, in a folder the service user can change.
set -u
umask 077

REPO_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd) || exit 1
LOG_DIR=${PHENI_LOG_DIR:-/var/lib/pheni/logs}

: "${PHENI_ENV_FILE:=/etc/pheni/pheni.env}"
: "${PHENI_PYTHON:=$REPO_DIR/.venv/bin/python}"
: "${PHENI_CADDY:=/opt/pheni-tools/bin/caddy}"
: "${PHENI_CADDY_ROOT:=$REPO_DIR/deploy/caddy}"
export PHENI_ENV_FILE PHENI_PYTHON PHENI_CADDY PHENI_CADDY_ROOT
# The code directory is read-only for the service.
export PYTHONDONTWRITEBYTECODE=1

# The commit on the pages is the one in the checkout at this start. git refuses
# a repository of another user (root) unless told that it is fine.
commit() {
	PHENI_COMMIT_SHA=$(git -c safe.directory="$REPO_DIR" -C "$REPO_DIR" rev-parse HEAD 2>/dev/null)
	export PHENI_COMMIT_SHA
}

case "${1:-} ${2:-}" in
'app ')
	exec >>"$LOG_DIR/app.log" 2>>"$LOG_DIR/app-error.log"
	commit
	exec "$REPO_DIR/deploy/macos/run-app.sh"
	;;
'caddy ')
	exec >/dev/null 2>>"$LOG_DIR/caddy.log"
	commit
	exec "$REPO_DIR/deploy/macos/run-caddy.sh"
	;;
'upload ')
	exec >/dev/null 2>>"$LOG_DIR/upload.log"
	exec "$REPO_DIR/deploy/macos/run-upload.sh"
	;;
'upload --now')
	exec "$REPO_DIR/deploy/macos/run-upload.sh" --now
	;;
*)
	printf 'usage: %s app | caddy | upload [--now]\n' "$0" >&2
	exit 2
	;;
esac

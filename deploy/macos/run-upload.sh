#!/bin/sh
# run-upload.sh — wrapper for the com.pheni.upload LaunchAgent (PROJECT_SPEC
# §2 "加密摘要（age）→ rclone → 代表个人 Google Drive", §6).
#
# Moves the encrypted outbox ($PHENI_DATA_DIR/outbox/*.age) to the
# representative's Google Drive with rclone. The app process itself never
# talks to the network for this; launchd runs this script every 300 s.
#
# `rclone move` deletes a local file only after the upload is verified, so a
# failed run leaves the ciphertext in the outbox and the next run retries it:
# the outbox directory IS the retry queue. `--min-age 10s` skips files that
# are still being written (the app writes a .tmp and renames it anyway, and
# `--include '*.age'` never matches the .tmp).
#
# Settings: PHENI_DATA_DIR (env file, required), PHENI_RCLONE_REMOTE (env file,
# default gdrive:pheni-outbox), PHENI_RCLONE (rclone binary, set by the
# rendered plist; falls back to PATH). The rclone remote itself lives in
# ~/.config/rclone/rclone.conf (mode 0600).
#
# Privacy: nothing below prints an env value, a token or a file name; only
# fixed messages and the env-file path. rclone runs with -q, so it prints only
# errors. Only ciphertext ever leaves the machine.
set -u
umask 077

ENV_FILE=${PHENI_ENV_FILE:-${HOME:?HOME is not set}/.config/pheni/pheni.env}
RCLONE=${PHENI_RCLONE:-rclone}

die() {
	printf 'pheni run-upload: %s\n' "$1" >&2
	exit 1
}

[ -f "$ENV_FILE" ] || die "env file not found: $ENV_FILE (see deploy/macos/README.md)"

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

# Sourced WITHOUT exporting: rclone gets no app setting (LLM endpoint, API
# key, ...) in its environment, only the arguments below.
PHENI_DATA_DIR=
PHENI_RCLONE_REMOTE=
# shellcheck disable=SC1090
. "$ENV_FILE"

[ -n "$PHENI_DATA_DIR" ] || die "PHENI_DATA_DIR is empty in $ENV_FILE"
REMOTE=${PHENI_RCLONE_REMOTE:-gdrive:pheni-outbox}
OUTBOX="$PHENI_DATA_DIR/outbox"

# Nothing submitted yet: nothing to do.
[ -d "$OUTBOX" ] || exit 0

exec "$RCLONE" move "$OUTBOX" "$REMOTE" \
	--include '*.age' --min-age 10s -q --stats 0 --retries 3

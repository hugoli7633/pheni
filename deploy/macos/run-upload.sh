#!/bin/sh
# run-upload.sh — wrapper for the com.pheni.upload LaunchAgent (PROJECT_SPEC
# §2 "已确认的脱敏摘要 → rclone → 代表个人 Google Drive", §6).
#
# Moves the confirmed opinions ($PHENI_DATA_DIR/outbox/*.json) to the
# representative's Google Drive with rclone. The app process itself never
# talks to the network for this; launchd runs this script once a day at 04:00.
#
#   run-upload.sh         # what launchd runs: opinions of completed days (JST)
#   run-upload.sh --now   # by hand: everything in the outbox, today included
#
# The app sets each file's time to 00:00 JST of the opinion's date, so
# `--min-age 24h` selects exactly the days that are over. A run at any other
# time (after a wake-up, at login, a retry) therefore uploads the same files
# the 04:00 run would have. Files queued before that rule are given the same
# time here first.
#
# `rclone move` deletes a local file only after the upload is verified, so a
# failed run leaves the files in the outbox: the outbox directory IS the
# retry queue. The daily run tries up to 6 times, 10 minutes apart; whatever
# is left waits for the next day's run. Files still being written are never
# picked up (the app writes a .tmp and renames it; only '*.json' matches). A
# .tmp left by a crash is deleted by the app when it starts.
#
# Settings: PHENI_DATA_DIR (env file, required), PHENI_RCLONE_REMOTE (env file,
# default gdrive:pheni-outbox), PHENI_RCLONE (rclone binary, set by the
# rendered plist; falls back to PATH). The rclone remote itself lives in
# ~/.config/rclone/rclone.conf (mode 0600).
#
# Privacy: nothing below prints an env value, a token or a file name; only
# fixed messages and the env-file path. rclone's own error lines name the file
# (and the second), so the daily run drops them and logs only its exit code;
# `--now`, by hand on a terminal, shows them.
set -u
umask 077

ENV_FILE=${PHENI_ENV_FILE:-${HOME:?HOME is not set}/.config/pheni/pheni.env}
RCLONE=${PHENI_RCLONE:-rclone}

die() {
	printf 'pheni run-upload: %s\n' "$1" >&2
	exit 1
}

NOW=0
case "${1:-}" in
	--now) NOW=1 ;;
	"") ;;
	*)
		printf 'usage: %s [--now]\n' "$0" >&2
		exit 2
		;;
esac

[ -f "$ENV_FILE" ] || die "env file not found: $ENV_FILE (see deploy/macos/README.md)"

PERMS=$(stat -f '%Lp' "$ENV_FILE" 2>/dev/null) ||
	PERMS=$(stat -c '%a' "$ENV_FILE" 2>/dev/null) ||
	die "cannot stat $ENV_FILE"
PERM_DEC=$(printf '%d' "0$PERMS" 2>/dev/null) || die "cannot parse mode of $ENV_FILE"
if [ $((PERM_DEC & 0077)) -ne 0 ]; then
	die "$ENV_FILE is group/world readable (mode $PERMS); run: chmod 600 '$ENV_FILE'"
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

# File times are 00:00 JST of their date (POSIX TZ string: no tzdata needed).
# `touch -c` never creates a file another run has just moved away.
export TZ=JST-9
for f in "$OUTBOX"/*.json; do
	[ -f "$f" ] || continue
	day=$(date -r "$f" +%Y%m%d 2>/dev/null) && touch -c -t "${day}0000" "$f" 2>/dev/null ||
		[ ! -f "$f" ] || die "cannot set the time of a file in the outbox"
done

# By hand: one attempt, so a failure is visible at once.
if [ "$NOW" -eq 1 ]; then
	exec "$RCLONE" move "$OUTBOX" "$REMOTE" \
		--include '*.json' -q --stats 0 --retries 3
fi

attempt=1
while :; do
	"$RCLONE" move "$OUTBOX" "$REMOTE" \
		--include '*.json' --min-age 24h -q --stats 0 --retries 3 2>/dev/null && exit 0
	code=$?
	[ "$attempt" -lt 6 ] ||
		die "upload failed (rclone exit code $code); the files stay in the outbox for the next run; run-upload.sh --now shows why"
	attempt=$((attempt + 1))
	sleep "${PHENI_UPLOAD_RETRY_WAIT_S:-600}"
done

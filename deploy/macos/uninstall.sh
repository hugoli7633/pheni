#!/bin/sh
# uninstall.sh — unload the フェニ酱 LaunchAgents (upload, proxy, app, local
# model) and remove their plists. The data dir (outbox, ticket index, logs), the model
# file and the rclone config are deliberately kept.
#
#   ./uninstall.sh
#
# Never uses sudo. Idempotent: missing plists / unloaded jobs are fine.
set -eu
umask 077

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)
UID_NUM=$(id -u)
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
DATA_DIR=${PHENI_DATA_DIR:-$HOME/.local/share/pheni}

for label in com.pheni.upload com.pheni.caddy com.pheni.app com.pheni.llm; do
	launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true
	if [ -f "$LAUNCH_AGENTS_DIR/$label.plist" ]; then
		rm "$LAUNCH_AGENTS_DIR/$label.plist"
		printf 'removed: %s\n' "$LAUNCH_AGENTS_DIR/$label.plist"
	fi
	printf 'unloaded: %s\n' "$label"
done

printf 'data kept at: %s (delete it by hand if you really want to)\n' "$DATA_DIR"
printf 'any .age files still in its outbox/ were NOT uploaded; run deploy/macos/run-upload.sh --now first if needed\n'
printf 'Tailscale Funnel is not touched here; stop it with: tailscale funnel off (check `tailscale funnel --help`)\n'
printf '(repo stays at %s)\n' "$REPO_DIR"

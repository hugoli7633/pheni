#!/bin/sh
# install.sh — render the LaunchAgent plists into ~/Library/LaunchAgents and
# load them for the current user (PROJECT_SPEC §9, deploy/README.md).
#
#   ./install.sh             # render + load (idempotent: boots out first)
#   ./install.sh --dry-run   # print what it would do, render plists into a
#                            # temp dir, change nothing under $HOME
#
# Never uses sudo: everything is a per-user LaunchAgent (gui/$UID).
# Placeholders __REPO__ / __DATA_DIR__ / __UV__ / __CADDY__ / __LLAMA_SERVER__ /
# __RCLONE__ / __ENV_FILE__ are substituted with sed; paths are escaped for the s|...|g| form (\\ & |).
set -eu
umask 077

DRY_RUN=0
case "${1:-}" in
	--dry-run) DRY_RUN=1 ;;
	"") ;;
	*)
		printf 'usage: %s [--dry-run]\n' "$0" >&2
		exit 2
		;;
esac

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)
UID_NUM=$(id -u)
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
DATA_DIR=${PHENI_DATA_DIR:-$HOME/.local/share/pheni}
UV_BIN=$(command -v uv 2>/dev/null || printf 'uv')
CADDY_BIN=$(command -v caddy 2>/dev/null || printf 'caddy')
# llama.cpp's llama-server for com.pheni.llm. The prebuilt release is not
# on PATH by default, so PHENI_LLAMA_SERVER may name it explicitly.
LLAMA_BIN=${PHENI_LLAMA_SERVER:-$(command -v llama-server 2>/dev/null || printf 'llama-server')}
# rclone for com.pheni.upload (outbox -> Google Drive). Default: PATH, else
# ~/.local/bin/rclone; PHENI_RCLONE may name it explicitly.
RCLONE_BIN=${PHENI_RCLONE:-$(command -v rclone 2>/dev/null || printf '%s' "$HOME/.local/bin/rclone")}
# The wrappers read this; launchd cannot source the env file itself, so the
# path is baked into the rendered plist (default: ~/.config/pheni/pheni.env).
ENV_FILE=${PHENI_ENV_FILE:-$HOME/.config/pheni/pheni.env}
# Load order: the model first, so the app finds it when it starts (it falls
# back to the static form while the model is still loading). The upload job
# last: it only moves what the app has already written.
LABELS="com.pheni.llm com.pheni.app com.pheni.caddy com.pheni.upload"

# Escape a value for use in a sed s|...|g| replacement.
sed_escape() {
	printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'
}

REPO_ESC=$(sed_escape "$REPO_DIR")
DATA_ESC=$(sed_escape "$DATA_DIR")
UV_ESC=$(sed_escape "$UV_BIN")
CADDY_ESC=$(sed_escape "$CADDY_BIN")
LLAMA_ESC=$(sed_escape "$LLAMA_BIN")
RCLONE_ESC=$(sed_escape "$RCLONE_BIN")
ENV_ESC=$(sed_escape "$ENV_FILE")

render() { # render <template> <output>
	sed \
		-e "s|__REPO__|$REPO_ESC|g" \
		-e "s|__DATA_DIR__|$DATA_ESC|g" \
		-e "s|__UV__|$UV_ESC|g" \
		-e "s|__CADDY__|$CADDY_ESC|g" \
		-e "s|__LLAMA_SERVER__|$LLAMA_ESC|g" \
		-e "s|__RCLONE__|$RCLONE_ESC|g" \
		-e "s|__ENV_FILE__|$ENV_ESC|g" \
		"$1" >"$2"
}

if [ "$DRY_RUN" -eq 1 ]; then
	WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/pheni-install.XXXXXX")
	LAUNCH_AGENTS_DIR="$WORK_DIR"
	printf '[dry-run] nothing under $HOME is changed; plists rendered into %s\n' "$WORK_DIR"
else
	mkdir -p "$LAUNCH_AGENTS_DIR"
	# Data + log dir, owner-only (privacy: logs and outbox stay private).
	mkdir -p "$DATA_DIR/logs"
	chmod 0700 "$DATA_DIR" "$DATA_DIR/logs"
fi

for label in $LABELS; do
	render "$SCRIPT_DIR/$label.plist.template" "$LAUNCH_AGENTS_DIR/$label.plist"
	printf 'rendered: %s\n' "$LAUNCH_AGENTS_DIR/$label.plist"
done

if [ ! -f "$ENV_FILE" ]; then
	printf 'WARNING: env file %s does not exist. Create it (mode 0600) with at least:\n' "$ENV_FILE"
	printf '  PHENI_AGE_RECIPIENTS=age1...   (the representative age PUBLIC key)\n'
	printf '  PHENI_DATA_DIR=%s\n' "$DATA_DIR"
	printf '  PHENI_CADDY_ROOT=%s/deploy/caddy\n' "$REPO_DIR"
	printf '  PHENI_LLM_BASE_URL=http://127.0.0.1:8090/v1\n'
	printf '  PHENI_LLM_MODEL=gemma-4-26b-a4b-it-qat\n'
	printf '  PHENI_LLM_MODEL_PATH=/path/to/gemma-4-26B-A4B-it-qat-UD-Q4_K_XL.gguf\n'
	printf 'The wrappers refuse to start without it. See deploy/macos/README.md.\n'
fi

if [ ! -x "$LLAMA_BIN" ]; then
	printf 'WARNING: llama-server not found (%s); com.pheni.llm will keep failing until\n' "$LLAMA_BIN"
	printf 'PHENI_LLAMA_SERVER=/path/to/llama-server is set and install.sh is re-run.\n'
fi

if [ ! -x "$RCLONE_BIN" ]; then
	printf 'WARNING: rclone not found (%s); com.pheni.upload will fail (files stay in\n' "$RCLONE_BIN"
	printf 'the outbox) until PHENI_RCLONE=/path/to/rclone is set and install.sh is re-run.\n'
fi
if [ ! -f "$HOME/.config/rclone/rclone.conf" ]; then
	printf 'WARNING: no ~/.config/rclone/rclone.conf; configure the gdrive remote (scope drive.file)\n'
	printf 'as in deploy/macos/README.md, or uploads keep failing and files stay in the outbox.\n'
fi

if [ "$DRY_RUN" -eq 1 ]; then
	for label in $LABELS; do
		printf '[dry-run] would run: launchctl bootout gui/%s/%s (ignored if not loaded)\n' "$UID_NUM" "$label"
		printf '[dry-run] would run: launchctl bootstrap gui/%s %s\n' "$UID_NUM" "$LAUNCH_AGENTS_DIR/$label.plist"
	done
	printf '[dry-run] data dir would be: %s (mode 0700)\n' "$DATA_DIR"
	printf '[dry-run] llama-server: %s\n' "$LLAMA_BIN"
	printf '[dry-run] rclone: %s\n' "$RCLONE_BIN"
	printf '[dry-run] done; nothing loaded.\n'
	exit 0
fi

for label in $LABELS; do
	# Idempotent: boot out a previous load first; failure just means it was
	# not loaded.
	launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true
	# bootout returns before a running job is gone; bootstrapping it again
	# too early fails with "5: Input/output error". Wait up to 10 s.
	tries=0
	while launchctl print "gui/$UID_NUM/$label" >/dev/null 2>&1 && [ "$tries" -lt 20 ]; do
		sleep 0.5
		tries=$((tries + 1))
	done
	launchctl bootstrap "gui/$UID_NUM" "$LAUNCH_AGENTS_DIR/$label.plist"
	printf 'loaded: %s\n' "$label"
done

printf 'installed. Check: launchctl print gui/%s/com.pheni.app (and com.pheni.llm, com.pheni.caddy, com.pheni.upload)\n' "$UID_NUM"
printf 'Then walk deploy/macos/checklist.md before exposing anything.\n'

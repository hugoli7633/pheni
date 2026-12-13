#!/bin/sh
# run-llm.sh — wrapper for the com.pheni.llm LaunchAgent (PROJECT_SPEC §9).
#
# Runs the local model behind PHENI_LLM_BASE_URL: llama.cpp's llama-server
# with the flags chosen in docs/model-eval-2026-12.md section 1, bound to
# 127.0.0.1 only. launchd restarts it when it exits (KeepAlive).
#
# launchd cannot source an env file, so this script reads the same 0600 env
# file as run-app.sh (default: ~/.config/pheni/pheni.env, override with
# PHENI_ENV_FILE) with the same checks, and execs llama-server (path via
# PHENI_LLAMA_SERVER, set by the rendered plist; falls back to PATH).
#
# Read from the env file:
#   PHENI_LLM_MODEL_PATH  the GGUF file (required)
#   PHENI_LLM_MODEL       name the server answers to (-a); the app sends the
#                         same variable as its model name, so they always match
#                         (default gemma-4-26b-a4b-it-qat)
#   PHENI_LLM_PORT        loopback port (default 8090); PHENI_LLM_BASE_URL
#                         must be http://127.0.0.1:<port>/v1
#
# The env file is sourced WITHOUT exporting: llama-server receives only the
# arguments below, never the app's settings (e.g. PHENI_LLM_API_KEY), and no
# LLAMA_ARG_* line in the env file can change a flag. The host is fixed to
# 127.0.0.1 and is not configurable. Nothing below ever prints an env value —
# only fixed messages and file paths. PHENI_AGE_RECIPIENTS is not required
# here: the model holds no keys, and it must be able to start (and be
# measured) before the representative's public key is set.
set -u
umask 077

ENV_FILE=${PHENI_ENV_FILE:-${HOME:?HOME is not set}/.config/pheni/pheni.env}
LLAMA_SERVER=${PHENI_LLAMA_SERVER:-llama-server}

die() {
	printf 'pheni run-llm: %s\n' "$1" >&2
	exit 1
}

[ -f "$ENV_FILE" ] || die "env file not found: $ENV_FILE (copy deploy/macos/README.md's example, chmod 600 it)"

# Same checks as run-app.sh: the shared env file must not leak to other local
# users and must never hold a private key (constraint 4).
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

# Not `set -a`: the values stay shell variables and are not exported.
# shellcheck disable=SC1090
. "$ENV_FILE"

MODEL_PATH=${PHENI_LLM_MODEL_PATH:-}
ALIAS=${PHENI_LLM_MODEL:-gemma-4-26b-a4b-it-qat}
PORT=${PHENI_LLM_PORT:-8090}

[ -n "$MODEL_PATH" ] || die "PHENI_LLM_MODEL_PATH is empty in $ENV_FILE; set it to the GGUF file (see deploy/macos/README.md)"
[ -f "$MODEL_PATH" ] || die "PHENI_LLM_MODEL_PATH in $ENV_FILE does not point to a file"
case "$PORT" in
	'' | *[!0-9]*) die "PHENI_LLM_PORT in $ENV_FILE is not a number" ;;
esac
if [ "$PORT" -lt 1024 ] || [ "$PORT" -gt 65535 ]; then
	die "PHENI_LLM_PORT in $ENV_FILE must be between 1024 and 65535"
fi
case "$ALIAS" in
	'' | *[!A-Za-z0-9._:-]*) die "PHENI_LLM_MODEL in $ENV_FILE may contain only letters, digits and . _ : -" ;;
esac
case "${PHENI_LLM_BASE_URL:-}" in
	"" | "http://127.0.0.1:$PORT/v1" | "http://127.0.0.1:$PORT/v1/") ;;
	*) printf 'pheni run-llm: warning: PHENI_LLM_BASE_URL in %s does not point at this server (http://127.0.0.1:<PHENI_LLM_PORT>/v1)\n' "$ENV_FILE" >&2 ;;
esac

# Flags: docs/model-eval-2026-12.md section 1 (table "flag | why").
#   --host 127.0.0.1           only the app on this machine reaches the model
#   -c 16384 -np 2             2 slots x 8k = config/limits.yaml llm_parallel
#   --cache-ram 0              no host-RAM prompt cache (constraint 2)
#   --no-slots --no-webui      no endpoint that shows in-flight prompts, no
#                              second chat UI that bypasses the Guard
#   -fit off                   never shrink the context on its own
# Deliberately absent: --slot-save-path, --api-key (would show in ps; the
# server is loopback-only), any raised log verbosity.
exec "$LLAMA_SERVER" \
	-m "$MODEL_PATH" \
	-a "$ALIAS" \
	--host 127.0.0.1 --port "$PORT" \
	-c 16384 -np 2 \
	-ngl 999 -fa on -ctk f16 -ctv f16 \
	--jinja --reasoning off \
	--cache-ram 0 --no-slots --no-webui \
	-fit off

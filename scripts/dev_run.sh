#!/usr/bin/env bash
# Run フェニ酱 locally against the OpenAI-compatible endpoint in your env
# (PHENI_LLM_BASE_URL, PHENI_LLM_MODEL, ...). Development only: never use
# this to serve real members.
#
#   scripts/dev_run.sh                         # reads .env if present
#   PHENI_DEV_FAKE_STORAGE=1 scripts/dev_run.sh  # no age key: in-memory fake
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

export PHENI_HOST="${PHENI_HOST:-127.0.0.1}"
export PHENI_PORT="${PHENI_PORT:-8000}"
export PHENI_DATA_DIR="${PHENI_DATA_DIR:-data/dev}"
# Plain HTTP on localhost: Safari drops Secure cookies over http://.
export PHENI_COOKIE_SECURE="${PHENI_COOKIE_SECURE:-0}"
export PHENI_LLM_BASE_URL="${PHENI_LLM_BASE_URL:-http://127.0.0.1:11434/v1}"

case "$PHENI_HOST" in
  127.0.0.1|localhost|::1) ;;
  *)
    if [ "$PHENI_COOKIE_SECURE" != "1" ]; then
      echo "dev_run: refusing to listen on $PHENI_HOST with PHENI_COOKIE_SECURE=0" >&2
      exit 1
    fi
    ;;
esac

if [ -z "${PHENI_AGE_RECIPIENTS:-}" ] && [ "${PHENI_DEV_FAKE_STORAGE:-0}" != "1" ]; then
  cat >&2 <<'MSG'
dev_run: PHENI_AGE_RECIPIENTS is not set.
  Throwaway test key:  eval "$(uv run python scripts/dev_keygen.py)"
  Or no encryption:    PHENI_DEV_FAKE_STORAGE=1 scripts/dev_run.sh
MSG
  exit 1
fi

echo "dev_run: LLM endpoint $PHENI_LLM_BASE_URL (model ${PHENI_LLM_MODEL:-local-model})" >&2
echo "dev_run: data dir $PHENI_DATA_DIR; open http://$PHENI_HOST:$PHENI_PORT/" >&2
exec uv run python -m app

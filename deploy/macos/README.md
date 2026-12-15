# deploy/macos — launchd deployment for the home Mac mini

Everything here runs as a **per-user LaunchAgent** (`gui/$UID`, no sudo) on the
Mac mini: the local model (llama.cpp `llama-server`), the app and Caddy are
supervised by launchd and restarted when they exit; Caddy is exposed through
Tailscale Funnel. The model runs natively on the host (Metal GPU, PROJECT_SPEC
§9); the app only needs `PHENI_LLM_BASE_URL` pointing at it, so another
OpenAI-compatible runtime can replace `com.pheni.llm` without code changes.

## Files

| File | Purpose |
|---|---|
| `com.pheni.app.plist.template` | LaunchAgent for `uv run python -m app` (via `run-app.sh`) |
| `com.pheni.caddy.plist.template` | LaunchAgent for Caddy (via `run-caddy.sh`) |
| `com.pheni.llm.plist.template` | LaunchAgent for llama.cpp `llama-server` (via `run-llm.sh`) |
| `run-app.sh` / `run-caddy.sh` / `run-llm.sh` | wrappers that source the 0600 env file (launchd cannot) and exec the service |
| `install.sh` | render plists into `~/Library/LaunchAgents`, create the data dir (0700), `launchctl bootstrap` — idempotent, `--dry-run` supported, never sudo |
| `uninstall.sh` | `launchctl bootout` + remove plists (data dir and model file kept) |
| `funnel.md` | exposing Caddy `:8088` via Tailscale Funnel + the TLS-decrypting-proxy caveat |
| `checklist.md` | go-live checklist (sleep, UPS, FileVault, keys, tests, …) |

## Install

```sh
# 1. Create the env file FIRST (the wrappers refuse to start without it):
mkdir -p ~/.config/pheni
cat > ~/.config/pheni/pheni.env <<'EOF'
PHENI_AGE_RECIPIENTS=age1...            # the representative's PUBLIC key(s)
PHENI_DATA_DIR=$HOME/.local/share/pheni
PHENI_CADDY_ROOT=<repo>/deploy/caddy
PHENI_HTTP_BIND=127.0.0.1               # loopback-only listen; Funnel is the only inbound door (funnel.md)
PHENI_LLM_BASE_URL=http://127.0.0.1:8090/v1
PHENI_LLM_MODEL=gemma-4-26b-a4b-it-qat  # also the llama-server alias (-a)
PHENI_LLM_MODEL_PATH=$HOME/pheni-models/gemma-4-26B-A4B-it-qat-UD-Q4_K_XL/gemma-4-26B-A4B-it-qat-UD-Q4_K_XL.gguf
PHENI_LLM_RESPONSE_FORMAT=json_schema
PHENI_LLM_TIMEOUT_S=30
PHENI_LLM_MAX_RETRIES=2
UV_CACHE_DIR=$HOME/.local/cache/uv      # optional: keep uv's cache under ~/.local
PHENI_COMMIT_SHA=                       # = git rev-parse HEAD of the deploy
EOF
chmod 600 ~/.config/pheni/pheni.env

# 2. Preview, then install (PHENI_LLAMA_SERVER only if llama-server is not on PATH):
export PHENI_LLAMA_SERVER=$HOME/.local/opt/llama.cpp/llama-b13171/llama-server
deploy/macos/install.sh --dry-run
deploy/macos/install.sh
```

`install.sh` renders the `__REPO__` / `__DATA_DIR__` / `__UV__` / `__CADDY__`
/ `__LLAMA_SERVER__` / `__ENV_FILE__` placeholders with `sed`, creates the
data dir mode 0700, and loads the three jobs (model first, then app, then
Caddy) with `launchctl bootstrap gui/$UID` (booting out any previous load
first, so re-running is safe). It never uses sudo. The `uv`, `caddy` and
`llama-server` paths are taken from `PATH` at install time (or from
`PHENI_LLAMA_SERVER`) and baked into the plists, because launchd's `PATH`
does not include `~/.local/bin`.

## Local model (`com.pheni.llm`)

`run-llm.sh` execs llama.cpp's `llama-server` with exactly the flags chosen in
[docs/model-eval-2026-12.md](../../docs/model-eval-2026-12.md) section 1:

```sh
llama-server -m "$PHENI_LLM_MODEL_PATH" -a "$PHENI_LLM_MODEL" \
  --host 127.0.0.1 --port "${PHENI_LLM_PORT:-8090}" -c 16384 -np 2 \
  -ngl 999 -fa on -ctk f16 -ctv f16 --jinja --reasoning off \
  --cache-ram 0 --no-slots --no-webui -fit off
```

- The host is fixed to `127.0.0.1`: only the app on this machine reaches the
  model. There is no API key (it would show in `ps`).
- `--cache-ram 0` keeps no prompt cache in RAM after a request; `--no-slots`
  and `--no-webui` remove the endpoint that shows in-flight prompts and the
  second chat UI that would bypass the Guard (privacy constraint 2, eval
  report §1).
- The env file is sourced **without exporting**: llama-server sees no app
  setting (e.g. `PHENI_LLM_API_KEY`), and a `LLAMA_ARG_*` line cannot change
  a flag. `PHENI_LLM_MODEL` is both the app's model name and the server alias,
  so the two cannot drift apart. `PHENI_LLM_PORT` (default 8090) must match
  the port in `PHENI_LLM_BASE_URL`; the wrapper warns otherwise.
- It does **not** need `PHENI_AGE_RECIPIENTS`: the model holds no keys, and it
  can be started and measured (`scripts/eval_model.py`) before the
  representative's public key is set.
- Loading the 14 GB of weights takes a while after boot. Until the model
  answers, the app's circuit breaker serves the static form; launchd restarts
  the server whenever it exits (`KeepAlive`, at most every 10 s).
- Upgrading llama.cpp: unpack the new official macOS arm64 release next to
  the old one (`~/.local/opt/llama.cpp/llama-bNNNNN/`, after checking its
  sha256 against the GitHub release asset digest), re-run `install.sh` with
  `PHENI_LLAMA_SERVER` pointing at it, and re-run the eval (report §7).

## Env-file rules (enforced by the wrappers)

The wrappers (`run-app.sh`, `run-caddy.sh`, `run-llm.sh`) refuse to start —
exit 1, message without echoing values — when the env file:

1. is group/world readable (`chmod 600` it);
2. has an empty `PHENI_AGE_RECIPIENTS` (app and Caddy only; see above for
   why the model does not need it);
3. contains `AGE-SECRET-KEY` in any letter case (private keys stay offline —
   privacy constraint 4).

`run-llm.sh` also refuses a missing `PHENI_LLM_MODEL_PATH` file, a
non-numeric or privileged `PHENI_LLM_PORT`, and a `PHENI_LLM_MODEL` with
characters other than letters, digits and `. _ : -`.

They also set `umask 077`, so anything the services create is owner-only, and
the plists set `Umask` 077 so the log files launchd opens are owner-only too.

## Logs

`__DATA_DIR__/logs/` holds `app.log`, `app-error.log` (app stdout/stderr),
`caddy.log` (Caddy stderr; its stdout goes to `/dev/null`) and `llm.log`
(llama-server stderr: load log, errors, request status lines from
`127.0.0.1`; stdout goes to `/dev/null`). The app logs only event type,
duration and error code, Caddy has no access-log directive, and llama-server
at its default verbosity logs no prompt or completion text (eval report §1;
`run-llm.sh` never raises it) — so these files carry no conversation content
and no client IPs (privacy constraint 3). They still live under the 0700 data dir and should be rotated
by hand occasionally.

## Uninstall

```sh
deploy/macos/uninstall.sh    # bootout + remove plists; data dir is kept
```

Then walk `checklist.md` (or its inverse) before declaring the mini retired.

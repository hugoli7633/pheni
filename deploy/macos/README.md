# deploy/macos — launchd deployment for the home Mac mini

Everything here runs as a **per-user LaunchAgent** (`gui/$UID`, no sudo) on the
Mac mini: the app and Caddy are supervised by launchd, exposed through
Tailscale Funnel. The LLM runtime (Ollama / llama.cpp / MLX) runs natively on
the host and is **not** managed here — the app only needs
`PHENI_LLM_BASE_URL` pointing at it (PROJECT_SPEC §9).

## Files

| File | Purpose |
|---|---|
| `com.pheni.app.plist.template` | LaunchAgent for `uv run python -m app` (via `run-app.sh`) |
| `com.pheni.caddy.plist.template` | LaunchAgent for Caddy (via `run-caddy.sh`) |
| `run-app.sh` / `run-caddy.sh` | wrappers that source the 0600 env file (launchd cannot) and exec the service |
| `install.sh` | render plists into `~/Library/LaunchAgents`, create the data dir (0700), `launchctl bootstrap` — idempotent, `--dry-run` supported, never sudo |
| `uninstall.sh` | `launchctl bootout` + remove plists (data dir kept) |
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
PHENI_LLM_BASE_URL=http://127.0.0.1:11434/v1
PHENI_LLM_MODEL=qwen2.5:7b-instruct
PHENI_COMMIT_SHA=                       # = git rev-parse HEAD of the deploy
EOF
chmod 600 ~/.config/pheni/pheni.env

# 2. Preview, then install:
deploy/macos/install.sh --dry-run
deploy/macos/install.sh
```

`install.sh` renders the `__REPO__` / `__DATA_DIR__` / `__UV__` / `__CADDY__`
placeholders with `sed`, creates the data dir mode 0700, and loads both jobs
with `launchctl bootstrap gui/$UID` (booting out any previous load first, so
re-running is safe). It never uses sudo.

## Env-file rules (enforced by the wrappers)

The wrappers (`run-app.sh`, `run-caddy.sh`) refuse to start — exit 1, message
without echoing values — when the env file:

1. is group/world readable (`chmod 600` it);
2. has an empty `PHENI_AGE_RECIPIENTS`;
3. contains `AGE-SECRET-KEY` in any letter case (private keys stay offline —
   privacy constraint 4).

They also set `umask 077`, so anything the services create is owner-only.

## Logs

`__DATA_DIR__/logs/` holds `app.log`, `app-error.log` (app stdout/stderr) and
`caddy.log` (Caddy stderr; its stdout goes to `/dev/null`). The app logs only
event type, duration and error code, and Caddy has no access-log directive —
so these files carry no conversation content and no client IPs (privacy
constraint 3). They still live under the 0700 data dir and should be rotated
by hand occasionally.

## Uninstall

```sh
deploy/macos/uninstall.sh    # bootout + remove plists; data dir is kept
```

Then walk `checklist.md` (or its inverse) before declaring the mini retired.

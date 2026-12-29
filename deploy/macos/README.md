# deploy/macos — launchd deployment for the home Mac mini

Everything here runs as a **per-user LaunchAgent** (`gui/$UID`, no sudo) on the
Mac mini: the local model (llama.cpp `llama-server`), the app and Caddy are
supervised by launchd and restarted when they exit; Caddy is exposed through
Tailscale Funnel. A fourth job (`com.pheni.upload`), once a day, moves the
confirmed opinions to the representative's Google Drive with rclone. The model runs natively on the host (Metal GPU, PROJECT_SPEC
§9); the app only needs `PHENI_LLM_BASE_URL` pointing at it, so another
OpenAI-compatible runtime can replace `com.pheni.llm` without code changes.

## Files

| File | Purpose |
|---|---|
| `com.pheni.app.plist.template` | LaunchAgent for `uv run python -m app` (via `run-app.sh`) |
| `com.pheni.caddy.plist.template` | LaunchAgent for Caddy (via `run-caddy.sh`) |
| `com.pheni.llm.plist.template` | LaunchAgent for llama.cpp `llama-server` (via `run-llm.sh`) |
| `com.pheni.upload.plist.template` | daily LaunchAgent (04:00) that moves `outbox/*.json` to Google Drive (via `run-upload.sh`) |
| `run-app.sh` / `run-caddy.sh` / `run-llm.sh` / `run-upload.sh` | wrappers that source the 0600 env file (launchd cannot) and exec the service |
| `install.sh` | render plists into `~/Library/LaunchAgents`, create the data dir (0700), `launchctl bootstrap` — idempotent, `--dry-run` supported, never sudo |
| `uninstall.sh` | `launchctl bootout` + remove plists (data dir and model file kept) |
| `acme_account.py` | registers the ACME account of the self-hosted entry before its first certificate ([../edge/README.md](../edge/README.md)) |
| `funnel.md` | exposing Caddy `:8088` via Tailscale Funnel + the TLS-decrypting-proxy caveat |
| `checklist.md` | go-live checklist (sleep, UPS, FileVault, access, tests, …) |

## Install

```sh
# 1. Create the env file FIRST (the wrappers refuse to start without it):
mkdir -p ~/.config/pheni
cat > ~/.config/pheni/pheni.env <<'EOF'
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
PHENI_RCLONE_REMOTE=gdrive:pheni-outbox # optional; this is the default
PHENI_GITHUB_ISSUE_TOKEN=               # feedback -> public issue; fine-grained PAT, see docs/handover.md 4.10
PHENI_EDGE_DOMAIN=                      # self-hosted entry; empty = off (deploy/edge/README.md)
PHENI_PRIMARY_URL=                      # https://... shown on the pages; both or neither,
PHENI_BACKUP_URL=                       #   and only once the self-hosted entry is in use
EOF
chmod 600 ~/.config/pheni/pheni.env

# 2. Configure the rclone remote (see "Outbox upload" below).

# 3. Preview, then install (PHENI_LLAMA_SERVER / PHENI_RCLONE only if the
#    binary is not on PATH; rclone defaults to ~/.local/bin/rclone):
export PHENI_LLAMA_SERVER=$HOME/.local/opt/llama.cpp/llama-b13171/llama-server
export PHENI_RCLONE=$HOME/.local/bin/rclone
deploy/macos/install.sh --dry-run
deploy/macos/install.sh
```

`install.sh` renders the `__REPO__` / `__DATA_DIR__` / `__UV__` / `__CADDY__`
/ `__LLAMA_SERVER__` / `__RCLONE__` / `__ENV_FILE__` placeholders with `sed`,
creates the data dir mode 0700, and loads the four jobs (model first, then
app, then Caddy, then the upload job) with `launchctl bootstrap gui/$UID` (booting out any previous load
first, so re-running is safe). It never uses sudo. The `uv`, `caddy`,
`llama-server` and `rclone` paths are taken from `PATH` at install time (or
from `PHENI_LLAMA_SERVER` / `PHENI_RCLONE`) and baked into the plists, because launchd's `PATH`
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
- Loading the 14 GB of weights takes a while after boot. Until the model
  answers, the app takes no new opinions or feedback (ticket lookups work) and
  starts again by itself once it does; launchd restarts
  the server whenever it exits (`KeepAlive`, at most every 10 s).
- Upgrading llama.cpp: unpack the new official macOS arm64 release next to
  the old one (`~/.local/opt/llama.cpp/llama-bNNNNN/`, after checking its
  sha256 against the GitHub release asset digest), re-run `install.sh` with
  `PHENI_LLAMA_SERVER` pointing at it, and re-run the eval (report §7).

## Outbox upload (`com.pheni.upload`)

PROJECT_SPEC §2 / §6: confirmed, anonymised summary → rclone → the representative's
personal Google Drive. The app only writes `$PHENI_DATA_DIR/outbox/*.json`
(plaintext, mode 0600; atomically: a `.tmp` file renamed into place, and a
`.tmp` left by a crash is deleted when the app starts) and makes no network call for
this; a separate launchd job, once a day at 04:00 and once at load, runs
`run-upload.sh`:

```sh
"${PHENI_RCLONE:-rclone}" move "$PHENI_DATA_DIR/outbox" "${PHENI_RCLONE_REMOTE:-gdrive:pheni-outbox}" \
  --include '*.json' --min-age 24h -q --stats 0 --retries 3
```

- **Whole days only.** For stronger anonymity the app sets each file's time to
  00:00 JST of the opinion's date, and `--min-age 24h` takes only days that are
  over. So an opinion submitted at any time of day D (its file is 28 hours old at
  04:00 on D+1, 4 hours at 04:00 on D) is uploaded at 04:00 on D+1; an
  opinion not uploaded yet is lost if the Mac's disk fails that day.
- **Asleep or switched off at 04:00**: launchd runs the job on wake-up; after a
  shutdown it runs at the next login (`RunAtLoad`). Either way it uploads what
  the 04:00 run would have.
- **Time zone**: launchd uses the system time zone, so the Mac must be set to
  Japan time (`date +%z` prints `+0900`).

- `rclone move` deletes a local file only after its upload is verified. A
  failed run (network down, token expired) leaves the files in the outbox:
  **the outbox is the retry queue**. The script tries up to 6 times, 10 minutes
  apart (`PHENI_UPLOAD_RETRY_WAIT_S`), then leaves the rest for the next day's
  run and exits 1 (`last exit code` in `launchctl print`). A missing
  outbox dir (nothing submitted yet) exits 0 quietly.
- Only `*.json` files of the outbox leave the machine. The env file is sourced
  *without* exporting, so rclone sees no app setting; the job never prints env
  values or tokens. rclone's own error lines name files, so the daily run drops
  them: `logs/upload.log` holds only the script's fixed messages with rclone's
  exit code. To see the reason of a failure, run `run-upload.sh --now`.
- `PHENI_RCLONE_REMOTE` (env file, default `gdrive:pheni-outbox`) names the
  destination; `PHENI_RCLONE` (baked into the plist by `install.sh`, default
  `~/.local/bin/rclone`) names the binary.

### One-time rclone setup on the Mac mini

Install rclone (official release binary into `~/.local/bin/rclone`, or
Homebrew), then create the remote — signed in with **the representative's
own Google account** and limited to files rclone itself creates:

```sh
rclone config create gdrive drive scope=drive.file
#  (opens a browser for the Google sign-in; on a headless mini use
#   `rclone authorize "drive"` on a machine with a browser, as rclone prompts)
chmod 600 ~/.config/rclone/rclone.conf
rclone mkdir gdrive:pheni-outbox
rclone lsd gdrive:                       # pheni-outbox is listed
```

`scope=drive.file` means the token on the mini can see and change only files
it uploaded, not the rest of the representative's Drive. The token lives in
`~/.config/rclone/rclone.conf` (0600); it is the only credential the upload
needs. Whoever holds it can read the uploaded opinions, so protect it like
them.

The representative pulls on their own machine with
`rclone sync gdrive:pheni-outbox ~/pheni-work/inbox` (docs/handover.md §3),
using their own rclone config there. A `drive.file` token only sees files
created through the same OAuth client, so give that remote
`scope=drive.readonly` (or `drive`) — or the same own client_id as the mini.

**Google client_id.** By default rclone uses its own shared OAuth client_id.
Its quota is shared by all rclone users and is rate limited from 2027-04-01,
so uploads may then start failing with 403 / rate-limit errors (files simply
stay in the outbox). To switch to an own client_id: create a Google Cloud
project, enable the Google Drive API, create an OAuth client of type
*Desktop app* (consent screen: External, add the representative as a test
user, or publish it), then

```sh
rclone config update gdrive client_id=<id> client_secret=<secret>
rclone config reconnect gdrive:          # re-authorise with the new client
```

and check `launchctl print gui/$(id -u)/com.pheni.upload` / `logs/upload.log`
after the next run. See rclone's "Making your own client_id" docs.

### Uploading by hand

```sh
deploy/macos/run-upload.sh --now    # everything in the outbox, today included
```

One attempt, errors on the terminal. If `rclone` is not on `PATH`, prefix it
with `PHENI_RCLONE=$HOME/.local/bin/rclone`. Use it before an uninstall, a disk
or machine change, or for the go-live round trip; in normal operation leave it
to the daily job. `launchctl kickstart gui/$(id -u)/com.pheni.upload` only
starts the daily job early: completed days, not today's opinions.

### Upgrading a running Mac to the daily upload (0.1.7)

No `install.sh` re-run: update the checkout, restart the app, then change the
schedule in the installed plist and reload that one job.

```sh
# 1. In the repo: git pull --ff-only && uv sync --frozen, set PHENI_COMMIT_SHA
#    in the env file, then restart the app and Caddy:
launchctl kickstart -k gui/$(id -u)/com.pheni.app
launchctl kickstart -k gui/$(id -u)/com.pheni.caddy

# 2. Every 300 s -> daily at 04:00 (paths in the plist stay as they are):
P=~/Library/LaunchAgents/com.pheni.upload.plist
cp "$P" ~/com.pheni.upload.plist.bak
plutil -remove StartInterval "$P"
plutil -insert StartCalendarInterval -json '{"Hour":4,"Minute":0}' "$P"
plutil -lint "$P"

# 3. Reload the job:
launchctl bootout gui/$(id -u)/com.pheni.upload
while launchctl print gui/$(id -u)/com.pheni.upload >/dev/null 2>&1; do sleep 1; done
launchctl bootstrap gui/$(id -u) "$P"

# 4. Check:
launchctl print gui/$(id -u)/com.pheni.upload | grep -E '"Hour"|"Minute"|last exit code'
date +%z                                      # +0900
ls -lT "${PHENI_DATA_DIR:-$HOME/.local/share/pheni}/outbox"
```

Files still in the outbox need no manual step: loading the job runs the
script once, which sets their times to 00:00 of their date and uploads those of
completed days; the rest follow at 04:00 the next morning. To roll back, copy
the backup over `$P` and repeat step 3.

## Env-file rules (enforced by the wrappers)

The wrappers (`run-app.sh`, `run-caddy.sh`, `run-llm.sh`, `run-upload.sh`)
refuse to start — exit 1, message without echoing values — when the env file:

1. is group/world readable (`chmod 600` it), or
2. has an empty `PHENI_DATA_DIR` (upload job only).

`PHENI_AGE_RECIPIENTS`, needed before 0.1.14, is ignored and can be removed.

`run-llm.sh` also refuses a missing `PHENI_LLM_MODEL_PATH` file, a
non-numeric or privileged `PHENI_LLM_PORT`, and a `PHENI_LLM_MODEL` with
characters other than letters, digits and `. _ : -`.

They also set `umask 077`, so anything the services create is owner-only, and
the plists set `Umask` 077 so the log files launchd opens are owner-only too.

## Logs

`__DATA_DIR__/logs/` holds `app.log`, `app-error.log` (app stdout/stderr),
`caddy.log` (Caddy stderr; its stdout goes to `/dev/null`), `upload.log`
(fixed messages and rclone's exit code) and `llm.log`
(llama-server stderr: load log, errors, request status lines from
`127.0.0.1`; stdout goes to `/dev/null`). The app logs only event type,
duration and error code, Caddy has no access-log directive and its own
messages lose client addresses in `../caddy/stderr-filter.awk`, and llama-server
at its default verbosity logs no prompt or completion text (eval report §1;
`run-llm.sh` never raises it) — so these files carry no conversation content
and no client IPs (privacy constraint 3). They still live under the 0700 data dir and should be rotated
by hand occasionally.

## Uninstall

```sh
deploy/macos/uninstall.sh    # bootout + remove plists; data dir is kept
```

Then walk `checklist.md` (or its inverse) before declaring the mini retired.

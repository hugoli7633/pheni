# deploy/

| Dir | Contents | Phase |
|---|---|---|
| `caddy/` | `Caddyfile` (no access log) + static bilingual `maintenance.html` | P2 |
| `macos/` | launchd LaunchAgents + wrappers + install/uninstall, Tailscale Funnel notes ([funnel.md](macos/funnel.md)), go-live [checklist](macos/checklist.md) | P1/P2 |
| `edge/` | the optional self-hosted public entry: HAProxy config and [guide](edge/README.md) | P2 |
| `linux/` | systemd services for an ordinary Linux server: [guide](linux/README.md), install/uninstall, [checklist](linux/checklist.md) | P2 |

Deployment is manual and goes through PR + CI + human review (see CLAUDE.md).
Agents never deploy. Set `PHENI_COMMIT_SHA` to the deployed commit so the page
footer shows it (also set it for the Caddy process so the maintenance page can
show it too).

## macOS (the home Mac mini, PROJECT_SPEC §9)

Start at [macos/README.md](macos/README.md): per-user LaunchAgents for the local
model (llama.cpp `llama-server`, loopback only), the app and Caddy (rendered from `macos/*.plist.template` by `macos/install.sh`, no
sudo, idempotent, `--dry-run` supported), wrapper scripts that source a 0600
env file launchd cannot read, [macos/funnel.md](macos/funnel.md) for Tailscale
Funnel HTTPS exposure of Caddy `:8088`, and the go-live
[macos/checklist.md](macos/checklist.md). The app itself only knows
`PHENI_LLM_BASE_URL`, so the model job can be swapped for any other
OpenAI-compatible runtime.

## Linux

Start at [linux/README.md](linux/README.md): app, Caddy and the daily upload as
systemd services of a user without login, for a small server (Debian 12, about
1 GB). The model runs on another machine of your own. The same wrappers
(`macos/run-*.sh`), Caddyfile and log filter are used as on the Mac.

## Two public entries

Caddy serves the Funnel entry on `127.0.0.1:8088`. With `PHENI_EDGE_DOMAIN` set it
also serves the self-hosted entry on `127.0.0.1:8444`, with TLS and only for
connections that carry a PROXY header ([edge/README.md](edge/README.md)). Both use
the same routes in the Caddyfile, so the maintenance flag, the maintenance page
and the proxy settings apply to both. Unset, nothing changes: no second port, no
certificate, no connection to a CA.

## Maintenance mode (Caddy)

The reverse proxy serves `deploy/caddy/maintenance.html` (bilingual, self-contained,
**503**) for **every path** when either:

- the flag file `{$PHENI_DATA_DIR}/maintenance.flag` exists, or
- Caddy itself cannot get a response from the app (it is down or restarting,
  e.g. connection refused → `502`), so the page still shows while the app
  process is dead.

A status the app returns itself passes through unchanged: in particular the
app's own `503` (busy page) is **not** replaced by the maintenance page.

### Toggling maintenance

```sh
# Enter maintenance mode (the flag file's content is ignored).
mkdir -p "${PHENI_DATA_DIR:-/srv/pheni/data}"
touch "${PHENI_DATA_DIR:-/srv/pheni/data}/maintenance.flag"

# Leave maintenance mode.
rm "${PHENI_DATA_DIR:-/srv/pheni/data}/maintenance.flag"
```

No Caddy restart is needed: the flag is checked on every request.

### Extra text on the maintenance page

Without any setup the page says only "under maintenance, please try again
later" (Japanese and Chinese). To add something, e.g. the expected recovery
time, write a small HTML fragment into the data dir, never into the repository:

```sh
mkdir -p "$PHENI_DATA_DIR/maintenance"
cat > "$PHENI_DATA_DIR/maintenance/maintenance_info.html" <<'EOF'
<dl>
  <dt><span lang="ja">復旧予定</span> · <span lang="zh">预计恢复时间</span></dt>
  <dd>6/1 4:00</dd>
</dl>
EOF
rm "$PHENI_DATA_DIR/maintenance/maintenance_info.html"   # back to the default
```

It is read on every request (no restart) and shown to everyone, so keep names
and other private details out of it. It is inserted as is: template syntax in
it does nothing. Caddy serves files from `PHENI_CADDY_ROOT` only and the page can
read only `$PHENI_DATA_DIR/maintenance/`; the outbox, ticket index, feedback
queue and logs are out of reach (`tests/unit/test_caddy_config.py` checks this
against a live Caddy).

### Upgrading a running server to 0.1.8

Before 0.1.8 this text and the announcements were edited in the repository. If
that was done on the server, `git pull --ff-only` stops on the edited files, so
move the edits to the data dir first:

```sh
# In the repo on the server, before the pull. PHENI_DATA_DIR as in the env file:
export PHENI_DATA_DIR=$HOME/.local/share/pheni
git status --short deploy/caddy config        # nothing listed: skip to the pull

# deploy/caddy/maintenance_info.html listed (delete unfilled example lines from the copy):
mkdir -p "$PHENI_DATA_DIR/maintenance"
cp -n deploy/caddy/maintenance_info.html "$PHENI_DATA_DIR/maintenance/"
git restore deploy/caddy/maintenance_info.html

# config/announcements.yaml listed:
cp -n config/announcements.yaml "$PHENI_DATA_DIR/announcements.yaml"
git restore config/announcements.yaml

# Any other file listed: keep a copy outside the repo before restoring it.

git pull --ff-only && uv sync --frozen        # then set PHENI_COMMIT_SHA in the env file
launchctl kickstart -k gui/$(id -u)/com.pheni.app
launchctl kickstart -k gui/$(id -u)/com.pheni.caddy     # the Caddyfile changed
```

Check: `touch "$PHENI_DATA_DIR/maintenance.flag"`, then `curl -si
http://127.0.0.1:8088/` shows `503` and the expected text; remove the flag again.

### Environment variables read by the Caddyfile

| Variable | Default | Meaning |
|---|---|---|
| `PHENI_HTTP_PORT` | `8088` | port Caddy listens on (8080 is taken by the local LLM proxy on dev machines) |
| `PHENI_HTTP_BIND` | `127.0.0.1` | address Caddy listens on. Loopback only by default: on the Mac mini Tailscale Funnel is the only inbound door and the LAN must not reach the app over plain HTTP (`deploy/macos/run-caddy.sh` sets it explicitly). Set `0.0.0.0` where Caddy must be reachable from other hosts (e.g. a container on Linux), or `:` for all interfaces (IPv4+IPv6), exactly what omitting `bind` would do |
| `PHENI_APP_UPSTREAM` | `127.0.0.1:8000` | app to reverse-proxy to |
| `PHENI_DATA_DIR` | `/srv/pheni/data` | directory holding `maintenance.flag` and the optional `maintenance/maintenance_info.html` |
| `PHENI_CADDY_ROOT` | `/srv/pheni/deploy/caddy` | directory with the maintenance page |
| `PHENI_COMMIT_SHA` | unset | shown in the maintenance page footer |

Set by `run-caddy.sh` for the self-hosted entry, not by hand: `PHENI_EDGE_SITE`,
`PHENI_EDGE_ACME_CA`. `PHENI_EDGE_PORT` (8444) exists for the tests. What goes into
the env file instead:

| Variable | Default | Meaning |
|---|---|---|
| `PHENI_EDGE_DOMAIN` | unset | domain of the self-hosted entry; unset or empty = off |
| `PHENI_EDGE_ACME` | `production` | `staging`: test certificates from Let's Encrypt's staging CA |
| `PHENI_EDGE_TLS_DIR` | `~/.local/share/pheni-tls` | certificates, their keys and the ACME account (0700, outside the repository) |
| `PHENI_PRIMARY_URL`, `PHENI_BACKUP_URL` | unset | read by the app: the two addresses, `https://host` each. Both or neither; when set, the pages name them and describe the way through the entry server. Set them only once the entry is in use |

### Checking the config

```sh
caddy validate --config deploy/caddy/Caddyfile --adapter caddyfile
```

`tests/unit/test_caddy_config.py` runs this automatically when a `caddy` binary is
on PATH (it skips with a reason otherwise).

### Privacy notes

- There is deliberately **no `log` directive**: Caddy writes no per-request access
  log, so client IPs and request bodies never reach disk (privacy constraint 3;
  `tests/privacy/test_repo_hygiene.py` enforces this).
- Caddy's own messages do name client addresses in some cases (a reply that breaks
  off is logged with the request and its `X-Forwarded-For`). `run-caddy.sh`
  (macOS and Linux) therefore passes them through `caddy/stderr-filter.awk`, for both entries: it
  keeps level, logger and message, and errors of certificate management, without
  IP addresses and with the hour only. Run Caddy with this filter in any other
  deployment too.
- Caddy sets **no CSP** and no other security header on proxied app responses —
  the app sets its own (`app/web/main.py`). Headers are added to the maintenance
  page only, which Caddy serves without the app involved.

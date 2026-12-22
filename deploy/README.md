# deploy/

| Dir | Contents | Phase |
|---|---|---|
| `caddy/` | `Caddyfile` (no access log) + static bilingual `maintenance.html` / `maintenance_info.html` | P2 |
| `macos/` | launchd LaunchAgents + wrappers + install/uninstall, Tailscale Funnel notes ([funnel.md](macos/funnel.md)), go-live [checklist](macos/checklist.md) | P1/P2 |
| `linux/` | systemd unit / docker compose | P2 |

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

### Recovery time and contact

Edit `deploy/caddy/maintenance_info.html` (a small file injected into the page on
every request). Fill in the two dashed `.placeholder` blocks: the expected recovery
time and the alternative contact. No restart needed either.

### Environment variables read by the Caddyfile

| Variable | Default | Meaning |
|---|---|---|
| `PHENI_HTTP_PORT` | `8088` | port Caddy listens on (8080 is taken by the local LLM proxy on dev machines) |
| `PHENI_HTTP_BIND` | `127.0.0.1` | address Caddy listens on. Loopback only by default: on the Mac mini Tailscale Funnel is the only inbound door and the LAN must not reach the app over plain HTTP (`deploy/macos/run-caddy.sh` sets it explicitly). Set `0.0.0.0` where Caddy must be reachable from other hosts (e.g. a container on Linux), or `:` for all interfaces (IPv4+IPv6), exactly what omitting `bind` would do |
| `PHENI_APP_UPSTREAM` | `127.0.0.1:8000` | app to reverse-proxy to |
| `PHENI_DATA_DIR` | `/srv/pheni/data` | directory holding `maintenance.flag` |
| `PHENI_CADDY_ROOT` | `/srv/pheni/deploy/caddy` | directory with the maintenance pages |
| `PHENI_COMMIT_SHA` | unset | shown in the maintenance page footer |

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
- Caddy sets **no CSP** and no other security header on proxied app responses —
  the app sets its own (`app/web/main.py`). Headers are added to the maintenance
  page only, which Caddy serves without the app involved.

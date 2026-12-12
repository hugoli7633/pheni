# deploy/

| Dir | Contents | Phase |
|---|---|---|
| `caddy/` | `Caddyfile` (no access log) and the static `maintenance.html` | P0 skeleton, P2 full |
| `macos/` | launchd plist for the app, Tailscale Funnel notes | P1/P2 |
| `linux/` | systemd unit / docker compose | P2 |

Deployment is manual and goes through PR + CI + human review (see CLAUDE.md).
Agents never deploy. Set `PHENI_COMMIT_SHA` to the deployed commit so the page
footer shows it.

# Tailscale Funnel — exposing Caddy over HTTPS (PROJECT_SPEC §9)

フェニ酱 on the Mac mini listens on **Caddy at `:8088`** (plain HTTP on the
tailnet / localhost). Tailscale Funnel puts it on the public internet with TLS.

## Why Funnel

- The app makes exactly one egress call: the configured local OpenAI-compatible
  LLM endpoint (privacy constraint 5). Funnel is the only inbound door.
- **TLS terminates on this Mac.** The Funnel edge (Tailscale's servers) decrypts
  and re-encrypts nothing else: from the edge to the mini the traffic stays
  inside the WireGuard tailnet. Certificates are managed by Tailscale
  automatically — no certbot, no port forwarding, no firewall holes.

## Enabling the funnel

Exact CLI syntax varies between Tailscale versions — older releases used
`tailscale serve` with a `--https=443` flag, newer ones have a dedicated
`tailscale funnel` subcommand. **Check `tailscale funnel --help` for your
version** instead of trusting flags copied from a blog post. The shape is:

```sh
# 1. Make sure the daemon is up and you are logged in:
tailscale up
tailscale status

# 2. Expose the local Caddy port (8088) through the funnel.
#    Modern syntax (per-port funnel):
tailscale funnel 8088 on        # or: tailscale funnel 8088
#    Older syntax (serve-based):
#    tailscale serve --https=443 --bg 8088

# 3. Funnel must be enabled for your tailnet first (admin console →
#    Settings → Funnel, or `tailscale funnel serve on` depending on version).
#    Check `tailscale funnel --help` / the admin console for your setup.

# 4. Verify the public URL (shown by `tailscale funnel status` or the serve
#    output): it looks like https://<machine>.<tailnet>.ts.net
curl -fsS https://<machine>.<tailnet>.ts.net/healthz
```

To take it back down: `tailscale funnel off` (or `tailscale funnel 8088 off`;
again — check `--help` for your version).

## What the public internet sees

- Requests to `https://<machine>.<tailnet>.ts.net` arrive at the Funnel edge,
  are forwarded over the tailnet to Caddy on this Mac, which proxies to the
  app on `127.0.0.1:8000`.
- Caddy writes **no access log** (no `log` directive in the Caddyfile), so no
  client IP or request body lands on disk here either.
- The app sets `PHENI_COOKIE_SECURE=1` behind this HTTPS front (the default).

## After a reboot (honest note)

The Funnel edge is always up, but this Mac is not: per-user LaunchAgents
(`gui/$UID`) only start after the user logs in, and with FileVault on an
Apple Silicon Mac the machine waits at the unlock screen after a power failure.
So after an unplanned reboot the public URL answers with a Tailscale error (or
nothing) until someone unlocks the Mac. See the trade-off and the two options
(FileVault vs. auto-login) in [checklist.md](checklist.md) §1; after unlocking,
verify with `launchctl print gui/$(id -u)/com.pheni.app` and
`curl -fsS http://127.0.0.1:8088/healthz`.

## Honest note: proxies that decrypt (PROJECT_SPEC §9)

The promise "no third party sees the conversation content" holds as long as
every hop in the path either **cannot** read plaintext or is **ours**:

- Tailscale Funnel: the edge decrypts TLS, but it is operated by Tailscale,
  which also carries the WireGuard keys for your tailnet — the same trust
  level as the tunnel itself. This is the smallest honest exposure.
- **A TLS-decrypting proxy such as Cloudflare would weaken the promise.**
  Cloudflare (or any corporate MITM proxy, or an LB that terminates TLS) sees
  plaintext bodies: every raw message the member typed, every anonymised
  summary, every ticket number. The app's own guarantees (no identity, no raw
  conversation on disk) are unchanged, but "the company cannot see content"
  becomes "the company cannot see content *unless it trusts the proxy*". If
  you ever move behind Cloudflare, say so in `docs/for-members.md` — do not
  let the marketing outrun the architecture.
- End-to-end encryption of the body itself (beyond TLS) is not implemented;
  if it ever is, the proxy problem disappears for everyone.

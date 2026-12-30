# Tailscale Funnel — exposing Caddy over HTTPS (PROJECT_SPEC §9)

フェニ酱 on the Mac mini listens on **Caddy at `127.0.0.1:8088`** (plain
HTTP, loopback only: `PHENI_HTTP_BIND=127.0.0.1`, so no device on the LAN can
reach the app directly). Tailscale Funnel puts it on the public internet with
TLS; tailnet devices reach it through tailscaled's proxy, never by connecting
to the mini's LAN address.

This is the backup address once the optional self-hosted entry
([../edge/README.md](../edge/README.md)) is in use, and the only one before.
Nothing on this page changes with it.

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

**For the Funnel, use the HTTP proxy form above (`tailscale funnel 8088`), not
`--tcp` or `--tls-terminated-tcp`.** (The self-hosted entry does use
`tailscale serve --tcp`, on another port and only inside the tailnet; there the
address comes in HAProxy's PROXY header.) Only the HTTP proxy form passes the client address
to Caddy (see "Client address" below); in TCP mode the per-IP daily quota
silently stops applying (the app logs `guard.ip_unknown` for every new
session).

To take it back down: `tailscale funnel off` (or `tailscale funnel 8088 off`;
again — check `--help` for your version).

## What the public internet sees

- Requests to `https://<machine>.<tailnet>.ts.net` arrive at the Funnel edge,
  are forwarded over the tailnet to Caddy on this Mac, which proxies to the
  app on `127.0.0.1:8000`.
- Caddy writes **no access log** (no `log` directive in the Caddyfile), and
  run-caddy.sh takes client addresses out of its other messages, so no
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

- Tailscale Funnel: per Tailscale's Funnel docs the relay servers forward
  the *TCP* stream ("Funnel relay servers do not decrypt the traffic between
  public devices and your device"), and the Tailscale client on this Mac
  "terminates the TLS connection and passes the decrypted request to the
  local service" (tailscale.com/kb/1223/funnel). The relay therefore sees
  the client IP and the TLS server name, not the content. Tailscale still
  runs the coordination server and issues the certificate, so it is trusted
  at the same level as the tunnel itself. This is the smallest honest
  exposure.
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

## Client address (per-IP-hash daily quota)

The app limits new sessions per client-address hash per day
(`app/guard/ip_rate.py`, `config/limits.yaml` `rate`). How the public client
address reaches it:

```
browser ──TCP──▶ Funnel relay ──tailnet──▶ tailscaled (TLS ends, HTTP proxy)
   ──▶ Caddy :8088 (peer 127.0.0.1) ──▶ app 127.0.0.1:8000 (peer 127.0.0.1)
```

1. The Funnel relay hands the connection to tailscaled with the client's
   `ip:port` in a `Tailscale-Ingress-Src` header of its ingress request.
2. tailscaled's reverse proxy (Go `httputil.ReverseProxy` with `Rewrite`)
   **deletes** any `X-Forwarded-For` the client sent and sets
   `X-Forwarded-For: <client IP>` (no port), plus `X-Forwarded-Host`,
   `X-Forwarded-Proto: https` and `Tailscale-Funnel-Request: ?1`.
3. Caddy trusts only loopback (`trusted_proxies 127.0.0.1/32 ::1/128` in
   `deploy/caddy/Caddyfile`), so it appends its peer:
   `X-Forwarded-For: <client IP>, 127.0.0.1`. Because Caddy binds loopback
   only (`bind {$PHENI_HTTP_BIND:127.0.0.1}`), tailscaled is the only peer
   that can reach it at all; were `PHENI_HTTP_BIND` ever widened, any other
   peer (say a tailnet device talking to :8088 directly) would be untrusted:
   Caddy would *replace* the header with that peer.
4. The app reads the header only when its direct peer is a trusted proxy
   (`PHENI_TRUSTED_PROXIES`, default `127.0.0.0/8,::1/128`) and takes the
   right-most hop that is not trusted. uvicorn's own proxy-header handling is
   switched off (`proxy_headers=False` in `app/__main__.py`) so that this is
   the only place that decides. No address: no per-IP limit for that request
   (event `guard.ip_unknown`), never one shared bucket.

Nothing on the path logs the address: Caddy has no `log` directive and
run-caddy.sh filters its own messages (`../caddy/stderr-filter.awk`), the app
logs event types only, and the address is hashed in memory with a daily
salt.

**What was verified (2026-12-13):**

- tailscaled source, `tailscale/tailscale` at commit `ebd3c03fdb6b`
  (main, 2026-12-12), `ipn/ipnlocal/serve.go`:
  `addProxyForwardedHeaders` sets `X-Forwarded-For` to
  `c.SrcAddr.Addr().String()`; for Funnel, `handleServeIngress` reads
  `SrcAddr` from `Tailscale-Ingress-Src` and passes it on through
  `HandleIngressTCPConn` and `tcpHandlerForServe`; the proxy uses
  `httputil.ReverseProxy{Rewrite: ...}`.
- Go `net/http/httputil/reverseproxy.go` (go1.24.0): with `Rewrite` set,
  `Forwarded`, `X-Forwarded-For`, `X-Forwarded-Host` and `X-Forwarded-Proto`
  are deleted from the outgoing request before `Rewrite` runs. A client
  cannot inject its own value through Funnel.
- Caddy v2.11.9 source (`reverseproxy.go` `addForwardedHeaders`) and a live
  run of this Caddyfile with caddy v2.11.9
  (`tests/unit/test_caddy_config.py::test_forwarded_for_live`): from
  loopback the upstream receives `<client>, 127.0.0.1`; from a non-loopback
  peer the header is replaced by that peer's address.
- The Funnel KB page (tailscale.com/kb/1223/funnel) on TCP relaying and TLS
  terminating on the node.

**What could not be verified here:**

- A real Funnel request end to end. No Funnel was available from this
  environment, and the Mac mini's tailscaled version is unknown, so the source
  reading above may not match it. After deploying, check it once: open the
  public URL from a phone on mobile data, then temporarily set
  `PHENI_LIMIT_RATE_SESSIONS_PER_IP_HASH_PER_DAY=1` and start two sessions.
  The second one should show the "come back tomorrow" page. A session
  started from the Mac itself (`curl http://127.0.0.1:8088/`) has no client
  address and is never limited. Remove the override afterwards.
- How Tailscale's relay servers treat the address before tailscaled sees it.
  This is outside our code, so we rely on Tailscale.
- Whether older tailscaled versions behaved the same way.

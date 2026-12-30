# deploy/edge — the self-hosted public entry

A small rented server with a public address that passes TCP connections on to
the Mac mini. Members get its domain as the main address; the Tailscale Funnel
address stays as it is and is the backup.

```
browser ──TLS──▶ entry server :443, HAProxy (copies bytes, no decryption, no logs)
   ──PROXY v2 + the same TLS bytes, over the tailnet──▶
Mac mini: tailscale serve --tcp=8444 ──▶ Caddy 127.0.0.1:8444 (TLS ends here)
   ──▶ app 127.0.0.1:8000
```

| File | Goes to |
|---|---|
| `haproxy.cfg` | entry server, `/etc/haproxy/haproxy.cfg` |
| `haproxy.service.d/pheni.conf` | entry server, `/etc/systemd/system/haproxy.service.d/pheni.conf` |
| [../caddy/Caddyfile](../caddy/Caddyfile), [../macos/run-caddy.sh](../macos/run-caddy.sh) | Mac mini; the entry is off until `PHENI_EDGE_DOMAIN` is set |
| [../macos/acme_account.py](../macos/acme_account.py) | Mac mini, run once by hand |

This repository is public: keep the real domain, addresses, tailnet name and
project name out of it. Below, `<domain>` is the entry's domain, `<mac>` the
Mac mini's tailnet IPv4 address and `<entry-ip>` the server's public address.

## Who sees what

- The entry server, and Google as its operator, can see each member's IP
  address, when they connect and how much is transferred. It has no
  certificate and no key, so it cannot read what is typed. We keep no record on
  it: no HAProxy log, nothing in the journal, counters in memory only.
- What Google records about its own network is outside our control. That is
  why the member guide says "we keep no access log on this server" and not
  "nobody records anything".
- Let's Encrypt learns the domain and the Mac mini's public address when Caddy
  asks for a certificate. Every certificate is listed in public certificate
  transparency logs, so the domain becomes public.

## 1. The entry server (Google Cloud, Debian 12, about 1 GB of memory)

Firewall and logging of the network, before anything else:

```sh
# Only 443 from the internet; SSH only through Google's IAP proxy.
gcloud compute firewall-rules create pheni-edge-https --network=<vpc> \
  --direction=INGRESS --allow=tcp:443 --source-ranges=0.0.0.0/0 \
  --target-tags=pheni-edge --no-enable-logging
gcloud compute firewall-rules create pheni-edge-ssh-iap --network=<vpc> \
  --direction=INGRESS --allow=tcp:22 --source-ranges=35.235.240.0/20 \
  --target-tags=pheni-edge --no-enable-logging
gcloud compute firewall-rules list --filter='network:<vpc>'   # delete default-allow-ssh / -rdp

# VPC flow logs record source addresses: they MUST be off.
gcloud compute networks subnets update <subnet> --region=<region> --no-enable-flow-logs
gcloud compute networks subnets describe <subnet> --region=<region> \
  --format='value(enableFlowLogs,logConfig.enable)'            # empty or False
```

No load balancer, no Packet Mirroring, no Ops Agent on this server, and no log
on any firewall rule: each of them could record member addresses.

On the server:

```sh
sudo apt-get update && sudo apt-get install -y haproxy unattended-upgrades
sudo systemctl stop haproxy
# Tailscale: install as in tailscale.com/download/linux, then
sudo tailscale up --advertise-tags=tag:pheni-edge --accept-dns=false

echo 'PHENI_EDGE_UPSTREAM=<mac>:8444' | sudo tee -a /etc/default/haproxy >/dev/null
sudo install -m 644 haproxy.cfg /etc/haproxy/haproxy.cfg
sudo install -d /etc/systemd/system/haproxy.service.d
sudo install -m 644 haproxy.service.d/pheni.conf /etc/systemd/system/haproxy.service.d/
sudo systemctl daemon-reload
```

Use the address of the Mac mini, not its MagicDNS name: HAProxy resolves names
only when it starts.

## 2. Tailnet policy

The entry server may reach one port of the Mac mini and nothing else. In the
policy file (admin console → Access controls):

```jsonc
{
  "tagOwners": { "tag:pheni-edge": ["autogroup:admin"] },
  "hosts": { "pheni-mac": "<mac>" },
  "grants": [
    { "src": ["tag:pheni-edge"], "dst": ["pheni-mac"], "ip": ["tcp:8444"] },
    // ... your own devices, as before, but with "autogroup:member" as src
  ],
  "tests": [
    { "src": "tag:pheni-edge", "accept": ["pheni-mac:8444"],
      "deny": ["pheni-mac:22", "pheni-mac:8088", "pheni-mac:443"] }
  ]
}
```

A default rule such as `"src": ["*"], "dst": ["*"]` also covers the tag and
must be replaced, otherwise the entry server reaches every device. Anyone who
can connect to port 8444 can claim any client address in a PROXY header, so no
other device should be allowed there either. Do not remove the `nodeAttrs`
entry that allows Funnel.

## 3. The Mac mini

```sh
# 3.1 The ACME accounts (nothing is printed but the account URI):
cd <repo>
uv run python deploy/macos/acme_account.py --ca staging --agree-tos
uv run python deploy/macos/acme_account.py --ca production --agree-tos --domain <domain>

# 3.2 ~/.config/pheni/pheni.env, first against Let's Encrypt's staging CA:
#       PHENI_EDGE_DOMAIN=<domain>
#       PHENI_EDGE_ACME=staging

# 3.3 Tailnet only (NOT funnel); the existing Funnel configuration stays:
tailscale serve --bg --tcp=8444 tcp://127.0.0.1:8444
tailscale serve status        # 8444 "tailnet only"; the Funnel on 443 unchanged
```

Never add `--proxy-protocol` to that command: HAProxy already sends the header,
and a second one would carry the entry server's address.

## 4. DNS, certificate, start

1. Point `<domain>` (A record) at `<entry-ip>`. No AAAA record: HAProxy listens
   on IPv4 only.
2. Entry server: `sudo systemctl start haproxy`. Mac mini:
   `launchctl kickstart -k gui/$(id -u)/com.pheni.caddy`.
3. Within a minute or two
   `openssl s_client -connect <domain>:443 -servername <domain> </dev/null 2>/dev/null | openssl x509 -noout -issuer -enddate`
   names a STAGING issuer. If not, see `logs/caddy.log`.
4. Add the two CAA records that `acme_account.py --ca production` printed. They
   limit certificates to Let's Encrypt, to TLS-ALPN-01 and to the Mac mini's
   account:

   ```
   <domain>. CAA 0 issue "letsencrypt.org; validationmethods=tls-alpn-01; accounturi=<account URI>"
   <domain>. CAA 0 issuewild ";"
   ```

   There must be no other `issue` record: one matching record is enough for a
   CA. Check with `dig +short CAA <domain>` at a public resolver, and turn on
   DNSSEC and two-factor login at the DNS provider: whoever controls the DNS can
   remove these records.
5. Remove `PHENI_EDGE_ACME=staging` from the env file, restart Caddy, and check
   step 3 again: the issuer is now Let's Encrypt without STAGING.
6. Walk through [../macos/checklist.md](../macos/checklist.md) §5, "Self-hosted
   entry". Only then set both addresses, which makes the pages name them and
   describe the way through this server:

   ```sh
   PHENI_PRIMARY_URL=https://<domain>
   PHENI_BACKUP_URL=https://<machine>.<tailnet>.ts.net
   ```

   and `launchctl kickstart -k gui/$(id -u)/com.pheni.app`. Give members the
   address with `https://` in front.

Caddy renews the certificate by itself, over the same path. While the entry
server is down no renewal is possible; Caddy starts trying weeks before the end.

### Where the keys are

`PHENI_EDGE_TLS_DIR` (default `~/.local/share/pheni-tls`, mode 0700, never in
the repository) holds the ACME account and the certificates with their keys,
each file 0600. Caddy finds the account registered in 3.1 there. run-caddy.sh
leaves the entry off when that account is missing, because Caddy would then
register another one. Should the CA ever forget the account, Caddy registers a
new one; the CAA record then stops the next certificate until its
`accounturi` is updated. Losing the folder: run 3.1 again and update the record.

## Update and restart

```sh
# Entry server: check first, HAProxy itself prints nothing to the journal.
sudo sh -c 'set -a; . /etc/default/haproxy; haproxy -c -f /etc/haproxy/haproxy.cfg'
sudo systemctl reload haproxy     # open connections finish on the old process
sudo systemctl restart haproxy    # closes them; browsers reconnect
systemctl is-active haproxy
sudo journalctl -u haproxy -n 20  # only systemd's own start / stop lines
```

Updating Debian's haproxy package keeps both files. Restarting Caddy or the app
on the Mac mini needs nothing here. Conversations live in the app, so a restart
of HAProxy or Caddy does not lose them.

## Limits

2000 connections in total, 300 at once and 300 new ones in 10 seconds per
address: high, because a whole office can share one address. The counters are in
memory for 10 minutes. The daily limit of new conversations is the app's and
counts the real client address on both entries.

## If the entry server is compromised

An attacker there can see addresses, times and amounts, and can cut the
connection. They cannot read or change what is typed, and cannot get a
certificate for the domain (CAA). Cut it off, in this order; the backup address
keeps working all the time:

1. Mac mini: `tailscale serve --tcp=8444 off`.
2. Tailscale admin console: remove the entry server's machine.
3. Mac mini: take `PHENI_EDGE_DOMAIN`, `PHENI_PRIMARY_URL` and
   `PHENI_BACKUP_URL` out of the env file, restart Caddy and the app.
4. DNS: delete the A record, keep the CAA records.
5. Tell members to use the backup address; stop the server, keep its disk if it
   is to be examined.
6. Look for certificates you did not order (for example crt.sh) and revoke them.
   The Mac mini's own certificate key was never on that server.

Then build a new server from step 1; never clean up the old one.

## Rollback

Steps 1 and 3 above, then `sudo systemctl disable --now haproxy` on the entry
server. Without `PHENI_EDGE_DOMAIN` Caddy opens no port 8444 and contacts no CA,
and the pages say nothing about a second address. Keep the certificate folder if
the entry is to come back.

## Checked, and not checked

Checked by tests that run in CI (`tests/unit/test_edge_*.py`,
`test_acme_account.py`): the real Caddyfile in Caddy 2.11.9 with PROXY v2 headers
over IPv4 and IPv6, forged, missing and broken headers and a sender that is not
loopback; HAProxy → Caddy → a fake app; a certificate from a local ACME server
(Pebble) over TLS-ALPN-01 with the registered account; Caddy's messages after
failed handshakes, bad headers and upstream errors.

Not checked, look at them when deploying: the tailnet part (`tailscale serve
--tcp`), Google Cloud, the systemd drop-in, and CAA enforcement by Let's Encrypt
(Pebble does not check CAA).

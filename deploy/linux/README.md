# deploy/linux — pheni on a Linux server with systemd

For an ordinary server. The reference is Debian 12 with 1 CPU and about 1 GB of
memory; Debian 13 and Ubuntu 24.04 pass the same test. Needed: systemd 252 or
later, cgroup v2, amd64 or arm64. `install.sh` refuses anything else and says why.

**The language model does not fit on a 1 GB server.** It runs on a stronger
machine that you operate yourself ([The language model](#the-language-model)).
**No external AI API may be used**, not even for a trial: everything members
type goes to the model. Without a model the site works, but takes no opinions.

| File | Purpose |
|---|---|
| `install.sh` | installs and updates; `--dry-run` only checks and prints |
| `uninstall.sh` | stops everything and removes the units; keeps data, settings and keys |
| `pheni-app.service`, `pheni-caddy.service` | the app and the reverse proxy, always restarted |
| `pheni-upload.service`, `.timer` | the daily upload, 04:00 Japan time |
| `pheni-.service.d/common.conf` | user, hardening, no swap, no core dumps: for all three services |
| `run.sh` | what the units start: opens the log file, then runs `../macos/run-*.sh` |
| `logrotate.conf` | weekly rotation of the logs, four kept |
| `pheni.env.example` | the settings |
| `tailscaled.service.d/pheni.conf` | only for Tailscale Funnel, installed by hand |
| [checklist.md](checklist.md) | before members get an address |

| Place | Contents | Owner, mode |
|---|---|---|
| `/opt/pheni` | this repository and its `.venv` | root; the service cannot write here |
| `/opt/pheni-tools` | uv, Python 3.12, Caddy | root |
| `/etc/pheni/pheni.env` | settings, tokens | pheni, 0600 |
| `/var/lib/pheni` | data and logs; home of the user `pheni` | pheni, 0700, files 0600 |

The places are fixed, so the units can be read as they are. For another disk,
mount it at `/var/lib/pheni`.

## Install

```sh
sudo apt-get update
sudo apt-get install -y git curl openssl logrotate tzdata rclone
sudo git clone https://github.com/hugoli7633/pheni /opt/pheni
/opt/pheni/deploy/linux/install.sh --dry-run
sudo /opt/pheni/deploy/linux/install.sh          # stops before the start: no access code yet

sudoedit /etc/pheni/pheni.env                    # at least PHENI_LLM_BASE_URL and PHENI_LLM_MODEL
cd /opt/pheni
sudo -u pheni .venv/bin/python -m app.guard.access_code generate
sudo -u pheni .venv/bin/python -m app.guard.access_code --data-dir /var/lib/pheni set

sudo /opt/pheni/deploy/linux/install.sh          # starts, and waits until the site answers
curl -fsS http://127.0.0.1:8088/healthz
```

Then set up the [upload](#upload) and [public access](#public-access), and walk
through the [checklist](checklist.md).

uv and Caddy are downloaded from their GitHub releases in a fixed version with a
fixed SHA-256; uv then installs Python 3.12 and the packages of `uv.lock`.
Debian's own Python (3.11) and Caddy are not used or changed. The installer opens
no port to the outside, touches no firewall and sets up no public access: the app
listens on `127.0.0.1:8000` and Caddy on `127.0.0.1:8088`. It refuses an env file
that is open to others or that widens these addresses.

Needed: about 60 MB of memory for app and Caddy when idle (measured, without
load) and 300 MB of disk, plus Tailscale and the system itself.

## Update

```sh
sudo git -C /opt/pheni pull --ff-only
sudo /opt/pheni/deploy/linux/install.sh
```

This restarts the app, which ends running conversations. Settings and data stay.
The pages show the commit of `/opt/pheni` by themselves; leave `PHENI_COMMIT_SHA`
out of the env file. To go back: `sudo git -C /opt/pheni switch --detach <commit>`,
then `install.sh` again.

After a change of the env file only:
`sudo systemctl restart pheni-app pheni-caddy`.

## Look after it

```sh
systemctl status pheni-app pheni-caddy
systemctl list-timers pheni-upload.timer
sudo tail /var/lib/pheni/logs/app-error.log      # events; also app.log, caddy.log, upload.log
sudo -u pheni touch /var/lib/pheni/maintenance.flag   # maintenance page on
sudo rm /var/lib/pheni/maintenance.flag               # and off
```

`docs/handover.md` §4 is written for the Mac mini. On Linux:

| There | Here |
|---|---|
| `uv run python -m ...` in the repository | `cd /opt/pheni && sudo -u pheni .venv/bin/python -m ...` |
| `~/.local/share/pheni` | `/var/lib/pheni` |
| `~/.config/pheni/pheni.env` | `/etc/pheni/pheni.env` (edit with `sudoedit`) |
| `launchctl kickstart -k gui/$(id -u)/com.pheni.app` | `sudo systemctl restart pheni-app` |
| `deploy/macos/run-upload.sh --now` | `sudo -u pheni -H /opt/pheni/deploy/linux/run.sh upload --now` |

The log files carry hours, not exact times, and no addresses. The journal
stamps every line with the exact time, so the services write nothing there; only
systemd's own start and stop lines are in it. `journalctl -u pheni-app` is
therefore no help with an error: read the files.

The token for feedback issues goes into `PHENI_GITHUB_ISSUE_TOKEN`, as in
`docs/handover.md` §4.10.

## The language model

`PHENI_LLM_BASE_URL` and `PHENI_LLM_MODEL` are the only connection to the model:
any server with an OpenAI-compatible API will do. Nothing here installs or
starts one.

- **On another machine, over a private network** (the normal case with a small
  server): a computer of yours with enough memory. Use an encrypted private
  network such as a tailnet or WireGuard: the address is usually plain
  `http://`, and the requests contain what members type. Let the model server
  listen on that network only, and allow only this server to reach its port. If
  it listens on loopback, as `deploy/macos/run-llm.sh` does, `tailscale serve
  --bg --tcp=8090 tcp://127.0.0.1:8090` on that machine passes the port on inside
  the tailnet (not tested). Then `PHENI_LLM_BASE_URL=http://<its tailnet
  address>:8090/v1`.
- **On this server**, if it is big enough: `http://127.0.0.1:<port>/v1`. The model
  chosen in `docs/model-eval-2026-12.md` has 14 GB of weights and was measured on
  a Mac with 32 GB. A smaller model must pass that evaluation first.

Wherever it runs, the model server sees raw conversations. It must write no
prompts to its log, keep no prompt cache on disk, and have neither swap nor core
dumps (next section). The app refuses known AI services and public addresses.
`PHENI_LLM_ALLOW_REMOTE=1` is only for a machine of your own with a public address,
over HTTPS.

Check from this server: `curl -fsS <PHENI_LLM_BASE_URL>/models`.

## Swap and core dumps

Conversations exist only in memory, and must not reach the disk from there.

- **App and Caddy** are covered by `common.conf`. `MemorySwapMax=0` keeps their
  memory out of swap; the installer reads the value back from the kernel and
  stops both services if it is not in force. `LimitCORE=1` prevents core dumps
  even where a handler such as systemd-coredump is installed. (With the usual
  value 0 the kernel still starts the handler. 1 is the special value for which
  it does not.)
- **Other programs that see conversations** need the same: the model server, and
  `tailscaled` when Funnel is used. For tailscaled install
  `tailscaled.service.d/pheni.conf`; for a model server as a systemd service, copy
  its lines `MemorySwapMax=0`, `LimitCORE=1` and `CoredumpFilter=0`.
- **Whole server**, as a second line of defence: use no swap at all (`swapon
  --show` prints nothing), no hibernation, and if systemd-coredump is installed,
  `Storage=none` in `/etc/systemd/coredump.conf`.
- **Snapshots** of a virtual machine that include its memory contain
  conversations. Take snapshots of the disk only.

Whoever operates the physical machine (a hosting company, for example) can in
principle read its memory and disk. That is different from a computer at home,
and members have to be told.

## Upload

As on the Mac ([../macos/README.md](../macos/README.md), "Outbox upload"): once a
day at 04:00 Japan time, whatever the time zone of the server, the opinions of
completed days move to the representative's Google Drive. If the server was off at
04:00, the job runs after the next start. A failed upload is tried six times, ten
minutes apart; the files stay in the outbox until one succeeds.

Connect the Google account of the representative once:

```sh
cd /
sudo -u pheni -H sh -c 'umask 077; rclone config'
#   n (new remote), name: gdrive, type: drive, scope: drive.file, no own client_id
#   or the one from ../macos/README.md; "Use web browser / auto config?": n.
#   rclone then prints a command for a computer with a browser and asks for its answer.
sudo -u pheni -H rclone mkdir gdrive:pheni-outbox
sudo -u pheni -H rclone lsd gdrive:
```

Debian 12 has rclone 1.60. Moving files was tested with it, Google Drive was not;
its one-line `rclone config create` does not ask for the sign-in. Should it fail,
install the current release from rclone.org.

The token is in `/var/lib/pheni/.config/rclone/rclone.conf`. By hand, today's
opinions included, with rclone's messages on the terminal:
`sudo -u pheni -H /opt/pheni/deploy/linux/run.sh upload --now`.

## Public access

Nothing is public until you choose one of these. Caddy stays on loopback in both
cases. Do not set `PHENI_HTTP_BIND` to another address: `:8088` is plain HTTP.

**Tailscale Funnel.** No open port, no domain. Read
[../macos/funnel.md](../macos/funnel.md), then:

```sh
sudo install -D -m 644 /opt/pheni/deploy/linux/tailscaled.service.d/pheni.conf \
  /etc/systemd/system/tailscaled.service.d/pheni.conf
sudo systemctl daemon-reload && sudo systemctl restart tailscaled
sudo tailscale funnel --bg 8088
```

- TLS ends in `tailscaled` on this server. Tailscale's relays see the member's
  address and the name of the server, not the content.
- `tailscaled` passes the member's address to Caddy in `X-Forwarded-For`, and
  Caddy believes that header only from loopback. Always use this HTTP form: with
  `--tcp` the address is missing and the daily limit per address stops working.
- Some messages of `tailscaled` contain the member's address. By default they go
  to the journal and to Tailscale. The file above stops both; Tailscale then gives
  no support for this machine.

**Self-hosted entry** ([../edge/README.md](../edge/README.md)). An own domain and a
second small server that only copies TCP.

- TLS ends in Caddy here. The entry server, and its operator, see each member's
  address, the time and the amount of data, not the content.
- The address arrives in a PROXY header that HAProxy writes. Caddy accepts it on
  `127.0.0.1:8444` from loopback only and ignores what the browser claims.
- In that guide, read "the Mac mini" as this server, with the table above, and:

  ```sh
  cd /opt/pheni
  sudo -u pheni -H .venv/bin/python deploy/macos/acme_account.py --ca staging --agree-tos
  ```

  The keys are then in `/var/lib/pheni/.local/share/pheni-tls`.

Do not put a proxy in front that decrypts (Cloudflare, a load balancer with a
certificate): its operator could read conversations, which breaks the promise to
members.

## Docker Compose

Not provided. On a small server it only adds a layer: systemd already isolates
and restarts the services. It can make sense on a bigger machine that runs the
model in a container with a GPU, or that runs everything else in containers.
Whoever builds it has to bring along every rule above, in particular: no swap and
no core dumps (also in the settings of the host), container logs off or through
`caddy/stderr-filter.awk` (Docker stores output with exact times), the data
directory as a mounted folder with mode 0700, and ports published on `127.0.0.1`
only (Docker bypasses the usual firewall tools).

## Remove

```sh
sudo -u pheni -H /opt/pheni/deploy/linux/run.sh upload --now   # opinions not uploaded yet
sudo /opt/pheni/deploy/linux/uninstall.sh
```

The script lists what it keeps. Turn off Funnel or the entry separately.

## Tested, and not tested

The CI job `linux-install` (`scripts/ci_linux_install.sh`) installs on a real
systemd and checks: access through Caddy, listening addresses, swap and core
limits, a crash of the app, the timer, an upload to a local folder, logs, file
modes, rotation, update and removal. It runs on GitHub's current Ubuntu. Once, by
hand, the same script passed on Debian 12 and 13 (containers with systemd) and on
Ubuntu 24.04 on amd64 and arm64.

Not tested: a real Debian 12 server with 1 GB, a reboot, Tailscale (Funnel, and the
drop-in for tailscaled), the self-hosted entry on Linux, a model over a private
network, Google Drive, other distributions (SELinux in particular).

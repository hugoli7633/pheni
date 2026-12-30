# Go-live checklist — Mac mini (PROJECT_SPEC §9)

Walk this top to bottom after `deploy/macos/install.sh` and before telling any
member the URL. Every item is either a command to run or a thing to verify.

## 1. Power and sleep

- [ ] **Disable sleep** (the mini must answer at 3 a.m.):

  ```sh
  sudo pmset -a sleep 0          # never system-sleep
  sudo pmset -a disksleep 0      # disks always up
  pmset -g                       # verify: sleep should read 0
  ```

- [ ] **Auto-restart after a power failure** (essential for an unattended box):

  ```sh
  sudo pmset -a autorestart 1    # boot again after power is restored
  pmset -g | grep -i restart     # verify
  ```

  (On Apple Silicon this is the "Power failure → automatically restart"
  behaviour; verify with `pmset -g` rather than assuming.)

- [ ] **UPS**: put the mini (and the router/modem if possible) on a UPS and
  configure it to shut down / stay up through brownouts. A mini on a UPS plus
  `autorestart 1` survives a real outage without anyone touching it.

- [ ] **Know what happens after an unplanned reboot — honest trade-off**:
  per-user LaunchAgents (`gui/$UID`) only start **after that user logs in**.
  With FileVault on an Apple Silicon Mac, a power failure boots the machine to
  the unlock screen and it waits there for a password — so after an unplanned
  reboot the services do **NOT** come back by themselves. Two options; the
  representative decides which one this machine lives with:

  - **(a) Keep FileVault, accept a manual unlock after power loss** (the
    alternative; not chosen). `sudo pmset -a autorestart 1` still powers the
    machine back on, but it parks at the unlock screen until someone types the
    password. For *planned* restarts use `sudo fdesetup authrestart`, which
    stores the unlock token for exactly one boot. The UPS above reduces how
    often the unplanned case happens at all.
  - **(b) Disable FileVault and enable automatic login — CHOSEN (decided by
    the representative).** The machine comes
    all the way back with nobody present, but nothing is protected
    at rest: confirmed opinions waiting for the upload (normally less than a
    day or so), the hash-only ticket index, the 0600 env file and the logs are
    on disk in the clear. Raw conversation never is.

  Whichever is chosen, write it down here and in `docs/for-members.md`: the
  promise is "the service comes back after a power cut", and only (b) keeps
  that promise literally.

## 2. Disk and network security

- [ ] **FileVault off** (decided: option b, see section 1 — the service must
  come back by itself after a power cut, so the disk stays in the clear):
  System Settings → Privacy & Security → FileVault, or `sudo fdesetup status`
  to verify it is *Off*.
- [ ] **Automatic login on**: System Settings → Users & Groups →
  **Automatically log in as** is set to the service user.
- [ ] **Firewall on**: System Settings → Network → Firewall, or
  `sudo /usr/libexec/ApplicationFirewall/socketfilterfw --setglobalstate on`.
  Nothing needs to be opened manually: the only inbound path is Tailscale, for
  the self-hosted entry too.

## 3. Access (privacy constraint 4)

- [ ] **Only the accounts that need it can log in** to this Mac: confirmed
  opinions wait in `$PHENI_DATA_DIR/outbox/` in plaintext, and an administrator
  can read them. The folder is owner-only:

  ```sh
  stat -f '%Lp' ~/.local/share/pheni ~/.local/share/pheni/outbox   # 700 700
  ```

- [ ] The wrappers refuse to start if the env file is group/world readable —
  trust that, don't work around it.
- [ ] Funnel uses the **HTTP proxy form** (`tailscale funnel 8088`, not
  `--tcp` / `--tls-terminated-tcp`), so the per-IP daily quota sees client
  addresses. Do the one-time end-to-end check in `funnel.md` → "Client
  address".
- [ ] A members' **access code is set** (the app refuses to start without one):
  `uv run python -m app.guard.access_code --data-dir ~/.local/share/pheni show`
  (the app's `PHENI_DATA_DIR`) says `access code: set`. Only its hash is on disk; set / rotate it as in `docs/handover.md` §4.8.

## 4. Storage outbox (PROJECT_SPEC §6)

- [ ] An **rclone remote `gdrive`** for the representative's Google Drive is
  configured **on the Mac mini** with `scope=drive.file`, and its config is
  owner-only (see README.md → "Outbox upload"):

  ```sh
  rclone config show gdrive | grep -E '^(type|scope)'   # drive / drive.file
  stat -f '%Lp' ~/.config/rclone/rclone.conf           # 600
  rclone lsd gdrive: | grep pheni-outbox
  ```

- [ ] The **upload job is loaded**:

  ```sh
  launchctl print gui/$(id -u)/com.pheni.upload | grep -E 'state|"Hour"|"Minute"|last exit code'
  # "Hour" => 4, "Minute" => 0; last exit code = 0 after the first run
  date +%z                                             # +0900: 04:00 is Japan time
  ```

- [ ] **Round trip once**: submit a test summary, confirm a
  `<uuid>.json` file (mode 0600) appears in `{$PHENI_DATA_DIR}/outbox/` with a
  file time of 00:00, run
  `deploy/macos/run-upload.sh --now` (the daily job only takes completed days;
  see README.md → "Uploading by hand"), check
  the outbox is empty again and `logs/upload.log` has no new error, then on
  the representative's machine `rclone sync gdrive:pheni-outbox
  ~/pheni-work/inbox` and `pheni summarize` it (docs/handover.md §3).
- [ ] **Retry works**: with the network off (or `PHENI_RCLONE_REMOTE` pointing
  at a missing remote), a new `.json` file stays in the outbox; once it is back,
  `run-upload.sh --now` (or the next daily run) uploads it.
- [ ] rclone's shared Google client_id is rate limited from **2027-04-01**:
  before then, switch the `gdrive` remote to an own client_id (README.md →
  "Google client_id").

## 5. Services and funnel

- [ ] `launchctl print gui/$(id -u)/com.pheni.llm`, `.../com.pheni.app` and
      `.../com.pheni.caddy` all show `state = running` (`com.pheni.upload`
      runs once a day: `state = not running` between runs is normal).
- [ ] **Model server bound to loopback only, with the eval flags**:

      ```sh
      lsof -nP -iTCP:8090 -sTCP:LISTEN     # 127.0.0.1:8090 only, never *:8090
      ps -o args= -p "$(launchctl print gui/$(id -u)/com.pheni.llm | awk '/pid =/{print $3}')"
      # must contain --host 127.0.0.1 --cache-ram 0 --no-slots --no-webui
      curl -fsS http://127.0.0.1:8090/v1/models   # lists gemma-4-26b-a4b-it-qat
      curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8090/slots  # not 200
      ```

- [ ] **Caddy bound to loopback only** (the LAN must not reach the app over
      plain HTTP; Tailscale Funnel is the only inbound door — see
      [funnel.md](funnel.md)):

      ```sh
      lsof -nP -iTCP:8088 -sTCP:LISTEN    # must show 127.0.0.1:8088 only, never *:8088
      ```

- [ ] **Model restarts on its own**: `launchctl kill SIGTERM
      gui/$(id -u)/com.pheni.llm`, wait ~20 s, the job shows a new pid and
      `/v1/models` answers again. Meanwhile a message sent in a
      conversation comes back on the page to copy, and after three failures the
      start page says that intake is paused; ticket lookups keep working. Once
      the model answers, intake reopens by itself within about two minutes.
- [ ] **After any reboot** (see the FileVault trade-off in §1): log in, then
      check status before trusting the funnel URL again:

      ```sh
      launchctl print gui/$(id -u)/com.pheni.llm   | grep -E 'state|pid'
      launchctl print gui/$(id -u)/com.pheni.app   | grep -E 'state|pid'
      launchctl print gui/$(id -u)/com.pheni.caddy | grep -E 'state|pid'
      curl -fsS http://127.0.0.1:8088/healthz     # {"status":"ok",...}
      ```

      If a job shows no pid, `launchctl kickstart -k gui/$(id -u)/<label>`
      restarts just that job; if all are missing, re-run `install.sh`
      (idempotent). The model needs a while to load after boot; until then
      the app takes no new opinions or feedback.
- [ ] **Maintenance flag test**: `touch {$PHENI_DATA_DIR}/maintenance.flag` →
      every URL serves the 503 maintenance page *even with the app stopped*
      (`launchctl kill SIGSTOP` is overkill; just `launchctl bootout` the app
      job and check). Remove the flag, service returns. No restart needed.
- [ ] **LLM reachable**: `curl -fsS "$PHENI_LLM_BASE_URL/models"` answers
      (llama-server from `com.pheni.llm`); then run one full conversation
      and check that the start page does not say intake is paused (circuit
      breaker open).
- [ ] **No prompt text in the model log**: after that conversation,
      `grep -c '<a word you typed>' {$PHENI_DATA_DIR}/logs/llm.log` is 0.
- [ ] **/status (health) check**: `curl -fsS http://127.0.0.1:8088/healthz`
      through Caddy, and the same via the Funnel URL.
- [ ] **Self-hosted entry** (only with `PHENI_EDGE_DOMAIN`;
      [../edge/README.md](../edge/README.md)):

      ```sh
      lsof -nP -iTCP:8444 -sTCP:LISTEN     # caddy: 127.0.0.1:8444 only (tailscaled may
                                           # show the tailnet address)
      lsof -nP -iTCP:443 -iTCP:80 -sTCP:LISTEN   # no caddy
      grep 'self-hosted entry is OFF' ~/.local/share/pheni/logs/caddy.log | tail -1
      stat -f '%Lp' ~/.local/share/pheni-tls     # 700
      curl -fsS https://<domain>/healthz
      dig +short CAA <domain>              # the two records, nothing else
      tailscale serve status               # 8444: tailnet only, not Funnel
      ```

      From a phone on mobile data, do the one-time client address check of
      `funnel.md` on this address too (limit 1, two conversations, "come back
      tomorrow"), then from another network: that one must still be able to
      start. Afterwards `grep -cE '([0-9]+\.){3}[0-9]+' logs/caddy.log` counts
      nothing new, and on the entry server `journalctl -u haproxy` has only
      systemd's start and stop lines. VPC flow logs are off.
- [ ] **Both addresses on the pages** (`PHENI_PRIMARY_URL`, `PHENI_BACKUP_URL`): the
      dialog after the access code names both, and each opens. The access code
      page does not mention them.
- [ ] **Certificate end date**, monthly: `openssl s_client -connect <domain>:443
      -servername <domain> </dev/null 2>/dev/null | openssl x509 -noout -enddate`
      is more than two weeks away.
- [ ] **Funnel on**: `tailscale funnel status` shows the public URL; see
      [funnel.md](funnel.md) — exact syntax varies by version.

## 6. Verifiability (privacy constraint 6)

- [ ] **Commit hash on the page matches** what is deployed:

  ```sh
  # on the mini, inside the repo:
  git rev-parse HEAD
  # compare with the hash shown in the page footer; if PHENI_COMMIT_SHA was
  # set in the env file it must equal this, and Caddy needs the same value for
  # the maintenance page footer.
  ```

- [ ] **Privacy tests green on the deployed commit**:

  ```sh
  git checkout "$(git rev-parse HEAD)"   # or just verify you are on it
  uv sync
  PHENI_PRIVACY_STRICT=1 uv run pytest tests/privacy
  ```

  Any red here means the deployed commit is not release-qualified.

## 7. Tell the members

- [ ] Hand out the access code and the address(es): the self-hosted one as the main
      address if it is in use, and the Funnel URL as the backup.
- [ ] `docs/for-members.md` explains what is and is not kept; make sure the
      funnel/Cloudflare caveat from [funnel.md](funnel.md) is reflected there.

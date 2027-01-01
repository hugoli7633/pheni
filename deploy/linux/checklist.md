# Go-live checklist — Linux server

After [README.md](README.md), before members get an address. `D=/var/lib/pheni`.

## Server

- [ ] Only people who need it can log in; `sudo` means being able to read confirmed
      opinions. SSH with keys only. Security updates are automatic
      (`unattended-upgrades`).
- [ ] Members are told the truth about this server: `docs/for-members.md` describes
      the computer at home (FileVault, no hosting company). Say who operates the
      machine and that its disk is not encrypted by us.
- [ ] No snapshots that include memory. Backups of the disk contain opinions not
      uploaded yet: none, or protected like the originals.

## Privacy

- [ ] Swap and core dumps, for `pheni-app` and `pheni-caddy` (and `tailscaled` with
      Funnel, and the model server):

      ```sh
      cat /sys/fs/cgroup/system.slice/pheni-app.service/memory.swap.max     # 0
      grep core /proc/$(systemctl show -p MainPID --value pheni-app)/limits # 1 1
      swapon --show                                                         # better: nothing
      ```

- [ ] `sudo find $D \( -perm /077 -o ! -user pheni \)` prints nothing except files
      you made yourself (announcements, maintenance text).
- [ ] `sudo ss -ltnp | grep -E 'python|caddy'`: only `127.0.0.1`. From another
      network, ports 8000, 8088 and 8444 of this server do not answer.
- [ ] After a test conversation:
      `sudo grep -rE '([0-9]+\.){3}[0-9]+' $D/logs` finds nothing, and
      `journalctl -u pheni-app -u pheni-caddy` has only lines from systemd. With
      Funnel, `journalctl -u tailscaled` has no new lines from tailscaled.

## Function

- [ ] `curl -fsS <PHENI_LLM_BASE_URL>/models` answers, the address is a machine of
      your own, and the way there is encrypted.
- [ ] A whole conversation works and gives a ticket number.
- [ ] `systemctl list-timers pheni-upload.timer` shows 04:00 Japan time.
- [ ] Upload, once: after that conversation
      `sudo -u pheni -H /opt/pheni/deploy/linux/run.sh upload --now`; the file is in
      Google Drive and no longer in `$D/outbox`.
- [ ] `sudo systemctl stop pheni-app`: the site shows the maintenance page; start it
      again.
- [ ] `sudo reboot`: everything comes back by itself, `/healthz` included.
- [ ] Member addresses arrive: the one-time check in
      [../macos/funnel.md](../macos/funnel.md), "Client address", for each public
      address.
- [ ] The commit in the page footer is `git -C /opt/pheni rev-parse HEAD`, and CI is
      green for it.
- [ ] `docs/for-members.md` and the access code are handed out.

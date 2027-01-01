#!/bin/sh
# uninstall.sh — stop pheni and remove its systemd units. Safe to run again.
#
#   sudo /opt/pheni/deploy/linux/uninstall.sh
#
# It deletes no data, no settings and no keys, and says where they are.
set -eu

[ "$(id -u)" = 0 ] || {
	printf 'uninstall.sh: run it as root (sudo)\n' >&2
	exit 1
}

UNIT_DIR=/etc/systemd/system
UNITS="pheni-upload.timer pheni-upload.service pheni-caddy.service pheni-app.service"

for unit in $UNITS; do
	# An error only means that the unit is not installed.
	systemctl stop "$unit" 2>/dev/null || true
	systemctl disable --quiet "$unit" 2>/dev/null || true
	# A unit that is still running must not lose its file unnoticed.
	case $(systemctl show --property=ActiveState --value "$unit") in
	inactive | failed) ;;
	*)
		printf 'uninstall.sh: %s is still running; nothing of it was removed\n' "$unit" >&2
		exit 1
		;;
	esac
	rm -f "$UNIT_DIR/$unit"
	printf 'removed: %s\n' "$unit"
done
rm -f "$UNIT_DIR/pheni-.service.d/common.conf" /etc/logrotate.d/pheni
# Only when empty: a drop-in of your own stays.
rmdir "$UNIT_DIR/pheni-.service.d" 2>/dev/null || true
systemctl daemon-reload
# Forget failed states; an error only means that there are none.
systemctl reset-failed 'pheni-*' 2>/dev/null || true

cat <<'TEXT'

Kept (delete them yourself once nothing in them is needed):
  /var/lib/pheni     data: outbox/ (opinions not uploaded yet), tickets, access code,
                     logs, rclone's token (.config/rclone), certificate keys (.local/share)
  /etc/pheni         settings with the tokens
  /opt/pheni         the code
  /opt/pheni-tools   uv, Python, Caddy
  the user "pheni"   owner of the data

Opinions still in the outbox are not uploaded any more. To upload them now:
  sudo -u pheni -H /opt/pheni/deploy/linux/run.sh upload --now
Before the server is given away, also revoke the tokens (GitHub, Google).
Public access is separate: turn off Tailscale Funnel / serve by hand.
TEXT

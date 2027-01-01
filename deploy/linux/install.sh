#!/bin/sh
# install.sh — install or update pheni on a Linux server with systemd
# (README.md next to this file). Safe to run again.
#
#   sudo /opt/pheni/deploy/linux/install.sh
#   /opt/pheni/deploy/linux/install.sh --dry-run   # checks, prints, changes nothing
#
# Fixed places, so that the units are plain files that can be read as they are:
#   /opt/pheni         this repository, owned by root
#   /opt/pheni-tools   uv, Python 3.12 and Caddy, pinned
#   /etc/pheni         the env file
#   /var/lib/pheni     the data directory, and the home of the user "pheni"
#
# It opens no port, touches no firewall and sets up no public access. It never
# prints a value from the env file.
set -eu
umask 022 # code and tools must be readable by the service user

CODE=/opt/pheni
TOOLS=/opt/pheni-tools
DATA=/var/lib/pheni
ENV_FILE=/etc/pheni/pheni.env
SVC=pheni
UNIT_DIR=/etc/systemd/system
ZONE=/usr/share/zoneinfo/Asia/Tokyo

UV_VERSION=0.14.0
CADDY_VERSION=2.11.9 # as in scripts/ci_install_proxies.sh

say() { printf '%s\n' "$*"; }
die() {
	printf 'install.sh: %s\n' "$*" >&2
	exit 1
}

DRY_RUN=0
case "${1:-}" in
--dry-run) DRY_RUN=1 ;;
'') ;;
*)
	printf 'usage: %s [--dry-run]\n' "$0" >&2
	exit 2
	;;
esac

# Run a command, or only print it. Nothing secret is ever an argument.
run() {
	if [ "$DRY_RUN" = 1 ]; then
		say "[dry-run] $*"
	else
		"$@"
	fi
}
# Something the real run stops at; the dry run names it and goes on.
require() {
	[ "$DRY_RUN" = 1 ] || die "$*"
	say "[dry-run] PROBLEM: $*"
}
as_svc() { runuser -u "$SVC" -- "$@"; }

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
REPO_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd -P)
cd / # the service user may not be allowed into the current directory

# --- is this system supported? ------------------------------------------------

[ "$(uname -s)" = Linux ] || die "this is for Linux; on a Mac use deploy/macos/install.sh"
case $(uname -m) in
x86_64)
	UV_ARCH=x86_64
	UV_SHA256=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9
	CADDY_ARCH=amd64
	CADDY_SHA256=5b8cb7faf8726a2028ad96a66e54e6e81e8f361bc6175e5d22bbd997cc5177fb
	;;
aarch64)
	UV_ARCH=aarch64
	UV_SHA256=8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef
	CADDY_ARCH=arm64
	CADDY_SHA256=5e377cff994fc9362a6fcf695c53f226cfca3a3ef85bd3a3687cf252d6310165
	;;
*) die "unsupported processor $(uname -m): only x86_64 (amd64) and aarch64 (arm64)" ;;
esac

# Asks the running systemd, so this also fails where systemd is only installed.
SYSTEMD=$(systemctl show --property=Version --value 2>/dev/null) || SYSTEMD=
SYSTEMD=$(printf '%s' "$SYSTEMD" | sed 's/^v//; s/[^0-9].*//')
[ -n "$SYSTEMD" ] || die "systemd is not running here (a container or another init system?)"
[ "$SYSTEMD" -ge 252 ] || die "systemd $SYSTEMD is too old; 252 (Debian 12) or later is needed"
# Without cgroup v2 MemorySwapMax=0 does nothing and conversations could be
# written to the swap area.
[ "$(stat -fc %T /sys/fs/cgroup 2>/dev/null)" = cgroup2fs ] ||
	die "cgroup v2 is needed (to keep conversations out of swap); see README.md"

MISSING=
for tool in curl tar sha256sum git openssl awk runuser useradd logrotate; do
	command -v "$tool" >/dev/null 2>&1 || MISSING="$MISSING $tool"
done
[ -z "$MISSING" ] ||
	require "missing:$MISSING (Debian: apt-get install curl git openssl logrotate tzdata)"
# The timer and the hour in Caddy's log need it; without it "date" silently
# prints UTC.
[ -f "$ZONE" ] || require "the time zone Asia/Tokyo is missing (Debian: apt-get install tzdata)"
[ "$(id -u)" = 0 ] || require "run it as root (sudo)"
[ "$REPO_DIR" = "$CODE" ] || require "the repository must be at $CODE, not $REPO_DIR"

# --- user, directories, env file ----------------------------------------------

if [ "$DRY_RUN" = 0 ]; then
	# Anyone who can change the code can read conversations.
	LOOSE=$(find "$CODE" -xdev ! -type l \( ! -user root -o -perm /002 -o -perm /020 ! -group root \) \
		-print -quit)
	[ -z "$LOOSE" ] ||
		die "$LOOSE can be changed by others than root; run: chown -R root:root $CODE && chmod -R go-w $CODE"
fi
if [ -n "$(git --no-optional-locks -C "$REPO_DIR" status --porcelain 2>/dev/null | head -n 1)" ]; then
	say "WARNING: $REPO_DIR has local changes: the commit shown on the pages is not what runs."
fi

if ! id "$SVC" >/dev/null 2>&1; then
	run useradd --system --user-group --no-create-home --home-dir "$DATA" \
		--shell /usr/sbin/nologin "$SVC"
fi
run install -d -m 0700 -o "$SVC" -g "$SVC" "$DATA"
# As the service user: it owns $DATA, so root must not follow what is in there.
for dir in logs outbox feedback-issues; do
	run runuser -u "$SVC" -- mkdir -p -m 0700 "$DATA/$dir"
	run runuser -u "$SVC" -- chmod 0700 "$DATA/$dir"
done

run install -d -m 0755 -o root -g root /etc/pheni
if [ "$DRY_RUN" = 1 ] || [ ! -e "$ENV_FILE" ]; then
	# Created with its final mode, before anyone puts a token into it.
	run install -m 0600 -o "$SVC" -g "$SVC" "$SCRIPT_DIR/pheni.env.example" "$ENV_FILE"
else
	# The mode is checked, not repaired: if it was open, its tokens may be known.
	[ "$(stat -c '%U %a' "$ENV_FILE")" = "$SVC 600" ] ||
		die "$ENV_FILE must belong to $SVC with mode 600: chown $SVC:$SVC and chmod 600 it (and replace its tokens if others could read it)"
fi

# Read as the service user; only the fixed words below ever come out.
if [ "$DRY_RUN" = 0 ]; then
	# shellcheck disable=SC2016
	PROBLEM=$(as_svc sh -c '
		. "$1" >/dev/null 2>&1 || { echo unreadable; exit; }
		[ "${PHENI_DATA_DIR:-}" = "$2" ] || echo PHENI_DATA_DIR
		case ${PHENI_HTTP_BIND:-127.0.0.1} in 127.0.0.1) ;; *) echo PHENI_HTTP_BIND ;; esac
		case ${PHENI_HOST:-127.0.0.1} in 127.0.0.1) ;; *) echo PHENI_HOST ;; esac
	' sh "$ENV_FILE" "$DATA" 2>/dev/null) || PROBLEM=unreadable
	case $PROBLEM in
	'') ;;
	*unreadable*) die "$ENV_FILE is not a valid shell file" ;;
	*) die "in $ENV_FILE, check:" $PROBLEM "(PHENI_DATA_DIR must be $DATA; the two addresses 127.0.0.1 or unset)" ;;
	esac
fi

# --- uv, Python, Caddy, the app's packages ------------------------------------

fetch() { # fetch <url> <sha256> <file>
	curl -fsSL --proto '=https' --retry 3 -o "$3" "$1" || die "download failed: $1"
	printf '%s  %s\n' "$2" "$3" | sha256sum -c --quiet - >/dev/null 2>&1 ||
		die "wrong checksum, not installed: $1"
}

UV_URL=https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-$UV_ARCH-unknown-linux-gnu.tar.gz
CADDY_URL=https://github.com/caddyserver/caddy/releases/download/v$CADDY_VERSION/caddy_${CADDY_VERSION}_linux_$CADDY_ARCH.tar.gz

if [ "$DRY_RUN" = 1 ]; then
	say "[dry-run] $TOOLS/bin/uv: $UV_URL (sha256 $UV_SHA256)"
	say "[dry-run] $TOOLS/bin/caddy: $CADDY_URL (sha256 $CADDY_SHA256)"
	say "[dry-run] $TOOLS/python: Python 3.12 from uv; packages of uv.lock into $CODE/.venv"
else
	install -d -m 0755 "$TOOLS" "$TOOLS/bin"
	WORK=$(mktemp -d "$TOOLS/.install.XXXXXX")
	trap 'rm -rf "$WORK"' EXIT
	trap 'exit 1' HUP INT TERM
	case "$("$TOOLS/bin/uv" --version 2>/dev/null)" in
	"uv $UV_VERSION" | "uv $UV_VERSION "*) ;;
	*)
		say "downloading uv $UV_VERSION"
		fetch "$UV_URL" "$UV_SHA256" "$WORK/uv.tgz"
		tar -xzf "$WORK/uv.tgz" -C "$WORK" --no-same-owner --strip-components=1 \
			"uv-$UV_ARCH-unknown-linux-gnu/uv"
		install -m 0755 "$WORK/uv" "$TOOLS/bin/uv.new"
		mv -f "$TOOLS/bin/uv.new" "$TOOLS/bin/uv"
		;;
	esac
	case "$("$TOOLS/bin/caddy" version 2>/dev/null)" in
	"v$CADDY_VERSION" | "v$CADDY_VERSION "*) ;;
	*)
		say "downloading Caddy $CADDY_VERSION"
		fetch "$CADDY_URL" "$CADDY_SHA256" "$WORK/caddy.tgz"
		tar -xzf "$WORK/caddy.tgz" -C "$WORK" --no-same-owner caddy
		install -m 0755 "$WORK/caddy" "$TOOLS/bin/caddy.new"
		mv -f "$TOOLS/bin/caddy.new" "$TOOLS/bin/caddy"
		;;
	esac
	say "installing Python 3.12 and the packages of uv.lock"
	# Only this Python, never one of the system; no cache left behind in /root.
	(
		cd "$CODE"
		# No setting from root's own environment or uv.toml.
		unset VIRTUAL_ENV PYTHONPATH PYTHONHOME
		export TMPDIR="$WORK" UV_NO_CACHE=1 UV_NO_CONFIG=1 UV_NO_PROGRESS=1 \
			UV_PYTHON_INSTALL_DIR="$TOOLS/python" UV_PYTHON_PREFERENCE=only-managed \
			UV_PROJECT_ENVIRONMENT="$CODE/.venv"
		"$TOOLS/bin/uv" python install --quiet --no-bin 3.12
		"$TOOLS/bin/uv" sync --quiet --frozen --no-dev --compile-bytecode --python 3.12
	) || die "uv could not install Python or the packages"
	rm -rf "$WORK"
	chmod -R go-w "$CODE/.venv" "$TOOLS" # uv leaves a lock file open to everybody
	# shellcheck disable=SC2016
	as_svc sh -c 'cd "$1" && PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -c "import app.__main__" &&
		"$2" version' sh "$CODE" "$TOOLS/bin/caddy" >/dev/null ||
		die "the user $SVC cannot run the app or Caddy from $CODE and $TOOLS"
fi

# --- units ----------------------------------------------------------------------

run install -d -m 0755 "$UNIT_DIR/pheni-.service.d"
for unit in pheni-app.service pheni-caddy.service pheni-upload.service pheni-upload.timer \
	pheni-.service.d/common.conf; do
	run install -m 0644 -o root -g root "$SCRIPT_DIR/$unit" "$UNIT_DIR/$unit"
done
run install -m 0644 -o root -g root "$SCRIPT_DIR/logrotate.conf" /etc/logrotate.d/pheni
run systemctl daemon-reload

command -v rclone >/dev/null 2>&1 ||
	say "WARNING: rclone is not installed: confirmed opinions stay on this server (README.md, \"Upload\")."
if [ "$DRY_RUN" = 0 ] && [ ! -e "$DATA/.config/rclone/rclone.conf" ]; then
	say "WARNING: no rclone remote for the user $SVC yet: confirmed opinions stay on this server (README.md, \"Upload\")."
fi

# --- start ------------------------------------------------------------------------

if [ "$DRY_RUN" = 0 ] && [ ! -e "$DATA/access_code.json" ]; then
	say ""
	say "Installed, not started: there is no access code yet."
	say "  1. edit the settings:  sudoedit $ENV_FILE"
	say "  2. set the code:       cd $CODE && sudo -u $SVC .venv/bin/python -m app.guard.access_code --data-dir $DATA set"
	say "  3. run this script again."
	exit 0
fi

run systemctl enable --quiet pheni-app.service pheni-caddy.service pheni-upload.timer
run systemctl restart pheni-app.service pheni-caddy.service pheni-upload.timer
if [ "$DRY_RUN" = 1 ]; then
	say "[dry-run] then: check /healthz through Caddy and the swap limit of both services"
	say "[dry-run] done; nothing was changed."
	exit 0
fi

# A kernel without swap accounting ignores the limit without a word.
for unit in pheni-app pheni-caddy; do
	LIMIT=$(cat "/sys/fs/cgroup$(systemctl show --property=ControlGroup --value $unit.service)/memory.swap.max" 2>/dev/null) || LIMIT=
	if [ "$LIMIT" != 0 ]; then
		systemctl stop pheni-app.service pheni-caddy.service
		die "the kernel does not apply MemorySwapMax=0 to $unit, so conversations could reach the swap area; both services are stopped (README.md, \"Swap and core dumps\")"
	fi
done

# shellcheck disable=SC2016
PORT=$(as_svc sh -c '. "$1" >/dev/null 2>&1; printf %s "${PHENI_HTTP_PORT:-8088}"' sh "$ENV_FILE")
say "waiting for the app"
tries=0
until HEALTH=$(curl -fsS --noproxy '*' --max-time 5 "http://127.0.0.1:$PORT/healthz" 2>/dev/null); do
	tries=$((tries + 1))
	[ "$tries" -lt 60 ] ||
		die "the app does not answer through Caddy; see $DATA/logs/app-error.log and $DATA/logs/caddy.log"
	sleep 1
done
COMMIT=$(git -C "$CODE" rev-parse HEAD 2>/dev/null) || COMMIT=
case $HEALTH in
*"\"${COMMIT:-unknown}\""*) ;;
*) say "WARNING: the pages do not show the commit of $CODE; take PHENI_COMMIT_SHA out of $ENV_FILE." ;;
esac
say "running: ${COMMIT:-unknown commit}, on 127.0.0.1:$PORT only"
say "next upload: $(TZ=Asia/Tokyo systemctl show --property=NextElapseUSecRealtime --value pheni-upload.timer)"
say "Walk through deploy/linux/checklist.md before members get an address."

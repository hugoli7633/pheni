#!/bin/sh
# Install pheni for real with deploy/linux/ and check what only a running
# systemd can show. For a throwaway machine (CI): it creates a user, installs
# services and changes the kernel's core dump handler.
#
#   sudo env CI=true scripts/ci_linux_install.sh
set -eu

[ "${CI:-}" = true ] && [ "$(id -u)" = 0 ] || {
	echo 'only for a throwaway CI machine, as root, with CI=true' >&2
	exit 2
}

SRC=$(cd "$(dirname "$0")/.." && pwd)
CODE=/opt/pheni
DATA=/var/lib/pheni
ENV_FILE=/etc/pheni/pheni.env
URL=http://127.0.0.1:8088
SECRET=not-a-real-secret-4711
OUT=$(mktemp)

step() { printf '\n== %s\n' "$*"; }
fail() {
	printf 'FAILED: %s\n' "$*" >&2
	systemctl --no-pager status 'pheni-*' >&2 || true
	tail -n 20 $DATA/logs/*.log >&2 || true
	exit 1
}
expect() { # expect <what> <wanted> <got>
	[ "$2" = "$3" ] || fail "$1: expected '$2', got '$3'"
	printf 'ok: %s = %s\n' "$1" "$3"
}
as_svc() { (cd $CODE && runuser -u pheni -- "$@"); }
install_sh() { $CODE/deploy/linux/install.sh 2>&1 | tee -a "$OUT"; }
prop() { systemctl show --property="$2" --value "$1"; }
healthy() { curl -fsS --max-time 5 $URL/healthz 2>/dev/null; }
until_ok() { # until_ok <seconds> <command...>
	left=$1
	shift
	until "$@" >/dev/null; do
		left=$((left - 1))
		[ "$left" -gt 0 ] || fail "timed out: $*"
		sleep 1
	done
}

step 'dry run changes nothing'
"$SRC/deploy/linux/install.sh" --dry-run
for path in /opt/pheni-tools /etc/pheni $DATA /etc/systemd/system/pheni-app.service; do
	[ ! -e "$path" ] || fail "$path exists after --dry-run"
done

step 'first install: stops before the start, without an access code'
git config --global --add safe.directory '*'
git clone -q "$SRC" $CODE
chmod -R go-w $CODE # /opt of GitHub's runners is open to everybody, also for new files
install_sh
grep -q 'not started' "$OUT" || fail 'no hint about the access code'
expect 'env file' 'pheni 600' "$(stat -c '%U %a' $ENV_FILE)"
expect 'app' inactive "$(prop pheni-app ActiveState)"
systemd-analyze verify /etc/systemd/system/pheni-*.service /etc/systemd/system/pheni-*.timer
mkdir -p $DATA/remote && chown pheni:pheni $DATA/remote && chmod 700 $DATA/remote
printf 'PHENI_LLM_API_KEY=%s\nPHENI_RCLONE_REMOTE=%s\n' "$SECRET" $DATA/remote >>$ENV_FILE
printf 'yama-kawa-sora-hoshi\n' |
	as_svc .venv/bin/python -m app.guard.access_code --data-dir $DATA set >/dev/null

step 'second install: running, through Caddy'
install_sh
healthy | grep -q "\"$(git -C $CODE rev-parse HEAD)\"" || fail 'healthz does not show the commit'
# Every listening port of the service user is on loopback.
ss -Hltnp | grep -E 'python|caddy' | awk '{print $4}' | sort >"$OUT.ports"
expect 'listening' '127.0.0.1:8000 127.0.0.1:8088' "$(paste -sd' ' "$OUT.ports")"

step 'swap, core dumps, privileges'
for unit in pheni-app pheni-caddy; do
	pid=$(prop $unit MainPID)
	expect "$unit user" pheni "$(ps -o user= -p "$pid" | tr -d ' ')"
	expect "$unit memory.swap.max" 0 "$(cat "/sys/fs/cgroup$(prop $unit ControlGroup)/memory.swap.max")"
	expect "$unit core limit" '1 1' "$(awk '/^Max core/ {print $5, $6}' "/proc/$pid/limits")"
	expect "$unit core filter" 00000000 "$(cat "/proc/$pid/coredump_filter")"
	expect "$unit capabilities" 0000000000000000 "$(awk '/^CapEff/ {print $2}' "/proc/$pid/status")"
	expect "$unit /tmp" tmpfs "$(awk '$2 == "/tmp" {print $3}' "/proc/$pid/mounts")"
	printf 'memory of %s: %s KB\n' $unit "$(($(cat "/sys/fs/cgroup$(prop $unit ControlGroup)/memory.current") / 1024))"
done
if as_svc test -w $CODE || as_svc test -w $CODE/.venv; then fail 'the service user can change the code'; fi

step 'crash: no dump handler is started, systemd restarts the app'
printf '#!/bin/sh\ncat >/dev/null\necho "$1" >>/usr/local/sbin/pheni-ci-dumps\n' >/usr/local/sbin/pheni-ci-dump
chmod 755 /usr/local/sbin/pheni-ci-dump
old_pattern=$(cat /proc/sys/kernel/core_pattern)
echo '|/usr/local/sbin/pheni-ci-dump %P' >/proc/sys/kernel/core_pattern
# The handler itself works: any other process does reach it, even with limit 0.
sh -c 'ulimit -c 0; kill -SEGV $$' || true
until_ok 10 test -s /usr/local/sbin/pheni-ci-dumps
expect 'dumps of another process' 1 "$(wc -l </usr/local/sbin/pheni-ci-dumps)"
pid=$(prop pheni-app MainPID)
kill -SEGV "$pid"
sleep 2
# Meanwhile Caddy shows the maintenance page.
expect 'status while the app is down' 503 \
	"$(curl -s -o /dev/null -w '%{http_code}' -H 'X-Forwarded-For: 203.0.113.7' $URL/)"
until_ok 60 healthy
[ "$(prop pheni-app MainPID)" != "$pid" ] || fail 'the app was not restarted'
expect 'dumps after the crash' 1 "$(wc -l </usr/local/sbin/pheni-ci-dumps)"
echo "$old_pattern" >/proc/sys/kernel/core_pattern

step 'timer and upload'
expect 'next upload (UTC)' 19:00:00 "$(TZ=UTC prop pheni-upload.timer NextElapseUSecRealtime | awk '{print $3}')"
expect 'caught up after downtime' yes "$(prop pheni-upload.timer Persistent)"
old=11111111-1111-4111-8111-111111111111.json
new=22222222-2222-4222-8222-222222222222.json
for f in $old $new; do as_svc sh -c "umask 077; echo '{}' >$DATA/outbox/$f"; done
as_svc touch -d '3 days ago' $DATA/outbox/$old
systemctl start pheni-upload.service
[ -e $DATA/remote/$old ] && [ ! -e $DATA/outbox/$old ] || fail 'a completed day was not uploaded'
[ -e $DATA/outbox/$new ] || fail "today's file was uploaded"
expect 'file time (UTC)' 15:00:00 "$(TZ=UTC stat -c %y $DATA/remote/$old | cut -c12-19)"
expect 'upload.log' '' "$(cat $DATA/logs/upload.log)"

step 'logs: hours only, no address, nothing in the journal'
hour='[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:00\+09:00'
grep -qE "^$hour INFO " $DATA/logs/app-error.log || fail 'no app log'
if grep -vE "^$hour [A-Z]+ [a-z_.]+ event=" $DATA/logs/app-error.log; then fail 'app log format'; fi
grep -q '"msg":"server running"' $DATA/logs/caddy.log || fail 'no Caddy log'
if grep -vE "\"hour\":\"$hour\"" $DATA/logs/caddy.log; then fail 'Caddy log format'; fi
if grep -rE '([0-9]+\.){3}[0-9]+' $DATA/logs; then fail 'an address in the logs'; fi
for unit in pheni-app pheni-caddy pheni-upload; do
	expect "journal lines printed by $unit" 0 "$(journalctl -q -o cat _SYSTEMD_UNIT=$unit.service | wc -l)"
done
journalctl -q -o cat UNIT=pheni-app.service | grep -q . || fail 'the journal was not readable'

step 'log rotation and file modes'
logrotate -f /etc/logrotate.d/pheni
expect 'rotated log' 'pheni 600' "$(stat -c '%U %a' $DATA/logs/app-error.log.1)"
expect 'log after rotation' 'pheni 600 0' "$(stat -c '%U %a %s' $DATA/logs/app-error.log)"
expect 'open or foreign files' '' "$(find $DATA \( -perm /077 -o ! -user pheni \) -print)"

step 'install again: same settings, still running'
before=$(sha256sum $ENV_FILE)
install_sh
expect 'env file' "$before" "$(sha256sum $ENV_FILE)"
[ -s $DATA/logs/app-error.log ] || fail 'nothing is logged after the rotation'
echo 'PHENI_HTTP_BIND=0.0.0.0' >>$ENV_FILE
if install_sh | grep -q '^running'; then fail 'accepted a public listen address'; fi
if grep -q "$SECRET" "$OUT"; then fail 'the installer printed a secret'; fi
du -sh $CODE/.venv /opt/pheni-tools $DATA

step 'uninstall: data, settings and code stay'
$CODE/deploy/linux/uninstall.sh
$CODE/deploy/linux/uninstall.sh >/dev/null
expect 'units left' '' "$(find /etc/systemd/system -name 'pheni*')"
if pgrep -u pheni; then fail 'processes left'; fi
for path in $DATA/outbox/$new $DATA/access_code.json $ENV_FILE $CODE/.git; do
	[ -e "$path" ] || fail "$path is gone"
done
echo
echo 'all checks passed'

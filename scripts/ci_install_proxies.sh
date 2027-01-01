#!/bin/sh
# Install the proxies the tests run against (CI, Linux amd64 only):
#   ci_install_proxies.sh caddy [haproxy] [pebble] [mawk]
# Caddy is the version the deployment uses. Downloads are pinned by checksum.
set -eu

CADDY_VERSION=2.11.9
CADDY_SHA512=0e85544340290a16ce4bfb76fe7d65e9de1bf3a6e67f5ccfff30b30d27ea4c73e078077b7bf3e58ae60b6b12e44327705287059c775bca5782e8ee85ea7edd75
PEBBLE_VERSION=v2.10.3
PEBBLE_SHA256=7e33cf3e426b67e9e647c44e8cc91683caa8ab331f7a99e5e27fcee291c4c7e2
CHALLTESTSRV_SHA256=00b2c5ef525cd8ad56cda898a7cac6169a10b0fd3f2a7456fe0cec92e7b36cb6

[ "$(uname -s)-$(uname -m)" = Linux-x86_64 ] || {
	echo 'Linux x86_64 only' >&2
	exit 1
}
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

fetch() { # fetch <url> <file>
	curl -fsSL --retry 3 -o "$WORK/$2" "$1"
}

for name in "$@"; do
	case $name in
	caddy)
		fetch "https://github.com/caddyserver/caddy/releases/download/v$CADDY_VERSION/caddy_${CADDY_VERSION}_linux_amd64.tar.gz" caddy.tgz
		echo "$CADDY_SHA512  $WORK/caddy.tgz" | sha512sum -c -
		tar -xzf "$WORK/caddy.tgz" -C "$WORK" caddy
		sudo install -m 755 "$WORK/caddy" /usr/local/bin/caddy
		;;
	haproxy)
		sudo apt-get update -qq
		sudo apt-get install -y -qq --no-install-recommends haproxy
		;;
	mawk)
		# Debian's awk, for Caddy's log filter (GitHub's Ubuntu has gawk).
		sudo apt-get install -y -qq --no-install-recommends mawk
		;;
	pebble)
		base=https://github.com/letsencrypt/pebble/releases/download/$PEBBLE_VERSION
		fetch "$base/pebble-linux-amd64.tar.gz" pebble.tgz
		fetch "$base/pebble-challtestsrv-linux-amd64.tar.gz" challtestsrv.tgz
		echo "$PEBBLE_SHA256  $WORK/pebble.tgz" | sha256sum -c -
		echo "$CHALLTESTSRV_SHA256  $WORK/challtestsrv.tgz" | sha256sum -c -
		tar -xzf "$WORK/pebble.tgz" -C "$WORK"
		tar -xzf "$WORK/challtestsrv.tgz" -C "$WORK"
		find "$WORK" -type f \( -name pebble -o -name pebble-challtestsrv \) \
			-exec sudo install -m 755 {} /usr/local/bin/ \;
		;;
	*)
		echo "unknown: $name" >&2
		exit 2
		;;
	esac
done

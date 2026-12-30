# stderr-filter.awk — what may reach the log file of Caddy's own messages.
#
# Caddy has no access log here, but its default error output still names client
# addresses, e.g. {"logger":"http.handlers.reverse_proxy","msg":"aborting with
# incomplete response","request":{... "X-Forwarded-For":["<client>"] ...}}.
# Constraint 3 forbids that, so deploy/macos/run-caddy.sh pipes stderr through
# this filter. It is an allowlist: of a JSON line only level, logger and msg
# are kept, plus `error` for certificate management (logger tls.*, needed to
# see why a certificate was refused; no request is involved there). Every IP
# address in what is left becomes <ip>. The time is the hour, like the app's
# own log. Anything that is not such a JSON line (a config error, a crash)
# keeps its text, also without addresses.
#
#   caddy run ... 2>&1 >/dev/null | LC_ALL=C awk -f deploy/caddy/stderr-filter.awk

function strip_addresses(s,    out, tok, probe) {
	# IPv4, also as part of ip:port or an IPv4-mapped IPv6 address.
	gsub(/[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/, "<ip>", s)
	# IPv6: any run of hex digits and colons with at least two colons.
	out = ""
	while (match(s, /[0-9A-Fa-f:]*:[0-9A-Fa-f:]*/)) {
		tok = substr(s, RSTART, RLENGTH)
		probe = tok
		if (gsub(/:/, "", probe) >= 2) tok = "<ip>"
		out = out substr(s, 1, RSTART - 1) tok
		s = substr(s, RSTART + RLENGTH)
	}
	return out s
}

# The JSON string value (with quotes) of `"name":` in s, or "".
function field(s, name,    start) {
	start = index(s, "\"" name "\":\"")
	if (start == 0) return ""
	s = substr(s, start + length(name) + 3)
	if (match(s, /^"([^"\\]|\\.)*"/) == 0) return ""
	return substr(s, 1, RLENGTH)
}

BEGIN { hour = "TZ=Asia/Tokyo date +%Y-%m-%dT%H:00+09:00" }

{
	srand()
	minute = int(srand() / 60)  # srand() returns the last seed: the time
	if (minute != last) {
		hour | getline now
		close(hour)
		last = minute
	}
	# zap writes level, ts, logger, msg first, in this order; everything after
	# them is a field and may be anything, so only this head is trusted.
	if (match($0, /^\{"level":"[a-z]+","ts":[0-9.e+]+,("logger":"[A-Za-z0-9_.-]+",)?"msg":"([^"\\]|\\.)*"/)) {
		head = substr($0, 1, RLENGTH)
		rest = substr($0, RLENGTH + 1)
		logger = field(head, "logger")
		line = "{\"level\":" field(head, "level") ",\"hour\":\"" now "\""
		if (logger != "") line = line ",\"logger\":" logger
		line = line ",\"msg\":" strip_addresses(field(head, "msg"))
		if (logger ~ /^"tls\./) {
			error = field(rest, "error")
			if (error != "") line = line ",\"error\":" strip_addresses(error)
		}
		print line "}"
	} else if ($0 ~ /^[ \t]*\{/) {
		print "{\"hour\":\"" now "\",\"msg\":\"(a message in an unknown format was left out)\"}"
	} else {
		print strip_addresses($0)
	}
	fflush()
}

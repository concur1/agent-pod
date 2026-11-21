#!/usr/bin/env bash
# Spike: does podman networking support the planned egress allowlist?
#
# Checks, on this machine's podman (ideally rootless + netavark):
#   1. a container on an `--internal` network has no route out (IP or DNS)
#   2. it can still resolve and reach a sibling container by name
#   3. a container on both the internal and the default network can reach out
#   4. an allowlisting CONNECT proxy on both networks lets the internal
#      container reach allowed hosts only, and the client error shows the
#      proxy's "Blocked by agent-pod" reason phrase
#   5. the internal container can't reach the network gateway / host
#   6. removing the network leaves nothing behind
# Optionally (--discover IMAGE -- CMD...), runs CMD from IMAGE behind a log-all
# proxy and prints every host it contacted, to seed an agent's required_hosts.
#
# Usage: scripts/spike-egress.sh [--discover IMAGE -- CMD...]
#   SPIKE_IMAGE           client/proxy image (default docker.io/library/python:3.12-alpine)
#   SPIKE_DISCOVER_ARGS   extra podman run args for --discover (e.g. credential mounts)
set -uo pipefail

IMAGE=${SPIKE_IMAGE:-docker.io/library/python:3.12-alpine}
ID="ap-spike-$$"
NET="$ID-int"
PROXY="$ID-proxy"
ALLOWED=example.com
BLOCKED=www.wikipedia.org
pass=0
fail=0

result() { # result PASS|FAIL|INFO message
  printf '%-4s %s\n' "$1" "$2"
  case $1 in PASS) pass=$((pass + 1)) ;; FAIL) fail=$((fail + 1)) ;; esac
}
expect_ok() { if "${@:2}" >/dev/null 2>&1; then result PASS "$1"; else result FAIL "$1"; fi; }
expect_fail() { if "${@:2}" >/dev/null 2>&1; then result FAIL "$1"; else result PASS "$1"; fi; }

cleanup() {
  podman rm -f -t 0 "$PROXY" >/dev/null 2>&1
  podman network rm -f "$NET" >/dev/null 2>&1
}
trap cleanup EXIT

# Minimal allowlisting proxy: CONNECT host:443 only for hosts in ALLOW
# ("*" allows all and logs, for --discover). Blocked hosts get a 403 whose reason
# phrase names the fix, as the real proxy will.
PROXY_PY='
import os, select, socket, socketserver, sys
allow = os.environ.get("ALLOW", "").split(",")
def allowed(host):
    return "*" in allow or host in allow or any(a.startswith("*.") and host.endswith(a[1:]) for a in allow)
class H(socketserver.StreamRequestHandler):
    def handle(self):
        line = self.rfile.readline().decode(errors="replace").split()
        while self.rfile.readline() not in (b"\r\n", b"\n", b""):
            pass
        if len(line) < 2 or line[0] != "CONNECT":
            self.wfile.write(b"HTTP/1.1 405 Only CONNECT\r\n\r\n"); return
        host, _, port = line[1].rpartition(":")
        print(("ALLOW " if allowed(host) else "BLOCK ") + line[1], flush=True)
        if not allowed(host):
            msg = f"HTTP/1.1 403 Blocked by agent-pod: add {host} to network.allow in .agent-pod.yaml\r\n\r\n"
            self.wfile.write(msg.encode()); return
        try:
            up = socket.create_connection((host, int(port)), timeout=10)
        except OSError as e:
            self.wfile.write(f"HTTP/1.1 502 {e}\r\n\r\n".encode()); return
        self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        a, b = self.connection, up
        while True:
            r, _, _ = select.select([a, b], [], [], 60)
            if not r: return
            for s in r:
                data = s.recv(65536)
                if not data: return
                (b if s is a else a).sendall(data)
class S(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
S(("0.0.0.0", 3128), H).serve_forever()
'

# fetch URL [proxy]: exit 0 on an HTTP response, else print the error and fail.
FETCH_PY='
import sys, urllib.request
url, proxy = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else None)
handlers = [urllib.request.ProxyHandler({"https": proxy, "http": proxy} if proxy else {})]
try:
    urllib.request.build_opener(*handlers).open(url, timeout=8).read(100)
except Exception as e:
    print(f"{type(e).__name__}: {e}"); sys.exit(1)
'

run_internal() { podman run --rm --network "$NET" "$IMAGE" "$@"; }

echo "== podman"
if ! command -v podman >/dev/null; then
  echo "podman not found"
  exit 1
fi
podman --version
result INFO "rootless: $(podman info --format '{{.Host.Security.Rootless}}' 2>/dev/null)"
result INFO "network backend: $(podman info --format '{{.Host.NetworkBackend}}' 2>/dev/null)"
result INFO "rootless network cmd: $(podman info --format '{{.Host.RootlessNetworkCmd}}' 2>/dev/null)"
podman pull -q "$IMAGE" >/dev/null || {
  echo "could not pull $IMAGE"
  exit 1
}

if [ "${1:-}" = "--discover" ]; then
  [ $# -ge 4 ] && [ "$3" = "--" ] || {
    echo "usage: $0 --discover IMAGE -- CMD..."
    exit 2
  }
  target=$2
  shift 3
  podman network create --internal "$NET" >/dev/null || exit 1
  podman run -d --name "$PROXY" --network "$NET" --network podman -e ALLOW='*' \
    "$IMAGE" python -c "$PROXY_PY" >/dev/null || exit 1
  sleep 1
  echo "== running $target $* behind a log-all proxy"
  # shellcheck disable=SC2086
  podman run --rm -it --network "$NET" ${SPIKE_DISCOVER_ARGS:-} \
    -e HTTPS_PROXY="http://$PROXY:3128" -e HTTP_PROXY="http://$PROXY:3128" \
    -e https_proxy="http://$PROXY:3128" -e http_proxy="http://$PROXY:3128" \
    --entrypoint "$1" "$target" "${@:2}"
  echo "== hosts contacted"
  podman logs "$PROXY" 2>/dev/null | grep -E '^(ALLOW|BLOCK) ' | cut -d' ' -f2 | sort | uniq -c | sort -rn
  exit 0
fi

echo "== 1. internal network has no route out"
podman network create --internal "$NET" >/dev/null || {
  echo "could not create an --internal network"
  exit 1
}
result PASS "created --internal network $NET"
expect_fail "internal: direct HTTPS by IP fails (1.1.1.1)" \
  run_internal python -c "$FETCH_PY" https://1.1.1.1
expect_fail "internal: direct HTTPS by name fails ($ALLOWED)" \
  run_internal python -c "$FETCH_PY" "https://$ALLOWED"
expect_fail "internal: external DNS lookup fails" \
  run_internal python -c "import socket; socket.getaddrinfo('$ALLOWED', 443)"

echo "== 2-3. dual-homed proxy reachable by name, and can reach out"
podman run -d --name "$PROXY" --network "$NET" --network podman -e ALLOW="$ALLOWED" \
  "$IMAGE" python -c "$PROXY_PY" >/dev/null || {
  echo "could not start a container on both networks"
  exit 1
}
sleep 1
expect_ok "internal: resolves the proxy container by name" \
  run_internal python -c "import socket; socket.getaddrinfo('$PROXY', 3128)"
expect_ok "proxy: direct HTTPS out works" \
  podman exec "$PROXY" python -c "$FETCH_PY" "https://$ALLOWED"

echo "== 4. allowlisting through the proxy"
expect_ok "internal via proxy: allowed host reachable ($ALLOWED)" \
  run_internal python -c "$FETCH_PY" "https://$ALLOWED" "http://$PROXY:3128"
blocked_out=$(run_internal python -c "$FETCH_PY" "https://$BLOCKED" "http://$PROXY:3128")
if [ $? -ne 0 ]; then result PASS "internal via proxy: blocked host refused ($BLOCKED)"; else result FAIL "internal via proxy: blocked host refused ($BLOCKED)"; fi
if grep -q "Blocked by agent-pod" <<<"$blocked_out"; then
  result PASS "client error shows the reason phrase"
else
  result FAIL "client error shows the reason phrase"
fi
result INFO "client saw: $blocked_out"
proxy_log=$(podman logs "$PROXY" 2>/dev/null | grep -E '^(ALLOW|BLOCK) ' | tr '\n' ' ')
result INFO "proxy log: $proxy_log"

echo "== 5. internal network can't reach the gateway / host"
gateway=$(podman network inspect "$NET" --format '{{range .Subnets}}{{.Gateway}}{{end}}' 2>/dev/null)
result INFO "internal gateway: ${gateway:-none}"
probe='
import socket, sys
for host in sys.argv[1:]:
    for port in (22, 80, 443, 3128, 8080):
        try:
            socket.create_connection((host, port), timeout=2).close()
            print(f"{host}:{port}"); sys.exit(0)
        except OSError:
            pass
sys.exit(1)
'
hosts=(host.containers.internal)
[ -n "$gateway" ] && hosts+=("$gateway")
reached=$(run_internal python -c "$probe" "${hosts[@]}")
if [ -n "$reached" ]; then
  result FAIL "internal: reached a host/gateway port ($reached)"
else
  result PASS "internal: no host/gateway port reachable (tried ${hosts[*]} on 22,80,443,3128,8080)"
fi

echo "== 6. cleanup"
cleanup
if podman network exists "$NET" 2>/dev/null; then result FAIL "network removed"; else result PASS "network removed"; fi
if podman container exists "$PROXY" 2>/dev/null; then result FAIL "proxy removed"; else result PASS "proxy removed"; fi

echo
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]

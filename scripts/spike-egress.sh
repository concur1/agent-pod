#!/usr/bin/env bash
# Spike: does podman networking support the planned egress allowlist?
#
# Checks, on this machine's podman (ideally rootless + netavark):
#   1. a container on an `--internal` network has no route out (IP or DNS)
#   2. it can reach a sibling container's static IP, and that sibling's proxy
#      port is NOT reachable from the default podman network. The internal
#      network has DNS disabled (no aardvark): nothing to exfiltrate through,
#      and the dual-homed proxy then uses ordinary resolv.conf / --dns
#   3. a container on both the internal and the default network can reach out
#   4. an allowlisting CONNECT proxy on both networks lets the internal
#      container reach allowed hosts only, the client error shows the proxy's
#      "Blocked by agent-pod" reason phrase, and the proxy refuses non-public
#      destinations (host, gateway, metadata IP) even when allowlisted
#   5. the internal container can't reach the network gateway / host directly
#   6. removing the network leaves nothing behind
# Optionally (--discover IMAGE -- CMD...), runs CMD from IMAGE behind a log-all
# proxy (still refusing non-public destinations) and prints every host it
# contacted, to seed an agent's required_hosts.
#
# Usage: scripts/spike-egress.sh [--discover IMAGE -- CMD...]
#   SPIKE_IMAGE           proxy/client image (default: python:3.12-alpine, digest-pinned)
#   SPIKE_TTL             seconds before the proxy exits on its own (default 900)
#   SPIKE_DISCOVER_COPY   space-separated HOST:CONTAINER paths for --discover to
#                         copy (following a symlinked top-level path; inner
#                         symlinks stay links) into a temp dir and mount
#                         writable, so the agent gets its config/credentials
#                         without touching the originals; deleted afterwards.
#                         e.g. "$HOME/.claude:/root/.claude $HOME/.claude.json:/root/.claude.json"
#   SPIKE_DISCOVER_ARGS   extra `podman run` args for --discover. Word-split and
#                         passed verbatim: anything in it (--privileged,
#                         -v /:/host) applies to that container.
set -uo pipefail

IMAGE=${SPIKE_IMAGE:-docker.io/library/python:3.12-alpine@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89}
TTL=${SPIKE_TTL:-900}
LABEL=ap-spike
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
# expect_ok/expect_fail LABEL CMD...: on an unexpected result, show CMD's output.
expect_ok() {
  local out
  if out=$("${@:2}" 2>&1); then result PASS "$1"; else result FAIL "$1" && show "$out"; fi
}
expect_fail() {
  local out
  if out=$("${@:2}" 2>&1); then result FAIL "$1" && show "$out"; else result PASS "$1"; fi
}
show() { tail -n 3 <<<"$1" | while IFS= read -r line; do printf '       %s\n' "$line"; done; }

sweep() { # remove every spike container/network, including ones a killed run left
  podman ps -aq --filter "label=$LABEL" | xargs -r podman rm -f -t 0 >/dev/null 2>&1
  podman network ls -q --filter "label=$LABEL" | xargs -r podman network rm -f >/dev/null 2>&1
}
trap sweep EXIT
trap 'exit 130' INT TERM HUP

# Allowlisting CONNECT proxy. ALLOW is a comma list of hosts / `*.suffix`
# ("*" allows any name, for --discover). Allowed names are resolved and every
# address must be public, then the checked address is dialled, so a name can't
# smuggle a connection to the host, LAN, or metadata service. Listens only on
# BIND (its internal-network address) and exits after TTL seconds. Each
# destination is logged once.
PROXY_PY='
import ipaddress, os, select, socket, socketserver, threading
allow = os.environ.get("ALLOW", "").split(",")
seen, seen_lock = set(), threading.Lock()
threading.Timer(int(os.environ["TTL"]), lambda: os._exit(0)).start()
def allowed(host):
    return "*" in allow or host in allow or any(a.startswith("*.") and host.endswith(a[1:]) for a in allow)
def public_addr(host, port):
    """(address, None) for a dialable public address, else (None, reason)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        return None, "UNRESOLVED", f"cannot resolve {host} ({e})"
    if not all(ipaddress.ip_address(i[4][0]).is_global for i in infos):
        return None, "PRIVATE", f"{host} is not a public address"
    infos.sort(key=lambda i: i[0] != socket.AF_INET)
    return infos[0][4], None, None
def log(verdict, target):
    with seen_lock:
        if (verdict, target) in seen or len(seen) > 1000:
            return
        seen.add((verdict, target))
    print(f"{verdict} {target}", flush=True)
class H(socketserver.StreamRequestHandler):
    def reply(self, status):
        self.wfile.write(f"HTTP/1.1 {status}\r\n\r\n".encode())
    def handle(self):
        line = self.rfile.readline(4096).decode(errors="replace").split()
        while self.rfile.readline(4096) not in (b"\r\n", b"\n", b""):
            pass
        if len(line) < 2 or line[0] != "CONNECT":
            return self.reply("405 Only CONNECT")
        host, _, port = line[1].rpartition(":")
        if not allowed(host):
            log("BLOCK", line[1])
            return self.reply(f"403 Blocked by agent-pod: add {host} to network.allow in .agent-pod.yaml")
        if not port.isdigit():
            return self.reply("400 Bad port")
        addr, verdict, reason = public_addr(host, int(port))
        if addr is None:
            log(verdict, line[1])
            return self.reply(f"403 Blocked by agent-pod: {reason}")
        log("ALLOW", line[1])
        try:
            up = socket.create_connection(addr[:2], timeout=10)
        except OSError as e:
            return self.reply(f"502 {e}")
        self.reply("200 Connection established")
        a, b = self.connection, up
        while True:
            r, _, _ = select.select([a, b], [], [], 60)
            if not r:
                return
            for s in r:
                data = s.recv(65536)
                if not data:
                    return
                (b if s is a else a).sendall(data)
class S(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
S((os.environ["BIND"], 3128), H).serve_forever()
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
RESOLVE_PY='import socket, sys; socket.getaddrinfo(sys.argv[1], 443)'
CONNECT_PY='import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=3).close()'

run_internal() { podman run --rm --label "$LABEL" --network "$NET" "$IMAGE" "$@"; }
run_default() { podman run --rm --label "$LABEL" --network podman "$IMAGE" "$@"; }

# DNS setups to try for the dual-homed proxy, first that resolves external names
# wins. It needn't resolve container names: the agent reaches it by static IP.
# (On a DNS-enabled network --dns only sets aardvark's upstreams, which an
# internal network never forwards to — hence --disable-dns above.)
DNS_VARIANTS=(
  "default (no --dns)|"
  "pasta forwarder (--dns 169.254.1.1)|--dns 169.254.1.1"
  "default network's gateway (--dns 10.88.0.1)|--dns 10.88.0.1"
  "public resolver (--dns 1.1.1.1)|--dns 1.1.1.1"
)
PROXY_DNS=()

pick_proxy_dns() {
  echo "== 3a. DNS for the dual-homed proxy"
  local variant label args conf
  conf=$(podman run --rm --label "$LABEL" --network "$NET" --network podman "$IMAGE" cat /etc/resolv.conf 2>&1)
  result INFO "default resolv.conf: $(grep -v '^#' <<<"$conf" | tr '\n' ';')"
  local by_ip
  if by_ip=$(podman run --rm --label "$LABEL" --network "$NET" --network podman \
    "$IMAGE" python -c "$FETCH_PY" https://1.1.1.1 2>&1); then
    result INFO "dual-homed: HTTPS to 1.1.1.1 by IP works"
  else
    result INFO "dual-homed: HTTPS to 1.1.1.1 by IP failed: $by_ip"
  fi
  for variant in "${DNS_VARIANTS[@]}"; do
    label=${variant%%|*}
    read -ra args <<<"${variant#*|}"
    if podman run --rm --label "$LABEL" --network "$NET" --network podman "${args[@]}" \
      "$IMAGE" python -c "$RESOLVE_PY" "$ALLOWED" >/dev/null 2>&1; then
      result INFO "resolves external names: $label"
      [ -z "${chosen:-}" ] && PROXY_DNS=("${args[@]}") && chosen=$label
    else
      result INFO "no external resolution: $label"
    fi
  done
  if [ -n "${chosen:-}" ]; then
    result PASS "proxy DNS: using $chosen"
  else
    result FAIL "proxy DNS: no variant resolves external names"
  fi
}

start_proxy() { # start_proxy ALLOW
  podman run -d --rm --label "$LABEL" --name "$PROXY" \
    --network "$NET:ip=$PROXY_IP" --network podman "${PROXY_DNS[@]}" \
    -e ALLOW="$1" -e BIND="$PROXY_IP" -e TTL="$TTL" \
    "$IMAGE" python -c "$PROXY_PY" >/dev/null || {
    echo "could not start a container on both networks"
    exit 1
  }
  sleep 1
}

echo "== podman"
if ! command -v podman >/dev/null; then
  echo "podman not found"
  exit 1
fi
podman --version
result INFO "rootless: $(podman info --format '{{.Host.Security.Rootless}}' 2>/dev/null)"
result INFO "network backend: $(podman info --format '{{.Host.NetworkBackend}}' 2>/dev/null)"
result INFO "rootless network cmd: $(podman info --format '{{.Host.RootlessNetworkCmd}}' 2>/dev/null)"
sweep
podman pull -q "$IMAGE" >/dev/null || {
  echo "could not pull $IMAGE"
  exit 1
}

podman network create --internal --disable-dns --label "$LABEL" "$NET" >/dev/null || {
  echo "could not create an --internal --disable-dns network"
  exit 1
}
# A DNS-disabled internal network has no gateway; addresses come from the
# subnet (podman's default /24).
SUBNET=$(podman network inspect "$NET" --format '{{range .Subnets}}{{.Subnet}}{{end}}')
SUBNET_BASE=${SUBNET%/*}
SUBNET_BASE=${SUBNET_BASE%.*}
PROXY_IP="$SUBNET_BASE.200"
NEIGHBOUR="$SUBNET_BASE.1"

if [ "${1:-}" = "--discover" ]; then
  [ $# -ge 4 ] && [ "$3" = "--" ] || {
    echo "usage: $0 --discover IMAGE -- CMD..."
    exit 2
  }
  target=$2
  shift 3
  copies=$(mktemp -d)
  trap 'sweep; rm -rf "$copies"' EXIT
  copy_args=()
  for pair in ${SPIKE_DISCOVER_COPY:-}; do
    src=${pair%%:*}
    dest=${pair#*:}
    [ -e "$src" ] || {
      echo "SPIKE_DISCOVER_COPY: $src does not exist"
      exit 2
    }
    copy="$copies/$(printf '%s' "$dest" | tr '/' '_')"
    cp -RH "$src" "$copy" || exit 2
    copy_args+=(-v "$copy:$dest:z")
    result INFO "copied $src -> $dest (temporary, writable)"
  done
  pick_proxy_dns
  start_proxy '*'
  proxy="http://$PROXY_IP:3128"
  echo "== running $target $* behind a log-all proxy"
  # shellcheck disable=SC2086
  podman run --rm -it --label "$LABEL" --network "$NET" "${copy_args[@]}" ${SPIKE_DISCOVER_ARGS:-} \
    -e HTTPS_PROXY="$proxy" -e HTTP_PROXY="$proxy" -e https_proxy="$proxy" -e http_proxy="$proxy" \
    --entrypoint "$1" "$target" "${@:2}"
  echo "== hosts contacted (verdict target)"
  podman logs "$PROXY" 2>/dev/null | grep -E '^(ALLOW|BLOCK|PRIVATE|UNRESOLVED) ' | sort
  exit 0
fi

echo "== 1. internal network has no route out"
result PASS "created --internal --disable-dns network $NET (subnet $SUBNET, proxy $PROXY_IP)"
expect_fail "internal: direct HTTPS by IP fails (1.1.1.1)" \
  run_internal python -c "$FETCH_PY" https://1.1.1.1
expect_fail "internal: direct HTTPS by name fails ($ALLOWED)" \
  run_internal python -c "$FETCH_PY" "https://$ALLOWED"
expect_fail "internal: external DNS lookup fails" \
  run_internal python -c "$RESOLVE_PY" "$ALLOWED"

pick_proxy_dns
echo "== 2-3. dual-homed proxy: reachable from internal only, and can reach out"
# Allowlisted on purpose: the proxy must still refuse them as non-public (check 4).
start_proxy "$ALLOWED,host.containers.internal,169.254.169.254,$NEIGHBOUR"
proxy="http://$PROXY_IP:3128"
expect_fail "internal: no DNS service (proxy name doesn't resolve)" \
  run_internal python -c "$RESOLVE_PY" "$PROXY"
expect_ok "internal: reaches the proxy port" \
  run_internal python -c "$CONNECT_PY" "$PROXY_IP" 3128
proxy_default_ip=$(podman inspect "$PROXY" --format '{{(index .NetworkSettings.Networks "podman").IPAddress}}' 2>/dev/null)
result INFO "proxy addresses: internal $PROXY_IP, default ${proxy_default_ip:-unknown}"
if [ -n "$proxy_default_ip" ]; then
  expect_fail "default network: proxy port not reachable ($proxy_default_ip:3128)" \
    run_default python -c "$CONNECT_PY" "$proxy_default_ip" 3128
else
  result FAIL "default network: could not determine the proxy's default-network address"
fi
expect_ok "proxy: direct HTTPS out works" \
  podman exec "$PROXY" python -c "$FETCH_PY" "https://$ALLOWED"

echo "== 4. allowlisting through the proxy"
expect_ok "internal via proxy: allowed host reachable ($ALLOWED)" \
  run_internal python -c "$FETCH_PY" "https://$ALLOWED" "$proxy"
blocked_out=$(run_internal python -c "$FETCH_PY" "https://$BLOCKED" "$proxy")
if [ $? -ne 0 ]; then result PASS "internal via proxy: blocked host refused ($BLOCKED)"; else result FAIL "internal via proxy: blocked host refused ($BLOCKED)"; fi
if grep -q "Blocked by agent-pod: add $BLOCKED" <<<"$blocked_out"; then
  result PASS "client error shows the reason phrase"
else
  result FAIL "client error shows the reason phrase"
fi
result INFO "client saw: $blocked_out"
for target in host.containers.internal:22 169.254.169.254:80 "$NEIGHBOUR:53"; do
  out=$(run_internal python -c "$FETCH_PY" "https://$target" "$proxy")
  if grep -qE "not a public address|cannot resolve" <<<"$out"; then
    result PASS "internal via proxy: non-public $target refused even though allowlisted"
  else
    result FAIL "internal via proxy: non-public $target refused even though allowlisted ($out)"
  fi
done
result INFO "proxy log: $(podman logs "$PROXY" 2>/dev/null | grep -E '^(ALLOW|BLOCK|PRIVATE|UNRESOLVED) ' | tr '\n' ' ')"

echo "== 5. internal network can't reach the gateway / host directly"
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
reached=$(run_internal python -c "$probe" host.containers.internal "$NEIGHBOUR")
if [ -n "$reached" ]; then
  result FAIL "internal: reached a host/gateway port ($reached)"
else
  result PASS "internal: no host/gateway TCP port reachable (host.containers.internal, $NEIGHBOUR; 22,80,443,3128,8080)"
fi

echo "== 6. cleanup"
sweep
if podman network exists "$NET" 2>/dev/null; then result FAIL "network removed"; else result PASS "network removed"; fi
if podman container exists "$PROXY" 2>/dev/null; then result FAIL "proxy removed"; else result PASS "proxy removed"; fi

echo
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]

"""agent-pod egress proxy: an allowlisting HTTP(S) forward proxy.

Stdlib only — it is the sole program in its own image, and agent-pod's tests
import it directly. The agent's network has no route out; this proxy, attached
to both that network and an outbound one, is its only way to reach the internet.

Policy: a request goes through only when its host matches the allowlist AND
every address the host resolves to is public; the proxy then dials the address
it checked, so an allowed name can't be pointed at the host, LAN or a metadata
service. Denials get a 403 whose reason phrase says how to fix them, and are
counted in a capped log the agent and agent-pod both read.

Environment: ALLOW (comma-separated hostnames / `*.domain`), BIND (listen
address), PORT (default 3128), LOG_DIR (where `denied.log` and `ready` go).
"""

import ipaddress
import os
import re
import select
import socket
import socketserver
import threading
import urllib.parse
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

Kind = Literal["ALLOW", "BLOCK", "PRIVATE", "UNRESOLVED"]
Address = tuple[str, int]
Resolver = Callable[[str, int], Sequence[str]]

MAX_LINE = 8192
MAX_HEADERS = 100
IDLE_TIMEOUT = 600
MAX_LOG_ENTRIES = 200
DENIED_LOG = "denied.log"
READY_FILE = "ready"
_SAFE_HOST_RE = re.compile(r"[^a-z0-9.\-\[\]:*]")


def normalize_host(host: str) -> str:
    return host.strip().lower().removesuffix(".").removeprefix("[").removesuffix("]")


def printable_host(host: str) -> str:
    """A client-supplied host made safe for a status line or log entry."""
    return _SAFE_HOST_RE.sub("?", host.lower())[:253]


def host_matches(host: str, patterns: Sequence[str]) -> bool:
    """Exact match, or `*.domain` matching any subdomain (not the domain itself)."""
    return any(
        host == pattern or (pattern.startswith("*.") and host.endswith(pattern[1:]))
        for pattern in patterns
    )


def resolve_addresses(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    # IPv4 first: the outbound network may have no IPv6 route.
    infos.sort(key=lambda info: info[0] != socket.AF_INET)
    return [str(info[4][0]) for info in infos]


def is_public(address: str) -> bool:
    return ipaddress.ip_address(address).is_global


@dataclass(frozen=True)
class Decision:
    kind: Kind
    address: Address | None = None
    reason: str = ""


@dataclass(frozen=True)
class Policy:
    allow: tuple[str, ...]
    resolve: Resolver = resolve_addresses
    public: Callable[[str], bool] = is_public

    def decide(self, raw_host: str, port: int) -> Decision:
        host = normalize_host(raw_host)
        shown = printable_host(host)
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if not self.public(host):
                return Decision("PRIVATE", reason=f"{shown} is not a public address")
            return Decision("BLOCK", reason=f"{shown} is an IP address; allowlist its hostname")
        if not host_matches(host, self.allow):
            return Decision("BLOCK", reason=f"add {shown} to network.allow in .agent-pod.yaml")
        try:
            addresses = list(self.resolve(host, port))
        except (OSError, UnicodeError):
            addresses = []
        if not addresses:
            return Decision("UNRESOLVED", reason=f"cannot resolve {shown}")
        if not all(self.public(a) for a in addresses):
            return Decision("PRIVATE", reason=f"{shown} is not a public address")
        return Decision("ALLOW", address=(addresses[0], port))


@dataclass
class DeniedLog:
    """Per-(kind, host) denial counts, rewritten atomically on each new denial."""

    path: Path | None
    counts: dict[tuple[str, str], int] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, kind: str, host: str) -> None:
        key = (kind, printable_host(normalize_host(host)))
        with self.lock:
            if key not in self.counts and len(self.counts) >= MAX_LOG_ENTRIES:
                return
            self.counts[key] = self.counts.get(key, 0) + 1
            if self.path is None:
                return
            lines = [f"{k} {n} {h}\n" for (k, h), n in sorted(self.counts.items())]
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text("".join(lines))
            tmp.replace(self.path)


def parse_target(method: str, target: str) -> tuple[str, int, str] | None:
    """(host, port, origin-form path) of a proxy request, or None if malformed."""
    if method == "CONNECT":
        host, sep, port = target.rpartition(":")
        if not sep or not host or not port.isdigit():
            return None
        return host, int(port), ""
    url = urllib.parse.urlsplit(target)
    if url.scheme != "http" or not url.hostname:
        return None
    try:
        port = url.port or 80
    except ValueError:
        return None
    path = urllib.parse.urlunsplit(("", "", url.path or "/", url.query, ""))
    return url.hostname, port, path


def pipe(a: socket.socket, b: socket.socket) -> None:
    while True:
        ready, _, _ = select.select([a, b], [], [], IDLE_TIMEOUT)
        if not ready:
            return
        for sock in ready:
            data = sock.recv(65536)
            if not data:
                return
            (b if sock is a else a).sendall(data)


class ProxyHandler(socketserver.StreamRequestHandler):
    server: "ProxyServer"
    # Unbuffered, so nothing past the headers is read ahead of the raw socket
    # that `pipe` takes over (a request body, or bytes sent after CONNECT).
    rbufsize = 0

    def reply(self, status: str) -> None:
        self.wfile.write(f"HTTP/1.1 {status}\r\nConnection: close\r\n\r\n".encode())

    def read_headers(self) -> list[bytes] | None:
        headers = []
        while len(headers) <= MAX_HEADERS:
            line = self.rfile.readline(MAX_LINE)
            if line in (b"\r\n", b"\n", b""):
                return headers
            headers.append(line)
        return None

    def handle(self) -> None:
        request = self.rfile.readline(MAX_LINE).decode("latin-1").split()
        headers = self.read_headers()
        if len(request) != 3 or headers is None:
            return self.reply("400 Bad request")
        method, target, version = request
        parsed = parse_target(method, target)
        if parsed is None:
            return self.reply("400 Only CONNECT or absolute http:// requests")
        host, port, path = parsed
        decision = self.server.policy.decide(host, port)
        if decision.address is None:
            self.server.denied.record(decision.kind, host)
            return self.reply(f"403 Blocked by agent-pod: {decision.reason}")
        try:
            upstream = socket.create_connection(decision.address, timeout=15)
        except OSError as error:
            return self.reply(f"502 Upstream unreachable ({type(error).__name__})")
        with upstream:
            upstream.settimeout(None)
            if method == "CONNECT":
                self.reply("200 Connection established")
            else:
                kept = [h for h in headers if not h.lower().startswith(b"proxy-")]
                head = f"{method} {path} {version}\r\n".encode()
                upstream.sendall(head + b"".join(kept) + b"\r\n")
            pipe(self.connection, upstream)


class ProxyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address: Address, policy: Policy, denied: DeniedLog) -> None:
        self.policy = policy
        self.denied = denied
        super().__init__(address, ProxyHandler)


def main() -> None:
    log_dir = Path(os.environ.get("LOG_DIR", "/log"))
    allow = tuple(p for p in os.environ.get("ALLOW", "").split(",") if p)
    server = ProxyServer(
        (os.environ["BIND"], int(os.environ.get("PORT", "3128"))),
        Policy(allow=allow),
        DeniedLog(log_dir / DENIED_LOG),
    )
    (log_dir / READY_FILE).write_text("")
    server.serve_forever()


if __name__ == "__main__":
    main()

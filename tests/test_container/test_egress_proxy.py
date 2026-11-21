"""Tests for the egress proxy, run in-process against local servers."""

import socket
import socketserver
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_pod.container.egress_proxy.proxy import (
    MAX_LOG_ENTRIES,
    DeniedLog,
    Policy,
    ProxyServer,
    host_matches,
    parse_target,
)


class TestMatching:
    @pytest.mark.parametrize(
        ("host", "patterns", "expected"),
        [
            ("pypi.org", ["pypi.org"], True),
            ("files.pythonhosted.org", ["*.pythonhosted.org"], True),
            ("a.b.pythonhosted.org", ["*.pythonhosted.org"], True),
            ("pythonhosted.org", ["*.pythonhosted.org"], False),
            ("evilpythonhosted.org", ["*.pythonhosted.org"], False),
            ("pypi.org.evil.com", ["pypi.org"], False),
            ("anything.com", [], False),
        ],
    )
    def test_host_matches(self, host, patterns, expected):
        assert host_matches(host, patterns) is expected

    @pytest.mark.parametrize(
        ("method", "target", "expected"),
        [
            ("CONNECT", "pypi.org:443", ("pypi.org", 443, "")),
            ("CONNECT", "[::1]:443", ("[::1]", 443, "")),
            ("GET", "http://example.com/a?b=1", ("example.com", 80, "/a?b=1")),
            ("GET", "http://example.com:8080", ("example.com", 8080, "/")),
            ("CONNECT", "pypi.org", None),
            ("CONNECT", "pypi.org:https", None),
            ("GET", "/relative", None),
            ("GET", "https://example.com/", None),
            ("GET", "http://example.com:99999/", None),
        ],
    )
    def test_parse_target(self, method, target, expected):
        assert parse_target(method, target) == expected


def _policy(allow, addresses=None, public=True):
    table = addresses if addresses is not None else {}
    return Policy(
        allow=tuple(allow),
        resolve=lambda host, port: table.get(host, []),
        public=lambda address: public if isinstance(public, bool) else public(address),
    )


class TestPolicy:
    def test_allowed_public_host_dials_the_checked_address(self):
        decision = _policy(["api.example.com"], {"api.example.com": ["203.0.113.5"]}).decide(
            "API.Example.com.", 443
        )
        assert decision.kind == "ALLOW" and decision.address == ("203.0.113.5", 443)

    def test_unlisted_host_is_blocked_with_the_fix(self):
        decision = _policy(["api.example.com"]).decide("pypi.org", 443)
        assert decision.kind == "BLOCK"
        assert decision.reason == "add pypi.org to network.allow in .agent-pod.yaml"

    def test_allowed_host_with_any_private_address_is_refused(self):
        policy = _policy(
            ["api.example.com"],
            {"api.example.com": ["203.0.113.5", "10.0.0.1"]},
            public=lambda a: not a.startswith("10."),
        )
        decision = policy.decide("api.example.com", 443)
        assert decision.kind == "PRIVATE" and decision.address is None

    def test_unresolvable_allowed_host(self):
        decision = _policy(["api.example.com"]).decide("api.example.com", 443)
        assert decision.kind == "UNRESOLVED"

    def test_ip_literals_are_never_allowlisted(self):
        decision = Policy(allow=("api.example.com",)).decide("[::1]", 443)
        assert decision.kind == "PRIVATE" and "not a public address" in decision.reason
        decision = Policy(allow=("api.example.com",)).decide("169.254.169.254", 80)
        assert decision.kind == "PRIVATE" and "not a public address" in decision.reason
        decision = Policy(allow=("api.example.com",)).decide("1.1.1.1", 443)
        assert decision.kind == "BLOCK" and "IP address" in decision.reason

    def test_real_policy_refuses_loopback_and_metadata(self):
        policy = Policy(allow=("localhost", "metadata.example"))
        assert policy.decide("localhost", 22).kind == "PRIVATE"
        assert not Policy(allow=()).public("169.254.169.254")

    def test_hostile_host_is_made_printable(self):
        decision = _policy([]).decide("evil.com\r\nX-Injected: 1", 443)
        assert "\r" not in decision.reason and "\n" not in decision.reason


class TestDeniedLog:
    def test_counts_and_rewrites_atomically(self, tmp_path):
        log = DeniedLog(tmp_path / "denied.log")
        log.record("BLOCK", "pypi.org")
        log.record("BLOCK", "PyPI.org.")
        log.record("PRIVATE", "localhost")
        assert (tmp_path / "denied.log").read_text() == "BLOCK 2 pypi.org\nPRIVATE 1 localhost\n"
        assert not (tmp_path / "denied.log.tmp").exists()

    def test_caps_distinct_entries(self, tmp_path):
        log = DeniedLog(tmp_path / "denied.log")
        for i in range(MAX_LOG_ENTRIES + 50):
            log.record("BLOCK", f"h{i}.example")
        assert len((tmp_path / "denied.log").read_text().splitlines()) == MAX_LOG_ENTRIES


class _Upstream(socketserver.ThreadingTCPServer):
    """Records what arrives and answers with a canned HTTP response."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        self.received: list[bytes] = []
        super().__init__(("127.0.0.1", 0), _UpstreamHandler)


class _UpstreamHandler(socketserver.BaseRequestHandler):
    server: _Upstream

    def handle(self) -> None:
        data = b""
        self.request.settimeout(2)
        try:
            while b"\r\n\r\n" not in data or (b"POST" in data and not data.endswith(b"body")):
                chunk = self.request.recv(4096)
                if not chunk:
                    break
                data += chunk
        except TimeoutError:
            pass
        self.server.received.append(data)
        self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")


def _serve(server: socketserver.TCPServer) -> None:
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()


@pytest.fixture
def upstream() -> Iterator[_Upstream]:
    server = _Upstream()
    _serve(server)
    yield server
    server.shutdown()


@pytest.fixture
def proxy(upstream, tmp_path) -> Iterator[tuple[ProxyServer, Path]]:
    """A proxy allowing `allowed.test`, which resolves to the local upstream."""
    policy = Policy(
        allow=("allowed.test",),
        resolve=lambda host, port: ["127.0.0.1"] if host == "allowed.test" else [],
        public=lambda address: True,
    )
    server = ProxyServer(("127.0.0.1", 0), policy, DeniedLog(tmp_path / "denied.log"))
    _serve(server)
    yield server, tmp_path / "denied.log"
    server.shutdown()


def _exchange(proxy_server: ProxyServer, payload: bytes, then: bytes = b"") -> bytes:
    with socket.create_connection(proxy_server.server_address[:2], timeout=5) as sock:
        sock.sendall(payload)
        reply = sock.recv(4096)
        if then and reply.startswith(b"HTTP/1.1 200"):
            sock.sendall(then)
            reply += sock.recv(4096)
        return reply


class TestProxyServer:
    def test_connect_tunnels_to_allowed_host(self, proxy, upstream):
        server, _ = proxy
        port = upstream.server_address[1]
        reply = _exchange(
            server,
            f"CONNECT allowed.test:{port} HTTP/1.1\r\nHost: x\r\n\r\n".encode(),
            then=b"GET / HTTP/1.1\r\nHost: allowed.test\r\n\r\n",
        )
        assert reply.startswith(b"HTTP/1.1 200 Connection established")
        assert reply.endswith(b"ok")
        assert upstream.received[0].startswith(b"GET / HTTP/1.1")

    def test_plain_http_is_rewritten_to_origin_form(self, proxy, upstream):
        server, _ = proxy
        port = upstream.server_address[1]
        body = b"body"
        request = (
            f"POST http://allowed.test:{port}/p?q=1 HTTP/1.1\r\nHost: allowed.test\r\n"
            f"Proxy-Authorization: secret\r\nContent-Length: {len(body)}\r\n\r\n"
        ).encode() + body
        reply = _exchange(server, request)
        assert reply.endswith(b"ok")
        sent = upstream.received[0]
        assert sent.startswith(b"POST /p?q=1 HTTP/1.1\r\n")
        assert b"Proxy-Authorization" not in sent
        assert sent.endswith(body)  # nothing read ahead of the tunnel is lost

    def test_blocked_host_gets_403_with_fix_and_is_logged(self, proxy):
        server, log = proxy
        reply = _exchange(server, b"CONNECT pypi.org:443 HTTP/1.1\r\n\r\n")
        assert reply.startswith(
            b"HTTP/1.1 403 Blocked by agent-pod: add pypi.org to network.allow in .agent-pod.yaml"
        )
        assert log.read_text() == "BLOCK 1 pypi.org\n"

    def test_malformed_requests_are_rejected(self, proxy):
        server, _ = proxy
        assert _exchange(server, b"nonsense\r\n\r\n").startswith(b"HTTP/1.1 400")
        https_get = b"GET https://x.test/ HTTP/1.1\r\n\r\n"
        assert _exchange(server, https_get).startswith(b"HTTP/1.1 400")

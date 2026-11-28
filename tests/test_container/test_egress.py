"""Tests for sandbox egress: config, podman wiring, orphan sweep, denial log."""

import os
import subprocess

import pytest
from pydantic import ValidationError

from agent_pod.config import get_effective_agent_config
from agent_pod.container import egress as eg
from agent_pod.container.egress import (
    Denial,
    Egress,
    agent_network_args,
    denied_summary,
    network_summary,
    orphaned_instances,
    parse_denied,
    proxy_command,
    proxy_env,
    proxy_ip_for,
    read_denied,
    start_egress,
)
from agent_pod.types import NetworkConfig, NetworkOverrides, ProfileConfig, UserConfig


def _egress(tmp_path) -> Egress:
    return Egress("pi-sandbox-instance-dev", "pi-net", "pi-egress", "10.89.0.200", tmp_path)


class TestConfig:
    def test_defaults_to_full_network(self):
        assert NetworkConfig() == NetworkConfig(mode="full", allow=[])

    def test_hosts_are_normalized(self):
        assert NetworkConfig(allow=["API.DeepSeek.com.", "*.Example.org"]).allow == [
            "api.deepseek.com",
            "*.example.org",
        ]

    @pytest.mark.parametrize(
        "bad", ["*", "1.2.3.4", "pypi.org:443", "https://pypi.org", "localhost", "*.org"]
    )
    def test_rejects_non_hostnames(self, bad):
        with pytest.raises(ValidationError):
            NetworkConfig(allow=[bad])

    def test_profile_mode_keeps_top_level_allow(self):
        cfg = UserConfig(
            network=NetworkOverrides(allow=["api.deepseek.com"]),
            profiles={"open": ProfileConfig(network=NetworkOverrides(mode="full"))},
        )
        agent = get_effective_agent_config("pi", cfg.effective("open"))
        assert agent.network == NetworkConfig(mode="full", allow=["api.deepseek.com"])

    def test_profile_allow_replaces_top_level_allow(self):
        cfg = UserConfig(
            network=NetworkOverrides(allow=["api.deepseek.com"]),
            profiles={"py": ProfileConfig(network=NetworkOverrides(allow=["pypi.org"]))},
        )
        assert get_effective_agent_config("pi", cfg.effective("py")).network.allow == ["pypi.org"]

    def test_required_hosts_come_first_and_dedupe(self):
        cfg = ProfileConfig(network=NetworkOverrides(allow=["api.anthropic.com", "pypi.org"]))
        agent = get_effective_agent_config("claude", cfg)
        assert agent.allowed_hosts == [
            "api.anthropic.com",
            "mcp-proxy.anthropic.com",
            "platform.claude.com",
            "downloads.claude.ai",
            "pypi.org",
        ]

    def test_pi_and_opencode_need_no_hosts_of_their_own(self):
        for name in ("pi", "opencode"):
            assert get_effective_agent_config(name, ProfileConfig()).required_hosts == []


class TestWiring:
    def test_proxy_ip_is_inside_the_subnet(self):
        assert proxy_ip_for("10.89.3.0/24") == "10.89.3.200"

    def test_agent_network_args_per_mode(self, tmp_path):
        egress = _egress(tmp_path)
        assert agent_network_args("allowlist", egress) == ["--network", "pi-net"]
        assert agent_network_args("none", None) == ["--network=none"]
        assert agent_network_args("full", None) == []

    def test_proxy_env_points_both_cases_at_the_proxy(self, tmp_path):
        env = proxy_env(_egress(tmp_path))
        assert env["HTTPS_PROXY"] == env["https_proxy"] == "http://10.89.0.200:3128"
        assert env["ALL_PROXY"] == env["http_proxy"] == "http://10.89.0.200:3128"
        assert "localhost" in env["NO_PROXY"]
        assert set(env) == set(eg.PROXY_ENV_NAMES)

    def test_proxy_is_dual_homed_bound_to_its_internal_address(self, tmp_path):
        cmd = proxy_command(_egress(tmp_path), ["api.deepseek.com", "*.example.org"])
        networks = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--network"]
        assert networks == ["pi-net:ip=10.89.0.200", "podman"]
        envs = {cmd[i + 1] for i, a in enumerate(cmd) if a == "-e"}
        assert "BIND=10.89.0.200" in envs
        assert "ALLOW=api.deepseek.com,*.example.org" in envs
        assert f"{tmp_path}:/log:rw,z" in cmd
        assert f"{eg.EGRESS_LABEL}=pi-sandbox-instance-dev" in cmd
        assert cmd[-1] == eg.EGRESS_IMAGE

    def test_network_summary(self):
        claude = get_effective_agent_config(
            "claude", ProfileConfig(network=NetworkOverrides(mode="allowlist", allow=["pypi.org"]))
        )
        lines = network_summary(claude)
        assert lines[0].startswith("Allowlist")
        assert lines[1:] == [
            "- api.anthropic.com (required by the agent)",
            "- mcp-proxy.anthropic.com (required by the agent)",
            "- platform.claude.com (required by the agent)",
            "- downloads.claude.ai (required by the agent)",
            "- pypi.org",
        ]
        pi = get_effective_agent_config(
            "pi", ProfileConfig(network=NetworkOverrides(mode="allowlist"))
        )
        assert network_summary(pi)[-1] == "- (none)"
        full = pi.model_copy(update={"network": NetworkConfig(mode="full")})
        assert "no restriction" in network_summary(full)[0]


class TestStartEgress:
    def _fake(self, monkeypatch, tmp_path, *, network_rc=0, proxy_rc=0, ready=True):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:3] == ["podman", "network", "create"]:
                return subprocess.CompletedProcess(cmd, network_rc, "", "boom")
            if cmd[:3] == ["podman", "network", "inspect"]:
                subnets = '[{"subnets": [{"subnet": "fd00::/64"}, {"subnet": "10.89.7.0/24"}]}]'
                return subprocess.CompletedProcess(cmd, 0, subnets, "")
            if cmd[:3] == ["podman", "run", "-d"]:
                if ready:
                    (tmp_path / "ready").write_text("")
                return subprocess.CompletedProcess(cmd, proxy_rc, "", "no image")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(eg.subprocess, "run", fake_run)
        monkeypatch.setattr(eg, "READY_TIMEOUT_SECONDS", 0.2)
        return calls

    def test_creates_an_internal_dns_less_network_and_waits_for_ready(self, tmp_path, monkeypatch):
        (tmp_path / "denied.log").write_text("BLOCK 1 stale.example\n")
        calls = self._fake(monkeypatch, tmp_path)

        egress = start_egress("inst", ["api.deepseek.com"], tmp_path)

        create = next(c for c in calls if c[:3] == ["podman", "network", "create"])
        assert "--internal" in create and "--disable-dns" in create
        assert egress.proxy_ip == "10.89.7.200"  # the IPv4 subnet
        assert not (tmp_path / "denied.log").exists()  # a stale log never leaks in
        # Leftovers of the same instance are removed before anything is created.
        assert calls.index(["podman", "network", "rm", "-f", "inst-net"]) < calls.index(create)

    @pytest.mark.parametrize(
        "kwargs", [{"network_rc": 1}, {"proxy_rc": 1}, {"ready": False}], ids=str
    )
    def test_failure_cleans_up_and_exits(self, tmp_path, monkeypatch, kwargs, capsys):
        calls = self._fake(monkeypatch, tmp_path, **kwargs)

        with pytest.raises(SystemExit):
            start_egress("inst", [], tmp_path)

        assert calls[-1] == ["podman", "network", "rm", "-f", "inst-net"]
        assert "network: {mode: full}" in capsys.readouterr().err


class TestOrphans:
    def test_only_old_proxies_of_dead_agents(self):
        entries = [
            {"Labels": {eg.EGRESS_LABEL: "dead"}, "StartedAt": 0},
            {"Labels": {eg.EGRESS_LABEL: "alive"}, "StartedAt": 0},
            {"Labels": {eg.EGRESS_LABEL: "starting"}, "StartedAt": 990},
            {"Labels": {}, "StartedAt": 0},
            {"Labels": {eg.EGRESS_LABEL: "weird"}, "StartedAt": "yesterday"},
        ]
        assert orphaned_instances(entries, lambda name: name == "alive", now=1000) == ["dead"]


class TestDeniedLog:
    def test_parse_is_strict(self):
        text = (
            "BLOCK 14 pypi.org\nPRIVATE 2 localhost\nUNRESOLVED 1 nope.invalid\n"
            "BLOCK x pypi.org\nALLOW 3 example.com\nBLOCK 1 \x1b[31mred\n" + "BLOCK 1 " + "a" * 300
        )
        assert parse_denied(text) == [
            Denial("BLOCK", 14, "pypi.org"),
            Denial("PRIVATE", 2, "localhost"),
            Denial("UNRESOLVED", 1, "nope.invalid"),
        ]

    def test_read_refuses_symlinks(self, tmp_path):
        secret = tmp_path / "secret"
        secret.write_text("BLOCK 1 leaked.example\n")
        logs = tmp_path / "logs"
        logs.mkdir()
        os.symlink(secret, logs / "denied.log")
        assert read_denied(logs) == []

    def test_read_caps_size(self, tmp_path, monkeypatch):
        monkeypatch.setattr(eg, "MAX_DENIED_LOG_BYTES", 20)
        (tmp_path / "denied.log").write_text("BLOCK 1 a.example\nBLOCK 1 b.example\n")
        assert read_denied(tmp_path) == [Denial("BLOCK", 1, "a.example")]

    def test_summary_gives_a_paste_ready_fix(self):
        lines = denied_summary(
            [
                Denial("BLOCK", 9, "files.pythonhosted.org"),
                Denial("BLOCK", 14, "pypi.org"),
                Denial("BLOCK", 1, "1.1.1.1"),
                Denial("PRIVATE", 2, "localhost"),
            ]
        )
        assert lines[0] == (
            "Blocked egress this session: pypi.org (14x), files.pythonhosted.org (9x), 1.1.1.1 (1x)"
        )
        assert lines[1] == (
            "To allow, add to .agent-pod.yaml:  "
            "network: {allow: [pypi.org, files.pythonhosted.org]}"
        )
        assert lines[2] == "Refused localhost (2x): not a public address"
        assert denied_summary([]) == []

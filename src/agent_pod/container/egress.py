"""Sandbox egress: the per-session internal network and its allowlisting proxy.

In `allowlist` mode the agent joins a network created `--internal
--disable-dns`: no route out, no gateway, no DNS service. Its only exit is an
egress proxy container attached to that network (at a static IP) and to
podman's default network, which connects only to allowed, public hosts. The
proxy's denial log is mounted read-only into the agent, and summarised on exit.
"""

import ipaddress
import json
import logging
import os
import re
import stat
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from agent_pod.container.builder import EGRESS_IMAGE
from agent_pod.container.egress_proxy.proxy import DENIED_LOG, READY_FILE
from agent_pod.types import AgentConfig, NetworkMode

logger = logging.getLogger(__name__)

EGRESS_LABEL = "agent-pod.egress"
PROXY_PORT = 3128
PROXY_HOST_INDEX = 200
DENIED_DIR_CONTAINER = "/run/agent-pod/egress"
DENIED_LOG_CONTAINER = f"{DENIED_DIR_CONTAINER}/{DENIED_LOG}"
READY_TIMEOUT_SECONDS = 15.0
ORPHAN_GRACE_SECONDS = 120
MAX_DENIED_LOG_BYTES = 64 * 1024

_DENIED_LINE_RE = re.compile(r"^(BLOCK|PRIVATE|UNRESOLVED) (\d{1,9}) ([a-z0-9.\-:*?\[\]]{1,253})$")


@dataclass(frozen=True)
class Egress:
    instance: str
    network: str
    proxy: str
    proxy_ip: str
    log_dir: Path

    @property
    def proxy_url(self) -> str:
        return f"http://{self.proxy_ip}:{PROXY_PORT}"


@dataclass(frozen=True)
class Denial:
    kind: str
    count: int
    host: str


def network_name(instance: str) -> str:
    return f"{instance}-net"


def proxy_name(instance: str) -> str:
    return f"{instance}-egress"


def proxy_ip_for(subnet: str) -> str:
    """The proxy's static address: a fixed host inside the network's subnet."""
    return str(ipaddress.ip_network(subnet)[PROXY_HOST_INDEX])


_PROXY_VARS = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")
# Both cases, since tools read either.
PROXY_ENV_NAMES = tuple(n for var in (*_PROXY_VARS, "NO_PROXY") for n in (var, var.lower()))


def proxy_env(egress: Egress) -> dict[str, str]:
    """Proxy variables pointing the agent's tools at the egress proxy."""
    env: dict[str, str] = {
        name: egress.proxy_url for var in _PROXY_VARS for name in (var, var.lower())
    }
    env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
    return env


def agent_network_args(mode: NetworkMode, egress: Egress | None) -> list[str]:
    if mode == "none":
        return ["--network=none"]
    if mode == "allowlist" and egress is not None:
        return ["--network", egress.network]
    return []


def proxy_command(egress: Egress, allowed: list[str]) -> list[str]:
    return [
        "podman",
        "run",
        "-d",
        "--rm",
        "--pull=never",
        "--name",
        egress.proxy,
        "--label",
        f"{EGRESS_LABEL}={egress.instance}",
        "--network",
        f"{egress.network}:ip={egress.proxy_ip}",
        "--network",
        "podman",
        "-v",
        f"{egress.log_dir}:/log:rw,z",
        "-e",
        f"ALLOW={','.join(allowed)}",
        "-e",
        f"BIND={egress.proxy_ip}",
        "-e",
        f"PORT={PROXY_PORT}",
        EGRESS_IMAGE,
    ]


def network_summary(config: AgentConfig) -> list[str]:
    """Human lines describing the egress posture, for `ap plan` and AGENTS.md."""
    mode = config.network.mode
    if mode == "full":
        return ["Full outbound network — no restriction."]
    if mode == "none":
        return ["No network access."]
    lines = [
        "Allowlist: no direct route out; HTTP(S) goes through an egress proxy that "
        "only connects to these hosts (public addresses only):"
    ]
    lines += [f"- {host} (required by the agent)" for host in config.required_hosts]
    lines += [f"- {host}" for host in config.network.allow if host not in config.required_hosts]
    if not config.allowed_hosts:
        lines.append("- (none)")
    return lines


# --- lifecycle ------------------------------------------------------------------


def _podman(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["podman", *args], capture_output=True, text=True)


def _remove(instance: str) -> None:
    _podman("rm", "-f", "-t", "0", "--ignore", proxy_name(instance))
    _podman("network", "rm", "-f", network_name(instance))


def _internal_subnet(network: str) -> str | None:
    out = _podman("network", "inspect", network, "--format", "json")
    if out.returncode != 0:
        return None
    try:
        subnets = json.loads(out.stdout)[0].get("subnets") or []
    except (ValueError, IndexError, AttributeError):
        return None
    ipv4 = [s["subnet"] for s in subnets if ipaddress.ip_network(s["subnet"]).version == 4]
    return ipv4[0] if ipv4 else None


def prepare_log_dir(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    for name in (DENIED_LOG, READY_FILE):
        (log_dir / name).unlink(missing_ok=True)


def start_egress(instance: str, allowed: list[str], log_dir: Path) -> Egress:
    """Create the session's internal network and start its proxy.

    Raises:
        SystemExit: If podman can't create the network or start the proxy.
    """
    _remove(instance)
    prepare_log_dir(log_dir)
    network = network_name(instance)
    created = _podman(
        "network",
        "create",
        "--internal",
        "--disable-dns",
        "--label",
        f"{EGRESS_LABEL}={instance}",
        network,
    )
    subnet = _internal_subnet(network) if created.returncode == 0 else None
    if subnet is None:
        _fail(instance, f"could not create the sandbox network: {created.stderr.strip()}")
    assert subnet is not None
    egress = Egress(instance, network, proxy_name(instance), proxy_ip_for(subnet), log_dir)
    started = subprocess.run(proxy_command(egress, allowed), capture_output=True, text=True)
    if started.returncode != 0:
        _fail(instance, f"could not start the egress proxy: {started.stderr.strip()}")
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while not (log_dir / READY_FILE).exists():
        if time.monotonic() > deadline:
            logs = _podman("logs", egress.proxy).stderr.strip()
            _fail(instance, f"the egress proxy did not start: {logs}")
        time.sleep(0.1)
    return egress


def _fail(instance: str, message: str) -> None:
    _remove(instance)
    logger.error("%s (or set `network: {mode: full}` to run without egress filtering)", message)
    raise SystemExit(1)


def stop_egress(egress: Egress) -> None:
    _remove(egress.instance)


def orphaned_instances(
    entries: list[Mapping[str, object]], running: Callable[[str], bool], now: float
) -> list[str]:
    """Instances whose proxy outlived its agent (and isn't a launch in progress)."""
    orphans = []
    for entry in entries:
        labels = entry.get("Labels")
        instance = labels.get(EGRESS_LABEL) if isinstance(labels, dict) else None
        started = entry.get("StartedAt")
        if not isinstance(instance, str) or not isinstance(started, int | float):
            continue
        if now - started > ORPHAN_GRACE_SECONDS and not running(instance):
            orphans.append(instance)
    return orphans


def sweep_orphan_egress(running: Callable[[str], bool]) -> None:
    """Remove proxies and networks left by sessions whose `ap` was killed."""
    try:
        out = _podman("ps", "-a", "--filter", f"label={EGRESS_LABEL}", "--format", "json")
    except FileNotFoundError:
        return
    try:
        entries = json.loads(out.stdout or "[]") if out.returncode == 0 else []
    except ValueError:
        return
    for instance in orphaned_instances(entries, running, time.time()):
        _remove(instance)


# --- denial log -----------------------------------------------------------------


def parse_denied(text: str) -> list[Denial]:
    """Proxy log lines (`KIND COUNT HOST`) that match the strict format; rest ignored."""
    denials = []
    for line in text.splitlines():
        match = _DENIED_LINE_RE.match(line)
        if match:
            denials.append(Denial(match.group(1), int(match.group(2)), match.group(3)))
    return denials


def read_denied(log_dir: Path) -> list[Denial]:
    """Read the proxy's log as untrusted data: no symlinks, regular file, size cap."""
    try:
        fd = os.open(log_dir / DENIED_LOG, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return []
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return []
        return parse_denied(handle.read(MAX_DENIED_LOG_BYTES).decode("ascii", errors="replace"))


def denied_summary(denials: list[Denial]) -> list[str]:
    """Exit-time lines telling the user what was blocked and how to allow it."""
    blocked = sorted((d for d in denials if d.kind == "BLOCK"), key=lambda d: -d.count)
    other = [d for d in denials if d.kind != "BLOCK"]
    lines = []
    if blocked:
        listed = ", ".join(f"{d.host} ({d.count}x)" for d in blocked)
        hosts = ", ".join(d.host for d in blocked if not _is_ip(d.host))
        lines.append(f"Blocked egress this session: {listed}")
        if hosts:
            lines.append(f"To allow, add to .agent-pod.yaml:  network: {{allow: [{hosts}]}}")
    for denial in other:
        reason = "not a public address" if denial.kind == "PRIVATE" else "could not be resolved"
        lines.append(f"Refused {denial.host} ({denial.count}x): {reason}")
    return lines


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True

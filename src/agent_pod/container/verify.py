"""Verify step: run the project's declared checks on a session branch, without the agent.

The branch's commit is exported with `git archive` (no `.git`, so no hooks,
config or alternates reach the container) into a fresh dir, mounted into a
container started from the profile's image with nothing else of the session:
no agent state, no host `.git`, no passthrough envs. Each command runs as its
own `podman exec`, so the exit code the gate uses is the one podman reports to
the host, not anything the checked code writes. All commands run, even after a
failure.
"""

import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import BinaryIO

from agent_pod.container.cleanup import cleanup_stale_container
from agent_pod.container.egress import (
    Egress,
    agent_network_args,
    proxy_env,
    read_denied,
    start_egress,
    stop_egress,
)
from agent_pod.container.run_result import (
    TIMEOUT_EXIT_CODE,
    CommandResult,
    DeniedEntry,
    VerifyResult,
    VerifyStatus,
    now,
    stamp,
)
from agent_pod.types import AgentConfig, parse_duration

VERIFY_DIR = ".verify"
VERIFY_LOG = "verify.log"
VERIFY_FILE = "verify.json"
_COMMAND_NOT_FOUND = 127
NO_COMMANDS = (
    "no `verify.commands` configured; set them in .agent-pod.yaml, "
    "e.g. `verify: {commands: [make check, make test]}`"
)


class VerifyError(Exception):
    """The branch can't be verified (not found, export failed)."""


def verify_instance(instance: str) -> str:
    return f"{instance}-verify"


def session_branches(branches: list[str], session: str) -> list[str]:
    """`agent/<profile>/<session>/main` branches among `branches`."""
    return [
        b
        for b in branches
        if (parts := b.split("/")) and len(parts) == 4 and parts[0] == "agent"
        if parts[2] == session and parts[3] == "main"
    ]


def branch_profile_session(branch: str) -> tuple[str, str] | None:
    """(profile, session) of an `agent/<profile>/<session>/...` branch."""
    parts = branch.split("/")
    if len(parts) < 4 or parts[0] != "agent":
        return None
    return parts[1], parts[2]


def overall_status(results: list[CommandResult], timed_out: bool) -> VerifyStatus:
    if timed_out:
        return "timeout"
    return "passed" if all(r.exit_code == 0 for r in results) else "failed"


def verify_dir_for(state_dir: Path) -> Path:
    return state_dir / VERIFY_DIR / stamp(now())


def verify_exit_code(result: VerifyResult) -> int:
    """0 passed or skipped (no branch commits to check), 124 timeout, 1 otherwise."""
    if result.status in ("passed", "skipped"):
        return 0
    return TIMEOUT_EXIT_CODE if result.status == "timeout" else 1


def container_command(
    *,
    name: str,
    image_tag: str,
    src: Path,
    workdir: str,
    network_args: list[str],
    resource_args: list[str],
    env: dict[str, str],
) -> list[str]:
    """podman args for the idle verify container the commands are exec'd in."""
    cmd = ["podman", "run", "-d", "--rm", "--init", "--pull=never", "--name", name]
    cmd += ["--entrypoint", "sleep", "-w", workdir]
    cmd += ["-v", f"{src}:{workdir}:rw,z", "--tmpfs", "/tmp:rw,exec"]
    cmd += network_args + resource_args
    for key, value in env.items():
        cmd += ["-e", f"{key}={value}"]
    return [*cmd, image_tag, "infinity"]


def exec_command(name: str, workdir: str, command: str) -> list[str]:
    return ["podman", "exec", "-w", workdir, name, "bash", "-c", command]


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)


def list_branches(cwd: Path) -> list[str]:
    out = _git(cwd, "for-each-ref", "--format=%(refname:short)", "refs/heads/")
    return out.stdout.splitlines() if out.returncode == 0 else []


def branch_sha(cwd: Path, branch: str) -> str:
    out = _git(cwd, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}")
    if out.returncode != 0:
        raise VerifyError(f"branch '{branch}' not found in {cwd}")
    return out.stdout.strip()


def export_tree(cwd: Path, sha: str, dest: Path) -> None:
    """Extract the commit's tree into `dest` (tar `data` filter: no links out, no devices)."""
    dest.mkdir(parents=True)
    proc = subprocess.Popen(
        ["git", "-C", str(cwd), "archive", "--format=tar", sha],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
            archive.extractall(dest, filter="data")
    except tarfile.TarError as error:
        proc.kill()
        raise VerifyError(f"could not export {sha}: {error}") from error
    finally:
        proc.stdout.close()
    if proc.wait() != 0:
        stderr = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
        raise VerifyError(f"git archive {sha} failed: {stderr.strip()}")


def _podman(*args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["podman", *args], capture_output=True, text=True, timeout=timeout)


def _exec(
    name: str, workdir: str, command: str, log: BinaryIO, remaining: float | None
) -> int | None:
    """Exit code of one command; None when it hit the verify deadline (container stopped)."""
    proc = subprocess.Popen(
        exec_command(name, workdir, command),
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        return proc.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        _podman("stop", "-t", "10", "--ignore", name)
        proc.kill()
        proc.wait()
        return None


def _run_commands(
    name: str, workdir: str, commands: list[str], log_path: Path, timeout_s: int
) -> tuple[list[CommandResult], bool]:
    """Run every command in order; (results, timed out). After a timeout the rest don't run."""
    deadline = time.monotonic() + timeout_s if timeout_s else None
    results: list[CommandResult] = []
    timed_out = False
    with open(log_path, "ab") as log:
        for command in commands:
            remaining = None if deadline is None else deadline - time.monotonic()
            timed_out = timed_out or (remaining is not None and remaining <= 0)
            if timed_out:
                results.append(CommandResult(command=command, exit_code=None, duration_s=0))
                continue
            log.write(f"==> {command}\n".encode())
            log.flush()
            start = os.fstat(log.fileno()).st_size
            started = time.monotonic()
            code = _exec(name, workdir, command, log, remaining)
            timed_out = code is None
            code = TIMEOUT_EXIT_CODE if code is None else code
            duration = round(time.monotonic() - started, 1)
            results.append(
                CommandResult(
                    command=command,
                    exit_code=code,
                    duration_s=duration,
                    log_start=start,
                    log_end=os.fstat(log.fileno()).st_size,
                )
            )
            _report(command, code, duration)
            log.write(f"==> exit {code} ({duration:.0f}s)\n\n".encode())
            log.flush()
    return results, timed_out


def _report(command: str, code: int, duration: float) -> None:
    outcome = "ok" if code == 0 else f"exit {code}"
    print(f"verify: {command} … {outcome} ({duration:.0f}s)", file=sys.stderr)
    if code == _COMMAND_NOT_FOUND:
        print(
            "verify: exit 127 is 'command not found' — add the missing tool to "
            "`extra_packages` in .agent-pod.yaml",
            file=sys.stderr,
        )


Outcome = tuple[VerifyStatus, str | None, list[CommandResult], str | None]


def _check(
    config: AgentConfig,
    cwd: Path,
    branch: str,
    src: Path,
    log_path: Path,
    egress_dir: Path,
    instance: str,
    resource_args: list[str],
    sha: str | None,
) -> Outcome:
    """(status, sha, command results, message); containers and proxy removed on return."""
    if not config.verify.commands:
        return "skipped", None, [], NO_COMMANDS
    try:
        sha = sha or branch_sha(cwd, branch)
    except VerifyError as error:
        return "skipped", None, [], f"{error} (no commits to verify?)"
    try:
        shutil.rmtree(src, ignore_errors=True)
        export_tree(cwd, sha, src)
    except VerifyError as error:
        return "error", sha, [], str(error)

    name = verify_instance(instance)
    workdir = f"/sandbox/{cwd.resolve().name}"
    egress: Egress | None = None
    try:
        cleanup_stale_container(name)
        if config.network.mode == "allowlist":
            egress = start_egress(name, config.allowed_hosts, egress_dir)
        started = _podman(
            *container_command(
                name=name,
                image_tag=config.image_tag,
                src=src,
                workdir=workdir,
                network_args=agent_network_args(config.network.mode, egress),
                resource_args=resource_args,
                env=proxy_env(egress) if egress is not None else {},
            )[1:]
        )
        if started.returncode != 0:
            message = f"could not start the verify container: {started.stderr.strip()}"
            return "error", sha, [], message
        timeout_s = parse_duration(config.verify.timeout)
        commands, timed_out = _run_commands(
            name, workdir, config.verify.commands, log_path, timeout_s
        )
        return overall_status(commands, timed_out), sha, commands, None
    finally:
        _podman("rm", "-f", "-t", "0", name)
        if egress is not None:
            stop_egress(egress)
        shutil.rmtree(src, ignore_errors=True)


def run_verify(
    *,
    config: AgentConfig,
    cwd: Path,
    branch: str,
    out_dir: Path,
    instance: str,
    resource_args: list[str],
    sha: str | None = None,
) -> VerifyResult:
    """Verify `branch` (or the commit `sha`) of the host repo at `cwd`; logs and verify.json
    go to `out_dir`."""
    started = now()
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / VERIFY_LOG
    log_path.touch()
    egress_dir = out_dir / "egress"
    status, sha, commands, message = _check(
        config, cwd, branch, out_dir / "src", log_path, egress_dir, instance, resource_args, sha
    )
    ended = now()
    verify = VerifyResult(
        status=status,
        branch=branch,
        sha=sha,
        started=started,
        ended=ended,
        duration_s=round((ended - started).total_seconds(), 1),
        timeout_s=parse_duration(config.verify.timeout),
        log_file=str(log_path),
        commands=commands,
        message=message,
        egress_denied=[
            DeniedEntry(kind=d.kind, host=d.host, count=d.count) for d in read_denied(egress_dir)
        ],
    )
    (out_dir / VERIFY_FILE).write_text(verify.model_dump_json(indent=2) + "\n")
    print(f"Verify {status}: {branch}\nResult: {out_dir / VERIFY_FILE}", file=sys.stderr)
    if message:
        print(f"verify: {message}", file=sys.stderr)
    return verify

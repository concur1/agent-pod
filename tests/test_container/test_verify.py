"""Tests for the verify step (container/verify.py)."""

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_pod.config import get_effective_agent_config
from agent_pod.container.run_result import CommandResult, VerifyResult
from agent_pod.container.verify import (
    VERIFY_FILE,
    VERIFY_LOG,
    branch_profile_session,
    container_command,
    exec_command,
    export_tree,
    overall_status,
    run_verify,
    session_branches,
    verify_exit_code,
)
from agent_pod.types import NetworkOverrides, ProfileConfig, UserConfig, VerifyOverrides


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    (path / "Makefile").write_text("test:\n\ttrue\n")
    (path / "pkg").mkdir()
    (path / "pkg" / "mod.py").write_text("x = 1\n")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "init")
    _git(path, "branch", "agent/fixes/dev/main")
    return path


@pytest.fixture
def fake_podman(tmp_path, monkeypatch):
    """A `podman` on PATH that logs its args and runs `exec`'s command locally."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "podman.log"
    script = bin_dir / "podman"
    script.write_text(
        f'#!{shutil.which("bash")}\necho "$*" >> "$PODMAN_LOG"\n'
        'if [ "$1" = exec ]; then shift $(($# - 1)); exec bash -c "$1"; fi\nexit 0\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("PODMAN_LOG", str(log))
    return log


def _config(commands: list[str], timeout: str | None = None):
    return get_effective_agent_config(
        "pi",
        ProfileConfig(
            network=NetworkOverrides(mode="none"),
            verify=VerifyOverrides(commands=commands, timeout=timeout),
        ),
    )


def _verify(repo: Path, out: Path, config, branch="agent/fixes/dev/main") -> VerifyResult:
    return run_verify(
        config=config, cwd=repo, branch=branch, out_dir=out, instance="pi-dev", resource_args=[]
    )


def _result(status) -> VerifyResult:
    moment = datetime.now(UTC)
    return VerifyResult(
        status=status,
        branch="b",
        sha=None,
        started=moment,
        ended=moment,
        duration_s=0,
        timeout_s=0,
        log_file="l",
        commands=[],
    )


class TestPure:
    def test_session_branches_match_only_the_session_main(self):
        branches = [
            "main",
            "agent/fixes/dev/main",
            "agent/fixes/dev/other",
            "agent/daily/dev/main",
            "agent/fixes/devx/main",
        ]
        assert session_branches(branches, "dev") == ["agent/fixes/dev/main", "agent/daily/dev/main"]

    def test_branch_profile_session(self):
        assert branch_profile_session("agent/fixes/dev/main") == ("fixes", "dev")
        assert branch_profile_session("feature/x") is None

    @pytest.mark.parametrize(
        ("codes", "timed_out", "status"),
        [([0, 0], False, "passed"), ([0, 2], False, "failed"), ([0, 124], True, "timeout")],
    )
    def test_overall_status(self, codes, timed_out, status):
        results = [CommandResult(command="c", exit_code=c, duration_s=0) for c in codes]
        assert overall_status(results, timed_out) == status

    @pytest.mark.parametrize(
        ("status", "code"),
        [("passed", 0), ("skipped", 0), ("failed", 1), ("error", 1), ("timeout", 124)],
    )
    def test_exit_code(self, status, code):
        assert verify_exit_code(_result(status)) == code

    def test_container_gets_only_the_source_and_proxy(self, tmp_path):
        cmd = container_command(
            name="pi-dev-verify",
            image_tag="localhost/pi:latest",
            src=tmp_path / "src",
            workdir="/sandbox/repo",
            network_args=["--network", "net"],
            resource_args=["--memory", "4g"],
            env={"HTTPS_PROXY": "http://p:3128"},
        )
        volumes = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-v"]
        assert volumes == [f"{tmp_path / 'src'}:/sandbox/repo:rw,z"]
        assert cmd[-2:] == ["localhost/pi:latest", "infinity"]
        assert {"--network", "net", "--memory", "4g", "HTTPS_PROXY=http://p:3128"} <= set(cmd)
        assert "--init" in cmd and "--rm" in cmd

    def test_exec_command(self):
        assert exec_command("n", "/sandbox/r", "make test") == [
            "podman",
            "exec",
            "-w",
            "/sandbox/r",
            "n",
            "bash",
            "-c",
            "make test",
        ]


class TestConfig:
    def test_defaults(self):
        config = get_effective_agent_config("pi", ProfileConfig())
        assert (config.verify.commands, config.verify.timeout) == ([], "30m")

    def test_profile_overrides_commands_and_keeps_timeout(self):
        user = UserConfig.model_validate(
            {
                "verify": {"commands": ["make check"], "timeout": "10m"},
                "profiles": {"fixes": {"verify": {"commands": ["make test"]}}},
            }
        )
        config = get_effective_agent_config("pi", user.effective("fixes"))
        assert (config.verify.commands, config.verify.timeout) == (["make test"], "10m")

    def test_rejects_bad_timeout(self):
        with pytest.raises(ValueError):
            VerifyOverrides(timeout="soon")


class TestExportTree:
    def test_exports_the_commit_without_git(self, repo, tmp_path):
        dest = tmp_path / "src"
        (repo / "pkg" / "mod.py").write_text("uncommitted\n")
        export_tree(repo, _git(repo, "rev-parse", "agent/fixes/dev/main"), dest)
        assert (dest / "pkg" / "mod.py").read_text() == "x = 1\n"
        assert not (dest / ".git").exists()


class TestRunVerify:
    def test_runs_every_command_even_after_a_failure(self, repo, tmp_path, fake_podman):
        out = tmp_path / "out"
        result = _verify(repo, out, _config(["echo one", "exit 3", "echo three"]))
        assert result.status == "failed"
        assert [c.exit_code for c in result.commands] == [0, 3, 0]
        log = (out / VERIFY_LOG).read_text()
        assert "==> echo one\none\n" in log and "three" in log
        assert json.loads((out / VERIFY_FILE).read_text())["status"] == "failed"
        assert not (out / "src").exists()
        assert "rm -f -t 0 pi-dev-verify" in fake_podman.read_text()

    def test_passes_when_all_exit_zero(self, repo, tmp_path, fake_podman):
        result = _verify(repo, tmp_path / "out", _config(["true", "true"]))
        assert result.status == "passed"
        assert result.sha == _git(repo, "rev-parse", "agent/fixes/dev/main")

    def test_network_none_reaches_the_container(self, repo, tmp_path, fake_podman):
        _verify(repo, tmp_path / "out", _config(["true"]))
        run_line = next(line for line in fake_podman.read_text().splitlines() if line[:3] == "run")
        assert "--network=none" in run_line and "/host.git" not in run_line

    def test_timeout_skips_the_rest(self, repo, tmp_path, fake_podman):
        result = _verify(repo, tmp_path / "out", _config(["sleep 5", "true"], timeout="1"))
        assert result.status == "timeout"
        assert [c.exit_code for c in result.commands] == [124, None]

    def test_missing_branch_is_skipped(self, repo, tmp_path, fake_podman):
        result = _verify(repo, tmp_path / "out", _config(["true"]), branch="agent/x/y/main")
        assert result.status == "skipped" and result.commands == []

    def test_no_commands_is_skipped(self, repo, tmp_path, fake_podman):
        result = _verify(repo, tmp_path / "out", _config([]))
        assert result.status == "skipped" and "verify.commands" in (result.message or "")

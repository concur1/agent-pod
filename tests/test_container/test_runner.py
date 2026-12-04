"""Tests for container runner module."""

import json
import os
import signal
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent_pod.config import get_agent_config, get_effective_agent_config
from agent_pod.container.cleanup import cleanup_stale_container, container_running
from agent_pod.container.egress import Egress
from agent_pod.container.review import ReviewDirs
from agent_pod.container.run_result import (
    CommandResult,
    Finding,
    Findings,
    MergeResult,
    ReviewResult,
    RiskResult,
    RoundResult,
    Usage,
    VerifyResult,
    now,
)
from agent_pod.container.runner import (
    Assessor,
    Launch,
    Mount,
    RiskSetup,
    TaskRun,
    _launch,
    _podman_command,
    _run_podman,
    _run_task,
    build_mounts,
    ensure_host_paths,
    prune_matching_branch,
    resolve_run,
    run_agent,
    tidy_noop_branches,
)
from agent_pod.container.verify import VERIFY_LOG
from agent_pod.types import (
    FileMount,
    HeadlessConfig,
    NetworkOverrides,
    PassthroughEnv,
    ProfileConfig,
    ResourcesConfig,
    RiskConfig,
    VerifyOverrides,
)


@pytest.fixture(autouse=True)
def _stub_egress(monkeypatch, tmp_path):
    """Never build or start a real proxy in allowlist-mode runs."""
    started = []

    def fake_start(instance, allowed, log_dir):
        log_dir.mkdir(parents=True, exist_ok=True)
        egress = Egress(instance, f"{instance}-net", f"{instance}-egress", "10.89.0.200", log_dir)
        started.append((egress, allowed))
        return egress

    monkeypatch.setattr("agent_pod.container.runner.ensure_egress_image", lambda: None)
    monkeypatch.setattr("agent_pod.container.runner.start_egress", fake_start)
    monkeypatch.setattr("agent_pod.container.runner.stop_egress", lambda egress: None)
    monkeypatch.setattr("agent_pod.container.runner.sweep_orphan_egress", lambda running: None)
    return started


def _config_with(agent: str, **updates):
    """Return the bundled agent config with the given fields overridden."""
    return get_effective_agent_config(agent).model_copy(update=updates)


def _with_skills_source(config, host_skills):
    """Point the `skills` file entry's host source at `host_skills`."""
    files = [
        f.model_copy(update={"source": str(host_skills)}) if f.name == "skills" else f
        for f in config.files
    ]
    return config.model_copy(update={"files": files})


def _skills_target(config) -> str:
    return next(config.file_container_path(f) for f in config.files if f.name == "skills")


def _minimal_config(container_name="test", container_home="/test", **updates):
    """A valid flake-based AgentConfig for runner tests that don't exercise builds."""
    return get_effective_agent_config("pi").model_copy(
        update={
            "image_tag": "test:latest",
            "container_name": container_name,
            "container_home": container_home,
            **updates,
        }
    )


def _capture_run(monkeypatch, error=None):
    """Patch run_agent's launch to capture the podman command instead of running it.

    `error`, if given, is raised by the fake launcher (e.g. FileNotFoundError).
    """
    captured = {}

    def fake_run(command, instance_name=None):
        captured["args"] = command
        captured["instance"] = instance_name
        if error is not None:
            raise error
        raise SystemExit(0)

    monkeypatch.setattr("agent_pod.container.runner._run_podman", fake_run)
    return captured


def _patch_prereqs(monkeypatch, tmp_path, *, patch_subprocess=True):
    """Point the runner's state dir at tmp_path and stub cleanup + image build.

    `patch_subprocess=False` keeps `runner.subprocess.run` real, for the
    ephemeral-git tests that shell out to git to read HEAD and prune worktrees.
    """
    monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
    monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda name: None)
    monkeypatch.setattr(
        "agent_pod.container.runner.build_image", lambda name, cfg, settings_file=None: None
    )
    if patch_subprocess:
        monkeypatch.setattr(
            "agent_pod.container.runner.subprocess.run",
            lambda *a, **k: MagicMock(returncode=1, stderr=""),
        )


class TestInstructionsPerSession:
    """Each launch's instructions are its own session's file, never a shared one."""

    def test_a_review_launch_leaves_a_running_sessions_instructions_alone(
        self, tmp_path, monkeypatch
    ):
        _patch_prereqs(monkeypatch, tmp_path)
        cfg = ProfileConfig(ephemeral=False)

        def instructions(session, **kw):
            resolved = resolve_run(
                agent_name="claude",
                session=session,
                profile="default",
                cwd=tmp_path,
                user_cfg=cfg,
                prepare_state=True,
                **kw,
            )
            (mount,) = [m for m in resolved.mounts if m.kind == "instructions"]
            return mount.host_path

        implementer = instructions("dev")
        before = implementer.read_text()
        reviewer = instructions("dev-review", review_dirs=ReviewDirs(tmp_path / "review-1"))

        assert implementer == tmp_path / "state" / "claude" / "dev" / ".instructions.md"
        assert reviewer == tmp_path / "state" / "claude" / "dev-review" / ".instructions.md"
        assert implementer.read_text() == before
        assert "## Review" in reviewer.read_text() and "## Review" not in before


class TestPiGlobalAgentsMd:
    def test_pi_instruction_path_is_global_agents_md(self):
        config = get_agent_config("pi")
        instr = next(f for f in config.files if f.source == "builtin:instructions")
        assert config.file_container_path(instr) == "/root/.pi/agent/AGENTS.md"

    def test_run_agent_pi_mounts_agents_md_and_passes_at_args(self, tmp_path, monkeypatch):
        repo = tmp_path / "repo"
        repo.mkdir()
        for cmd in (
            ["git", "-C", str(repo), "init", "-b", "main"],
            ["git", "-C", str(repo), "config", "user.name", "test"],
            ["git", "-C", str(repo), "config", "user.email", "t@t"],
        ):
            subprocess.run(cmd, check=True, capture_output=True)
        (repo / "f").write_text("x\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
        )
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda name: None)
        monkeypatch.setattr(
            "agent_pod.container.runner.build_image", lambda name, cfg, settings_file=None: None
        )

        captured = _capture_run(monkeypatch)
        monkeypatch.chdir(repo)

        ctx = tmp_path / "ctx.md"
        ctx.write_text("# ctx")

        with pytest.raises(SystemExit):
            run_agent(
                "pi",
                ["hello"],
                ephemeral=True,
                context_files=[
                    FileMount(source=str(ctx), name="ctx.md", permissions="ro", context=True)
                ],
            )

        args = captured["args"]
        # Global AGENTS.md is mounted into the container
        assert any(a.endswith("/root/.pi/agent/AGENTS.md:ro,z") for a in args)
        # In ephemeral git runs the git-workflow skill is mounted as a discoverable
        # skill, not a context prompt
        assert any(
            a.endswith("/root/.pi/agent/skills/ephemeral-git-workflow/SKILL.md:ro,z") for a in args
        )
        assert not any("/etc/agent-instructions" in a for a in args)
        # Context files are still passed as @ file arguments to pi
        assert "@/root/.config/agent/contexts/ctx.md" in args
        # User args still forwarded after the @ args
        assert args[-1] == "hello"

        # Generated AGENTS.md points at the skill and @-references the context file
        agents_md = tmp_path / "state" / "pi" / ".instructions.md"
        content = agents_md.read_text()
        assert "ephemeral-git-workflow" in content
        assert "/root/.pi/agent/skills/ephemeral-git-workflow/SKILL.md" in content
        assert "/etc/agent-instructions" not in content
        assert "@/root/.config/agent/contexts/ctx.md" in content

    def test_run_agent_pi_non_ephemeral_dictates_no_git_flow(self, tmp_path, monkeypatch):
        """Outside ephemeral git mode the git-workflow skill is not mounted and
        the generated AGENTS.md has no version-control section."""
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda name: None)
        monkeypatch.setattr(
            "agent_pod.container.runner.build_image", lambda name, cfg, settings_file=None: None
        )
        # Swallow the real-git tidy_noop_branches call against the host repo.
        monkeypatch.setattr(
            "agent_pod.container.runner.subprocess.run",
            lambda *a, **k: MagicMock(returncode=1, stderr=""),
        )

        captured = _capture_run(monkeypatch)

        with pytest.raises(SystemExit):
            run_agent("pi", ["hello"])

        args = captured["args"]
        assert not any(
            a.endswith("/root/.pi/agent/skills/ephemeral-git-workflow/SKILL.md:ro,z") for a in args
        )
        content = (tmp_path / "state" / "pi" / ".instructions.md").read_text()
        assert "## Version control" not in content
        assert "ephemeral-git-workflow" not in content

    def test_context_flag_in_files_config_equals_context_files(self, tmp_path, monkeypatch):
        """`context: true` in a config `files` entry behaves like --context-file:
        mounted ro, @-referenced in instructions, passed as a pi @ arg."""
        ctx = tmp_path / "spec.md"
        ctx.write_text("# spec\n")
        config = get_agent_config("pi").model_copy(
            update={
                "files": [
                    *get_agent_config("pi").files,
                    FileMount(source=str(ctx), name="spec.md", permissions="ro", context=True),
                ]
            }
        )
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda name: None)
        monkeypatch.setattr(
            "agent_pod.container.runner.build_image", lambda name, cfg, settings_file=None: None
        )
        monkeypatch.setattr(
            "agent_pod.container.runner.subprocess.run",
            lambda *a, **k: MagicMock(returncode=1, stderr=""),
        )
        monkeypatch.setattr(
            "agent_pod.container.runner.get_effective_agent_config", lambda n, _u=None: config
        )
        captured = _capture_run(monkeypatch)

        with pytest.raises(SystemExit):
            run_agent("pi", ["hello"])

        args = captured["args"]
        assert any(a == f"{ctx}:/root/.config/agent/contexts/spec.md:ro,z" for a in args)
        assert "@/root/.config/agent/contexts/spec.md" in args
        agents_md = (tmp_path / "state" / "pi" / ".instructions.md").read_text()
        assert "@/root/.config/agent/contexts/spec.md" in agents_md

    def test_run_agent_pi_bash_does_not_pass_at_args(self, tmp_path, monkeypatch):
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda name: None)
        monkeypatch.setattr(
            "agent_pod.container.runner.build_image", lambda name, cfg, settings_file=None: None
        )
        monkeypatch.setattr(
            "agent_pod.container.runner.subprocess.run",
            lambda *a, **k: MagicMock(returncode=1, stderr=""),
        )

        captured = _capture_run(monkeypatch)

        with pytest.raises(SystemExit):
            run_agent("pi", ["hello"], use_bash=True)

        args = captured["args"]
        # In bash mode the @ file args are not appended
        assert "@" not in args
        assert "hello" not in args


class TestOpencodeSkillAndInstructions:
    def test_opencode_instruction_path_is_global_agents_md(self):
        config = get_agent_config("opencode")
        instr = next(f for f in config.files if f.source == "builtin:instructions")
        assert config.file_container_path(instr) == "/root/.config/opencode/AGENTS.md"

    def test_claude_instruction_path_is_user_level(self):
        # User-level ~/.claude/CLAUDE.md auto-loads regardless of where the
        # repo's own CLAUDE.md sits, so it is mounted read-only from the
        # container home.
        config = get_agent_config("claude")
        instr = next(f for f in config.files if f.source == "builtin:instructions")
        assert config.file_container_path(instr) == "/root/.claude/CLAUDE.md"

    def test_run_agent_opencode_mounts_skill_and_agents_md(self, tmp_path, monkeypatch):
        repo = tmp_path / "repo"
        repo.mkdir()
        for cmd in (
            ["git", "-C", str(repo), "init", "-b", "main"],
            ["git", "-C", str(repo), "config", "user.name", "test"],
            ["git", "-C", str(repo), "config", "user.email", "t@t"],
        ):
            subprocess.run(cmd, check=True, capture_output=True)
        (repo / "f").write_text("x\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
        )
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda name: None)
        monkeypatch.setattr(
            "agent_pod.container.runner.build_image", lambda name, cfg, settings_file=None: None
        )

        captured = _capture_run(monkeypatch)
        monkeypatch.chdir(repo)

        with pytest.raises(SystemExit):
            run_agent("opencode", [], ephemeral=True)

        args = captured["args"]
        # In ephemeral git runs the skill is mounted into opencode's skills dir as SKILL.md
        assert any(
            a.endswith("/root/.config/opencode/skills/ephemeral-git-workflow/SKILL.md:ro,z")
            for a in args
        )
        # Global AGENTS.md is mounted for opencode
        assert any(a.endswith("/root/.config/opencode/AGENTS.md:ro,z") for a in args)

        # Generated AGENTS.md points at the opencode skill path
        agents_md = tmp_path / "state" / "opencode" / ".instructions.md"
        content = agents_md.read_text()
        assert "ephemeral-git-workflow" in content
        assert "/root/.config/opencode/skills/ephemeral-git-workflow/SKILL.md" in content


class TestHostSkillsDirPassthrough:
    """The `skills` file entry mounts the host skills dir read-only, when present."""

    def _run(self, tmp_path, monkeypatch, agent="opencode", config=None, repo=None):
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda name: None)
        monkeypatch.setattr(
            "agent_pod.container.runner.build_image", lambda name, cfg, settings_file=None: None
        )
        if repo is None:
            # Swallow the real-git tidy_noop_branches call against the host repo.
            monkeypatch.setattr(
                "agent_pod.container.runner.subprocess.run",
                lambda *a, **k: MagicMock(returncode=1, stderr=""),
            )
        if config is not None:
            monkeypatch.setattr(
                "agent_pod.container.runner.get_effective_agent_config", lambda n, _u=None: config
            )
        if repo is not None:
            monkeypatch.chdir(repo)

        captured = _capture_run(monkeypatch)
        with pytest.raises(SystemExit):
            run_agent(agent, [], ephemeral=repo is not None)
        return captured["args"]

    def test_each_agent_mounts_host_skills_dir_at_its_global_skills_dir(
        self, tmp_path, monkeypatch
    ):
        host_skills = tmp_path / "host-skills"
        (host_skills / "review" / "SKILL.md").parent.mkdir(parents=True)
        (host_skills / "review" / "SKILL.md").write_text("---\nname: review\ndescription: x\n---\n")

        for agent in ("pi", "opencode", "claude"):
            base = get_agent_config(agent)
            config = _with_skills_source(base, host_skills)
            target = _skills_target(config)
            args = self._run(tmp_path, monkeypatch, agent=agent, config=config)
            assert any(a == f"{host_skills}:{target}:ro,z" for a in args), agent

    def test_missing_host_skills_dir_is_not_mounted(self, tmp_path, monkeypatch):
        missing = tmp_path / "does-not-exist"
        config = _with_skills_source(get_agent_config("opencode"), missing)

        args = self._run(tmp_path, monkeypatch, agent="opencode", config=config)
        assert not any("/root/.config/opencode/skills:ro,z" in a for a in args)

    def test_host_skills_dir_mounted_before_git_workflow_file(self, tmp_path, monkeypatch):
        """The skill file ordering guard needs an ephemeral git run: that is the
        only case the builtin skill is mounted at all, and the host skills dir
        mount must precede it so the runner-authoritative file wins for that
        exact path."""
        host_skills = tmp_path / "host-skills"
        host_skills.mkdir()
        config = _with_skills_source(get_agent_config("opencode"), host_skills)
        repo = tmp_path / "repo"
        repo.mkdir()
        for cmd in (
            ["git", "-C", str(repo), "init", "-b", "main"],
            ["git", "-C", str(repo), "config", "user.name", "test"],
            ["git", "-C", str(repo), "config", "user.email", "t@t"],
        ):
            subprocess.run(cmd, check=True, capture_output=True)
        (repo / "f").write_text("x\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
        )

        args = self._run(tmp_path, monkeypatch, agent="opencode", config=config, repo=repo)
        # The host skills dir mount precedes the git-workflow file mount so the
        # runner-authoritative file wins for that exact path.
        target = _skills_target(config)
        skills_mount = next(i for i, a in enumerate(args) if a == f"{host_skills}:{target}:ro,z")
        git_mount = next(
            i
            for i, a in enumerate(args)
            if a.endswith("/root/.config/opencode/skills/ephemeral-git-workflow/SKILL.md:ro,z")
        )
        assert skills_mount < git_mount


class TestEnvPassthrough:
    def test_missing_passthrough_env_var_aborts_launch(self, tmp_path, monkeypatch):
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda name: None)
        monkeypatch.setattr(
            "agent_pod.container.runner.build_image", lambda name, cfg, settings_file=None: None
        )
        monkeypatch.setattr(
            "agent_pod.container.runner.subprocess.run",
            lambda *a, **k: MagicMock(returncode=1, stderr=""),
        )
        # Env passthrough is opt-in; exercise it with a config that declares some.
        cfg = get_effective_agent_config("opencode").model_copy(
            update={
                "passthrough_envs": [
                    PassthroughEnv(name="EXAMPLE_TOKEN", description="example token"),
                    PassthroughEnv(name="EXAMPLE_SECRET_KEY", description="example secret"),
                    PassthroughEnv(name="EXAMPLE_PROJECT_ID", description="example project"),
                ]
            }
        )
        monkeypatch.setattr(
            "agent_pod.container.runner.get_effective_agent_config", lambda n, _u=None: cfg
        )

        _capture_run(monkeypatch)

        # One configured var absent from the launching shell: launch is refused.
        monkeypatch.setenv("EXAMPLE_SECRET_KEY", "example-secret")
        monkeypatch.setenv("EXAMPLE_PROJECT_ID", "example-project")
        monkeypatch.delenv("EXAMPLE_TOKEN", raising=False)

        with pytest.raises(SystemExit) as exc:
            run_agent("opencode", [])
        assert exc.value.code == 2

    def test_all_passthrough_env_vars_are_forwarded(self, tmp_path, monkeypatch):
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda name: None)
        monkeypatch.setattr(
            "agent_pod.container.runner.build_image", lambda name, cfg, settings_file=None: None
        )
        monkeypatch.setattr(
            "agent_pod.container.runner.subprocess.run",
            lambda *a, **k: MagicMock(returncode=1, stderr=""),
        )
        # Env passthrough is opt-in; exercise it with a config that declares some.
        cfg = get_effective_agent_config("opencode").model_copy(
            update={
                "passthrough_envs": [
                    PassthroughEnv(name="EXAMPLE_TOKEN", description="example token"),
                    PassthroughEnv(name="EXAMPLE_SECRET_KEY", description="example secret"),
                    PassthroughEnv(name="EXAMPLE_PROJECT_ID", description="example project"),
                ]
            }
        )
        monkeypatch.setattr(
            "agent_pod.container.runner.get_effective_agent_config", lambda n, _u=None: cfg
        )

        captured = _capture_run(monkeypatch)

        # With every configured var set, each one lands in the podman command.
        for name in ("EXAMPLE_TOKEN", "EXAMPLE_SECRET_KEY", "EXAMPLE_PROJECT_ID"):
            monkeypatch.setenv(name, f"{name}-value")

        with pytest.raises(SystemExit):
            run_agent("opencode", [])

        passed = {captured["args"][i + 1] for i, a in enumerate(captured["args"]) if a == "-e"}
        assert {"EXAMPLE_TOKEN", "EXAMPLE_SECRET_KEY", "EXAMPLE_PROJECT_ID"} <= passed


class TestDevicePassthrough:
    def test_configured_devices_reach_podman(self, tmp_path, monkeypatch):
        _patch_prereqs(monkeypatch, tmp_path)
        cfg = _minimal_config(devices=["/dev/snd"])
        monkeypatch.setattr(
            "agent_pod.container.runner.get_effective_agent_config", lambda n, _u=None: cfg
        )
        captured = _capture_run(monkeypatch)

        with pytest.raises(SystemExit):
            run_agent("pi", [])

        args = captured["args"]
        assert [args[i + 1] for i, arg in enumerate(args) if arg == "--device"] == ["/dev/snd"]


class TestOpencodeAuthJson:
    def _run_opencode(self, tmp_path, monkeypatch, config):
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda name: None)
        monkeypatch.setattr(
            "agent_pod.container.runner.build_image", lambda name, cfg, settings_file=None: None
        )
        monkeypatch.setattr(
            "agent_pod.container.runner.subprocess.run",
            lambda *a, **k: MagicMock(returncode=1, stderr=""),
        )
        monkeypatch.setattr(
            "agent_pod.container.runner.get_effective_agent_config", lambda n, _u=None: config
        )
        captured = _capture_run(monkeypatch)
        with pytest.raises(SystemExit):
            run_agent("opencode", [])
        return captured["args"]

    def _credential_config(self, host_auth):
        files = [
            f for f in _config_with("opencode").files if not (f.name == "auth.json" and f.secret)
        ]
        files.append(
            FileMount(
                source=str(host_auth),
                name="auth.json",
                target="/root/.local/share/opencode/auth.json",
                permissions="rw",
                seed=True,
                secret=True,
            )
        )
        return _config_with("opencode", files=files)

    def test_seeds_and_mounts_auth_json_from_host(self, tmp_path, monkeypatch):
        host_auth = tmp_path / "host-auth.json"
        host_auth.write_text('{"example": {"type": "api", "key": "k"}}\n')
        config = self._credential_config(host_auth)

        args = self._run_opencode(tmp_path, monkeypatch, config)
        # auth.json is seeded into the state dir, then folded inside the XDG data
        # dir state mount that covers opencode's whole /root/.local/share/opencode.
        auth_state = tmp_path / "state" / "opencode" / "data" / "auth.json"
        assert auth_state.exists()
        assert auth_state.read_text() == '{"example": {"type": "api", "key": "k"}}\n'
        assert any(a.endswith("/root/.local/share/opencode:rw,z") for a in args)
        assert not any("/root/.local/share/opencode/auth.json" in a for a in args)

    def test_empty_host_auth_seeds_empty_state_file(self, tmp_path, monkeypatch):
        # A placeholder host auth is copied through; the state file is still
        # mounted so the agent owns its credential file inside the sandbox.
        host_auth = tmp_path / "host-auth.json"
        host_auth.write_text("{}\n")
        config = self._credential_config(host_auth)

        args = self._run_opencode(tmp_path, monkeypatch, config)
        auth_state = tmp_path / "state" / "opencode" / "data" / "auth.json"
        assert auth_state.exists()
        assert auth_state.read_text() == "{}\n"
        assert any(a.endswith("/root/.local/share/opencode:rw,z") for a in args)
        assert not any("/root/.local/share/opencode/auth.json" in a for a in args)


class TestReadonlyConfigMounts:
    def _run(self, tmp_path, monkeypatch, agent, files):
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda name: None)
        monkeypatch.setattr(
            "agent_pod.container.runner.build_image", lambda name, cfg, settings_file=None: None
        )
        monkeypatch.setattr(
            "agent_pod.container.runner.subprocess.run",
            lambda *a, **k: MagicMock(returncode=1, stderr=""),
        )
        config = _config_with(agent, files=files)
        monkeypatch.setattr(
            "agent_pod.container.runner.get_effective_agent_config", lambda n, _u=None: config
        )

        captured = _capture_run(monkeypatch)
        with pytest.raises(SystemExit):
            run_agent(agent, [])
        return captured["args"]

    def test_opencode_mounts_host_config_readonly(self, tmp_path, monkeypatch):
        host_cfg = tmp_path / "opencode.json"
        host_cfg.write_text('{"permission": "allow"}\n')
        args = self._run(
            tmp_path,
            monkeypatch,
            "opencode",
            [
                FileMount(
                    source=str(host_cfg),
                    name="opencode.json",
                    target="/root/.config/opencode/opencode.json",
                    permissions="ro",
                )
            ],
        )
        # Host config is mounted at opencode's path, read-only
        assert any(a == f"{host_cfg}:/root/.config/opencode/opencode.json:ro,z" for a in args)

    def test_opencode_missing_host_config_is_not_mounted(self, tmp_path, monkeypatch):
        missing = tmp_path / "does-not-exist.json"
        args = self._run(
            tmp_path,
            monkeypatch,
            "opencode",
            [
                FileMount(
                    source=str(missing),
                    name="opencode.json",
                    target="/root/.config/opencode/opencode.json",
                    permissions="ro",
                    optional=True,
                )
            ],
        )
        assert not any("/root/.config/opencode/opencode.json" in a for a in args)

    def test_pi_mounts_settings_and_models_readonly(self, tmp_path, monkeypatch):
        settings = tmp_path / "settings.json"
        settings.write_text('{"provider": "example"}\n')
        models = tmp_path / "models.json"
        models.write_text("{}\n")
        files = [
            FileMount(source=str(settings), name="settings.json", permissions="ro"),
            FileMount(source=str(models), name="models.json", permissions="ro"),
            FileMount(
                source=str(tmp_path / "models-store.json"),
                name="models-store.json",
                permissions="ro",
                optional=True,
            ),
        ]
        args = self._run(tmp_path, monkeypatch, "pi", files)
        assert any(a == f"{settings}:/root/.pi/agent/settings.json:ro,z" for a in args)
        assert any(a == f"{models}:/root/.pi/agent/models.json:ro,z" for a in args)
        # models-store.json missing on host -> not mounted
        assert not any("/root/.pi/agent/models-store.json" in a for a in args)


class TestWritableHostOutputDir:
    def test_creates_missing_host_dir_instead_of_skipping(self, tmp_path):
        host_dir = tmp_path / "insights-reports"
        config = _config_with(
            "pi",
            files=[
                FileMount(
                    source=str(host_dir),
                    name="insights-reports",
                    permissions="rw",
                    description="insights reports (host passthrough)",
                )
            ],
        )
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        mounts = build_mounts(
            agent_name="pi",
            config=config,
            cwd=tmp_path,
            agent_host_dir=state_dir,
            prompts_dir=tmp_path / "prompts",
        )
        # Missing host dir is created, then mounted rw at the pi home path.
        assert host_dir.is_dir()
        reports = next(m for m in mounts if m.container_path == "/root/.pi/agent/insights-reports")
        assert reports.mode == "rw"
        assert reports.kind == "config"


class TestEnvVarSources:
    def test_source_expands_env_vars(self, tmp_path, monkeypatch):
        host_dir = tmp_path / "pulse"
        host_dir.mkdir()
        monkeypatch.setenv("AP_TEST_RUNTIME_DIR", str(tmp_path))
        config = _config_with(
            "claude",
            files=[
                FileMount(
                    source="$AP_TEST_RUNTIME_DIR/pulse",
                    name="runtime-pulse",
                    target="/run/user/0/pulse",
                    permissions="rw",
                )
            ],
        )
        state_dir = tmp_path / "state"
        state_dir.mkdir()

        mounts = build_mounts(
            agent_name="claude",
            config=config,
            cwd=tmp_path,
            agent_host_dir=state_dir,
            prompts_dir=tmp_path / "prompts",
        )

        pulse = next(m for m in mounts if m.container_path == "/run/user/0/pulse")
        assert pulse.host_path == host_dir


class TestClaudeSharedConfig:
    def _mounts(self, tmp_path, monkeypatch, session):
        state = tmp_path / "state"
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", state)
        host_settings = tmp_path / "host-settings.json"
        host_settings.write_text('{"model": "opus"}\n')
        files = [
            f.model_copy(update={"source": str(host_settings)})
            if f.name == "config/settings.json"
            else f
            for f in _config_with("claude").files
            if f.name != "skills"
        ]
        config = _config_with("claude", files=files)
        agent_host_dir = ensure_host_paths("claude", config, session=session)
        mounts = build_mounts(
            agent_name="claude",
            config=config,
            cwd=tmp_path,
            agent_host_dir=agent_host_dir,
            prompts_dir=tmp_path / "prompts",
        )
        return state / "claude" / ".shared" / "config", agent_host_dir, mounts

    def test_config_dir_shared_across_sessions(self, tmp_path, monkeypatch):
        shared, _, first = self._mounts(tmp_path, monkeypatch, "amber-fox")
        _, _, second = self._mounts(tmp_path, monkeypatch, "brisk-otter")
        for mounts in (first, second):
            config = next(m for m in mounts if m.container_path == "/root/.claude")
            assert config.host_path == shared
            assert config.mode == "rw"
            assert config.secret

    def test_settings_seeded_into_dir_not_bind_mounted(self, tmp_path, monkeypatch):
        shared, _, mounts = self._mounts(tmp_path, monkeypatch, "amber-fox")
        assert (shared / "settings.json").read_text() == '{"model": "opus"}\n'
        assert not any(m.container_path == "/root/.claude/settings.json" for m in mounts)

    def test_sandbox_settings_change_survives_next_session(self, tmp_path, monkeypatch):
        shared, _, _ = self._mounts(tmp_path, monkeypatch, "amber-fox")
        (shared / "settings.json").write_text('{"model": "sonnet"}\n')
        self._mounts(tmp_path, monkeypatch, "brisk-otter")
        assert (shared / "settings.json").read_text() == '{"model": "sonnet"}\n'

    def test_session_state_stays_mounted_on_top(self, tmp_path, monkeypatch):
        shared, session_dir, mounts = self._mounts(tmp_path, monkeypatch, "amber-fox")
        projects = next(m for m in mounts if m.container_path == "/root/.claude/projects")
        assert projects.host_path == session_dir / "projects"
        assert (shared / "projects").is_dir()
        claude_md = next(m for m in mounts if m.container_path == "/root/.claude/CLAUDE.md")
        assert claude_md.mode == "ro"
        assert (shared / "CLAUDE.md").is_file()
        paths = [m.container_path for m in mounts]
        assert paths.index("/root/.claude") < paths.index("/root/.claude/projects")


class TestRunAgentSessionValidation:
    @pytest.mark.parametrize(
        "bad",
        ["../pi2", "/tmp/evil", "a/b", "a\\b", "..", ".", "a b", "a\tb"],
    )
    def test_unsafe_session_name_exits_and_creates_no_state(
        self, tmp_path, monkeypatch, capsys, bad
    ):
        _patch_prereqs(monkeypatch, tmp_path)
        with pytest.raises(SystemExit) as excinfo:
            run_agent("pi", [], session=bad)
        assert excinfo.value.code == 2
        assert "invalid session name" in capsys.readouterr().err
        # No state dir was created for the unsafe name.
        assert not (tmp_path / "state" / "pi").exists()

    def test_valid_session_name_starts(self, tmp_path, monkeypatch, capsys):
        _patch_prereqs(monkeypatch, tmp_path)
        captured = _capture_run(monkeypatch)
        with pytest.raises(SystemExit):
            run_agent("pi", [], session="dev")
        # The session flows into the podman args via the instance name and the
        # state-dir mount paths.
        assert captured["instance"] == "pi-sandbox-instance-dev"
        # The session's state mounts point into the per-session state dir.
        state_root = f"{tmp_path / 'state' / 'pi' / 'dev'}/"
        assert any(str(v).startswith(state_root) for v in captured["args"])


class TestEnsureHostPaths:
    def test_creates_directories_and_files(self, tmp_path, monkeypatch):
        state = tmp_path / "state"
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", state)

        config = _minimal_config(
            files=[
                FileMount(name="settings.json", permissions="rw"),
                FileMount(name="trust.json", permissions="rw"),
                FileMount(name="sessions", permissions="rw"),
            ]
        )
        result = ensure_host_paths("pi", config, session="default")

        assert result == state / "pi"
        assert (state / "pi" / ".gitconfig").exists()
        assert (state / "pi" / "sessions").is_dir()
        assert (state / "pi" / "settings.json").exists()
        assert (state / "pi" / "trust.json").exists()
        # JSON files should contain empty object when not seeded
        assert (state / "pi" / "settings.json").read_text() == "{}\n"

    def test_seeds_host_git_identity(self, tmp_path, monkeypatch):
        state = tmp_path / "state"
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", state)
        gitconfig = tmp_path / "host-gitconfig"
        gitconfig.write_text("[user]\n\tname = Ada\n\temail = ada@example.com\n")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
        monkeypatch.setenv("HOME", str(tmp_path))

        config = _minimal_config(files=[FileMount(name="x.json", permissions="rw")])
        ensure_host_paths("pi", config)
        content = (state / "pi" / ".gitconfig").read_text()
        assert "[safe]" in content
        assert "name = Ada" in content
        assert "ada@example.com" in content

    def test_seeds_default_git_identity_when_host_unset(self, tmp_path, monkeypatch):
        state = tmp_path / "state"
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", state)
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty"))
        monkeypatch.setenv("HOME", str(tmp_path))

        config = _minimal_config(files=[FileMount(name="x.json", permissions="rw")])
        ensure_host_paths("pi", config)
        content = (state / "pi" / ".gitconfig").read_text()
        assert "agent@localhost" in content

    def test_named_session_creates_nested_dir(self, tmp_path, monkeypatch):
        state = tmp_path / "state"
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", state)

        config = _minimal_config()
        result = ensure_host_paths("pi", config, session="dev")
        assert result == state / "pi" / "dev"

    def test_idempotent(self, tmp_path, monkeypatch):
        state = tmp_path / "state"
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", state)

        config = _minimal_config(files=[FileMount(name="x.json", permissions="rw")])
        ensure_host_paths("pi", config)
        # modify the file
        (state / "pi" / "x.json").write_text("changed")
        # second call should not overwrite existing file
        ensure_host_paths("pi", config)
        assert (state / "pi" / "x.json").read_text() == "changed"

    def test_supplied_settings_file_copied_on_new_session(self, tmp_path, monkeypatch):
        state = tmp_path / "state"
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", state)

        supplied = tmp_path / "supplied-settings.json"
        supplied.write_text('{"packages": ["npm:pi-web-access"]}\n')

        config = _minimal_config(files=[FileMount(name="settings.json", permissions="rw")])
        ensure_host_paths("pi", config, session="default", settings_file=supplied)
        assert (state / "pi" / "settings.json").read_text() == (
            '{"packages": ["npm:pi-web-access"]}\n'
        )

    def test_supplied_settings_file_overrides_default_seed(self, tmp_path, monkeypatch):
        state = tmp_path / "state"
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", state)
        default_seed = tmp_path / "default.json"
        default_seed.write_text('{"defaultProvider": "host"}\n')

        supplied = tmp_path / "supplied.json"
        supplied.write_text('{"defaultProvider": "supplied"}\n')

        config = _minimal_config(
            files=[
                FileMount(
                    name="settings.json",
                    permissions="rw",
                    source=str(default_seed),
                    seed=True,
                )
            ]
        )
        ensure_host_paths("pi", config, settings_file=supplied)
        assert (state / "pi" / "settings.json").read_text() == ('{"defaultProvider": "supplied"}\n')

    def test_missing_supplied_settings_file_falls_back_to_default_seed(self, tmp_path, monkeypatch):
        state = tmp_path / "state"
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", state)
        default_seed = tmp_path / "default.json"
        default_seed.write_text('{"defaultProvider": "host"}\n')

        config = _minimal_config(
            files=[
                FileMount(
                    name="settings.json",
                    permissions="rw",
                    source=str(default_seed),
                    seed=True,
                )
            ]
        )
        # Supplied file does not exist -> default seed source is used instead.
        ensure_host_paths("pi", config, settings_file=tmp_path / "nope.json")
        assert (state / "pi" / "settings.json").read_text() == ('{"defaultProvider": "host"}\n')

    def test_supplied_settings_file_does_not_overwrite_existing(self, tmp_path, monkeypatch):
        state = tmp_path / "state"
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", state)

        supplied = tmp_path / "supplied.json"
        supplied.write_text('{"x": 1}\n')

        config = _minimal_config(files=[FileMount(name="settings.json", permissions="rw")])
        state_dir = state / "pi"
        state_dir.mkdir(parents=True)
        (state_dir / "settings.json").write_text('{"existing": true}\n')
        # Existing session settings are never clobbered, even when a file is supplied.
        ensure_host_paths("pi", config, settings_file=supplied)
        assert (state_dir / "settings.json").read_text() == '{"existing": true}\n'


class TestRunAgentErrorHandling:
    """Tests for the podman launch failure paths in run_agent."""

    def test_podman_not_found_exits_with_message(self, tmp_path, monkeypatch, capsys):
        _patch_prereqs(monkeypatch, tmp_path)
        _capture_run(monkeypatch, error=FileNotFoundError("podman"))
        with pytest.raises(SystemExit) as excinfo:
            run_agent("pi", ["hello"])
        assert excinfo.value.code == 1
        assert "podman" in capsys.readouterr().err.lower()

    def test_generic_exec_error_exits_with_message(self, tmp_path, monkeypatch, capsys):
        _patch_prereqs(monkeypatch, tmp_path)
        _capture_run(monkeypatch, error=RuntimeError("boom"))
        with pytest.raises(SystemExit) as excinfo:
            run_agent("pi", ["hello"])
        assert excinfo.value.code == 1
        assert "boom" in capsys.readouterr().err

    def test_missing_settings_file_warns_and_falls_back(self, tmp_path, monkeypatch, capsys):
        """A missing --settings-file warns on stderr and falls back to default seeding."""
        _patch_prereqs(monkeypatch, tmp_path)
        captured = _capture_run(monkeypatch)
        with pytest.raises(SystemExit):
            run_agent("pi", ["hello"], settings_file=tmp_path / "nonexistent.json")
        assert "settings file not found" in capsys.readouterr().err.lower()
        assert captured["args"][0] == "podman"


class TestRunAgentDirectWorkspaceFallback:
    """With ephemeral off (or the cwd not a git repo) the agent works directly
    in the mounted /sandbox working tree."""

    def test_works_directly_in_sandbox(self, tmp_path, monkeypatch):
        _patch_prereqs(monkeypatch, tmp_path)
        captured = _capture_run(monkeypatch)
        with pytest.raises(SystemExit):
            run_agent("pi", ["hello"])
        args = captured["args"]
        # Repo is mounted at /sandbox and set as the working dir.
        assert any(":/sandbox:rw,z" in a for a in args)
        assert "-w" in args and args[args.index("-w") + 1] == "/sandbox"
        # No worktree tmpfs or worktree env is passed.
        assert not any(a == "/worktrees" for a in args)
        assert not any("AGENT_WORKTREE_PATH" in a for a in args)


class TestCleanupStaleContainer:
    @patch("agent_pod.container.cleanup.subprocess.run")
    def test_successful_removal(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        cleanup_stale_container("foo-instance")
        mock_run.assert_called_once_with(
            ["podman", "rm", "-f", "foo-instance"],
            capture_output=True,
            text=True,
        )

    @patch("agent_pod.container.cleanup.subprocess.run")
    def test_no_such_container_is_silent(self, mock_run, capsys):
        mock_run.return_value = MagicMock(returncode=1, stderr="Error: no such container\n")
        cleanup_stale_container("foo-instance")
        captured = capsys.readouterr()
        assert captured.err == ""

    @patch("agent_pod.container.cleanup.subprocess.run")
    def test_other_error_prints_warning(self, mock_run, capsys):
        mock_run.return_value = MagicMock(returncode=1, stderr="some other error")
        cleanup_stale_container("foo-instance")
        captured = capsys.readouterr()
        assert "Warning: Failed to clean up" in captured.err
        assert "some other error" in captured.err


class TestContainerRunning:
    @patch("agent_pod.container.cleanup.subprocess.run")
    def test_running_name_is_detected(self, mock_run):
        mock_run.return_value = MagicMock(stdout="foo-instance\nother\n")
        assert container_running("foo-instance") is True

    @patch("agent_pod.container.cleanup.subprocess.run")
    def test_not_running_name_is_false(self, mock_run):
        mock_run.return_value = MagicMock(stdout="foo-instance-deux\n")
        # A substring name must not match the exact container.
        assert container_running("foo-instance") is False

    @patch(
        "agent_pod.container.cleanup.subprocess.run",
        side_effect=FileNotFoundError,
    )
    def test_missing_podman_is_not_running(self, mock_run):
        assert container_running("foo-instance") is False


class TestRunAgentRefusesLiveSession:
    """A session with a running container must not be force-removed on relaunch;
    launching it again is refused with a clear error instead (concurrent agents
    with the same session name must not kill each other)."""

    def test_refuses_when_session_already_running(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.container_running", lambda name: True)
        mock_build = MagicMock()
        monkeypatch.setattr("agent_pod.container.runner.build_image", mock_build)

        with pytest.raises(SystemExit) as excinfo:
            run_agent("pi", [], session="dev")

        assert excinfo.value.code == 1
        mock_build.assert_not_called()
        captured = capsys.readouterr()
        assert "already running" in captured.err


class TestRunAgentEphemeral:
    """With ephemeral on in a git repo, run_agent mounts the repo's .git read-only
    and gives the container its own session repo, whose agent/<profile>/<session>/*
    branches an agent-less sidecar exports back to the host."""

    def _make_repo(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        for cmd in (
            ["git", "-C", str(repo), "init", "-b", "main"],
            ["git", "-C", str(repo), "config", "user.name", "test"],
            ["git", "-C", str(repo), "config", "user.email", "t@t"],
        ):
            subprocess.run(cmd, check=True, capture_output=True)
        (repo / "f.txt").write_text("one\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
        )
        return repo

    def test_mounts_git_and_passes_worktree_env(self, tmp_path, monkeypatch):
        repo = self._make_repo(tmp_path)
        _patch_prereqs(monkeypatch, tmp_path, patch_subprocess=False)
        captured = _capture_run(monkeypatch)
        monkeypatch.chdir(repo)

        with pytest.raises(SystemExit):
            run_agent("pi", ["hello"], ephemeral=True, session="crisp-lamp", profile="fixes")

        args = captured["args"]
        # The host .git is read-only; the session's own repo is the writable one.
        # The host working tree is not mounted at all.
        assert f"{repo / '.git'}:/host.git:ro,z" in args
        assert not any(a.startswith(f"{repo / '.git'}:") and a.endswith(":rw,z") for a in args)
        session_repo = [a for a in args if a.endswith(":/repo.git:rw,z")]
        assert len(session_repo) == 1
        assert session_repo[0].startswith(str(tmp_path / "state"))
        assert not any(a.startswith(f"{repo}:") for a in args)
        # The image entrypoint gets the branch/namespace/base/worktree it needs.
        envs = {args[i + 1] for i, a in enumerate(args) if a == "-e"}
        assert "AP_BRANCH=agent/fixes/crisp-lamp/main" in envs
        assert "AP_NAMESPACE=agent/fixes/crisp-lamp" in envs
        # The worktree lives in a per-session subfolder of /sandbox named after
        # the instance, so concurrent sessions on one repo never collide on a
        # single shared path.
        assert "AP_WORKTREE=/sandbox/pi-sandbox-instance-crisp-lamp" in envs
        # Start in the always-present /sandbox; the entrypoint `cd`s into the
        # per-session worktree after creating it (podman rejects a missing
        # workdir).
        assert args[args.index("-w") + 1] == "/sandbox"
        head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip()
        assert f"AP_BASE={head}" in envs

    def test_session_repo_keyed_by_host_repo(self, tmp_path, monkeypatch):
        """One explicit session name used in two repos gets two session repos."""
        _patch_prereqs(monkeypatch, tmp_path, patch_subprocess=False)
        paths = []
        for name in ("one", "two"):
            (tmp_path / name).mkdir()
            repo = self._make_repo(tmp_path / name)
            captured = _capture_run(monkeypatch)
            monkeypatch.chdir(repo)
            with pytest.raises(SystemExit):
                run_agent("pi", [], ephemeral=True, session="dev")
            paths += [a for a in captured["args"] if a.endswith(":/repo.git:rw,z")]
        assert len(set(paths)) == 2

    def test_legacy_branch_blocks_launch(self, tmp_path, monkeypatch, capsys):
        """A pre-namespace agent/<profile>/<session> branch can't coexist with
        agent/<profile>/<session>/*, so launch stops with a fix-it message."""
        repo = self._make_repo(tmp_path)
        subprocess.run(["git", "-C", str(repo), "switch", "-qc", "agent/fixes/dev"], check=True)
        (repo / "f.txt").write_text("work\n")
        subprocess.run(["git", "-C", str(repo), "commit", "-qam", "work"], check=True)
        subprocess.run(["git", "-C", str(repo), "switch", "-q", "main"], check=True)
        _patch_prereqs(monkeypatch, tmp_path, patch_subprocess=False)
        captured = _capture_run(monkeypatch)
        monkeypatch.chdir(repo)

        with pytest.raises(SystemExit) as excinfo:
            run_agent("pi", [], ephemeral=True, session="dev", profile="fixes")

        assert excinfo.value.code == 2
        assert "args" not in captured
        assert "git branch -m agent/fixes/dev" in capsys.readouterr().err

    def test_empty_repo_falls_back_to_direct_mount(self, tmp_path, monkeypatch):
        """A git repo with no commits yet has no HEAD to fork from, so the
        working tree is mounted directly at /sandbox instead."""
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(
            ["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True
        )
        _patch_prereqs(monkeypatch, tmp_path, patch_subprocess=False)
        captured = _capture_run(monkeypatch)
        monkeypatch.chdir(repo)

        with pytest.raises(SystemExit):
            run_agent("pi", [], ephemeral=True)

        args = captured["args"]
        assert any(a == f"{repo}:/sandbox:rw,z" for a in args)
        assert not any(a.endswith((":/host.git:ro,z", ":/repo.git:rw,z")) for a in args)
        envs = {args[i + 1] for i, a in enumerate(args) if a == "-e"}
        assert not any(e.startswith("AP_BRANCH=") for e in envs)


class TestPruneSessionBranch:
    """A closed session's branch is pruned when it adds no commits to main."""

    def _make_repo(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        for cmd in (
            ["git", "-C", str(repo), "init", "-b", "main"],
            ["git", "-C", str(repo), "config", "user.name", "test"],
            ["git", "-C", str(repo), "config", "user.email", "t@t"],
        ):
            subprocess.run(cmd, check=True, capture_output=True)
        (repo / "f.txt").write_text("one\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
        )
        return repo

    def _branches(self, repo):
        out = subprocess.run(
            ["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads/"],
            capture_output=True,
            text=True,
        ).stdout
        return set(out.splitlines())

    def test_prunes_branch_equal_to_main(self, tmp_path):
        repo = self._make_repo(tmp_path)
        subprocess.run(["git", "-C", str(repo), "branch", "agent/default/sesh"])

        assert prune_matching_branch(repo, "agent/default/sesh") is True
        assert "agent/default/sesh" not in self._branches(repo)

    def test_prunes_branch_behind_main(self, tmp_path):
        """Main moved on, but the branch never gained commits: still a no-op branch."""
        repo = self._make_repo(tmp_path)
        subprocess.run(["git", "-C", str(repo), "branch", "agent/default/sesh"])
        (repo / "f.txt").write_text("two\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "next"], check=True, capture_output=True
        )

        assert prune_matching_branch(repo, "agent/default/sesh") is True
        assert "agent/default/sesh" not in self._branches(repo)

    def test_keeps_branch_with_unique_commit(self, tmp_path):
        repo = self._make_repo(tmp_path)
        subprocess.run(["git", "-C", str(repo), "switch", "-c", "agent/default/work"])
        (repo / "f.txt").write_text("work\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "work"], check=True, capture_output=True
        )
        subprocess.run(["git", "-C", str(repo), "switch", "main"])

        assert prune_matching_branch(repo, "agent/default/work") is False
        assert "agent/default/work" in self._branches(repo)

    def test_keeps_branch_without_mainline(self, tmp_path):
        """No main/master to compare against: never delete anything."""
        repo = tmp_path / "repo"
        repo.mkdir()
        for cmd in (
            ["git", "-C", str(repo), "init", "-b", "dev"],
            ["git", "-C", str(repo), "config", "user.name", "test"],
            ["git", "-C", str(repo), "config", "user.email", "t@t"],
        ):
            subprocess.run(cmd, check=True, capture_output=True)
        (repo / "f.txt").write_text("one\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
        )
        subprocess.run(["git", "-C", str(repo), "branch", "agent/default/sesh"])

        assert prune_matching_branch(repo, "agent/default/sesh") is False
        assert "agent/default/sesh" in self._branches(repo)

    def test_keeps_branch_that_does_not_exist(self, tmp_path):
        repo = self._make_repo(tmp_path)
        assert prune_matching_branch(repo, "agent/default/ghost") is False

    def test_run_agent_prunes_noop_branch_on_exit(self, tmp_path, monkeypatch):
        """Closing a session whose exported branch adds nothing to main drops it."""
        repo = self._make_repo(tmp_path)
        subprocess.run(["git", "-C", str(repo), "branch", "agent/fixes/crisp-lamp/main"])
        _patch_prereqs(monkeypatch, tmp_path, patch_subprocess=False)
        # The launch sweep would prune this branch too; pin this test to the
        # close-path prune it's named after.
        monkeypatch.setattr("agent_pod.container.runner.tidy_noop_branches", lambda cwd: 0)
        _capture_run(monkeypatch)
        monkeypatch.chdir(repo)

        with pytest.raises(SystemExit):
            run_agent("pi", [], ephemeral=True, session="crisp-lamp", profile="fixes")

        assert "agent/fixes/crisp-lamp/main" not in self._branches(repo)

    def test_run_agent_keeps_branch_with_commits_on_exit(self, tmp_path, monkeypatch):
        """Closing a session with unique commits leaves its branch for review."""
        repo = self._make_repo(tmp_path)
        subprocess.run(["git", "-C", str(repo), "switch", "-c", "agent/fixes/crisp-lamp/main"])
        (repo / "f.txt").write_text("work\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "work"], check=True, capture_output=True
        )
        _patch_prereqs(monkeypatch, tmp_path, patch_subprocess=False)
        _capture_run(monkeypatch)
        monkeypatch.setattr("agent_pod.container.runner.tidy_noop_branches", lambda cwd: 0)
        monkeypatch.chdir(repo)

        with pytest.raises(SystemExit):
            run_agent("pi", [], ephemeral=True, session="crisp-lamp", profile="fixes")

        assert "agent/fixes/crisp-lamp/main" in self._branches(repo)

    def test_tidy_removes_noop_branches_keeps_work(self, tmp_path):
        repo = self._make_repo(tmp_path)
        for name in ("agent/default/a", "agent/claude/b", "agent/default/c"):
            subprocess.run(["git", "-C", str(repo), "branch", name])
        subprocess.run(["git", "-C", str(repo), "switch", "-c", "agent/default/work"])
        (repo / "f.txt").write_text("work\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "work"], check=True, capture_output=True
        )
        subprocess.run(["git", "-C", str(repo), "switch", "main"])

        assert tidy_noop_branches(repo) == 3
        branches = self._branches(repo)
        assert "agent/default/work" in branches
        for name in ("agent/default/a", "agent/claude/b", "agent/default/c"):
            assert name not in branches

    def test_tidy_skips_checked_out_branch(self, tmp_path):
        """A branch checked out in a host worktree survives the sweep."""
        repo = self._make_repo(tmp_path)
        live = tmp_path / "live-wt"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-b", "agent/default/live", str(live)],
            check=True,
            capture_output=True,
        )

        assert tidy_noop_branches(repo) == 0
        assert "agent/default/live" in self._branches(repo)

    def test_tidy_noop_without_mainline(self, tmp_path):
        repo = self._make_repo(tmp_path)
        subprocess.run(["git", "-C", str(repo), "branch", "-m", "dev"])
        subprocess.run(["git", "-C", str(repo), "branch", "agent/default/sesh"])

        assert tidy_noop_branches(repo) == 0
        assert "agent/default/sesh" in self._branches(repo)

    def test_run_agent_tidies_legacy_branches_at_launch(self, tmp_path, monkeypatch):
        """Launch sweeps leftover no-op branches; work branches survive."""
        repo = self._make_repo(tmp_path)
        subprocess.run(["git", "-C", str(repo), "branch", "agent/default/legacy"])
        subprocess.run(["git", "-C", str(repo), "branch", "agent/claude/legacy"])
        subprocess.run(["git", "-C", str(repo), "switch", "-c", "agent/default/keep"])
        (repo / "f.txt").write_text("work\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "work"], check=True, capture_output=True
        )
        subprocess.run(["git", "-C", str(repo), "switch", "main"])
        _patch_prereqs(monkeypatch, tmp_path, patch_subprocess=False)
        _capture_run(monkeypatch)
        monkeypatch.chdir(repo)

        with pytest.raises(SystemExit):
            run_agent("pi", [], ephemeral=True)

        branches = self._branches(repo)
        assert "agent/default/legacy" not in branches
        assert "agent/claude/legacy" not in branches
        assert "agent/default/keep" in branches


class TestRunPodman:
    """The launcher that runs podman and force-cleans on terminal teardown."""

    def _proc(self, monkeypatch, proc):
        monkeypatch.setattr("agent_pod.container.runner.subprocess.Popen", lambda *a, **k: proc)

    def _fake_subprocess_run(self, monkeypatch, calls):
        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return MagicMock(returncode=0, stderr="")

        monkeypatch.setattr("agent_pod.container.runner.subprocess.run", fake_run)

    def test_propagates_podman_returncode(self, monkeypatch):
        proc = MagicMock()
        proc.wait.return_value = None
        proc.returncode = 7
        self._proc(monkeypatch, proc)

        with pytest.raises(SystemExit) as excinfo:
            _run_podman(["podman", "run", "img"], "inst")
        assert excinfo.value.code == 7

    def test_sighup_force_removes_container(self, monkeypatch):
        """Closing the terminal (e.g. a zellij pane) force-stops and removes the container."""
        proc = MagicMock()
        calls = []

        def fake_wait():
            os.kill(os.getpid(), signal.SIGHUP)
            return None

        proc.wait.side_effect = fake_wait
        proc.returncode = None
        self._proc(monkeypatch, proc)
        self._fake_subprocess_run(monkeypatch, calls)

        with pytest.raises(SystemExit) as excinfo:
            _run_podman(["podman", "run", "img"], "inst")
        assert excinfo.value.code == 128 + signal.SIGHUP
        assert ["podman", "stop", "-t", "0", "--ignore", "inst"] in calls
        assert ["podman", "rm", "-f", "--ignore", "inst"] in calls

    def test_run_command_forces_immediate_stop(self, tmp_path, monkeypatch):
        """--stop-timeout 0 means podman's own stop path kills the container instantly."""
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda name: None)
        monkeypatch.setattr(
            "agent_pod.container.runner.build_image", lambda name, cfg, settings_file=None: None
        )
        monkeypatch.setattr(
            "agent_pod.container.runner.subprocess.run",
            lambda *a, **k: MagicMock(returncode=1, stderr=""),
        )
        captured = _capture_run(monkeypatch)
        with pytest.raises(SystemExit):
            run_agent("pi", ["hello"])
        args = captured["args"]
        assert "--stop-timeout" in args
        assert args[args.index("--stop-timeout") + 1] == "0"


class TestLaunchScreen:
    def test_run_prints_the_plan_before_launching(self, tmp_path, monkeypatch, capsys):
        """A launch renders the `ap plan` preview (files/env/security) as the launch
        screen, built from the exact mounts handed to podman."""
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda name: None)
        monkeypatch.setattr(
            "agent_pod.container.runner.build_image", lambda name, cfg, settings_file=None: None
        )
        monkeypatch.setattr(
            "agent_pod.container.runner.subprocess.run",
            lambda *a, **k: MagicMock(returncode=1, stderr=""),
        )
        captured = _capture_run(monkeypatch)

        with pytest.raises(SystemExit):
            run_agent("pi", ["hello"])

        out = capsys.readouterr().out
        assert "FILESYSTEM ACCESS" in out
        assert "ENVIRONMENT VARIABLES" in out
        assert "NETWORK & CAPABILITIES" in out
        assert "pi  ·  session: default" in out
        assert "hello" in captured["args"]


class TestRunAgentEgress:
    """The agent joins only its session's internal network, reaching out through
    the proxy; full/none modes skip the proxy entirely."""

    def _run(self, monkeypatch, tmp_path, user_cfg=None, agent="claude", on_run=None):
        _patch_prereqs(monkeypatch, tmp_path)
        captured = {}

        def fake_run(command, instance_name=None):
            captured["args"] = command
            if on_run is not None:
                on_run()
            raise SystemExit(0)

        monkeypatch.setattr("agent_pod.container.runner._run_podman", fake_run)
        monkeypatch.chdir(tmp_path)
        with pytest.raises(SystemExit):
            run_agent(agent, [], ephemeral=False, user_cfg=user_cfg)
        return captured["args"]

    def test_allowlist_routes_through_the_proxy(self, tmp_path, monkeypatch, _stub_egress):
        cfg = ProfileConfig(
            ephemeral=False, network=NetworkOverrides(mode="allowlist", allow=["pypi.org"])
        )
        args = self._run(monkeypatch, tmp_path, user_cfg=cfg)

        ((egress, allowed),) = _stub_egress
        assert allowed == [
            "api.anthropic.com",
            "mcp-proxy.anthropic.com",
            "platform.claude.com",
            "downloads.claude.ai",
            "pypi.org",
        ]
        assert args[args.index("--network") + 1] == egress.network
        envs = {args[i + 1] for i, a in enumerate(args) if a == "-e"}
        assert "HTTPS_PROXY=http://10.89.0.200:3128" in envs
        assert "no_proxy=localhost,127.0.0.1,::1" in envs
        assert f"{egress.log_dir}:/run/agent-pod/egress:ro,z" in args
        assert egress.log_dir.name == ".egress"

    @pytest.mark.parametrize(("mode", "expected"), [("full", None), ("none", "--network=none")])
    def test_full_and_none_skip_the_proxy(
        self, tmp_path, monkeypatch, _stub_egress, mode, expected
    ):
        cfg = ProfileConfig(ephemeral=False, network=NetworkOverrides(mode=mode))
        args = self._run(monkeypatch, tmp_path, user_cfg=cfg)

        assert _stub_egress == []
        assert "--network" not in args
        assert (expected in args) if expected else not any(a.startswith("--network") for a in args)
        assert not any(a.startswith("HTTPS_PROXY=") for a in args)
        assert not any(a.endswith(":/run/agent-pod/egress:ro,z") for a in args)

    def test_exit_summary_names_blocked_hosts(self, tmp_path, monkeypatch, _stub_egress, capsys):
        def block():
            egress, _ = _stub_egress[0]
            (egress.log_dir / "denied.log").write_text("BLOCK 3 pypi.org\n")

        cfg = ProfileConfig(ephemeral=False, network=NetworkOverrides(mode="allowlist"))
        self._run(monkeypatch, tmp_path, user_cfg=cfg, on_run=block)

        err = capsys.readouterr().err
        assert "Blocked egress this session: pypi.org (3x)" in err
        assert "network: {allow: [pypi.org]}" in err


class TestRunAgentTask:
    """`run_agent(task=...)`: unattended, no TTY, a run folder with result.json."""

    def _run(self, monkeypatch, tmp_path, fake_task, *, agent="claude", user_cfg=None, **kw):
        _patch_prereqs(monkeypatch, tmp_path)
        captured = {}

        def fake_run_task(command, instance_name, log_path, timeout_s):
            captured.update(command=command, log=log_path, timeout=timeout_s)
            return fake_task(log_path)

        monkeypatch.setattr("agent_pod.container.runner._run_task", fake_run_task)
        monkeypatch.chdir(tmp_path)
        cfg = user_cfg or ProfileConfig(ephemeral=False, network=NetworkOverrides(mode="full"))
        with pytest.raises(SystemExit) as excinfo:
            run_agent(agent, ["--model", "x"], session="dev", user_cfg=cfg, **kw)
        run_dir = captured["log"].parent if "log" in captured else None
        return excinfo.value.code, captured, run_dir

    def test_unattended_command_and_result(self, tmp_path, monkeypatch, capsys):
        def ok(log):
            log.write_text('{"type": "result", "total_cost_usd": 0.5, "num_turns": 3}\n')
            return 0, False

        code, captured, run_dir = self._run(
            monkeypatch, tmp_path, ok, task="Fix the flaky test", timeout="45m"
        )

        assert code == 0
        cmd = captured["command"]
        assert "-it" not in cmd
        tail = cmd[cmd.index("localhost/claude-sandbox:latest") + 1 :]
        assert tail[:2] == ["-p", "Fix the flaky test"]
        assert "--dangerously-skip-permissions" in tail
        assert tail[-2:] == ["--model", "x"]  # profile/CLI extra args follow
        assert "IS_SANDBOX=1" in {cmd[i + 1] for i, a in enumerate(cmd) if a == "-e"}
        assert f"{run_dir / 'task.md'}:/run/agent-pod/task.md:ro,z" in cmd
        assert captured["timeout"] == 45 * 60
        assert (run_dir / "task.md").read_text() == "Fix the flaky test"

        result = json.loads((run_dir / "result.json").read_text())
        assert result["status"] == "ok" and result["exit_code"] == 0
        assert (result["agent"], result["session"]) == ("claude", "dev")
        assert result["usage"]["cost_usd"] == 0.5
        err = capsys.readouterr()
        assert "Result: " in err.err and "ap logs dev -f" in err.err
        assert "FILESYSTEM ACCESS" not in err.out  # the launch screen goes to stderr

    def test_timeout_exits_124(self, tmp_path, monkeypatch):
        code, _, run_dir = self._run(monkeypatch, tmp_path, lambda log: (124, True), task="t")
        assert code == 124
        assert json.loads((run_dir / "result.json").read_text())["status"] == "timeout"

    def test_interrupted_run_still_records_a_result(self, tmp_path, monkeypatch):
        def hangup(log):
            raise SystemExit(129)

        code, _, run_dir = self._run(monkeypatch, tmp_path, hangup, task="t")
        assert code == 129
        result = json.loads((run_dir / "result.json").read_text())
        assert result["status"] == "interrupted" and result["exit_code"] is None

    def test_default_timeout_from_config(self, tmp_path, monkeypatch):
        cfg = ProfileConfig(
            ephemeral=False, network=NetworkOverrides(mode="full"), task_timeout="2h"
        )
        _, captured, _ = self._run(
            monkeypatch, tmp_path, lambda log: (0, False), task="t", user_cfg=cfg
        )
        assert captured["timeout"] == 7200

    def test_agent_without_headless_mode_is_refused(self, tmp_path, monkeypatch, capsys):
        _patch_prereqs(monkeypatch, tmp_path)
        bare = _config_with("pi", headless=HeadlessConfig())
        monkeypatch.setattr(
            "agent_pod.container.runner.get_effective_agent_config", lambda name, cfg=None: bare
        )
        with pytest.raises(SystemExit) as excinfo:
            run_agent("pi", [], task="t")
        assert excinfo.value.code == 2
        assert "no headless mode" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("cfg", "message"),
        [
            (ProfileConfig(ephemeral=False), "verify.commands"),
            (
                ProfileConfig(ephemeral=False, verify=VerifyOverrides(commands=["true"])),
                "needs an ephemeral session",
            ),
        ],
    )
    def test_verify_is_refused_without_commands_or_branch(
        self, tmp_path, monkeypatch, capsys, cfg, message
    ):
        code, captured, _ = self._run(
            monkeypatch, tmp_path, lambda log: (0, False), task="t", user_cfg=cfg, verify=True
        )
        assert code == 2 and "command" not in captured
        assert message in capsys.readouterr().err

    def test_resource_limits_reach_podman(self, tmp_path, monkeypatch):
        cfg = ProfileConfig(
            ephemeral=False,
            network=NetworkOverrides(mode="full"),
            resources=ResourcesConfig(cpus=1.5, memory="4g", pids=512),
        )
        _, captured, _ = self._run(
            monkeypatch, tmp_path, lambda log: (0, False), task="t", user_cfg=cfg
        )
        cmd = captured["command"]
        assert cmd[cmd.index("--cpus") + 1] == "1.5"
        assert cmd[cmd.index("--memory") + 1] == "4g"
        assert cmd[cmd.index("--pids-limit") + 1] == "512"


class TestVerifyLoop:
    """`run_agent(task=..., verify=True)` rounds, with each launch stubbed."""

    def _run(
        self,
        monkeypatch,
        tmp_path,
        verify_statuses,
        *,
        task_status="ok",
        rounds=None,
        reviews=None,
        merge=False,
    ):
        _patch_prereqs(monkeypatch, tmp_path)
        monkeypatch.chdir(tmp_path)
        tasks = []
        reviewed = []
        if reviews is not None:
            monkeypatch.setattr(
                "agent_pod.container.runner.resolve_reviewer",
                lambda cfg: Assessor("review", "reviewer", "claude", ProfileConfig(), 60),
            )

            def fake_review(**kw):
                reviewed.append(kw["branch"])
                status = reviews[len(reviewed) - 1]
                severity = "major" if status == "changes_requested" else "nit"
                findings = Findings(
                    verdict="approve",
                    summary="s",
                    findings=[Finding(severity=severity, title=f"review {len(reviewed)}")],
                )
                moment = now()
                return ReviewResult(
                    status=status,
                    branch=kw["branch"],
                    sha="abc",
                    started=moment,
                    ended=moment,
                    duration_s=0,
                    timeout_s=60,
                    agent="claude",
                    profile="reviewer",
                    exit_code=0,
                    findings=findings,
                )

            monkeypatch.setattr("agent_pod.container.runner.run_review", fake_review)
            monkeypatch.setattr("agent_pod.container.runner.risk_setup", lambda *a, **k: None)

        def fake_launch(launch, run, task, round_no):
            tasks.append(task)
            run.dir.mkdir(parents=True, exist_ok=True)
            run.repo = MagicMock(
                branch="agent/default/dev/main", base="base", namespace="agent/default/dev"
            )
            log = run.dir / VERIFY_LOG
            start = log.stat().st_size if log.exists() else 0
            with open(log, "ab") as handle:
                handle.write(f"round {round_no} failure\n".encode())
            status = verify_statuses[round_no - 1]
            command = CommandResult(
                command="make test",
                exit_code=0 if status == "passed" else 2,
                duration_s=0,
                log_start=start,
                log_end=log.stat().st_size,
            )
            moment = now()
            verify = VerifyResult(
                status=status,
                branch="agent/default/dev/main",
                sha="abc",
                started=moment,
                ended=moment,
                duration_s=0,
                timeout_s=0,
                log_file=str(log),
                commands=[command],
            )
            run.rounds.append(
                RoundResult(
                    round=round_no,
                    status=task_status,
                    exit_code=0 if task_status == "ok" else 1,
                    started=moment,
                    ended=moment,
                    duration_s=0,
                    task_file="t",
                    egress_denied=[],
                    usage=Usage(cost_usd=1.0),
                    verify=verify if task_status == "ok" else None,
                )
            )

        monkeypatch.setattr("agent_pod.container.runner._launch", fake_launch)
        cfg = ProfileConfig(verify=VerifyOverrides(commands=["make test"]))
        with pytest.raises(SystemExit) as excinfo:
            run_agent(
                "claude",
                [],
                session="dev",
                user_cfg=cfg,
                task="Fix it",
                verify=True,
                rounds=rounds,
                review=reviews is not None,
                merge=merge,
            )
        (run_dir,) = (tmp_path / "state" / "claude" / "dev" / ".runs").iterdir()
        return excinfo.value.code, tasks, json.loads((run_dir / "result.json").read_text())

    def test_retries_with_feedback_until_verify_passes(self, tmp_path, monkeypatch):
        code, tasks, result = self._run(monkeypatch, tmp_path, ["failed", "passed", "failed"])
        assert code == 0
        assert tasks[0] == "Fix it" and len(tasks) == 2
        assert tasks[1].startswith("Fix it\n") and "Round 2 of 3" in tasks[1]
        assert "round 1 failure" in tasks[1]
        assert result["stop_reason"] == "passed" and len(result["rounds"]) == 2
        assert result["verify"]["status"] == "passed"
        assert result["usage"]["cost_usd"] == 2.0

    def test_stops_at_the_round_cap(self, tmp_path, monkeypatch):
        code, tasks, result = self._run(monkeypatch, tmp_path, ["failed"] * 3, rounds=2)
        assert code == 1 and len(tasks) == 2
        assert result["stop_reason"] == "rounds_exhausted"
        assert "Round 2 of 2" in tasks[1]

    def test_default_rounds_is_three(self, tmp_path, monkeypatch):
        _, tasks, result = self._run(monkeypatch, tmp_path, ["failed"] * 4)
        assert len(tasks) == 3 and result["stop_reason"] == "rounds_exhausted"

    def test_a_failed_task_stops_the_loop(self, tmp_path, monkeypatch):
        code, tasks, result = self._run(monkeypatch, tmp_path, ["failed"] * 3, task_status="failed")
        assert code == 1 and len(tasks) == 1
        assert result["stop_reason"] == "task_failed"

    def test_review_findings_feed_the_next_round(self, tmp_path, monkeypatch):
        code, tasks, result = self._run(
            monkeypatch,
            tmp_path,
            ["passed", "failed", "passed"],
            reviews=["changes_requested", "approved"],
        )
        assert code == 0 and len(tasks) == 3
        assert "reviewer asked for changes" in tasks[1] and "review 1" in tasks[1]
        assert "round 2 failure" in tasks[2]  # a failed verify skips the review
        assert [r["review"] and r["review"]["status"] for r in result["rounds"]] == [
            "changes_requested",
            None,
            "approved",
        ]
        assert result["stop_reason"] == "approved" and result["review"]["status"] == "approved"

    def test_review_never_approving_exits_1(self, tmp_path, monkeypatch):
        code, tasks, result = self._run(
            monkeypatch, tmp_path, ["passed"] * 3, reviews=["changes_requested"] * 3
        )
        assert code == 1 and len(tasks) == 3
        assert result["stop_reason"] == "rounds_exhausted"

    def test_review_error_stops_the_loop(self, tmp_path, monkeypatch):
        code, tasks, result = self._run(monkeypatch, tmp_path, ["passed"] * 3, reviews=["error"])
        assert code == 1 and len(tasks) == 1
        assert result["stop_reason"] == "review_unavailable"


class TestRiskAfterTheLoop(TestVerifyLoop):
    """A configured `risk:` is assessed once the loop ends with a passing verify."""

    def _with_risk(self, monkeypatch, tmp_path, verify_statuses, merge=False):
        calls = []

        def fake_run_risk(**kw):
            calls.append(kw)
            moment = now()
            return RiskResult(
                status="assessed",
                tier="medium",
                branch=kw["branch"],
                sha="abc",
                rules_source="main:.agent-pod.yaml",
                started=moment,
                ended=moment,
                duration_s=0,
                timeout_s=60,
            )

        assessor = Assessor("risk", "reviewer", "claude", ProfileConfig(), 60)
        monkeypatch.setattr(
            "agent_pod.container.runner.risk_setup",
            lambda *a, **k: RiskSetup(RiskConfig(), "main:.agent-pod.yaml", None, assessor),
        )
        monkeypatch.setattr("agent_pod.container.runner.run_risk", fake_run_risk)
        code, _, result = self._run(monkeypatch, tmp_path, verify_statuses, merge=merge)
        return code, calls, result

    def test_assessed_after_a_pass(self, tmp_path, monkeypatch):
        code, calls, result = self._with_risk(monkeypatch, tmp_path, ["failed", "passed"])
        assert code == 0 and len(calls) == 1
        assert calls[0]["verify"].status == "passed"
        assert result["risk"]["tier"] == "medium"

    def test_not_assessed_when_verify_never_passed(self, tmp_path, monkeypatch):
        code, calls, result = self._with_risk(monkeypatch, tmp_path, ["failed"] * 3)
        assert code == 1 and calls == [] and result["risk"] is None


class TestMergeAfterTheLoop(TestRiskAfterTheLoop):
    """With --merge, a passing run's assessed risk goes to `run_merge`, which sets the exit."""

    def _with_merge(self, monkeypatch, tmp_path, verify_statuses, status):
        merges = []

        def fake_run_merge(**kw):
            merges.append(kw)
            moment = now()
            return MergeResult(
                status=status,
                branch=kw["branch"],
                source_sha="abc",
                target="main",
                tier=kw["risk"].tier,
                auto="low",
                started=moment,
                ended=moment,
                duration_s=0,
            )

        monkeypatch.setattr("agent_pod.container.runner.run_merge", fake_run_merge)
        code, _, result = self._with_risk(monkeypatch, tmp_path, verify_statuses, merge=True)
        return code, merges, result

    @pytest.mark.parametrize(("status", "code"), [("merged", 0), ("held", 3), ("conflict", 1)])
    def test_merge_sets_the_exit_code(self, tmp_path, monkeypatch, status, code):
        exit_code, merges, result = self._with_merge(monkeypatch, tmp_path, ["passed"], status)
        assert exit_code == code and len(merges) == 1
        assert merges[0]["verified"].status == "passed"
        assert result["merge"]["status"] == status

    def test_no_merge_when_verify_never_passed(self, tmp_path, monkeypatch):
        code, merges, result = self._with_merge(monkeypatch, tmp_path, ["failed"] * 3, "merged")
        assert code == 1 and merges == [] and result["merge"] is None

    def test_merge_needs_verify(self, tmp_path, monkeypatch, capsys):
        _patch_prereqs(monkeypatch, tmp_path)
        with pytest.raises(SystemExit) as excinfo:
            run_agent("claude", [], session="dev", task="Fix it", merge=True)
        assert excinfo.value.code == 2 and "--merge runs after --verify" in capsys.readouterr().err


class TestContinueArgs:
    """Later rounds launch the harness with its `continue_args`."""

    def _command(self, monkeypatch, tmp_path, round_no):
        _patch_prereqs(monkeypatch, tmp_path)
        monkeypatch.chdir(tmp_path)
        captured = {}

        def fake_run_task(command, instance_name, log_path, timeout_s):
            captured["command"] = command
            return 0, False

        monkeypatch.setattr("agent_pod.container.runner._run_task", fake_run_task)
        cfg = ProfileConfig(ephemeral=False, network=NetworkOverrides(mode="full"))
        launch = Launch(
            agent_name="claude",
            extra_args=[],
            use_bash=False,
            session="dev",
            profile="default",
            context_files=None,
            settings_file=None,
            ephemeral=False,
            user_cfg=cfg,
            instance_name="claude-dev",
            cwd=tmp_path,
            verify=False,
        )
        run = TaskRun(dir=tmp_path / "run", started=now(), timeout_s=0, rounds_max=3)
        _launch(launch, run, "do it", round_no)
        cmd = captured["command"]
        return cmd[cmd.index("localhost/claude-sandbox:latest") + 1 :], run

    def test_first_round_starts_fresh(self, tmp_path, monkeypatch):
        tail, run = self._command(monkeypatch, tmp_path, 1)
        assert tail[:2] == ["-p", "do it"]
        assert (run.dir / "task.md").read_text() == "do it"

    def test_later_rounds_continue_the_conversation(self, tmp_path, monkeypatch):
        tail, run = self._command(monkeypatch, tmp_path, 2)
        assert tail[:3] == ["--continue", "-p", "do it"]
        assert (run.dir / "task-2.md").read_text() == "do it"
        assert "=== agent-pod: round 2/3 ===" in (run.dir / "output.log").read_text()
        assert run.rounds[0].round == 2


class TestRunTask:
    """The real `_run_task`, with a stand-in for `podman run`."""

    def test_output_goes_to_the_log(self, tmp_path):
        log = tmp_path / "output.log"
        code, timed_out = _run_task(["sh", "-c", "echo out; echo err >&2; exit 3"], "inst", log, 0)
        assert (code, timed_out) == (3, False)
        assert sorted(log.read_text().split()) == ["err", "out"]

    def test_no_stdin(self, tmp_path):
        log = tmp_path / "output.log"
        _run_task(["sh", "-c", "cat; echo done"], "inst", log, 0)
        assert log.read_text() == "done\n"

    def test_timeout_stops_the_container(self, tmp_path, monkeypatch):
        stopped = []
        real_run = subprocess.run

        def fake_run(cmd, **kw):
            if cmd[:2] == ["podman", "stop"]:
                stopped.append(cmd)
                return MagicMock(returncode=0)
            return real_run(cmd, **kw)

        monkeypatch.setattr("agent_pod.container.runner.subprocess.run", fake_run)
        code, timed_out = _run_task(["sleep", "1.5"], "inst", tmp_path / "log", 1)
        assert (code, timed_out) == (124, True)
        assert stopped == [["podman", "stop", "-t", "10", "--ignore", "inst"]]


class TestSelinuxLabels:
    """Bind mounts get a shared SELinux label, except host-wide paths, which must not be
    relabelled: then the container runs unlabelled instead."""

    def _command(self, monkeypatch, home, mounts):
        monkeypatch.setenv("HOME", str(home))
        return _podman_command(
            agent_name="claude",
            config=get_agent_config("claude"),
            instance_name="i",
            session="s",
            use_bash=False,
            extra_args=[],
            env={},
            mounts=mounts,
        )

    def test_user_paths_are_relabelled_shared(self, monkeypatch, tmp_path):
        home = tmp_path / "home"
        mounts = [
            Mount(home / "projects" / "x", "/repo", "rw", "repo"),
            Mount(home / ".config" / "app.json", "/app.json", "ro", "file"),
            Mount(tmp_path / "out", "/out", "rw", "state"),
        ]
        cmd = self._command(monkeypatch, home, mounts)
        assert f"{home / 'projects' / 'x'}:/repo:rw,z" in cmd
        assert f"{home / '.config' / 'app.json'}:/app.json:ro,z" in cmd
        assert f"{tmp_path / 'out'}:/out:rw,z" in cmd
        assert "label=disable" not in cmd

    @pytest.mark.parametrize("protected", ["home", "home-parent", "/", "/etc/hosts", "/usr/share"])
    def test_host_wide_path_is_not_relabelled(self, monkeypatch, tmp_path, protected):
        home = tmp_path / "home"
        host = {"home": home, "home-parent": tmp_path}.get(protected, Path(protected))
        mounts = [
            Mount(home / "repo", "/repo", "rw", "repo"),
            Mount(host, "/mnt/host", "ro", "file"),
        ]
        cmd = self._command(monkeypatch, home, mounts)
        assert cmd[cmd.index("--security-opt") + 1] == "label=disable"
        assert f"{host}:/mnt/host:ro" in cmd
        assert f"{home / 'repo'}:/repo:rw,z" in cmd

    def test_symlink_into_nix_store_is_not_relabelled(self, monkeypatch, tmp_path):
        link = tmp_path / "home" / ".gitconfig"
        link.parent.mkdir()
        link.symlink_to("/nix/store/abc-gitconfig")
        cmd = self._command(monkeypatch, tmp_path / "home", [Mount(link, "/g", "ro", "file")])
        assert "label=disable" in cmd
        assert f"{link}:/g:ro" in cmd

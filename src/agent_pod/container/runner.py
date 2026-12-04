"""Container runner logic."""

import logging
import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from agent_pod.config import get_effective_agent_config, get_global_user_config, get_user_config
from agent_pod.config.loader import CONFIG_NAME
from agent_pod.container.builder import build_image, ensure_egress_image, image_exists
from agent_pod.container.cleanup import cleanup_stale_container, container_running
from agent_pod.container.egress import (
    DENIED_DIR_CONTAINER,
    DENIED_LOG_CONTAINER,
    PROXY_ENV_NAMES,
    Egress,
    agent_network_args,
    denied_summary,
    network_summary,
    proxy_env,
    read_denied,
    start_egress,
    stop_egress,
    sweep_orphan_egress,
)
from agent_pod.container.loop import final_exit_code, next_task, stop_reason, total_usage
from agent_pod.container.merge import (
    MERGE_DIR,
    MERGE_FILE,
    MergeError,
    advance,
    base_of,
    changed_files,
    hold_reason,
    merge_exit_code,
    merge_message,
    merge_policy,
    queue_lock,
    rev,
    squash,
    tree,
)
from agent_pod.container.review import (
    OUT_CONTAINER,
    REVIEW_CONTAINER,
    REVIEW_DIR,
    REVIEW_FILE,
    ReviewDirs,
    locked_down,
    merge_base,
    prepare_bundle,
    read_findings,
    review_exit_code,
    review_status,
    review_task,
)
from agent_pod.container.risk import (
    RISK_DIR,
    RISK_FILE,
    RiskError,
    committed_config,
    read_answer,
    risk_rules,
    risk_task,
)
from agent_pod.container.run_result import (
    OUTPUT_LOG,
    RESULT_FILE,
    TASK_CONTAINER,
    TASK_FILE,
    TIMEOUT_EXIT_CODE,
    DeniedEntry,
    MergeResult,
    MergeStatus,
    ReviewResult,
    ReviewStatus,
    RiskMatch,
    RiskResult,
    RoundResult,
    RunResult,
    StopReason,
    VerifyResult,
    branch_results,
    merge_denials,
    now,
    parse_usage,
    run_dir_for,
    stamp,
    status_for,
    substitute_task,
)
from agent_pod.container.session_repo import (
    HOST_GITDIR_CONTAINER,
    SESSION_REPO_CONTAINER,
    EphemeralRepo,
    ExportWatcher,
    SessionRecord,
    audit_host_git,
    entrypoint_env,
    finish_session,
    legacy_branch_exists,
    prepare_session,
    recover_orphan_sessions,
    session_dir_for,
    sidecar_name,
    start_sidecar,
)
from agent_pod.container.verify import (
    NO_COMMANDS,
    VERIFY_LOG,
    VerifyError,
    branch_sha,
    run_verify,
    verify_dir_for,
    verify_exit_code,
)
from agent_pod.skills import load_skill
from agent_pod.types import (
    SHARED_STATE_DIR,
    STATE_DIR,
    AgentConfig,
    FileMount,
    MergeConfig,
    ProfileConfig,
    ReviewConfig,
    RiskConfig,
    Tier,
    expand_host_path,
    parse_duration,
)
from agent_pod.utils.names import get_instance_name, valid_session_name

logger = logging.getLogger(__name__)

# Reserved `source` values for content agent-pod generates at runtime rather than
# mounting from the host. Used by `files` entries in the agent configs.
BUILTIN_INSTRUCTIONS = "builtin:instructions"
BUILTIN_EPHEMERAL_GIT_WORKFLOW = "builtin:ephemeral-git-workflow"
BUILTIN_AGENT_POD_CONFIG = "builtin:agent-pod-config"

# `builtin:` ids that mount a bundled skill, mapped to the skill's directory
# name under `agent_pod/skills/` (its SKILL.md is what gets mounted).
BUILTIN_SKILLS = {
    BUILTIN_EPHEMERAL_GIT_WORKFLOW: "ephemeral-git-workflow",
    BUILTIN_AGENT_POD_CONFIG: "agent-pod-config",
}

# Env vars whose name looks like a credential are treated as secrets.
SECRET_ENV_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)", re.IGNORECASE)

BASE_STATE_DIR = Path.home() / STATE_DIR
# A launch's generated instructions, in its session state dir (dot-prefixed: not a session).
SESSION_INSTRUCTIONS = ".instructions.md"

# Container paths shared by every agent (not per-agent configurable).
GITCONFIG_CONTAINER = "/root/.gitconfig"
CONTEXTS_CONTAINER_DIR = "/root/.config/agent/contexts"

# opencode writes a $schema-only skeleton (possibly with trailing comma) as its
# default; treat as empty so seeding replaces it with the host config.
_SCHEMA_ONLY_RE = re.compile(r'^\{\s*"\$schema"\s*:\s*"[^"]*"\s*,?\s*\}$')


@dataclass(frozen=True)
class Mount:
    """A host path mounted into the container, or a container-private tmpfs.

    `host_path` is what podman actually mounts; `source` is the host path shown
    to users when it differs (e.g. a credential file copied into the session
    state dir, whose original lives elsewhere on the host).
    """

    host_path: Path | None
    container_path: str
    mode: str  # "rw", "ro", or "" for tmpfs
    kind: str  # repo|file|context|instructions|state|credential|gitconfig|tmpfs
    source: Path | None = None
    secret: bool = False
    tmpfs: bool = False
    description: str | None = None
    shared: bool = False


# Kernel-capability posture granted to the sandbox container. The runner passes
# no `--cap-*` or host-network flags, so these are podman's defaults; keep in
# sync with `_podman_command` so `ap plan` stays truthful. Network egress is
# per-config (see container/egress.py).
SANDBOX_HOST_NETWORK = False
SANDBOX_CAPABILITIES = "default"  # "default" (no drop) | "drop_all"


def _is_placeholder(content: str) -> bool:
    stripped = content.strip()
    return stripped == "" or stripped == "{}" or _SCHEMA_ONLY_RE.match(stripped) is not None


def _seed_source(entry: FileMount, settings_file: Path | None) -> Path | None:
    """The host path a writable state file is seeded from on first run."""
    # A caller-supplied settings file overrides the host seed for new sessions.
    if entry.name == "settings.json" and settings_file is not None and settings_file.exists():
        return settings_file
    if entry.source is None or not entry.seed:
        return None
    return expand_host_path(entry.source)


def _ensure_state_file(file_path: Path, seed_src: Path | None) -> None:
    is_placeholder = file_path.exists() and _is_placeholder(file_path.read_text())
    if file_path.exists() and not is_placeholder:
        return
    if seed_src is not None and seed_src.exists():
        shutil.copy2(seed_src, file_path)
        return
    if file_path.exists() and is_placeholder:
        return
    if file_path.suffix == ".json":
        file_path.write_text("{}\n")
    else:
        file_path.touch()


def shared_state_dir(agent_name: str) -> Path:
    """Host dir holding an agent's `shared: true` state, common to all sessions."""
    return BASE_STATE_DIR / agent_name / SHARED_STATE_DIR


def _state_root(agent_name: str, agent_host_dir: Path, entry: FileMount) -> Path:
    return shared_state_dir(agent_name) if entry.shared else agent_host_dir


def _warn_missing(entry: FileMount, host: Path) -> None:
    if not entry.optional:
        logger.warning("%s: source not found, skipping: %s", entry.name, host)


_GITCONFIG_SAFE = "[safe]\n\tdirectory = *\n"
_GITCONFIG_DEFAULT_USER = "[user]\n\tname = AI Agent\n\temail = agent@localhost\n"


def _git_global_get(key: str, env: Mapping[str, str]) -> str | None:
    """Resolved global git value for `key` on the host; None if unset."""
    try:
        out = subprocess.run(
            ["git", "config", "--global", "--get", key],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return out or None


def _git_user_block(env: Mapping[str, str] | None = None) -> str:
    """Host's global git identity as a `[user]` block; default when unset.

    Read through `git config` (not the raw file) so `[include]`d identity is
    picked up too. The seeded `.gitconfig` is bind-mounted into the container,
    where `git config --global` cannot rewrite it (rename onto a mounted file
    is EBUSY), so the identity must already be present for ephemeral commits.
    """
    env = {**os.environ, **(env or {})}
    email = _git_global_get("user.email", env)
    if email is None:
        return _GITCONFIG_DEFAULT_USER
    name = _git_global_get("user.name", env)
    block = ["[user]"]
    if name:
        block.append(f"\tname = {name}")
    block.append(f"\temail = {email}")
    return "\n".join(block) + "\n"


def _gitconfig_seed() -> str:
    return _GITCONFIG_SAFE + "\n" + _git_user_block()


def _mainline_branch(cwd: Path) -> str | None:
    """The local mainline branch ('main', else 'master'); None if neither exists.

    None means "don't prune": without a mainline to compare against we never
    delete a session branch.
    """
    for name in ("main", "master"):
        try:
            result = subprocess.run(
                ["git", "-C", str(cwd), "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"],
                capture_output=True,
                text=True,
            )
        except (subprocess.CalledProcessError, FileNotFoundError):
            return None
        if result.returncode == 0:
            return name
    return None


def _delete_noop_branch(cwd: Path, branch: str, mainline: str) -> bool:
    """Delete `branch` when its tip is an ancestor of `mainline`; True if deleted."""
    try:
        contained = subprocess.run(
            ["git", "-C", str(cwd), "merge-base", "--is-ancestor", branch, mainline],
            capture_output=True,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False
    if contained.returncode != 0:
        return False
    deleted = subprocess.run(
        ["git", "-C", str(cwd), "branch", "-D", branch], capture_output=True, text=True
    )
    return deleted.returncode == 0


def prune_matching_branch(cwd: Path, branch: str) -> bool:
    """Delete `branch` when it adds no commits to the mainline.

    A branch whose tip is an ancestor of the mainline carries no work beyond it
    (never committed, or its commits were folded back), so it's a no-op session
    branch safe to drop; branches with unique commits stay for review.
    """
    mainline = _mainline_branch(cwd)
    if mainline is None:
        return False
    return _delete_noop_branch(cwd, branch, mainline)


def tidy_noop_branches(cwd: Path) -> int:
    """Prune leftover `agent/*` branches that add nothing to the mainline.

    Sweeps what a crashed or legacy session never pruned on close. A branch
    checked out in a host worktree is untouched (`branch -D` refuses it); a live
    session's exported copy may go, but its sidecar re-exports any new work.
    Returns the number of branches deleted.
    """
    mainline = _mainline_branch(cwd)
    if mainline is None:
        return 0
    try:
        out = subprocess.run(
            [
                "git",
                "-C",
                str(cwd),
                "for-each-ref",
                "--format=%(refname:short)",
                "refs/heads/agent/",
            ],
            capture_output=True,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return 0
    return sum(_delete_noop_branch(cwd, branch, mainline) for branch in out.stdout.splitlines())


def _git_head_commit(cwd: Path) -> str | None:
    """The repo's current HEAD commit id; None outside a repo or on an unborn HEAD."""
    try:
        out = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return out or None


def repo_workspace(
    *, ephemeral: bool, cwd: Path, state_dir: Path, namespace: str, worktree: str
) -> EphemeralRepo | None:
    """The ephemeral git exposure for this run, if any.

    Ephemeral mode mounts `.git` read-only and gives the container its own
    session repo (under `state_dir`), whose `<namespace>/main` branch is checked
    out at `worktree` (a subfolder of /sandbox), forked from the current host
    HEAD. Falls back to the direct /sandbox mount when `ephemeral` is off, cwd
    isn't a git repo, or the repo has no commits yet.
    """
    if not ephemeral or not (cwd / ".git").is_dir():
        return None
    base = _git_head_commit(cwd)
    if base is None:
        return None
    return EphemeralRepo(
        host_gitdir=cwd / ".git",
        session_dir=session_dir_for(state_dir, cwd),
        namespace=namespace,
        base=base,
        worktree=worktree,
    )


def egress_log_dir(agent_host_dir: Path) -> Path:
    """Where the egress proxy writes its denial log (dot-prefixed: not a session)."""
    return agent_host_dir / ".egress"


def agent_state_dir(agent_name: str, session: str) -> Path:
    """Host state dir for an agent session: `<state>/<agent>[/<session>]`."""
    return BASE_STATE_DIR / (agent_name if session == "default" else f"{agent_name}/{session}")


def ensure_host_paths(
    agent_name: str,
    config: AgentConfig,
    session: str = "default",
    settings_file: Path | None = None,
) -> Path:
    agent_host_dir = agent_state_dir(agent_name, session)
    agent_host_dir.mkdir(parents=True, exist_ok=True)

    gitconfig = agent_host_dir / ".gitconfig"
    if not gitconfig.exists():
        gitconfig.write_text(_gitconfig_seed())

    for entry in config.writable_state:
        path = _state_root(agent_name, agent_host_dir, entry) / entry.name
        if entry.effective_type == "dir":
            path.mkdir(parents=True, exist_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        _ensure_state_file(path, _seed_source(entry, settings_file))

    return agent_host_dir


def _instructions_content(
    mounted_skills: Mapping[str, str],
    context_entries: list[FileMount],
    config: AgentConfig,
    mounts: list[Mount],
    env: Mapping[str, str],
    headless: bool = False,
    review: bool = False,
) -> str:
    """The generated AGENTS.md: the bundled skill conventions plus the sandbox's grants.

    The agent reads the same launch screen `ap plan` shows, so it understands
    what it can touch: mounts (with secrets flagged), forwarded env vars with
    their descriptions, and the network posture. `mounted_skills` maps a
    `builtin:` skill id to the container path it was mounted at.
    """
    lines = ["# Agent instructions", ""]
    lines.extend(
        [
            "## Environment",
            "",
            "You are running in an isolated container sandbox for this task, and not on the "
            "host machine. The rest of this file and any further context describe the "
            "environment: the working tree you act in, the files and secrets you can access, "
            "network, and environment variables.",
            "",
        ]
    )
    if config.prompt:
        lines.extend(["## Instructions", "", config.prompt, ""])
    if review:
        lines.extend(
            [
                "## Review",
                "",
                "You are running unattended to assess another agent's change: nobody will "
                "answer questions. The code is read-only and nothing you change is kept; your "
                f"only output is the file your prompt describes, in `{OUT_CONTAINER}`.",
                "",
            ]
        )
    if headless:
        lines.extend(
            [
                "## Headless task",
                "",
                "You are running unattended: nobody will answer questions or approve "
                "anything until you finish. Your task is your prompt, and is also in "
                f"`{TASK_CONTAINER}`. Work only on that task; where it is ambiguous, make "
                "a reasonable choice and say so in your final message. Commit all work "
                "before finishing — uncommitted work is lost. End with a short summary of "
                "what you did and anything left undone.",
                "",
            ]
        )
    git_skill = mounted_skills.get(BUILTIN_EPHEMERAL_GIT_WORKFLOW)
    if git_skill and not review:
        lines.extend(
            [
                "## Version control",
                "",
                "Follow the `ephemeral-git-workflow` skill for all code change operations.",
                f"Load it with `read {git_skill}` before any code changes; it covers"
                " the commit flow and working conventions.",
            ]
        )
    config_skill = mounted_skills.get(BUILTIN_AGENT_POD_CONFIG)
    if config_skill:
        lines.extend(
            [
                "## Configuring this sandbox",
                "",
                "Follow the `agent-pod-config` skill when creating or editing a"
                " `.agent-pod.yaml` file (mounts, profiles, passthrough env vars, nix"
                f" packages). Load it with `read {config_skill}` before changing that config.",
            ]
        )
    if context_entries:
        lines.extend(["## Context files", ""])
        for entry in context_entries:
            lines.append(f"@{CONTEXTS_CONTAINER_DIR}/{entry.name}")

    host_net = "enabled" if SANDBOX_HOST_NETWORK else "disabled"
    lines.extend(["", "## Sandbox access", "", "### Network", ""])
    lines.extend(network_summary(config))
    lines.extend(["", f"Host network: {host_net}."])
    if config.network.mode == "allowlist":
        lines.extend(
            [
                "",
                "There is no DNS and no direct route out, so tools must use the HTTP(S) "
                "proxy (`HTTPS_PROXY` is set). A blocked request fails with "
                "`403 Blocked by agent-pod: ...` (some clients, like curl without "
                "`-v`, show only the 403), and every refusal is listed in "
                f"`{DENIED_LOG_CONTAINER}`. If a network call fails, check that file "
                "first. To allow a host, follow the `agent-pod-config` skill (network "
                "section): add it to `network.allow` in `.agent-pod.yaml`, which takes "
                "effect next session, or ask the user.",
            ]
        )
    lines.append("")

    lines.extend(["### Installed tools", ""])
    lines.append("- the agent CLI, `bash`, `git` — always in the image")
    if config.flake.extra_packages:
        tools = ", ".join(f"`{p}`" for p in config.flake.extra_packages)
        lines.append(f"- {tools} — from `extra_packages`")
    lines.append("- nothing else is guaranteed — check `command -v <tool>` before relying on it")

    lines.extend(["### Files & secrets", ""])
    listed = [
        m for m in mounts if not m.tmpfs and m.kind not in ("gitconfig", "instructions", "skill")
    ]
    for mount in listed:
        word = "read/write" if mount.mode == "rw" else "read-only"
        secret = " [secret]" if mount.secret else ""
        suffix = f" — {mount.description}" if mount.description else ""
        lines.append(f"- {mount.container_path} — {word}{secret}{suffix}")
    if not listed:
        lines.append("- (none)")

    lines.extend(["", "### Environment variables", ""])
    for entry in config.passthrough_envs:
        secret = " [secret]" if SECRET_ENV_RE.search(entry.name) else ""
        status = "" if entry.name in env else " (not set — not forwarded)"
        lines.append(f"- {entry.name}{secret} — {entry.description}{status}")
    if not config.passthrough_envs:
        lines.append("- (none — no environment variables are forwarded)")

    lines.append("")
    return "\n".join(lines)


def build_mounts(
    *,
    agent_name: str,
    config: AgentConfig,
    cwd: Path,
    agent_host_dir: Path,
    prompts_dir: Path,
    ephemeral_repo: EphemeralRepo | None = None,
    env: Mapping[str, str] | None = None,
    task_file: Path | None = None,
    review_dirs: ReviewDirs | None = None,
    instructions_file: Path | None = None,
) -> list[Mount]:
    """Assemble every host mount and tmpfs the agent will get.

    The generated instructions are written to `instructions_file` (default: the
    preview copy in `prompts_dir`). A launch must pass a file of its own session:
    the mount is a live view, so a shared file would let every new launch rewrite
    the instructions of sessions already running.

    With `review_dirs` the workspace is the review's exported tree, read-only,
    plus its bundle (read-only) and out dir (the reviewer's only writable output).

    Shared by the runner (which turns these into podman -v/--tmpfs args) and the
    `ap plan` preview, so the plan always reflects what will actually run. The
    sandbox's `files` are mounted in list order, so a directory entry placed
    before a file entry nested inside it wins for the exact path (e.g. the host
    skills dir before the runner-authoritative ephemeral-git-workflow SKILL.md). Context
    (`context: true`) files are read-only entries also referenced in the
    generated instructions and passed to pi as `@<path>` args.
    """
    mounts: list[Mount] = []
    mounted_skills: dict[str, str] = {}
    context_entries = [
        e for e in config.files if e.context and e.source and expand_host_path(e.source).exists()
    ]

    if ephemeral_repo is not None:
        # The host .git is only read; commits land in the session's own repo and
        # reach the host via the export sidecar. Uncommitted work never leaves.
        mounts.append(
            Mount(
                host_path=ephemeral_repo.host_gitdir,
                container_path=HOST_GITDIR_CONTAINER,
                mode="ro",
                kind="repo",
                description="Your repository (.git)",
            )
        )
        mounts.append(
            Mount(
                host_path=ephemeral_repo.session_repo,
                container_path=SESSION_REPO_CONTAINER,
                mode="rw",
                kind="repo",
                description=f"Session repo; {ephemeral_repo.namespace}/* branches are exported "
                "to the host",
            )
        )
    elif review_dirs is not None:
        mounts += [
            Mount(
                host_path=review_dirs.src,
                container_path="/sandbox",
                mode="ro",
                kind="repo",
                description="The code under review (read-only)",
            ),
            Mount(
                host_path=review_dirs.bundle,
                container_path=REVIEW_CONTAINER,
                mode="ro",
                kind="review",
                description="Review bundle: diff, task, verify result",
            ),
            Mount(
                host_path=review_dirs.out,
                container_path=OUT_CONTAINER,
                mode="rw",
                kind="out",
                description="Your findings go here",
            ),
        ]
    else:
        mounts.append(
            Mount(
                host_path=cwd,
                container_path="/sandbox",
                mode="rw",
                kind="repo",
                description="Your repository",
            )
        )

    for entry in config.files:
        container_path = config.file_container_path(entry)
        if entry.context:
            host = expand_host_path(entry.source) if entry.source else None
            if host is None or not host.exists():
                if host is not None:
                    _warn_missing(entry, host)
                continue
            mounts.append(
                Mount(
                    host_path=host,
                    container_path=f"{CONTEXTS_CONTAINER_DIR}/{entry.name}",
                    mode="ro",
                    kind="context",
                    description=entry.description,
                )
            )
            continue
        if entry.source == BUILTIN_INSTRUCTIONS:
            # Generated after the full mount list is assembled, so it can describe
            # the whole sandbox (mounts, env vars, network).
            continue
        if entry.source in BUILTIN_SKILLS:
            # The ephemeral git-workflow skill only applies when the container owns
            # the worktree (its whole point is that only commits reach the host);
            # mounting it with the tree mounted directly would dictate a flow that
            # does not exist. Other bundled skills apply in every run.
            if entry.source == BUILTIN_EPHEMERAL_GIT_WORKFLOW and ephemeral_repo is None:
                continue
            skill_name = BUILTIN_SKILLS[entry.source]
            prompts_dir.mkdir(parents=True, exist_ok=True)
            host = prompts_dir / f"{skill_name}.md"
            host.write_text(load_skill(skill_name))
            mounted_skills[entry.source] = container_path
            mounts.append(
                Mount(
                    host_path=host,
                    container_path=container_path,
                    mode="ro",
                    kind="skill",
                    description=entry.description,
                )
            )
            continue

        host = expand_host_path(entry.source) if entry.source else None

        if entry.permissions == "ro":
            if host is None or not host.exists():
                if host is not None:
                    _warn_missing(entry, host)
                continue
            mounts.append(
                Mount(
                    host_path=host,
                    container_path=container_path,
                    mode="ro",
                    kind="config",
                    description=entry.description,
                )
            )
            continue

        # Read/write.
        if entry.source is not None and not entry.seed:
            # A writable host path mounted directly (writes flow back to the host).
            rw_host = expand_host_path(entry.source)
            if not rw_host.exists():
                if entry.effective_type == "dir":
                    # Writable output dir (e.g. insights reports): create it so the
                    # mount isn't silently skipped on a fresh host.
                    rw_host.mkdir(parents=True, exist_ok=True)
                else:
                    _warn_missing(entry, rw_host)
                    continue
            mounts.append(
                Mount(
                    host_path=rw_host,
                    container_path=container_path,
                    mode="rw",
                    kind="config",
                    description=entry.description,
                    secret=entry.secret,
                )
            )
            continue

        # Writable state: seeded from the host (or empty), mounted from the state dir.
        state_path = _state_root(agent_name, agent_host_dir, entry) / entry.name
        seed_host = expand_host_path(entry.source) if entry.seed and entry.source else None
        mounts.append(
            Mount(
                host_path=state_path,
                container_path=container_path,
                mode="rw",
                kind="credential" if entry.secret else "state",
                source=seed_host,
                secret=entry.secret,
                description=entry.description,
                shared=entry.shared,
            )
        )

    mounts.append(
        Mount(
            host_path=agent_host_dir / ".gitconfig",
            container_path=GITCONFIG_CONTAINER,
            mode="rw",
            kind="gitconfig",
        )
    )

    if task_file is not None:
        mounts.append(
            Mount(
                host_path=task_file,
                container_path=TASK_CONTAINER,
                mode="ro",
                kind="task",
                description="the headless task",
            )
        )

    if config.network.mode == "allowlist":
        mounts.append(
            Mount(
                host_path=egress_log_dir(agent_host_dir),
                container_path=DENIED_DIR_CONTAINER,
                mode="ro",
                kind="egress",
                description="egress proxy refusals (denied.log)",
            )
        )

    for container_path, mount_options in config.tmpfs_mounts.items():
        mounts.append(
            Mount(
                host_path=None,
                container_path=f"{container_path}:{mount_options}",
                mode="",
                kind="tmpfs",
                tmpfs=True,
            )
        )

    instructions_entry = next((e for e in config.files if e.source == BUILTIN_INSTRUCTIONS), None)
    if instructions_entry is not None:
        host = instructions_file or prompts_dir / f"{agent_name}-instructions.md"
        host.parent.mkdir(parents=True, exist_ok=True)
        host.write_text(
            _instructions_content(
                mounted_skills,
                context_entries,
                config,
                mounts,
                os.environ if env is None else env,
                headless=task_file is not None,
                review=review_dirs is not None,
            )
        )
        mounts.append(
            Mount(
                host_path=host,
                container_path=config.file_container_path(instructions_entry),
                mode="ro",
                kind="instructions",
                description=instructions_entry.description,
            )
        )

    return _finalize_mounts(mounts)


def _finalize_mounts(mounts: list[Mount]) -> list[Mount]:
    """Resolve same-path and nested-path conflicts before handing to podman.

    - Last mount for a container path wins, kept at its first-appearance
      position, so podman never gets two -v flags for one destination and
      `ap plan` shows the mount that actually takes effect.
    - A nested mount under a directory we own (writable session state) is
      folded into that directory instead of bind-mounting file-under-dir:
      crun cannot create a mount point *inside* a bind-mounted directory whose
      source lacks the nested path (e.g. `…/skills/ephemeral-git-workflow/SKILL.md` after the
      skills profile replaces `…/skills` with a rw state dir). Folding the
      nested content into the on-disk state dir keeps the agent seeing it — the
      nested (builtin) version wins for the exact path, as before — without the
      conflicting bind.
    - Shared state dirs outlive sessions, so per-session mounts nested in one
      must stay real mounts rather than be folded in: their mount points are
      created in the shared dir up front instead. A nested mount whose host path
      already is that spot in the shared dir is dropped — binding a file over
      itself would only make the agent's atomic renames fail with EBUSY.
    """
    unique: dict[str, Mount] = {}
    for mount in mounts:
        unique[mount.container_path] = mount
    ordered = list(unique.values())
    owned_dirs = [m for m in ordered if m.host_path and m.kind in ("state", "credential")]
    shared_dirs = [m for m in owned_dirs if m.shared]
    result = []
    for mount in ordered:
        shared_parent = _nested_under_owned_dir(mount, shared_dirs)
        if shared_parent is not None:
            spot = _nested_host_path(mount, shared_parent)
            if mount.host_path == spot:
                continue
            _create_mount_point(mount, spot)
            result.append(mount)
            continue
        parent = _nested_under_owned_dir(mount, owned_dirs)
        if parent is not None and mount.host_path and Path(mount.host_path).exists():
            _fold_mount_into_dir(mount, parent)
            continue
        result.append(mount)
    return result


def _nested_under_owned_dir(mount: Mount, owned_dirs: list[Mount]) -> Mount | None:
    """Return the owned directory mount this mount nests under, if any."""
    if not mount.container_path:
        return None
    for owned in owned_dirs:
        if owned is mount:
            continue
        base = owned.container_path.rstrip("/")
        if base and mount.container_path.startswith(base + "/"):
            return owned
    return None


def _nested_host_path(mount: Mount, parent: Mount) -> Path:
    """Where `mount`'s container path lands inside `parent`'s host dir."""
    assert parent.host_path is not None
    rel = mount.container_path[len(parent.container_path.rstrip("/")) :].lstrip("/")
    return Path(parent.host_path) / rel


def _create_mount_point(mount: Mount, spot: Path) -> None:
    """Pre-create `mount`'s mount point so crun needn't create it in a bind mount."""
    if mount.tmpfs or mount.host_path is None:
        return
    try:
        if Path(mount.host_path).is_dir():
            spot.mkdir(parents=True, exist_ok=True)
            return
        spot.parent.mkdir(parents=True, exist_ok=True)
        spot.touch(exist_ok=True)
    except OSError:
        pass  # plan preview must not crash; a runtime error would surface anyway


def _fold_mount_into_dir(mount: Mount, parent: Mount) -> None:
    assert mount.host_path is not None
    dest = _nested_host_path(mount, parent)
    src = Path(mount.host_path)
    try:
        if src.is_dir():
            shutil.copytree(src, dest, dirs_exist_ok=True)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
    except OSError:
        pass  # plan preview must not crash; a runtime error would surface anyway


@dataclass(frozen=True)
class ResolvedRun:
    """The effective config and mounts for an agent run."""

    config: AgentConfig
    ephemeral_repo: EphemeralRepo | None
    mounts: list[Mount]
    state_dir: Path


def resolve_run(
    *,
    agent_name: str,
    session: str,
    profile: str,
    cwd: Path,
    user_cfg: ProfileConfig | None = None,
    context_files: list[FileMount] | None = None,
    ephemeral: bool = True,
    env: Mapping[str, str] | None = None,
    settings_file: Path | None = None,
    prepare_state: bool = False,
    task_file: Path | None = None,
    review_dirs: ReviewDirs | None = None,
) -> ResolvedRun:
    """Resolve a run's effective config, state dir, ephemeral repo, and mounts.

    Shared by the runner and `ap plan` so the preview cannot drift from what
    actually runs. `prepare_state` creates and seeds the host state dir (the
    runner); `ap plan` leaves the filesystem untouched.
    """
    config = get_effective_agent_config(agent_name, user_cfg)
    if user_cfg is not None:
        ephemeral = bool(user_cfg.ephemeral)
    # Profile `context_files` are just additional `files` entries; append them so
    # mounts, instructions, and pi args all derive from one list.
    if context_files:
        config = config.model_copy(update={"files": [*config.files, *context_files]})

    host_dir = (
        ensure_host_paths(agent_name, config, session, settings_file)
        if prepare_state
        else agent_state_dir(agent_name, session)
    )

    ephemeral_repo = repo_workspace(
        ephemeral=ephemeral,
        cwd=cwd,
        state_dir=host_dir,
        namespace=f"agent/{profile}/{session}",
        worktree=f"/sandbox/{get_instance_name(config, session)}",
    )
    mounts = build_mounts(
        agent_name=agent_name,
        config=config,
        cwd=cwd,
        agent_host_dir=host_dir,
        prompts_dir=BASE_STATE_DIR / "prompts",
        ephemeral_repo=ephemeral_repo,
        env=env,
        task_file=task_file,
        review_dirs=review_dirs,
        instructions_file=host_dir / SESSION_INSTRUCTIONS if prepare_state else None,
    )
    return ResolvedRun(
        config=config, ephemeral_repo=ephemeral_repo, mounts=mounts, state_dir=host_dir
    )


def resource_args(config: AgentConfig) -> list[str]:
    limits = config.resources
    args = []
    if limits.cpus is not None:
        args += ["--cpus", f"{limits.cpus:g}"]
    if limits.memory is not None:
        args += ["--memory", limits.memory]
    if limits.pids is not None:
        args += ["--pids-limit", str(limits.pids)]
    return args


def resources_summary(config: AgentConfig) -> str:
    args = resource_args(config)
    return " ".join(args) if args else "podman defaults — no limits"


def missing_passthrough_envs(config: AgentConfig, env: Mapping[str, str]) -> list[str]:
    """Declared `passthrough_envs` names that aren't set in `env`."""
    return [entry.name for entry in config.passthrough_envs if entry.name not in env]


# Relabelling these for SELinux would change what other host programs may
# access (podman refuses some outright); the Nix store is read-only.
NO_RELABEL_DIRS = tuple(
    Path(p) for p in ("/usr", "/etc", "/nix", "/bin", "/sbin", "/lib", "/lib64", "/boot")
)


def relabel_safe(host_path: Path, home: Path) -> bool:
    """Whether podman may relabel `host_path` (`:z`) without touching host-wide trees.

    Symlinks are resolved: a home-manager dotfile points into /nix/store.
    """
    path = host_path.resolve()
    if home.resolve().is_relative_to(path):
        return False
    return not any(path.is_relative_to(d) for d in NO_RELABEL_DIRS)


def _podman_command(
    *,
    agent_name: str,
    config: AgentConfig,
    instance_name: str,
    session: str,
    use_bash: bool,
    extra_args: list[str],
    env: Mapping[str, str],
    mounts: list[Mount],
    internal_env: Mapping[str, str] | None = None,
    network_args: list[str] | None = None,
    tty: bool = True,
) -> list[str]:
    cmd = [
        "podman",
        "run",
        "--rm",
        *(["-it"] if tty else []),
        # A real init as PID 1: it reaps orphaned processes (e.g. git's detached
        # auto-maintenance), which the agent CLI as PID 1 never does, so a long
        # session can't fill the pids limit with zombies.
        "--init",
        "--stop-timeout",
        "0",
        "--pull=never",
        "--name",
        instance_name,
        "-w",
        # Podman rejects a workdir that doesn't exist in the container yet, and
        # the ephemeral worktree path is created by the entrypoint only after
        # startup; the entrypoint `cd`s into it itself. /sandbox always exists.
        "/sandbox",
    ]

    cmd += network_args or []
    cmd += resource_args(config)

    if use_bash:
        cmd += ["--entrypoint", "bash"]

    unlabelled = [m for m in mounts if m.host_path and not relabel_safe(m.host_path, Path.home())]
    if unlabelled:
        cmd += ["--security-opt", "label=disable"]

    for mount in mounts:
        if mount.tmpfs:
            cmd += ["--tmpfs", mount.container_path]
            continue
        label = "" if mount in unlabelled else ",z"
        cmd += ["-v", f"{mount.host_path}:{mount.container_path}:{mount.mode}{label}"]

    for device in config.devices:
        cmd += ["--device", device]

    for entry in config.passthrough_envs:
        if entry.name in env:
            cmd += ["-e", entry.name]

    for env_key, env_value in (internal_env or {}).items():
        cmd += ["-e", f"{env_key}={env_value}"]

    cmd.append(config.image_tag)

    # pi loads `@<file>` args into the message: one per context file mount.
    if agent_name == "pi" and not use_bash:
        at_args = [f"@{m.container_path}" for m in mounts if m.kind == "context"]
        if at_args:
            extra_args = at_args + extra_args

    if not use_bash:
        cmd += extra_args

    return cmd


def run_agent(
    agent_name: str,
    extra_args: list[str],
    use_bash: bool = False,
    session: str = "default",
    profile: str = "default",
    context_files: list[FileMount] | None = None,
    settings_file: Path | None = None,
    ephemeral: bool = True,
    user_cfg: ProfileConfig | None = None,
    task: str | None = None,
    timeout: str | None = None,
    verify: bool = False,
    rounds: int | None = None,
    review: bool = False,
    merge: bool = False,
) -> None:
    """Launch an agent under a profile's effective config.

    `user_cfg` is the resolved config (top-level defaults + active profile
    overrides, see UserConfig.effective); when given it drives the agent config
    (passthrough envs, tmpfs, flake, file mounts...) and `ephemeral`. With
    `task`, the agent runs it unattended (no TTY, output to the run folder's
    log, killed after `timeout` or the config's `task_timeout`), and a
    `result.json` is written; the exit code is the agent's, or 124 on timeout.
    With `verify` too, a successful task's branch is then verified (see
    `run_verify`); while it fails, the session is resumed with the failures as
    its next task, up to `rounds` (default `verify.rounds`) rounds in all, and
    the last round's verify sets the exit code. With `review` too, a passing
    verify is followed by an agent review (see `run_review`) whose blocker/major
    findings are fed back the same way, and only an approval exits 0. With
    `merge` too, a passing run's risk is assessed and, if its tier allows, the
    change lands on the mainline (see `run_merge`); the merge sets the exit code.
    """
    config = get_effective_agent_config(agent_name, user_cfg)
    if task is not None and not config.headless.args:
        print(f"Error: agent '{agent_name}' has no headless mode for --task.", file=sys.stderr)
        raise SystemExit(2)
    if verify and not config.verify.commands:
        print(f"Error: {NO_COMMANDS}.", file=sys.stderr)
        raise SystemExit(2)
    if review and not verify:
        print("Error: --review runs after --verify; add --verify.", file=sys.stderr)
        raise SystemExit(2)
    if merge and not verify:
        print("Error: --merge runs after --verify; add --verify.", file=sys.stderr)
        raise SystemExit(2)
    reviewer = resolve_reviewer(config.review) if review else None
    configured_only = not (review or merge)
    risk = risk_setup(Path.cwd(), config.review, configured_only) if verify else None

    missing = missing_passthrough_envs(config, os.environ)
    if missing:
        print(
            "Error: passthrough env var(s) not set in this shell: "
            f"{', '.join(missing)}. Set them or remove them from `passthrough_envs`.",
            file=sys.stderr,
        )
        raise SystemExit(2)

    if not valid_session_name(session):
        print(
            f"Error: invalid session name {session!r}: must be a plain name without "
            "path separators, dot segments, or whitespace.",
            file=sys.stderr,
        )
        raise SystemExit(2)

    instance_name = get_instance_name(config, session)

    if container_running(instance_name):
        print(
            f"Error: a session is already running as container '{instance_name}'. Stop it"
            f" first (e.g. `ap sessions {agent_name} --rm {session}`) before relaunching.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    if settings_file is not None and not settings_file.exists():
        logger.warning("settings file not found, falling back to default seed: %s", settings_file)
        settings_file = None

    launch = Launch(
        agent_name=agent_name,
        extra_args=extra_args,
        use_bash=use_bash,
        session=session,
        profile=profile,
        context_files=context_files,
        settings_file=settings_file,
        ephemeral=ephemeral,
        user_cfg=user_cfg,
        instance_name=instance_name,
        cwd=Path.cwd(),
        verify=verify,
    )
    if task is None:
        _launch(launch)
        return

    started = now()
    run = TaskRun(
        dir=run_dir_for(agent_state_dir(agent_name, session), started),
        started=started,
        timeout_s=parse_duration(timeout or config.task_timeout),
        rounds_max=(rounds or config.verify.rounds) if verify else 1,
    )
    reason: StopReason | None = None
    round_task = task
    try:
        for round_no in range(1, run.rounds_max + 1):
            _launch(launch, run, round_task, round_no)
            last = run.rounds[-1]
            verified = last.status == "ok" and last.verify and last.verify.status == "passed"
            if reviewer is not None and verified and run.repo is not None:
                last.review = run_review(
                    reviewer=reviewer,
                    cwd=launch.cwd,
                    branch=run.repo.branch,
                    base=run.repo.base,
                    task=task,
                    verify=last.verify,
                    dirs=ReviewDirs(run.dir / f"review-{round_no}"),
                    session=session,
                    log_path=run.dir / OUTPUT_LOG,
                    header=f"\n=== agent-pod: review (round {round_no}) ===\n",
                )
            reason = stop_reason(last, run.rounds_max, review) if verify else None
            if reason is not None or last.verify is None:
                break
            round_task = next_task(task, last, run.dir / VERIFY_LOG, round_no + 1, run.rounds_max)
        if risk is not None and reason in ("passed", "approved") and run.repo is not None:
            run.risk = run_risk(
                setup=risk,
                cwd=launch.cwd,
                branch=run.repo.branch,
                base=run.repo.base,
                task=task,
                verify=run.rounds[-1].verify,
                dirs=ReviewDirs(run.dir / "risk"),
                session=session,
                log_path=run.dir / OUTPUT_LOG,
                header="\n=== agent-pod: risk ===\n",
            )
        if merge and run.risk is not None and run.repo is not None:
            run.merge = run_merge(
                config=config,
                cwd=launch.cwd,
                branch=run.repo.branch,
                risk=run.risk,
                verified=run.rounds[-1].verify,
                out_dir=run.dir / "merge",
                instance=instance_name,
            )
    finally:
        if run.rounds:
            _write_result(run, launch, reason)
    if run.merge is not None:
        raise SystemExit(merge_exit_code(run.merge))
    raise SystemExit(final_exit_code(run.rounds[-1]))


@dataclass(frozen=True)
class Launch:
    """Everything one container launch of `run_agent` needs, fixed across rounds."""

    agent_name: str
    extra_args: list[str]
    use_bash: bool
    session: str
    profile: str
    context_files: list[FileMount] | None
    settings_file: Path | None
    ephemeral: bool
    user_cfg: ProfileConfig | None
    instance_name: str
    cwd: Path
    verify: bool


@dataclass
class TaskRun:
    """A headless run's folder and the rounds recorded in it so far."""

    dir: Path
    started: datetime
    timeout_s: int
    rounds_max: int
    rounds: list[RoundResult] = field(default_factory=list)
    repo: EphemeralRepo | None = None
    risk: RiskResult | None = None
    merge: MergeResult | None = None


def _round_task_file(run: TaskRun, round_no: int) -> Path:
    return run.dir / (TASK_FILE if round_no == 1 else f"task-{round_no}.md")


def _launch(
    launch: Launch, run: TaskRun | None = None, task: str | None = None, round_no: int = 1
) -> None:
    """One container launch: interactive (exits via SystemExit) or one round of `run`."""
    agent_name, session, cwd = launch.agent_name, launch.session, launch.cwd
    instance_name = launch.instance_name
    # Work from sessions of this repo whose `ap` died before importing it, and
    # egress proxies/networks whose session's `ap` died before removing them.
    recover_orphan_sessions(cwd, BASE_STATE_DIR)
    sweep_orphan_egress(container_running)
    cleanup_stale_container(instance_name)

    # Leftover agent branches from crashed or legacy sessions accumulate; sweep
    # no-op ones before launching.
    tidy_noop_branches(cwd)

    config = get_effective_agent_config(agent_name, launch.user_cfg)
    build_image(agent_name, config, launch.settings_file)
    if config.network.mode == "allowlist":
        ensure_egress_image()

    started = now()
    task_file = _round_task_file(run, round_no) if run is not None else None

    # Assemble the run exactly as `ap plan` previews it: effective config,
    # per-session state (created + seeded), ephemeral git exposure, and mounts.
    resolved = resolve_run(
        agent_name=agent_name,
        session=session,
        profile=launch.profile,
        cwd=cwd,
        user_cfg=launch.user_cfg,
        context_files=launch.context_files,
        ephemeral=launch.ephemeral,
        settings_file=launch.settings_file,
        prepare_state=True,
        task_file=task_file,
    )
    config = resolved.config
    ephemeral_repo = resolved.ephemeral_repo
    internal_env = entrypoint_env(ephemeral_repo) if ephemeral_repo is not None else {}
    if ephemeral_repo is not None and legacy_branch_exists(cwd, ephemeral_repo.namespace):
        print(
            f"Error: branch '{ephemeral_repo.namespace}' (from an older agent-pod) blocks this "
            f"session's '{ephemeral_repo.namespace}/*' branches. Merge or rename it first, e.g. "
            f"`git branch -m {ephemeral_repo.namespace} {ephemeral_repo.namespace}-old`.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if launch.verify and ephemeral_repo is None:
        print(
            "Error: --verify needs an ephemeral session (a git repo, not --no-ephemeral).",
            file=sys.stderr,
        )
        raise SystemExit(2)
    mounts = resolved.mounts

    # Launch screen: the same truthful preview `ap plan` renders, built from the
    # exact mounts + envs just handed to podman, so the operator sees what the
    # sandbox can touch before the agent takes over the terminal. Imported here
    # (not at module scope) because plan.py imports from this module.
    from agent_pod.plan import EnvVar, Plan, build_envs, color_enabled, render_plan

    allowlist = config.network.mode == "allowlist"
    envs = build_envs(config, os.environ)
    internal_names = [*internal_env, *(PROXY_ENV_NAMES if allowlist else ())]
    envs = [EnvVar(name=key, forwarded=False, internal=True) for key in internal_names] + envs

    plan = Plan(
        agent=agent_name,
        session=session,
        mounts=mounts,
        envs=envs,
        export_namespace=ephemeral_repo.namespace if ephemeral_repo else None,
        network=network_summary(config),
        resources=resources_summary(config),
    )
    if round_no == 1:
        # A task's stdout is for its own output; ap's messages go to stderr.
        print(render_plan(plan, color=color_enabled()), file=sys.stderr if task else sys.stdout)

    egress: Egress | None = None
    if allowlist:
        egress = start_egress(
            instance_name, config.allowed_hosts, egress_log_dir(resolved.state_dir)
        )
        internal_env = {**internal_env, **proxy_env(egress)}
    extra_args = launch.extra_args
    if task is not None:
        internal_env = {**internal_env, **config.headless.env}
        headless_args = (round_no > 1 and config.headless.continue_args) or config.headless.args
        extra_args = substitute_task(headless_args, task) + extra_args

    command = _podman_command(
        agent_name=agent_name,
        config=config,
        instance_name=instance_name,
        session=session,
        use_bash=launch.use_bash,
        extra_args=extra_args,
        env=os.environ,
        mounts=mounts,
        internal_env=internal_env or None,
        network_args=agent_network_args(config.network.mode, egress),
        tty=task is None,
    )

    watcher = None
    if ephemeral_repo is not None:
        audit_host_git(cwd, BASE_STATE_DIR)
        prepare_session(
            ephemeral_repo,
            SessionRecord(
                repo=cwd.resolve(),
                namespace=ephemeral_repo.namespace,
                base=ephemeral_repo.base,
                image_tag=config.image_tag,
                instance=instance_name,
            ),
        )
        cleanup_stale_container(sidecar_name(instance_name))
        if start_sidecar(config.image_tag, instance_name, ephemeral_repo):
            watcher = ExportWatcher(cwd, ephemeral_repo).start()

    outcome: tuple[int, bool] | None = None
    log_start = 0
    if run is not None and task_file is not None and task is not None:
        # Created only now, so every run folder ends up with a result.json.
        run.dir.mkdir(parents=True, exist_ok=True)
        run.repo = ephemeral_repo
        task_file.write_text(task)
        log = run.dir / OUTPUT_LOG
        if round_no > 1:
            with open(log, "a") as handle:
                handle.write(f"\n=== agent-pod: round {round_no}/{run.rounds_max} ===\n")
        log_start = log.stat().st_size if log.exists() else 0
        print(
            f"Task running as session '{session}'; follow it with `ap logs {session} -f`."
            if round_no == 1
            else f"Round {round_no}/{run.rounds_max}: resuming session '{session}' with the "
            "verify failures.",
            file=sys.stderr,
        )
    try:
        if run is None:
            _run_podman(command, instance_name)
        else:
            outcome = _run_task(command, instance_name, run.dir / OUTPUT_LOG, run.timeout_s)
    except FileNotFoundError:
        print("Error: 'podman' executable was not found on your PATH.", file=sys.stderr)
        sys.exit(1)
    except Exception as execution_error:
        print(f"Error: Failed to execute podman command: {execution_error}", file=sys.stderr)
        sys.exit(1)
    finally:
        if ephemeral_repo is not None:
            finish_session(cwd, instance_name, ephemeral_repo, watcher)
        if egress is not None:
            _finish_egress(egress)
        verified = None
        succeeded = outcome == (0, False)
        if launch.verify and succeeded and run is not None and ephemeral_repo is not None:
            verified = run_verify(
                config=config,
                cwd=cwd,
                branch=ephemeral_repo.branch,
                out_dir=run.dir,
                instance=instance_name,
                resource_args=resource_args(config),
            )
        if run is not None and task_file is not None:
            run.rounds.append(
                _round_result(
                    run, round_no, task_file, started, log_start, outcome, egress, verified
                )
            )


def _round_result(
    run: TaskRun,
    round_no: int,
    task_file: Path,
    started: datetime,
    log_start: int,
    outcome: tuple[int, bool] | None,
    egress: Egress | None,
    verified: VerifyResult | None,
) -> RoundResult:
    """What the host observed about one round of a task run (finished or interrupted)."""
    ended = now()
    exit_code, timed_out = outcome if outcome is not None else (None, False)
    log = run.dir / OUTPUT_LOG
    log_text = log.read_bytes()[log_start:].decode(errors="replace") if log.exists() else ""
    return RoundResult(
        round=round_no,
        status=status_for(exit_code, timed_out),
        exit_code=exit_code,
        started=started,
        ended=ended,
        duration_s=round((ended - started).total_seconds(), 1),
        task_file=str(task_file),
        egress_denied=[
            DeniedEntry(kind=d.kind, host=d.host, count=d.count)
            for d in (read_denied(egress.log_dir) if egress is not None else [])
        ],
        usage=parse_usage(log_text),
        verify=verified,
    )


def _write_result(run: TaskRun, launch: Launch, reason: StopReason | None) -> None:
    """Record what the host observed about a finished (or interrupted) task run."""
    ended = now()
    last = run.rounds[-1]
    result = RunResult(
        status=last.status,
        exit_code=last.exit_code,
        agent=launch.agent_name,
        profile=launch.profile,
        session=launch.session,
        started=run.started,
        ended=ended,
        duration_s=round((ended - run.started).total_seconds(), 1),
        timeout_s=run.timeout_s,
        task_file=str(run.dir / TASK_FILE),
        log_file=str(run.dir / OUTPUT_LOG),
        branches=(
            branch_results(launch.cwd, run.repo.namespace, run.repo.base)
            if run.repo is not None
            else {}
        ),
        egress_denied=merge_denials([r.egress_denied for r in run.rounds]),
        usage=total_usage([r.usage for r in run.rounds]),
        verify=last.verify,
        review=last.review,
        risk=run.risk,
        merge=run.merge,
        rounds=run.rounds,
        stop_reason=reason,
    )
    (run.dir / RESULT_FILE).write_text(result.model_dump_json(indent=2) + "\n")
    branches = ", ".join(f"{b} (+{r.commits})" for b, r in result.branches.items()) or "none"
    print(
        f"Task {result.status} (exit {last.exit_code}) in {result.duration_s:.0f}s; "
        f"branches: {branches}",
        file=sys.stderr,
    )
    if last.verify is not None or reason is not None:
        verify_status = last.verify.status if last.verify is not None else "not run"
        print(
            f"Verify {verify_status} after {len(run.rounds)}/{run.rounds_max} round(s) ({reason})",
            file=sys.stderr,
        )
    if last.review is not None:
        print(_review_line(last.review), file=sys.stderr)
    if run.risk is not None:
        print(_risk_line(run.risk), file=sys.stderr)
    if run.merge is not None:
        print(_merge_line(run.merge), file=sys.stderr)
    print(f"Result: {run.dir / RESULT_FILE}", file=sys.stderr)


def _finish_egress(egress: Egress) -> None:
    """Remove the session's proxy and network, then report what it refused."""
    previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGHUP, signal.SIGTERM)}
    try:
        stop_egress(egress)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    for line in denied_summary(read_denied(egress.log_dir)):
        print(line, file=sys.stderr)


def _run_podman(command: list[str], instance_name: str) -> None:
    """Run podman, force-removing the container if the terminal is torn down.

    `podman run --rm -it` removes the container only when it exits on its own.
    When the terminal goes away — e.g. a zellij pane running the agent is closed
    — a TUI agent such as opencode can leave a background server process behind,
    which keeps the container alive and consuming memory; `--rm` never fires.
    Trapping SIGHUP here lets agent-pod force-stop and remove the container in
    that case instead of relying on podman to notice the terminal is gone.
    """
    logger.debug("podman: %s", " ".join(command))
    proc = subprocess.Popen(command)
    with _removed_on_hangup(instance_name):
        proc.wait()
    raise SystemExit(proc.returncode or 0)


def _run_task(
    command: list[str], instance_name: str, log_path: Path, timeout_s: int
) -> tuple[int, bool]:
    """Run a headless task with output to `log_path`; (exit code, timed out).

    No TTY and no stdin. After `timeout_s` (0: no limit) the container gets 10s
    to stop before it's killed, and the exit code is 124.
    """
    logger.debug("podman: %s", " ".join(command))
    with open(log_path, "ab") as log, _removed_on_hangup(instance_name):
        proc = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT
        )
        try:
            return proc.wait(timeout=timeout_s or None), False
        except subprocess.TimeoutExpired:
            subprocess.run(
                ["podman", "stop", "-t", "10", "--ignore", instance_name],
                capture_output=True,
                timeout=60,
            )
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            return TIMEOUT_EXIT_CODE, True


@contextmanager
def _removed_on_hangup(instance_name: str) -> Iterator[None]:
    """Force-remove the container if the terminal hangs up or ap is terminated."""

    def _force_remove(signum: int, frame) -> None:
        subprocess.run(
            ["podman", "stop", "-t", "0", "--ignore", instance_name],
            capture_output=True,
            text=True,
            timeout=15,
        )
        subprocess.run(
            ["podman", "rm", "-f", "--ignore", instance_name],
            capture_output=True,
            text=True,
            timeout=15,
        )
        sys.exit(128 + signum)

    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, _force_remove)
    try:
        yield
    finally:
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, signal.SIG_DFL)


def verify_branch(
    agent_name: str, session: str, branch: str, user_cfg: ProfileConfig | None = None
) -> None:
    """`ap verify`: run the profile's checks on `branch`; exits with the verify result."""
    config = get_effective_agent_config(agent_name, user_cfg)
    _require_verify(config, agent_name)
    sweep_orphan_egress(container_running)
    result = run_verify(
        config=config,
        cwd=Path.cwd(),
        branch=branch,
        out_dir=verify_dir_for(agent_state_dir(agent_name, session)),
        instance=get_instance_name(config, session),
        resource_args=resource_args(config),
    )
    raise SystemExit(verify_exit_code(result))


def _require_verify(config: AgentConfig, agent_name: str) -> None:
    """Exit 2 unless `config` has verify commands and its image is built."""
    if not config.verify.commands:
        print(f"Error: {NO_COMMANDS}.", file=sys.stderr)
        raise SystemExit(2)
    if not image_exists(config.image_tag):
        print(
            f"Error: image '{config.image_tag}' not found; build it with `ap build {agent_name}`.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if config.network.mode == "allowlist":
        ensure_egress_image()


@dataclass(frozen=True)
class Assessor:
    """A locked-down agent that judges a branch (see `locked_down`): a reviewer or risk."""

    kind: str  # "review" | "risk": its session suffix, `<session>-<kind>`
    profile: str
    agent: str
    user_cfg: ProfileConfig
    timeout_s: int


def resolve_assessor(kind: str, profile_name: str, timeout: str, key: str) -> Assessor:
    """The configured profile for `kind`, or exit 2 naming the config to add."""
    user = get_user_config()
    if profile_name not in user.profiles:
        print(
            f"Error: the {key} profile '{profile_name}' isn't defined. Add it to "
            f".agent-pod.yaml, e.g.\n\nprofiles:\n  {profile_name}:\n    agent: claude\n"
            "    extra_args: [--model, claude-opus-5-5]\n",
            file=sys.stderr,
        )
        raise SystemExit(2)
    profile = locked_down(user.effective(profile_name))
    agent = profile.agent
    if agent is None or not get_effective_agent_config(agent, profile).headless.args:
        print(
            f"Error: the {key} profile '{profile_name}' needs an `agent` with a headless "
            "mode (claude, pi or opencode).",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return Assessor(kind, profile_name, agent, profile, parse_duration(timeout))


def resolve_reviewer(review: ReviewConfig) -> Assessor:
    return resolve_assessor("review", review.profile, review.timeout, "review")


@dataclass(frozen=True)
class RiskSetup:
    """The rules (from the mainline + global config) and who judges them."""

    rules: RiskConfig
    source: str
    error: str | None  # the rules can't be read: the tier is high without an assessment
    assessor: Assessor


def risk_setup(cwd: Path, review: ReviewConfig, configured_only: bool = False) -> RiskSetup | None:
    """Load the risk rules and resolve their assessor (exit 2 if its profile is missing).

    `configured_only`: None when no `risk:` block is configured anywhere.
    """
    try:
        rules, source = load_risk_rules(cwd)
        error = None
    except RiskError as problem:
        rules, source, error = RiskConfig(), "invalid", str(problem)
    if configured_only and source == "none":
        return None
    profile = rules.profile or review.profile
    assessor = resolve_assessor("risk", profile, rules.timeout, "risk")
    return RiskSetup(rules, source, error, assessor)


@dataclass
class Assessment:
    """What the host observed of one locked-down run; `error` when it never ran."""

    sha: str | None = None
    base: str | None = None
    exit_code: int | None = None
    timed_out: bool = False
    egress_denied: list[DeniedEntry] = field(default_factory=list)
    error: str | None = None


def _assess(
    *,
    assessor: Assessor,
    cwd: Path,
    branch: str,
    base: str | None,
    task: str | None,
    verify: VerifyResult | None,
    dirs: ReviewDirs,
    session: str,
    log_path: Path,
    header: str,
    prompt: Callable[[str, str], str],
) -> Assessment:
    """Run `assessor` on `branch` with `prompt(base, sha)`; its answer is left in `dirs.out`."""
    seen = Assessment()
    try:
        seen.sha = branch_sha(cwd, branch)
        seen.base = base or merge_base(cwd, seen.sha)
        if seen.base is None:
            seen.error = f"no merge base between HEAD and {branch}"
            return seen
        prepare_bundle(cwd, dirs, seen.base, seen.sha, task, verify)
    except VerifyError as error:
        seen.error = str(error)
        return seen

    asession = f"{session}-{assessor.kind}"
    config = get_effective_agent_config(assessor.agent, assessor.user_cfg)
    instance_name = get_instance_name(config, asession)
    if container_running(instance_name):
        seen.error = f"already running as '{instance_name}'"
        return seen
    cleanup_stale_container(instance_name)
    if not image_exists(config.image_tag):
        build_image(assessor.agent, config, None)
    ensure_egress_image()
    resolved = resolve_run(
        agent_name=assessor.agent,
        session=asession,
        profile=assessor.profile,
        cwd=cwd,
        user_cfg=assessor.user_cfg,
        prepare_state=True,
        review_dirs=dirs,
    )
    config = resolved.config
    egress = start_egress(instance_name, config.allowed_hosts, egress_log_dir(resolved.state_dir))
    command = _podman_command(
        agent_name=assessor.agent,
        config=config,
        instance_name=instance_name,
        session=asession,
        use_bash=False,
        extra_args=substitute_task(config.headless.args, prompt(seen.base, seen.sha))
        + (assessor.user_cfg.extra_args or []),
        env=os.environ,
        mounts=resolved.mounts,
        internal_env={**proxy_env(egress), **config.headless.env},
        network_args=agent_network_args("allowlist", egress),
        tty=False,
    )
    print(
        f"{assessor.kind.capitalize()} by {assessor.agent} (profile '{assessor.profile}') "
        f"of {branch} …",
        file=sys.stderr,
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a") as log:
        log.write(header)
    try:
        seen.exit_code, seen.timed_out = _run_task(
            command, instance_name, log_path, assessor.timeout_s
        )
    finally:
        _finish_egress(egress)
        shutil.rmtree(dirs.src, ignore_errors=True)
        denied = read_denied(egress.log_dir)
        seen.egress_denied = [DeniedEntry(kind=d.kind, host=d.host, count=d.count) for d in denied]
    return seen


def _review_line(review: ReviewResult) -> str:
    counts: dict[str, int] = {}
    for finding in review.findings.findings if review.findings else []:
        counts[finding.severity] = counts.get(finding.severity, 0) + 1
    found = ", ".join(f"{n} {severity}" for severity, n in counts.items()) or "no findings"
    detail = f": {review.message}" if review.message else ""
    return f"Review {review.status} ({found}){detail}"


def run_review(
    *,
    reviewer: Assessor,
    cwd: Path,
    branch: str,
    base: str | None,
    task: str | None,
    verify: VerifyResult | None,
    dirs: ReviewDirs,
    session: str,
    log_path: Path,
    header: str = "",
) -> ReviewResult:
    """Review `branch` with the reviewer profile; review.json goes to `dirs.root`."""
    started = now()
    seen = _assess(
        assessor=reviewer,
        cwd=cwd,
        branch=branch,
        base=base,
        task=task,
        verify=verify,
        dirs=dirs,
        session=session,
        log_path=log_path,
        header=header,
        prompt=lambda base, sha: review_task(branch, base, sha),
    )
    findings, problem = None, seen.error
    if seen.error is None:
        findings, problem = (
            (None, "the review timed out") if seen.timed_out else read_findings(dirs.out)
        )
    status: ReviewStatus = "error" if seen.error else review_status(findings, seen.timed_out)
    ended = now()
    review = ReviewResult(
        status=status,
        branch=branch,
        sha=seen.sha,
        started=started,
        ended=ended,
        duration_s=round((ended - started).total_seconds(), 1),
        timeout_s=reviewer.timeout_s,
        agent=reviewer.agent,
        profile=reviewer.profile,
        exit_code=seen.exit_code,
        findings=findings,
        message=problem,
        egress_denied=seen.egress_denied,
    )
    dirs.root.mkdir(parents=True, exist_ok=True)
    (dirs.root / REVIEW_FILE).write_text(review.model_dump_json(indent=2) + "\n")
    print(_review_line(review), file=sys.stderr)
    return review


def _risk_line(risk: RiskResult) -> str:
    cited = "; ".join(f"rule {m.rule}: {m.text}" for m in risk.matched)
    detail = f" ({cited})" if cited else ""
    problem = f" — {risk.message}" if risk.message else ""
    return f"Risk {risk.tier}{detail}{problem}"


def _mainline_config(cwd: Path) -> tuple[str | None, dict | None]:
    """(mainline branch, its committed .agent-pod.yaml); RiskError if unreadable."""
    mainline = _mainline_branch(cwd)
    return mainline, committed_config(cwd, mainline) if mainline else None


def load_risk_rules(cwd: Path) -> tuple[RiskConfig, str]:
    """The risk rules from the global config and the mainline's committed config.

    Raises:
        RiskError: If either can't be read.
    """
    global_cfg = get_global_user_config()
    mainline, main_config = _mainline_config(cwd)
    sources = [f"{mainline}:{CONFIG_NAME}"] if main_config is not None else []
    if global_cfg.risk is not None:
        sources.insert(0, "global config")
    rules = risk_rules(
        global_cfg.risk.model_dump(exclude_unset=True) if global_cfg.risk else None, main_config
    )
    return rules, " + ".join(sources) or "none"


def run_risk(
    *,
    setup: RiskSetup,
    cwd: Path,
    branch: str,
    base: str | None,
    task: str | None,
    verify: VerifyResult | None,
    dirs: ReviewDirs,
    session: str,
    log_path: Path,
    header: str = "",
) -> RiskResult:
    """Assess `branch`'s risk; risk-result.json goes to `dirs.root`. Unusable → high."""
    started = now()
    assessor, rules = setup.assessor, setup.rules
    seen = Assessment(error=setup.error)
    tier: Tier = "high"
    rationale: str | None = None
    matched: list[RiskMatch] = []
    try:
        if seen.error is None:
            seen = _assess(
                assessor=assessor,
                cwd=cwd,
                branch=branch,
                base=base,
                task=task,
                verify=verify,
                dirs=dirs,
                session=session,
                log_path=log_path,
                header=header,
                prompt=lambda base, sha: risk_task(rules, branch, base, sha),
            )
        if seen.error is None and seen.timed_out:
            seen.error = "the assessment timed out"
        if seen.error is None:
            tier, rationale, matched = read_answer(dirs.out, rules)
    except RiskError as error:
        seen.error = str(error)
    ended = now()
    status = "timeout" if seen.timed_out else "error" if seen.error else "assessed"
    risk = RiskResult(
        status=status,
        tier="high" if seen.error else tier,
        branch=branch,
        sha=seen.sha,
        rules_source=setup.source,
        rationale=rationale,
        matched=matched,
        message=seen.error,
        agent=assessor.agent,
        profile=assessor.profile,
        started=started,
        ended=ended,
        duration_s=round((ended - started).total_seconds(), 1),
        timeout_s=assessor.timeout_s,
        exit_code=seen.exit_code,
        egress_denied=seen.egress_denied,
    )
    dirs.root.mkdir(parents=True, exist_ok=True)
    (dirs.root / RISK_FILE).write_text(risk.model_dump_json(indent=2) + "\n")
    print(_risk_line(risk), file=sys.stderr)
    return risk


def _assessor_out_dir(assessor: Assessor, session: str, kind_dir: str) -> Path:
    state = agent_state_dir(assessor.agent, f"{session}-{assessor.kind}")
    return state / kind_dir / stamp(now())


def review_branch(
    agent_name: str,
    session: str,
    branch: str,
    user_cfg: ProfileConfig | None = None,
    task: str | None = None,
) -> None:
    """`ap review`: review `branch` with the configured reviewer; exits with its result."""
    config = get_effective_agent_config(agent_name, user_cfg)
    reviewer = resolve_reviewer(config.review)
    sweep_orphan_egress(container_running)
    out_dir = _assessor_out_dir(reviewer, session, REVIEW_DIR)
    result = run_review(
        reviewer=reviewer,
        cwd=Path.cwd(),
        branch=branch,
        base=None,
        task=task,
        verify=None,
        dirs=ReviewDirs(out_dir),
        session=session,
        log_path=out_dir / OUTPUT_LOG,
    )
    print(f"Result: {out_dir / REVIEW_FILE}", file=sys.stderr)
    raise SystemExit(review_exit_code(result))


def risk_branch(
    agent_name: str,
    session: str,
    branch: str,
    user_cfg: ProfileConfig | None = None,
    task: str | None = None,
) -> RiskResult:
    """`ap risk`: assess `branch`'s risk with the configured assessor."""
    config = get_effective_agent_config(agent_name, user_cfg)
    setup = risk_setup(Path.cwd(), config.review)
    assert setup is not None
    sweep_orphan_egress(container_running)
    out_dir = _assessor_out_dir(setup.assessor, session, RISK_DIR)
    result = run_risk(
        setup=setup,
        cwd=Path.cwd(),
        branch=branch,
        base=None,
        task=task,
        verify=None,
        dirs=ReviewDirs(out_dir),
        session=session,
        log_path=out_dir / OUTPUT_LOG,
    )
    print(f"Result: {out_dir / RISK_FILE}", file=sys.stderr)
    return result


def load_merge_policy(cwd: Path) -> MergeConfig:
    """The merge policy from the global config and the mainline's committed config."""
    global_cfg = get_global_user_config()
    try:
        _, main_config = _mainline_config(cwd)
    except RiskError as error:
        raise MergeError(str(error)) from None
    global_merge = global_cfg.merge.model_dump(exclude_unset=True) if global_cfg.merge else None
    return merge_policy(global_merge, main_config)


def _merge_line(merge: MergeResult) -> str:
    commit = f" as {merge.commit[:12]}" if merge.status == "merged" and merge.commit else ""
    detail = f": {merge.message}" if merge.message else ""
    return f"Merge {merge.status} into {merge.target or '?'}{commit} (risk {merge.tier}){detail}"


@dataclass
class Landing:
    """How far one merge got: the last attempt's mainline tip, commit and verify."""

    attempts: int = 0
    onto: str | None = None
    commit: str | None = None
    verify: VerifyResult | None = None


def _land(
    *,
    config: AgentConfig,
    cwd: Path,
    branch: str,
    risk: RiskResult,
    verified: VerifyResult | None,
    out_dir: Path,
    instance: str,
    target: str | None,
    policy: MergeConfig,
    landing: Landing,
) -> tuple[MergeStatus, str | None]:
    """Squash, re-verify and fast-forward under the queue lock; (status, message)."""
    if target is None:
        raise MergeError("no main or master branch to merge into")
    if risk.status != "assessed" or risk.sha is None:
        return "held", f"the risk assessment is unusable ({risk.message or risk.status})"
    base = base_of(cwd, target, risk.sha)
    reason = hold_reason(risk.tier, policy.auto, changed_files(cwd, base, risk.sha))
    if reason is not None:
        return "held", reason
    message = merge_message(cwd, base, risk.sha, branch, risk.tier)
    with queue_lock(cwd):
        for attempt in range(1, policy.attempts + 1):
            landing.attempts = attempt
            landing.onto = rev(cwd, target)
            landing.commit = squash(cwd, landing.onto, risk.sha, message)
            if landing.commit is None:
                return "conflict", f"{branch} conflicts with {target} at {landing.onto[:12]}"
            already = (
                verified is not None
                and verified.status == "passed"
                and verified.sha == risk.sha
                and tree(cwd, landing.commit) == tree(cwd, risk.sha)
            )
            landing.verify = (
                verified
                if already
                else run_verify(
                    config=config,
                    cwd=cwd,
                    branch=branch,
                    out_dir=out_dir / f"verify-{attempt}",
                    instance=instance,
                    resource_args=resource_args(config),
                    sha=landing.commit,
                )
            )
            if landing.verify.status != "passed":
                return "verify_failed", f"verify {landing.verify.status} on top of {target}"
            if advance(cwd, target, landing.onto, landing.commit):
                return "merged", None
            print(f"merge: {target} moved; squashing again", file=sys.stderr)
    return "error", f"{target} kept moving: gave up after {policy.attempts} attempts"


def run_merge(
    *,
    config: AgentConfig,
    cwd: Path,
    branch: str,
    risk: RiskResult,
    verified: VerifyResult | None,
    out_dir: Path,
    instance: str,
) -> MergeResult:
    """Land the assessed commit on the mainline if its tier allows; merge.json → `out_dir`.

    `verified`: a passing verify of that commit, reused when squashing it onto the
    mainline leaves its tree unchanged.
    """
    started = now()
    target = _mainline_branch(cwd)
    landing = Landing()
    auto = "none"
    try:
        policy = load_merge_policy(cwd)
        auto = policy.auto
        status, message = _land(
            config=config,
            cwd=cwd,
            branch=branch,
            risk=risk,
            verified=verified,
            out_dir=out_dir,
            instance=instance,
            target=target,
            policy=policy,
            landing=landing,
        )
    except MergeError as error:
        status, message = "error", str(error)
    ended = now()
    result = MergeResult(
        status=status,
        branch=branch,
        source_sha=risk.sha,
        target=target,
        onto=landing.onto,
        commit=landing.commit,
        tier=risk.tier,
        auto=auto,
        attempts=landing.attempts,
        verify=landing.verify,
        message=message,
        started=started,
        ended=ended,
        duration_s=round((ended - started).total_seconds(), 1),
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / MERGE_FILE).write_text(result.model_dump_json(indent=2) + "\n")
    print(_merge_line(result), file=sys.stderr)
    return result


def merge_branch(
    agent_name: str,
    session: str,
    branch: str,
    user_cfg: ProfileConfig | None = None,
    task: str | None = None,
) -> None:
    """`ap merge`: assess `branch`'s risk and land it if the tier allows; exits with the merge."""
    config = get_effective_agent_config(agent_name, user_cfg)
    _require_verify(config, agent_name)
    cwd = Path.cwd()
    setup = risk_setup(cwd, config.review)
    assert setup is not None
    mainline = _mainline_branch(cwd)
    try:
        base = base_of(cwd, mainline, branch) if mainline else None
    except MergeError:
        base = None
    sweep_orphan_egress(container_running)
    out_dir = agent_state_dir(agent_name, session) / MERGE_DIR / stamp(now())
    risk = run_risk(
        setup=setup,
        cwd=cwd,
        branch=branch,
        base=base,
        task=task,
        verify=None,
        dirs=ReviewDirs(out_dir / "risk"),
        session=session,
        log_path=out_dir / OUTPUT_LOG,
    )
    result = run_merge(
        config=config,
        cwd=cwd,
        branch=branch,
        risk=risk,
        verified=None,
        out_dir=out_dir,
        instance=get_instance_name(config, session),
    )
    print(f"Result: {out_dir / MERGE_FILE}", file=sys.stderr)
    raise SystemExit(merge_exit_code(result))

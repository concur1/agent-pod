"""Container runner logic."""

import logging
import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from agent_pod.config import get_effective_agent_config
from agent_pod.container.builder import build_image, ensure_egress_image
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
from agent_pod.skills import load_skill
from agent_pod.types import (
    SHARED_STATE_DIR,
    STATE_DIR,
    AgentConfig,
    FileMount,
    ProfileConfig,
    expand_host_path,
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
    git_skill = mounted_skills.get(BUILTIN_EPHEMERAL_GIT_WORKFLOW)
    if git_skill:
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
) -> list[Mount]:
    """Assemble every host mount and tmpfs the agent will get.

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
        prompts_dir.mkdir(parents=True, exist_ok=True)
        host = prompts_dir / f"{agent_name}-instructions.md"
        host.write_text(
            _instructions_content(
                mounted_skills,
                context_entries,
                config,
                mounts,
                os.environ if env is None else env,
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
    ephemeral: bool = False,
    env: Mapping[str, str] | None = None,
    settings_file: Path | None = None,
    prepare_state: bool = False,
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
    )
    return ResolvedRun(
        config=config, ephemeral_repo=ephemeral_repo, mounts=mounts, state_dir=host_dir
    )


def missing_passthrough_envs(config: AgentConfig, env: Mapping[str, str]) -> list[str]:
    """Declared `passthrough_envs` names that aren't set in `env`."""
    return [entry.name for entry in config.passthrough_envs if entry.name not in env]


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
) -> list[str]:
    cmd = [
        "podman",
        "run",
        "--rm",
        "-it",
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

    if use_bash:
        cmd += ["--entrypoint", "bash"]

    for mount in mounts:
        if mount.tmpfs:
            cmd += ["--tmpfs", mount.container_path]
        else:
            cmd += ["-v", f"{mount.host_path}:{mount.container_path}:{mount.mode},z"]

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
    ephemeral: bool = False,
    user_cfg: ProfileConfig | None = None,
) -> None:
    """Launch an agent under a profile's effective config.

    `user_cfg` is the resolved config (top-level defaults + active profile
    overrides, see UserConfig.effective); when given it drives the agent config
    (passthrough envs, tmpfs, flake, file mounts...) and `ephemeral`.
    """
    config = get_effective_agent_config(agent_name, user_cfg)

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

    cwd = Path.cwd()
    # Work from sessions of this repo whose `ap` died before importing it, and
    # egress proxies/networks whose session's `ap` died before removing them.
    recover_orphan_sessions(cwd, BASE_STATE_DIR)
    sweep_orphan_egress(container_running)
    cleanup_stale_container(instance_name)

    # Leftover agent branches from crashed or legacy sessions accumulate; sweep
    # no-op ones before launching.
    tidy_noop_branches(cwd)

    build_image(agent_name, config, settings_file)
    if config.network.mode == "allowlist":
        ensure_egress_image()

    # Assemble the run exactly as `ap plan` previews it: effective config,
    # per-session state (created + seeded), ephemeral git exposure, and mounts.
    resolved = resolve_run(
        agent_name=agent_name,
        session=session,
        profile=profile,
        cwd=cwd,
        user_cfg=user_cfg,
        context_files=context_files,
        ephemeral=ephemeral,
        settings_file=settings_file,
        prepare_state=True,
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
    )
    print(render_plan(plan, color=color_enabled()))

    egress: Egress | None = None
    if allowlist:
        egress = start_egress(
            instance_name, config.allowed_hosts, egress_log_dir(resolved.state_dir)
        )
        internal_env = {**internal_env, **proxy_env(egress)}

    command = _podman_command(
        agent_name=agent_name,
        config=config,
        instance_name=instance_name,
        session=session,
        use_bash=use_bash,
        extra_args=extra_args,
        env=os.environ,
        mounts=mounts,
        internal_env=internal_env or None,
        network_args=agent_network_args(config.network.mode, egress),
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

    try:
        _run_podman(command, instance_name)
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
        proc.wait()
    finally:
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, signal.SIG_DFL)
    raise SystemExit(proc.returncode or 0)

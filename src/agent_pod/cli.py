"""Command-line interface for agent-pod."""

import argparse
import logging
import shutil
import subprocess
import sys
from pathlib import Path

from agent_pod.config import (
    get_all_agent_names,
    get_effective_agent_config,
    get_user_config,
)
from agent_pod.container import run_agent
from agent_pod.container.run_result import OUTPUT_LOG, RESULT_FILE, TASK_FILE, find_runs, follow
from agent_pod.container.runner import merge_branch, review_branch, risk_branch, verify_branch
from agent_pod.container.session_repo import sidecar_name
from agent_pod.container.verify import branch_profile_session, list_branches, session_branches
from agent_pod.log import configure_logging
from agent_pod.types import (
    DEFAULT_PROFILE,
    STATE_DIR,
    AgentConfig,
    FileMount,
    ProfileConfig,
    UserConfig,
    parse_duration,
)
from agent_pod.utils.names import get_instance_name, humanized_id, valid_session_name

logger = logging.getLogger(__name__)


def _split_double_dash(argv: list[str]) -> tuple[list[str], list[str] | None]:
    """Split at the first bare `--`; returns (before, after) or None if absent."""
    if "--" in argv:
        i = argv.index("--")
        return argv[:i], argv[i + 1 :]
    return argv, None


class _CliParser(argparse.ArgumentParser):
    """Treat a bare `--` as a hard separator for extra agent args.

    argparse otherwise feeds the tokens after `--` into the optional `profile`
    positional when none was given (`ap run --agent pi -- --flag` → profile
    "--flag"). Split before parsing and re-attach the tail as `extra_args`.
    """

    def parse_args(self, args=None, namespace=None):
        argv, tail = _split_double_dash(list(sys.argv[1:]) if args is None else args)
        ns = super().parse_args(argv, namespace)
        if tail is not None and hasattr(ns, "extra_args"):
            ns.extra_args = tail
        return ns


# Shared ``-v/--verbose`` flag, inherited by the top-level parser and every
# subparser so it works in any position (``ap -v run`` or ``ap run -v``).
_VERBOSE = _CliParser(add_help=False)
_VERBOSE.add_argument(
    "-v",
    "--verbose",
    action="store_true",
    help="Verbose output: DEBUG logs (subprocess commands, error tracebacks) to stderr.",
)


def _state_dir() -> Path:
    return Path.home() / STATE_DIR


def _valid_context_name(name: str) -> bool:
    """Whether `name` is safe as a context-file name: no separators/dot-segments/
    whitespace (they could escape the contexts dir or break the podman mount / @-reference).
    """
    if not name or name in {".", ".."}:
        return False
    return "/" not in name and "\\" not in name and not any(c.isspace() for c in name)


def _parse_context_files(context_file_args: list[str]) -> list[FileMount]:
    """Parse --context-file arguments into context FileMount entries.

    Each argument is HOST_PATH or HOST_PATH:NAME and becomes a `context: true`
    FileMount — the generic form of a context file (see types.FileMount.context).

    Raises:
        SystemExit: If a supplied name contains path separators, dot segments, or whitespace.
    """
    context_files = []
    for cf in context_file_args:
        if ":" in cf:
            host_path_str, name = cf.rsplit(":", 1)
        else:
            host_path_str = cf
            name = Path(cf).name
        if not _valid_context_name(name):
            print(
                f"Error: invalid --context-file name {name!r}: must be a plain file "
                "name without path separators, dot segments, or whitespace.",
                file=sys.stderr,
            )
            raise SystemExit(2)
        context_files.append(
            FileMount(
                source=str(Path(host_path_str).expanduser().resolve()),
                name=name,
                permissions="ro",
                context=True,
            )
        )
    return context_files


def _default_settings_path() -> str:
    return str(Path.home() / ".pi" / "settings.json")


def _resolve_agent(cli_agent: str | None, cfg: ProfileConfig, subcommand: str) -> str:
    """Return the agent for a subcommand: CLI arg wins, else the config default."""
    agent = cli_agent or cfg.agent
    if agent is None:
        print(
            f"Error: no agent given for '{subcommand}'. "
            "Pass one or set 'agent' in your user config.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if agent not in get_all_agent_names():
        print(
            f"Error: unknown agent '{agent}' for '{subcommand}'. "
            f"Available: {', '.join(get_all_agent_names())}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return agent


def _effective_user_config(
    user_cfg: UserConfig, cli_profile: str | None
) -> tuple[str, ProfileConfig]:
    """Resolve the active profile to its complete config.

    Returns (profile_name, effective_config). The profile is the positional
    `cli_profile`, else the config `profile`, else "default". The effective
    config is the top-level defaults applied to all configs, overlaid with the
    selected profile's per-key overrides (`files` appends after the top level) —
    see UserConfig.effective. It resolves into the concrete AgentConfig used by
    the runner, so any config option settable at the top level is settable per
    profile.
    """
    profile = cli_profile or user_cfg.profile or DEFAULT_PROFILE
    if profile != "default" and profile not in user_cfg.profiles:
        defined = ", ".join(sorted(user_cfg.profiles)) or "(none)"
        print(f"Error: unknown profile {profile!r}. Defined: {defined}", file=sys.stderr)
        raise SystemExit(2)
    if not valid_session_name(profile):
        print(
            f"Error: invalid profile name {profile!r}: must be a plain name without "
            "path separators, dot segments, or whitespace.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return profile, user_cfg.effective(profile)


def _resolve_target(
    args: argparse.Namespace, subcommand: str
) -> tuple[str, str, ProfileConfig, list[FileMount]]:
    """Resolve (profile, agent, effective config, context files) for a subcommand.

    Shared by `run`/`shell`/`plan`/`context`: CLI flags win over the effective
    (profile-resolved) config, then defaults.
    """
    user_cfg = get_user_config()
    profile, eff = _effective_user_config(user_cfg, args.profile)
    if args.ephemeral is not None:
        eff = eff.model_copy(update={"ephemeral": args.ephemeral})
    agent = _resolve_agent(args.agent, eff, subcommand)
    context_file_args = (
        args.context_file if args.context_file is not None else (eff.context_files or [])
    )
    return profile, agent, eff, _parse_context_files(context_file_args)


def _used_session_ids(agent_dir: Path) -> set[str]:
    """Session names already taken (state dirs), so fresh auto sessions don't collide."""
    if not agent_dir.is_dir():
        return set()
    return {d.name for d in agent_dir.iterdir() if d.is_dir()}


def _open_session_instances(base: str) -> list[str]:
    """Running container instances for this agent: `base` (default session) and
    `base-<session>`. Podman absence/failure counts as none, so `ap shell` still
    falls back to a fresh launch.
    """
    try:
        out = subprocess.run(
            ["podman", "ps", "--format", "{{.Names}}"], capture_output=True, text=True
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    prefix = f"{base}-"
    return sorted(n for n in out.splitlines() if n == base or n.startswith(prefix))


def _session_label(base: str, instance: str) -> str:
    return "default" if instance == base else instance[len(base) + 1 :]


def _select_session(instances: list[str], base: str) -> str:
    """Interactive numbered picker over the running session containers."""
    print("Open sessions:")
    for i, instance in enumerate(instances, 1):
        print(f"  {i}. {_session_label(base, instance)}")
    while True:
        try:
            choice = input("Select a session to shell into (Ctrl-C to abort): ").strip()
        except (EOFError, KeyboardInterrupt):
            raise SystemExit(130) from None
        if choice.isdigit() and 1 <= int(choice) <= len(instances):
            return instances[int(choice) - 1]
        sys.stderr.write(f"Pick a number between 1 and {len(instances)}.\n")


def _exec_shell(instance: str) -> int:
    """Attach an interactive bash to a running session container."""
    return subprocess.run(["podman", "exec", "-it", instance, "bash"]).returncode or 0


def _task_text(args: argparse.Namespace) -> str | None:
    """The headless task from `--task`/`--task-file`, validated; None when interactive."""
    task = getattr(args, "task", None)
    task_file = getattr(args, "task_file", None)
    if task_file is not None:
        try:
            task = Path(task_file).read_text()
        except OSError as error:
            print(f"Error: cannot read --task-file: {error}", file=sys.stderr)
            raise SystemExit(2) from None
    if task is not None and not task.strip():
        print("Error: the task is empty.", file=sys.stderr)
        raise SystemExit(2)
    rounds = getattr(args, "rounds", None)
    if (getattr(args, "verify", False) or rounds is not None) and task is None:
        print("Error: --verify/--rounds only apply to --task/--task-file runs.", file=sys.stderr)
        raise SystemExit(2)
    for flag in ("review", "merge"):
        if getattr(args, flag, False) and task is None:
            print(f"Error: --{flag} only applies to --task/--task-file runs.", file=sys.stderr)
            raise SystemExit(2)
    if rounds is not None and rounds < 1:
        print("Error: --rounds must be at least 1.", file=sys.stderr)
        raise SystemExit(2)
    timeout = getattr(args, "timeout", None)
    if timeout is not None:
        if task is None:
            print("Error: --timeout only applies to --task/--task-file runs.", file=sys.stderr)
            raise SystemExit(2)
        try:
            parse_duration(timeout)
        except ValueError as error:
            print(f"Error: --timeout: {error}", file=sys.stderr)
            raise SystemExit(2) from None
    return task


def _run(args: argparse.Namespace, use_bash: bool, label: str) -> None:
    task = _task_text(args)
    # First-time setup: if no user config exists on any level, walk the user
    # through generating one before launching the sandbox (never for an
    # unattended task, which can't answer it).
    from agent_pod.config.init import ensure_user_config

    if task is None:
        ensure_user_config(agent_hint=args.agent)
    profile, agent, eff, context_files = _resolve_target(args, label)
    # `ap shell`: attach to an already-open session instead of launching a fresh
    # container into an empty /sandbox worktree (which the bash entrypoint skips).
    if use_bash:
        base = get_effective_agent_config(agent, eff).container_name
        open_sessions = _open_session_instances(base)
        if open_sessions:
            instance = _select_session(open_sessions, base)
            print(f"Attaching to {instance} …")
            raise SystemExit(_exec_shell(instance))
    # CLI flags win over the config; unset flags fall back to the effective
    # (profile-resolved) config values, then to CLI defaults. Config extra_args
    # don't apply when dropping to a bash shell (the runner ignores them anyway).
    extra_args = [a for a in args.extra_args if a != "--"]
    if not extra_args and not use_bash:
        extra_args = eff.extra_args or []
    # The settings-file bake is pi-specific; other agents never read it, so only
    # resolve it (and warn about a missing file) for the pi agent.
    settings_file = (
        args.settings_file or eff.settings_file or _default_settings_path()
        if agent == "pi"
        else None
    )

    # Explicit --session/config session: persistent session name + isolated state.
    # Auto sessions get a fresh humanized id so each run gets its own branch/
    # worktree instead of reusing the profile's; dedupe against session state dirs.
    explicit_session = args.session or eff.session
    session = explicit_session or humanized_id(_used_session_ids(_state_dir() / agent))

    run_agent(
        agent,
        extra_args,
        use_bash=use_bash,
        session=session,
        profile=profile,
        context_files=context_files,
        settings_file=Path(settings_file).expanduser().resolve() if settings_file else None,
        user_cfg=eff,
        task=task,
        timeout=getattr(args, "timeout", None),
        verify=getattr(args, "verify", False) or getattr(args, "rounds", None) is not None,
        rounds=getattr(args, "rounds", None),
        review=getattr(args, "review", False),
        merge=getattr(args, "merge", False),
    )


def cmd_logs(args: argparse.Namespace) -> None:
    """`ap logs` — show (and with -f, follow) a headless task's output."""
    runs = find_runs(_state_dir(), args.agent, args.session)
    if not runs:
        which = f" for session '{args.session}'" if args.session else ""
        print(f"Error: no task runs found{which}.", file=sys.stderr)
        raise SystemExit(1)
    run = runs[-1]
    print(f"Run: {run}", file=sys.stderr)
    finished = (lambda: (run / RESULT_FILE).exists()) if args.follow else (lambda: True)
    try:
        follow(run / OUTPUT_LOG, finished, sys.stdout, raw=args.raw)
    except KeyboardInterrupt:
        raise SystemExit(130) from None


def _session_branch(cwd: Path, session: str) -> str:
    """The one `agent/<profile>/<session>/main` branch in the repo at `cwd`."""
    matches = session_branches(list_branches(cwd), session)
    if len(matches) == 1:
        return matches[0]
    if not matches:
        print(f"Error: no agent/<profile>/{session}/main branch in this repo.", file=sys.stderr)
    else:
        print(
            f"Error: session '{session}' has several branches: {', '.join(matches)}. "
            "Pick one with --branch.",
            file=sys.stderr,
        )
    raise SystemExit(2)


def cmd_verify(args: argparse.Namespace) -> None:
    """`ap verify` — run the profile's `verify.commands` on a session branch."""
    branch, session, eff, agent = _branch_target(args)
    verify_branch(agent, session, branch, eff)


def _branch_target(args: argparse.Namespace) -> tuple[str, str, ProfileConfig, str]:
    """(branch, session, effective config, agent) for `ap verify`/`ap review`."""
    if args.session is None and args.branch is None:
        print(f"Error: give a session or --branch to {args.subcommand}.", file=sys.stderr)
        raise SystemExit(2)
    branch = args.branch or _session_branch(Path.cwd(), args.session)
    profile, session = branch_profile_session(branch) or (None, "default")
    _, eff = _effective_user_config(get_user_config(), profile)
    return branch, session, eff, _resolve_agent(args.agent, eff, args.subcommand)


def _review_task(args: argparse.Namespace, session: str) -> str | None:
    """The task a change is judged against: --task-file, else the session's latest run."""
    if args.task_file is not None:
        return _task_text(args)
    runs = find_runs(_state_dir(), None, session)
    return (runs[-1] / TASK_FILE).read_text() if runs else None


def cmd_review(args: argparse.Namespace) -> None:
    """`ap review` — have the review profile's agent review a session branch."""
    branch, session, eff, agent = _branch_target(args)
    review_branch(agent, session, branch, eff, _review_task(args, session))


def cmd_risk(args: argparse.Namespace) -> None:
    """`ap risk` — the tier the risk assessor gives a session branch, on stdout."""
    branch, session, eff, agent = _branch_target(args)
    result = risk_branch(agent, session, branch, eff, _review_task(args, session))
    print(result.model_dump_json(indent=2) if args.json else result.tier)


def cmd_merge(args: argparse.Namespace) -> None:
    """`ap merge` — land a session branch on the mainline if its risk tier allows."""
    branch, session, eff, agent = _branch_target(args)
    merge_branch(agent, session, branch, eff, _review_task(args, session))


def cmd_run(args: argparse.Namespace) -> None:
    _run(args, use_bash=False, label="run")


def cmd_shell(args: argparse.Namespace) -> None:
    """`ap shell` — like `run`, but with an interactive bash entrypoint."""
    _run(args, use_bash=True, label="shell")


def cmd_init(args: argparse.Namespace) -> None:
    """Execute the 'init' subcommand: interactively generate a user config."""
    from agent_pod.config.init import run_init

    path = run_init(target=args.target, force=args.force)
    if path is None:
        return
    print(f"Created config at {path}")
    print("Run `ap run` to launch an agent with this config.")


def cmd_build(args: argparse.Namespace) -> None:
    from agent_pod.container import build_image

    user_cfg = get_user_config()
    agent = _resolve_agent(args.agent, user_cfg, "build")
    config = get_effective_agent_config(agent)
    settings_file = (
        args.settings_file or user_cfg.settings_file or _default_settings_path()
        if agent == "pi"
        else None
    )
    build_image(
        agent,
        config,
        Path(settings_file).expanduser().resolve() if settings_file else None,
    )


def cmd_list(args: argparse.Namespace) -> None:
    """List configured profiles by default; `--agents` lists agents instead."""
    if args.agents:
        _list_agents()
    else:
        _list_profiles()


def _list_agents() -> None:
    print("Configured Agents:")
    for name in get_all_agent_names():
        config = get_effective_agent_config(name)
        print(f"  - {name:<10} Image: {config.image_tag}")


def _list_profiles() -> None:
    """List configured profiles: the `default` profile plus any named ones.

    The `default` profile always exists (its settings are the config's baseline
    run options); named profiles are run-level overrides on top of it. The
    active profile — the config's `profile:` key, else `default` — is marked.
    `ap list --agents` lists the supported agents instead.
    """
    user_cfg = get_user_config()
    active = user_cfg.profile or DEFAULT_PROFILE
    print("Configured Profiles:")
    marker = " (active)" if active == DEFAULT_PROFILE else ""
    print(f"  - {DEFAULT_PROFILE}{marker}{_default_profile_summary(user_cfg)}")
    for name in sorted(p for p in user_cfg.profiles if p != DEFAULT_PROFILE):
        marker = " (active)" if name == active else ""
        print(f"  - {name}{marker}{_profile_summary(user_cfg.profiles[name])}")


def _default_profile_summary(user_cfg: UserConfig) -> str:
    """Compact summary of the `default` profile's effective run settings.

    The config's top-level run keys are the baseline applied to all configs; a
    `profiles: {default: …}` block (if any) overlays them per key — exactly what
    `_effective_user_config` resolves for the active profile.
    """
    return _profile_summary(user_cfg.effective("default"))


def _profile_summary(profile: ProfileConfig) -> str:
    """Compact human summary of a profile's run-level overrides."""
    parts = []
    if profile.agent:
        parts.append(f"agent={profile.agent}")
    if profile.context_files:
        parts.append(f"{len(profile.context_files)} context file(s)")
    if profile.files:
        parts.append(f"{len(profile.files)} file mount(s)")
    if profile.extra_args:
        parts.append(f"flags: {' '.join(profile.extra_args)}")
    if profile.settings_file:
        parts.append(f"settings_file={profile.settings_file}")
    return f"  [{', '.join(parts)}]" if parts else ""


def _detect_sessions(agent_dir: Path, config: AgentConfig) -> list[str]:
    """Named session dirs plus `default` when its own state is present."""
    sessions = {d.name for d in agent_dir.iterdir() if d.is_dir() and not d.name.startswith(".")}
    default_present = (
        any((agent_dir / entry.name).exists() for entry in config.session_state)
        or (agent_dir / ".gitconfig").exists()
    )
    if default_present:
        sessions.add("default")
    return sorted(sessions)


def _session_status(instance_name: str, ps_output: str) -> str:
    for line in ps_output.splitlines():
        parts = line.split("\t", 1)
        if parts[0] == instance_name:
            return parts[1] if len(parts) > 1 else "stopped"
    return "stopped"


def _remove_session(agent: str, session: str, config: AgentConfig) -> None:
    if not valid_session_name(session):
        print(
            f"Error: invalid session name {session!r}: must be a plain name without "
            "path separators, dot segments, or whitespace.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    subprocess.run(["podman", "rm", "-f", get_instance_name(config, session)], capture_output=True)
    subprocess.run(
        ["podman", "rm", "-f", sidecar_name(get_instance_name(config, session))],
        capture_output=True,
    )
    # The session repo lives in the state dir; branches already exported stay in
    # the host repo.
    state_dir = _state_dir() / agent
    if session == "default":
        if state_dir.exists():
            for entry in config.session_state:
                path = state_dir / entry.name
                if path.exists():
                    if entry.effective_type == "dir":
                        shutil.rmtree(path)
                    else:
                        path.unlink()
            gitconfig = state_dir / ".gitconfig"
            if gitconfig.exists():
                gitconfig.unlink()
    else:
        session_dir = state_dir / session
        if session_dir.exists():
            shutil.rmtree(session_dir)
    print(f"Removed session '{session}' for agent '{agent}'.")


def cmd_plan(args: argparse.Namespace) -> None:
    from agent_pod.plan import build_plan, color_enabled, render_plan

    profile, agent, eff, context_files = _resolve_target(args, "plan")
    plan = build_plan(
        agent=agent,
        session=args.session or eff.session or profile,
        context_files=context_files,
        user_cfg=eff,
        profile=profile,
    )
    print(render_plan(plan, color=color_enabled()))


def cmd_context(args: argparse.Namespace) -> None:
    """Print the generated agent instructions (AGENTS.md) a profile gives the agent.

    Reuses the plan build so it resolves the profile exactly as `ap plan` does,
    then prints the instructions file `build_mounts` wrote — the same text the
    container mounts at /root/.pi/agent/AGENTS.md, with live forwarded/not-set
    env status from the current shell.
    """
    from agent_pod.container.runner import BASE_STATE_DIR
    from agent_pod.plan import build_plan

    profile, agent, eff, context_files = _resolve_target(args, "context")
    build_plan(
        agent=agent,
        session=args.session or eff.session or profile,
        context_files=context_files,
        user_cfg=eff,
        profile=profile,
    )
    path = BASE_STATE_DIR / "prompts" / f"{agent}-instructions.md"
    sys.stdout.write(path.read_text())


def cmd_sessions(args: argparse.Namespace) -> None:
    user_cfg = get_user_config()
    agent = _resolve_agent(args.agent, user_cfg, "sessions")
    config = get_effective_agent_config(agent)
    if args.rm:
        _remove_session(agent, args.rm, config)
        return

    agent_dir = _state_dir() / agent
    if not agent_dir.exists():
        print(f"No sessions found for agent '{agent}'.")
        sys.exit(0)

    sessions = _detect_sessions(agent_dir, config)
    if not sessions:
        print(f"No sessions found for agent '{agent}'.")
        sys.exit(0)

    print(f"Sessions for '{agent}':")
    for session in sessions:
        instance_name = get_instance_name(config, session)
        result = subprocess.run(
            ["podman", "ps", "-a", "--format", "{{.Names}}\t{{.Status}}"],
            capture_output=True,
            text=True,
        )
        status = _session_status(instance_name, result.stdout)
        print(f"  - {session:<20} {status}")


def _fatal_message(error: Exception) -> str:
    """A single-line, size-capped rendering of an uncaught error for the CLI."""
    message = " ".join(str(error).split())
    return message[:400] or type(error).__name__


def main() -> None:
    parser = _CliParser(
        prog="ap",
        parents=[_VERBOSE],
        description="Fast, isolated container sandboxes for AI coding agents using Podman CLI.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    subparsers = parser.add_subparsers(dest="subcommand", help="Available subcommands")

    # Options shared by every profile-addressed subcommand (run/shell/plan/context):
    # the profile is always the positional, the harness comes from the profile's
    # `agent`, else the config default, with `--agent` to override explicitly.
    _TARGET_OPTIONS = _CliParser(add_help=False)
    _TARGET_OPTIONS.add_argument(
        "--agent",
        choices=get_all_agent_names(),
        default=None,
        help="Agent override (defaults to the profile's `agent`, else the config's `agent`).",
    )
    _TARGET_OPTIONS.add_argument(
        "--session",
        default=None,
        help=(
            "Session name for isolated state and parallel runs. Explicit sessions "
            "map to a stable `agent/<profile>/<session>` branch (resume re-checks "
            "it out); otherwise each run gets a fresh humanized session name "
            "(e.g. crisp-lamp) and its own branch."
        ),
    )
    _TARGET_OPTIONS.add_argument(
        "--ephemeral",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Ephemeral git sessions (default: the config's `ephemeral`, else true): "
            "the container works in its own branch/worktree on the repo's .git. "
            "--no-ephemeral mounts the working tree directly at /sandbox."
        ),
    )
    _TARGET_OPTIONS.add_argument(
        "--context-file",
        action="append",
        dest="context_file",
        default=None,
        help=(
            "Mount a context file into the agent (format: HOST_PATH[:NAME]). "
            "Can be specified multiple times."
        ),
    )

    # `run`/`shell` additionally choose the settings.json baked into the image.
    _RUN_OPTIONS = _CliParser(add_help=False, parents=[_TARGET_OPTIONS])
    _RUN_OPTIONS.add_argument(
        "--settings-file",
        metavar="HOST_PATH",
        default=None,
        help=(
            "Path to the pi settings.json to bake into the image (defaults to "
            "~/.pi/settings.json); its 'packages' are installed at build time. At "
            "runtime the host's ~/.pi/settings.json is mounted read-only when "
            "present, so the baked copy only applies when it's absent."
        ),
    )

    run_parser = subparsers.add_parser(
        "run", parents=[_VERBOSE, _RUN_OPTIONS], help="Run a sandboxed AI agent under a profile"
    )
    run_parser.add_argument(
        "profile",
        nargs="?",
        default=None,
        help=(
            "Named profile to run (branch namespace agent/<profile>/<name> + run "
            "overrides). The harness agent comes from the profile's `agent`, else "
            "the config's `agent`; --agent overrides it."
        ),
    )
    run_parser.add_argument(
        "extra_args",
        nargs="*",
        default=[],
        help="Additional arguments to pass to the agent.",
    )
    task_source = run_parser.add_mutually_exclusive_group()
    task_source.add_argument(
        "--task",
        default=None,
        help=(
            "Run this task unattended: no TTY, output to the run's log (see `ap logs`), "
            "a result.json at the end, and the agent's exit code (124 on timeout)."
        ),
    )
    task_source.add_argument(
        "--task-file", metavar="PATH", default=None, help="Like --task, reading the task from PATH."
    )
    run_parser.add_argument(
        "--timeout",
        default=None,
        help="Time limit for --task (e.g. 45m, 2h; 0 for none). Default: `task_timeout`, else 60m.",
    )

    run_parser.add_argument(
        "--verify",
        action="store_true",
        help=(
            "After a successful --task, run `verify.commands` on the session branch "
            "(see `ap verify`); while it fails, resume the session with the failures, "
            "up to `verify.rounds` rounds (default 3). The last verify sets the exit code."
        ),
    )
    run_parser.add_argument(
        "--review",
        action="store_true",
        help=(
            "With --verify: after verify passes, the `review.profile` agent reviews the "
            "branch; its blocker/major findings are fed back as the next round. Exits 0 "
            "only when the review approves."
        ),
    )
    run_parser.add_argument(
        "--merge",
        action="store_true",
        help=(
            "With --verify: after a passing run (and an approving review, with --review), "
            "assess the risk and, if its tier is within `merge.auto`, squash the change "
            "onto the mainline, verify it again and fast-forward. Exits 0 merged, 3 held "
            "for a person, 1 when the merge failed."
        ),
    )
    run_parser.add_argument(
        "--rounds",
        type=int,
        default=None,
        metavar="N",
        help="Like --verify, with at most N rounds (1: verify once, no retry).",
    )

    shell_parser = subparsers.add_parser(
        "shell",
        parents=[_VERBOSE, _RUN_OPTIONS],
        help="Attach to an open session, or drop into a fresh sandbox shell",
    )
    shell_parser.add_argument(
        "profile",
        nargs="?",
        default=None,
        help="Named profile to shell into (same selection rules as `run`).",
    )
    shell_parser.add_argument(
        "extra_args",
        nargs="*",
        default=[],
        help="Additional arguments to pass to the agent (ignored in bash mode).",
    )

    build_parser = subparsers.add_parser(
        "build", parents=[_VERBOSE], help="Build container image for a specific agent"
    )
    build_parser.add_argument(
        "agent",
        nargs="?",
        choices=get_all_agent_names(),
        default=None,
        help="The agent image to build (defaults to the 'agent' in your user config).",
    )
    build_parser.add_argument(
        "--settings-file",
        metavar="HOST_PATH",
        default=None,
        help=(
            "Path to a pi settings.json to bake into the image at build time, so pi "
            "loads its extensions/packages offline instead of at runtime (defaults to "
            "the pi global settings at ~/.pi/settings.json). Each package in the file's "
            "'packages' list is installed via `pi install` during the build."
        ),
    )

    list_parser = subparsers.add_parser(
        "list",
        parents=[_VERBOSE],
        help="List configured profiles (or supported agents with --agents)",
    )
    list_parser.add_argument(
        "--agents",
        action="store_true",
        help="List the supported agents and their target image tags instead.",
    )

    init_parser = subparsers.add_parser(
        "init",
        parents=[_VERBOSE],
        help="Interactively generate an agent-pod user config file",
    )
    init_parser.add_argument(
        "--target",
        choices=["project", "global"],
        default=None,
        help=(
            "Write to the project (.agent-pod.yaml) or global "
            "(~/.agent-pod.yaml) config without asking "
            "(default: ask)."
        ),
    )
    init_parser.add_argument(
        "--force",
        "-f",
        action="store_true",
        help="Overwrite an existing config file instead of refusing.",
    )

    sessions_parser = subparsers.add_parser(
        "sessions", parents=[_VERBOSE], help="List or manage agent sessions"
    )
    sessions_parser.add_argument(
        "agent",
        nargs="?",
        choices=get_all_agent_names(),
        default=None,
        help="The agent whose sessions to manage (defaults to the 'agent' in your user config).",
    )
    sessions_parser.add_argument(
        "--rm",
        metavar="SESSION",
        help="Remove a specific session: its container and session state dir.",
    )

    logs_parser = subparsers.add_parser(
        "logs",
        parents=[_VERBOSE],
        help="Show a headless task's output (the latest run unless a session is given)",
    )
    logs_parser.add_argument(
        "session", nargs="?", default=None, help="Session whose latest task run to show."
    )
    logs_parser.add_argument(
        "--agent", choices=get_all_agent_names(), default=None, help="Only this agent's runs."
    )
    logs_parser.add_argument(
        "-f",
        "--follow",
        action="store_true",
        help="Keep streaming new output until the task finishes.",
    )
    logs_parser.add_argument(
        "--raw", action="store_true", help="Show the raw log (claude's JSON events unrendered)."
    )

    verify_parser = subparsers.add_parser(
        "verify",
        parents=[_VERBOSE],
        help="Run the configured checks on a session branch in a container without the agent",
    )
    verify_parser.add_argument(
        "session",
        nargs="?",
        default=None,
        help="Session whose agent/<profile>/<session>/main branch to verify.",
    )
    verify_parser.add_argument(
        "--branch", default=None, help="Verify this branch instead of a session's."
    )
    verify_parser.add_argument(
        "--agent",
        choices=get_all_agent_names(),
        default=None,
        help="Agent whose image to run the checks in (default: the profile's `agent`).",
    )

    review_parser = subparsers.add_parser(
        "review",
        parents=[_VERBOSE],
        help="Have the review profile's agent review a session branch (read-only, model API only)",
    )
    review_parser.add_argument(
        "session",
        nargs="?",
        default=None,
        help="Session whose agent/<profile>/<session>/main branch to review.",
    )
    review_parser.add_argument(
        "--branch", default=None, help="Review this branch instead of a session's."
    )
    review_parser.add_argument(
        "--agent",
        choices=get_all_agent_names(),
        default=None,
        help="Agent of the session's profile (for its `review` config).",
    )
    review_parser.add_argument(
        "--task-file",
        metavar="PATH",
        default=None,
        help="The task the change was for (default: the session's latest task run, if any).",
    )

    risk_parser = subparsers.add_parser(
        "risk",
        parents=[_VERBOSE],
        help="Have an agent judge a session branch's risk tier against the project's risk rules",
    )
    risk_parser.add_argument(
        "session",
        nargs="?",
        default=None,
        help="Session whose agent/<profile>/<session>/main branch to assess.",
    )
    risk_parser.add_argument(
        "--branch", default=None, help="Assess this branch instead of a session's."
    )
    risk_parser.add_argument(
        "--agent",
        choices=get_all_agent_names(),
        default=None,
        help="Agent of the session's profile (for its `review` config).",
    )
    risk_parser.add_argument(
        "--task-file",
        metavar="PATH",
        default=None,
        help="The task the change was for (default: the session's latest task run, if any).",
    )
    risk_parser.add_argument(
        "--json", action="store_true", help="Print the whole result as JSON instead of the tier."
    )

    merge_parser = subparsers.add_parser(
        "merge",
        parents=[_VERBOSE],
        help="Assess a session branch's risk and, if `merge.auto` allows, land it on the mainline",
    )
    merge_parser.add_argument(
        "session",
        nargs="?",
        default=None,
        help="Session whose agent/<profile>/<session>/main branch to merge.",
    )
    merge_parser.add_argument(
        "--branch", default=None, help="Merge this branch instead of a session's."
    )
    merge_parser.add_argument(
        "--agent",
        choices=get_all_agent_names(),
        default=None,
        help="Agent whose image to re-verify in (default: the profile's `agent`).",
    )
    merge_parser.add_argument(
        "--task-file",
        metavar="PATH",
        default=None,
        help="The task the change was for (default: the session's latest task run, if any).",
    )

    plan_parser = subparsers.add_parser(
        "plan",
        parents=[_VERBOSE, _TARGET_OPTIONS],
        help="Show what files, secrets, and env vars the agent will be granted",
    )
    plan_parser.add_argument(
        "profile",
        nargs="?",
        default=None,
        help="Named profile to preview (branch namespace + run overrides).",
    )

    context_parser = subparsers.add_parser(
        "context",
        parents=[_VERBOSE, _TARGET_OPTIONS],
        help="Print the generated agent instructions (AGENTS.md) a profile gives the agent",
    )
    context_parser.add_argument(
        "profile",
        nargs="?",
        default=None,
        help="Named profile to render (branch namespace + run overrides).",
    )

    args = parser.parse_args()
    configure_logging(args.verbose)

    def _dispatch() -> None:
        if args.subcommand == "run":
            cmd_run(args)
        elif args.subcommand == "shell":
            cmd_shell(args)
        elif args.subcommand == "build":
            cmd_build(args)
        elif args.subcommand == "list":
            cmd_list(args)
        elif args.subcommand == "init":
            cmd_init(args)
        elif args.subcommand == "plan":
            cmd_plan(args)
        elif args.subcommand == "context":
            cmd_context(args)
        elif args.subcommand == "sessions":
            cmd_sessions(args)
        elif args.subcommand == "logs":
            cmd_logs(args)
        elif args.subcommand == "verify":
            cmd_verify(args)
        elif args.subcommand == "review":
            cmd_review(args)
        elif args.subcommand == "risk":
            cmd_risk(args)
        elif args.subcommand == "merge":
            cmd_merge(args)
        else:
            parser.print_help()

    try:
        _dispatch()
    except SystemExit:
        raise  # usage errors, session exits, and the agent's own exit code pass through
    except KeyboardInterrupt:
        raise
    except Exception as error:
        # One clean line, not a raw traceback; the full traceback is logged under -v.
        logger.debug("Unhandled error", exc_info=True)
        print(f"Error: {_fatal_message(error)}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

"""Pydantic models for agent configuration validation."""

import os
import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator


def expand_host_path(source: str) -> Path:
    """Expand `~` and `$VAR`/`${VAR}` in a config-supplied host path.

    Env expansion lets a config mount host paths that only exist at launch time,
    e.g. `$XDG_RUNTIME_DIR/pulse` for the host's audio socket.
    """
    return Path(os.path.expandvars(source)).expanduser()


# Lists that add up across config layers instead of being replaced, at any
# depth (top level, `flake`, a profile): packages only ever add tools.
APPENDED_KEYS = frozenset({"extra_packages"})


def union(base: list, override: list) -> list:
    """`base` then `override`'s new items, order kept, duplicates dropped."""
    return list(dict.fromkeys([*base, *override]))


def deep_merge(base: dict, override: dict, append: frozenset[str] = APPENDED_KEYS) -> dict:
    """Deep-merge `override` onto `base`: dicts merge key-by-key, else replace.

    Lists and scalars in `override` replace the base value, except lists under
    an `append` key, which are unioned; nested dicts (e.g. `flake`,
    `tmpfs_mounts`) merge field-by-field.
    """
    merged = dict(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            merged[key] = deep_merge(current, value, append)
        elif key in append and isinstance(value, list) and isinstance(current, list):
            merged[key] = union(current, value)
        else:
            merged[key] = value
    return merged


# Base directory under the user's home holding agent-pod state and config.
# Relative so each consumer resolves it against the current home at call time
# (tests patch Path.home); the runner additionally exports it as BASE_STATE_DIR.
STATE_DIR = Path(".config") / "container-agents"

# Per-agent subdir (`<STATE_DIR>/<agent>/.shared`) holding `shared: true` state
# that outlives any one session. Dot-prefixed so it never reads as a session.
SHARED_STATE_DIR = ".shared"

# Profile selected when `ap run`/`ap plan` get no profile and the config sets none.
DEFAULT_PROFILE = "default"


_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
# A dotted hostname whose last label isn't all digits (so no IPv4), optionally
# prefixed with `*.` to match any subdomain. No ports, schemes, paths or bare `*`.
_HOST_PATTERN_RE = re.compile(rf"^(\*\.)?(?:{_HOST_LABEL}\.)+(?=[a-z0-9-]*[a-z])({_HOST_LABEL})$")


def normalize_host_pattern(value: str) -> str:
    """Validate an allowlist entry, lowercased and without a trailing dot."""
    host = value.strip().lower().removesuffix(".")
    if not _HOST_PATTERN_RE.match(host):
        raise ValueError(
            f"{value!r} is not a hostname or `*.domain` pattern (e.g. `pypi.org`, "
            "`*.pythonhosted.org`); IP addresses, ports, URLs and a bare `*` are not allowed"
        )
    return host


HostPattern = Annotated[str, AfterValidator(normalize_host_pattern)]

NetworkMode = Literal["allowlist", "full", "none"]


_NETWORK_MODE_DOC = (
    "`allowlist` (default): the agent has no route out and no DNS; HTTP(S) goes "
    "through an egress proxy that only connects to the agent's `required_hosts` "
    "plus `allow`, and only to public addresses. `full`: unrestricted outbound "
    "network. `none`: no network at all."
)
_NETWORK_ALLOW_DOC = (
    "Hosts the agent may reach in `allowlist` mode, on top of its `required_hosts`: "
    "exact hostnames or `*.domain` for any subdomain. Empty by default; a blocked "
    "request names the host to add here."
)


class NetworkConfig(BaseModel):
    """Sandbox egress: which hosts the agent may reach."""

    mode: NetworkMode = Field(default="allowlist", description=_NETWORK_MODE_DOC)
    allow: list[HostPattern] = Field(
        default_factory=list,
        examples=[["pypi.org", "*.pythonhosted.org"]],
        description=_NETWORK_ALLOW_DOC,
    )


class NetworkOverrides(BaseModel):
    """All-optional mirror of NetworkConfig so user configs can override any subset."""

    mode: NetworkMode | None = Field(
        default=None, examples=["allowlist"], description=_NETWORK_MODE_DOC
    )
    allow: list[HostPattern] | None = Field(
        default=None,
        examples=[["api.deepseek.com", "api.scaleway.ai"]],
        description=(
            _NETWORK_ALLOW_DOC + " Replaces (does not extend) the list from a lower layer, "
            "so a profile that sets it must repeat the top-level hosts it needs."
        ),
    )


_DURATION_RE = re.compile(r"^(\d+)([smh]?)$")
_DURATION_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600}


def parse_duration(value: str | int) -> int:
    """Seconds in a duration like `90`, `45m` or `2h`; 0 means no limit."""
    match = _DURATION_RE.match(str(value).strip().lower())
    if not match:
        raise ValueError(f"{value!r} is not a duration like `30s`, `45m` or `2h`")
    return int(match.group(1)) * _DURATION_UNITS[match.group(2)]


def _check_duration(value: str) -> str:
    parse_duration(value)
    return value


Duration = Annotated[str, AfterValidator(_check_duration)]

_MEMORY_RE = re.compile(r"^\d+(\.\d+)?[bkmg]?$")


def _check_memory(value: str) -> str:
    if not _MEMORY_RE.match(value.lower()):
        raise ValueError(f"{value!r} is not a podman memory size like `512m` or `4g`")
    return value.lower()


class ResourcesConfig(BaseModel):
    """Container resource limits; unset fields leave podman's defaults."""

    cpus: float | None = Field(
        default=None, gt=0, examples=[2], description="CPUs the sandbox may use (`--cpus`)."
    )
    memory: Annotated[str, AfterValidator(_check_memory)] | None = Field(
        default=None,
        examples=["4g"],
        description="Memory limit (`--memory`), e.g. `512m` or `4g`.",
    )
    pids: int | None = Field(
        default=None,
        gt=0,
        examples=[1024],
        description="Maximum number of processes (`--pids-limit`).",
    )


_VERIFY_COMMANDS_DOC = (
    "Shell commands `ap verify` runs, in order, on a fresh export of the session "
    "branch in a container without the agent (e.g. `make check`, `make test`). "
    "Every command runs; verify passes only if all exit 0. Read from the host's "
    "config, never from the agent's branch. Unset: `ap verify` refuses to run."
)
_VERIFY_TIMEOUT_DOC = "Time limit for the whole verify run (`30s`, `45m`, `2h`; `0` for none)."
_VERIFY_ROUNDS_DOC = (
    "Attempts `ap run --task --verify` makes: after a failed verify the same "
    "session is resumed with the failures as its next task, until verify passes, "
    "the task fails, or this many rounds ran. `--rounds` overrides it."
)


class VerifyConfig(BaseModel):
    """The checks `ap verify` / `ap run --task --verify` gate a session branch on."""

    commands: list[str] = Field(default_factory=list, description=_VERIFY_COMMANDS_DOC)
    timeout: Duration = Field(default="30m", description=_VERIFY_TIMEOUT_DOC)
    rounds: int = Field(default=3, ge=1, description=_VERIFY_ROUNDS_DOC)


class VerifyOverrides(BaseModel):
    """All-optional mirror of VerifyConfig so user configs can override any subset."""

    commands: list[str] | None = Field(
        default=None, examples=[["make check", "make test"]], description=_VERIFY_COMMANDS_DOC
    )
    timeout: Duration | None = Field(
        default=None, examples=["30m"], description=_VERIFY_TIMEOUT_DOC
    )
    rounds: int | None = Field(default=None, ge=1, examples=[3], description=_VERIFY_ROUNDS_DOC)


_REVIEW_PROFILE_DOC = (
    "Profile whose agent reviews a session branch (`ap review`, `ap run --task "
    "--verify --review`): its agent, model (`extra_args`) and `prompt` apply, but "
    "it always runs with network access to its model API only, the code read-only, "
    "and its own `<session>-review` state."
)
_REVIEW_TIMEOUT_DOC = "Time limit for one review (`30s`, `45m`, `2h`; `0` for none)."


class ReviewConfig(BaseModel):
    """The agent review `ap review` / `ap run --task --verify --review` runs."""

    profile: str = Field(default="reviewer", description=_REVIEW_PROFILE_DOC)
    timeout: Duration = Field(default="20m", description=_REVIEW_TIMEOUT_DOC)


class ReviewOverrides(BaseModel):
    """All-optional mirror of ReviewConfig so user configs can override any subset."""

    profile: str | None = Field(
        default=None, examples=["reviewer"], description=_REVIEW_PROFILE_DOC
    )
    timeout: Duration | None = Field(
        default=None, examples=["20m"], description=_REVIEW_TIMEOUT_DOC
    )


Tier = Literal["low", "medium", "high"]
TIERS: tuple[Tier, ...] = ("low", "medium", "high")

_RISK_RULE_DOC = (
    "Plain-language descriptions of changes that are {tier} risk. An agent judges "
    "each change against all the rules and picks the tier; with no rules it uses "
    "its own judgement."
)


class RiskConfig(BaseModel):
    """How risky a change is, judged by an agent against the project's own rules.

    Read from the mainline branch's `.agent-pod.yaml` (plus the global config),
    never from the working tree or an agent's branch, so an agent can't rewrite
    the rules it is judged by.
    """

    model_config = ConfigDict(extra="forbid")

    high: list[str] = Field(
        default_factory=list,
        examples=[["anything that touches security: authentication, secrets, permissions"]],
        description=_RISK_RULE_DOC.format(tier="high"),
    )
    medium: list[str] = Field(
        default_factory=list,
        examples=[["changes to public APIs or the config format"]],
        description=_RISK_RULE_DOC.format(tier="medium"),
    )
    low: list[str] = Field(
        default_factory=list,
        examples=[["documentation and tests-only changes"]],
        description=_RISK_RULE_DOC.format(tier="low"),
    )
    profile: str | None = Field(
        default=None,
        examples=["reviewer"],
        description=(
            "Profile whose agent assesses the risk; default: `review.profile`. It runs "
            "locked down like the reviewer, as its own `<session>-risk` session."
        ),
    )
    timeout: Duration = Field(
        default="20m", examples=["20m"], description="Time limit for one assessment; `0` for none."
    )

    def numbered(self) -> list[tuple[int, Tier, str]]:
        """Every rule as (number, tier, text), high first, numbered from 1."""
        by_tier: list[tuple[Tier, list[str]]] = [
            ("high", self.high),
            ("medium", self.medium),
            ("low", self.low),
        ]
        ordered = [(tier, rule) for tier, rules in by_tier for rule in rules]
        return [(n, tier, rule) for n, (tier, rule) in enumerate(ordered, 1)]


AutoMerge = Literal["none", "low", "medium", "high"]


class MergeConfig(BaseModel):
    """Which changes `ap merge` / `ap run --task --verify --merge` land on the mainline.

    Read like `risk`: from the mainline branch's `.agent-pod.yaml` (plus the global
    config), so an agent can't widen what it may merge.
    """

    model_config = ConfigDict(extra="forbid")

    auto: AutoMerge = Field(
        default="low",
        examples=["low"],
        description=(
            "Highest risk tier merged without a person: a change at or below it is "
            "squashed onto the mainline, verified again and fast-forwarded; one above "
            "it is left on its branch. `none` turns auto-merge off."
        ),
    )
    attempts: int = Field(
        default=3,
        ge=1,
        examples=[3],
        description="Times to re-squash and re-verify when the mainline moves mid-merge.",
    )


class HeadlessConfig(BaseModel):
    """How a harness runs a task unattended (`ap run --task`); set by the agent configs."""

    args: list[str] = Field(
        default_factory=list,
        description=(
            "Agent arguments for an unattended task run; `{task}` is replaced by the "
            "task text as a single argument. The profile's `extra_args` follow them."
        ),
    )
    env: dict[str, str] = Field(
        default_factory=dict,
        description="Extra environment variables for unattended runs.",
    )
    continue_args: list[str] = Field(
        default_factory=list,
        description=(
            "Like `args`, for a later `--verify` round: resumes the session's last "
            "conversation with `{task}` as the next message. Empty: `args` again "
            "(a fresh conversation)."
        ),
    )


class FlakeConfig(BaseModel):
    """Flake-based build config: content comes from a nix flake, runtime from agent-pod."""

    dir: str = Field(
        ...,
        description="Directory containing flake.nix + flake.lock (relative to the repo root)",
    )
    extra_packages: list[str] = Field(
        default_factory=list,
        description=(
            "Additional nix package attr names (e.g. 'uv') to install into the image from "
            "the flake's locked nixpkgs input and expose on PATH. Prefer these over apt "
            "for deployable tooling; the agent itself and git are always in the closure."
        ),
    )
    allow_unfree: bool = Field(
        default=False,
        description=(
            "Allow nixpkgs packages with unfree licenses in `extra_packages` "
            "(e.g. 'unrar'). False by default; nix refuses to evaluate unfree "
            "packages otherwise."
        ),
    )
    permitted_insecure: list[str] = Field(
        default_factory=list,
        description=(
            "Exact nixpkgs package versions allowed despite being marked "
            "insecure, e.g. ['openssl-1.1.1w']. Default-deny: insecure software "
            "in an agent sandbox is a deliberate, per-version opt-in."
        ),
    )


class FileMount(BaseModel):
    """A file or directory supplied to the sandbox."""

    source: str | None = Field(
        default=None,
        examples=["~/dotfiles/aliases.sh"],
        description=(
            "Host file or folder to mount, or a `builtin:` generator id "
            "(`builtin:instructions`, `builtin:ephemeral-git-workflow`, "
            "`builtin:agent-pod-config`) for content agent-pod "
            "generates at runtime. `~` and `$VAR` are expanded. Omit for a "
            "writable state file/dir with no host seed (it is created empty in "
            "the session state dir)."
        ),
    )
    name: str = Field(
        ...,
        examples=[".bashrc.d/aliases.sh"],
        description=(
            "Mount name; the container path defaults to `<container_home>/<name>`. "
            "Slash-separated names nest (e.g. `skills/ephemeral-git-workflow/SKILL.md`)."
        ),
    )
    permissions: Literal["ro", "rw"] = Field(
        ...,
        examples=["ro", "rw"],
        description="Mount permissions: read-only (`ro`) or read/write (`rw`).",
    )
    description: str | None = Field(
        default=None,
        examples=["shared aliases"],
        description="Human-readable description shown by `ap plan`.",
    )
    target: str | None = Field(
        default=None,
        examples=["/etc/skills/SKILL.md"],
        description=(
            "Absolute container path override; defaults to `<container_home>/<name>` "
            "(e.g. opencode's auth.json lives outside its home)."
        ),
    )
    optional: bool = Field(
        default=False,
        examples=[True],
        description=(
            "Skip silently if the host `source` is missing (default False prints a "
            "warning and skips). Writable state entries are always created."
        ),
    )
    context: bool = Field(
        default=False,
        examples=[True],
        description=(
            "Treat the file as a context file: mounted read-only into the shared "
            "contexts dir, listed in the generated instructions, and passed to pi "
            "as an `@<path>` arg. `--context-file` / the `context_files` config key "
            "are sugar for a `context: true` files entry; adding `context: true` "
            "here is the generic form."
        ),
    )
    seed: bool = Field(
        default=False,
        examples=[True],
        description=(
            "For read/write files: copy the host `source` into the session state "
            "dir on first run, then mount the copy writable so the host file is "
            "never modified."
        ),
    )
    shared: bool = Field(
        default=False,
        examples=[True],
        description=(
            "For writable state: keep it in the agent's shared state dir "
            "(`<agent>/.shared/`) instead of the session's, so it persists across "
            "sessions (e.g. logins). `ap sessions --rm` leaves it in place. Mounts "
            "nested inside a shared dir are mounted on top of it; an entry whose "
            "state already sits at its container path inside one (e.g. a seeded "
            "`config/settings.json` under a shared `config` dir) is not mounted "
            "separately, so the agent can replace the file atomically."
        ),
    )
    secret: bool = Field(
        default=False,
        examples=[True],
        description="Flag the mount as `[secret]` in `ap plan`; values never shown.",
    )
    type: Literal["file", "dir"] | None = Field(
        default=None,
        examples=["file", "dir"],
        description=(
            "Explicit file/dir kind for writable state entries; inferred when "
            "omitted (`file` when `seed` is set, otherwise from the source's type "
            "or the name's extension)."
        ),
    )

    @property
    def effective_type(self) -> Literal["file", "dir"]:
        """The file/dir kind used for writable state entries."""
        if self.type is not None:
            return self.type
        if self.seed:
            return "file"
        if self.source:
            host = expand_host_path(self.source)
            if host.exists():
                return "file" if host.is_file() else "dir"
            return "file" if Path(self.name).suffix else "dir"
        return "file" if Path(self.name).suffix else "dir"


class PassthroughEnv(BaseModel):
    """An environment variable forwarded from the host into the sandbox."""

    name: str = Field(
        ...,
        examples=["HF_TOKEN"],
        description="Environment variable name to forward from the host into the container.",
    )
    description: str = Field(
        ...,
        examples=["Hugging Face token for model downloads"],
        description=(
            "Human-readable description of what the variable is for; required, so "
            "the generated agent instructions and `ap plan` can tell the agent what "
            "each forwarded credential grants and whether it is a secret."
        ),
    )


class AgentConfig(BaseModel):
    """Runtime configuration for an agent container."""

    flake: FlakeConfig = Field(
        ...,
        description="Flake-based build config: the environment comes from the flake's image output",
    )
    image_tag: str = Field(
        ...,
        description="Full image tag for the built container (e.g., 'localhost/pi-sandbox:latest')",
    )
    container_name: str = Field(
        ...,
        description="Base name for the container instance",
    )
    container_home: str = Field(
        ...,
        description="Home directory path inside the container for agent state",
    )
    files: list[FileMount] = Field(
        default_factory=list,
        description=(
            "Files and directories supplied to the sandbox: host passthrough "
            "(read-only mirrors), generated instruction/skill files, and writable "
            "state seeded from the host. Mount order follows list order."
        ),
    )
    tmpfs_mounts: dict[str, str] = Field(
        default_factory=dict,
        description="RAM-backed tmpfs mounts (container_path -> mount_options)",
    )
    devices: list[str] = Field(
        default_factory=list,
        examples=[["/dev/snd"]],
        description=(
            "Host devices passed into the sandbox with podman `--device` (e.g. "
            "`/dev/snd` so a voice/microphone feature can record audio). The "
            "container's root user owns the recreated nodes, so no group mapping "
            "is needed. Opt-in: nothing is passed by default."
        ),
    )
    passthrough_envs: list[PassthroughEnv] = Field(
        default_factory=list,
        description=(
            "Environment variables to pass through from host to container, each with "
            "a required description so the agent understands what the value grants."
        ),
    )
    prompt: str | None = Field(
        default=None,
        examples=["You work on the payments service. Run `make check` before every commit."],
        description=(
            "Optional custom prompt injected at the top of the generated agent "
            "instructions (AGENTS.md), so the agent reads its role/task before the "
            "sandbox grants. Only rendered when set."
        ),
    )
    network: NetworkConfig = Field(
        default_factory=NetworkConfig,
        description="Sandbox egress posture and allowlist (see NetworkConfig).",
    )
    required_hosts: list[HostPattern] = Field(
        default_factory=list,
        examples=[["api.anthropic.com"]],
        description=(
            "Hosts the agent harness itself needs (e.g. its model API); always "
            "allowed in `allowlist` mode. Set by the bundled agent configs."
        ),
    )
    headless: HeadlessConfig = Field(
        default_factory=HeadlessConfig,
        description="How the harness runs `ap run --task` (see HeadlessConfig).",
    )
    resources: ResourcesConfig = Field(
        default_factory=ResourcesConfig,
        description="Container resource limits (see ResourcesConfig).",
    )
    task_timeout: Duration = Field(
        default="60m",
        description="Time limit for `ap run --task`; `0` means none.",
    )
    verify: VerifyConfig = Field(
        default_factory=VerifyConfig,
        description="Checks a session branch is verified with (see VerifyConfig).",
    )
    review: ReviewConfig = Field(
        default_factory=ReviewConfig,
        description="The agent review of a session branch (see ReviewConfig).",
    )

    @property
    def allowed_hosts(self) -> list[str]:
        """Everything the egress proxy lets through in `allowlist` mode."""
        return list(dict.fromkeys([*self.required_hosts, *self.network.allow]))

    @property
    def writable_state(self) -> list[FileMount]:
        """Read/write entries whose state lives in the session state dir.

        These are the entries `ensure_host_paths` creates (non-`shared` ones are
        what `ap sessions --rm` cleans up): writable entries with a `seed` (host
        copy on first run) or no `source` (empty state file/dir). A plain
        writable host-path mount is excluded — it points at the host directly.
        """
        return [f for f in self.files if f.permissions == "rw" and (f.seed or f.source is None)]

    @property
    def session_state(self) -> list[FileMount]:
        """Writable state owned by a single session (excludes `shared` entries)."""
        return [f for f in self.writable_state if not f.shared]

    def file_container_path(self, entry: FileMount) -> str:
        """The container path a file entry mounts at."""
        return entry.target or f"{self.container_home}/{entry.name}"


class FlakeOverrides(BaseModel):
    """All-optional mirror of FlakeConfig so user configs can override any subset."""

    dir: str | None = Field(
        default=None,
        examples=["config/agents/pi"],
        description="See FlakeConfig.dir",
    )
    extra_packages: list[str] | None = Field(
        default=None,
        examples=[["uv", "jq"]],
        description="See FlakeConfig.extra_packages",
    )
    allow_unfree: bool | None = Field(
        default=None,
        examples=[True],
        description="See FlakeConfig.allow_unfree",
    )
    permitted_insecure: list[str] | None = Field(
        default=None,
        examples=[["openssl-1.1.1w"]],
        description="See FlakeConfig.permitted_insecure",
    )


class ProfileConfig(BaseModel):
    """The main config model: a complete user configuration for an agent run.

    Every field is optional, so one instance serves both as the config file's
    top-level defaults (applied to ALL profiles unless explicitly overridden)
    and as a single named profile's overrides on top of those defaults. An
    effective profile — `top_level.merged_with(profiles[name])` — resolves into
    a concrete `AgentConfig` via `get_effective_agent_config`. Every config
    option lives here, so any of them can be supplied per-profile.
    """

    agent: str | None = Field(
        default=None,
        examples=["pi"],
        description="Default agent for `ap run`/`build`/`sessions` when none is given on the CLI.",
    )
    context_files: list[str] | None = Field(
        default=None,
        examples=[["docs/notes.md", "docs/api.md:api.md"]],
        description="Default `--context-file` entries (HOST_PATH[:NAME]).",
    )
    files: list[FileMount] | None = Field(
        default=None,
        examples=[[{"name": "spec.md", "permissions": "ro"}]],
        description=(
            "File/dir mounts appended to the agent's `files` (see AgentConfig.files); a "
            "later mount at the same container path replaces an earlier one."
        ),
    )
    extra_args: list[str] | None = Field(
        default=None,
        examples=[["--model", "sonnet"]],
        description="Default extra args forwarded to the agent.",
    )
    settings_file: str | None = Field(
        default=None,
        examples=["~/.pi/settings.json"],
        description="Default `--settings-file` path.",
    )
    session: str | None = Field(
        default=None,
        examples=["dev"],
        description="Default --session value.",
    )
    ephemeral: bool = Field(
        default=True,
        examples=[True],
        description=(
            "Ephemeral git sessions: in a git repo, mount the .git read-only and let "
            "the container commit to its own session repo; its "
            "`agent/<profile>/<session>/*` branches are copied into your repo as they "
            "change — only committed work reaches the host. Default true; "
            "`ephemeral: false` (`ap run --no-ephemeral`) mounts the working tree "
            "directly at /sandbox."
        ),
    )
    flake: FlakeOverrides | None = Field(
        default=None,
        examples=[{"extra_packages": ["uv", "jq"], "allow_unfree": True}],
        description="Override of the agent's `flake` config (see AgentConfig.flake).",
    )
    extra_packages: list[str] | None = Field(
        default=None,
        examples=[["uv", "jq"]],
        description=(
            "Nix packages to add to the agent's flake image (shorthand for "
            "`flake.extra_packages`, so it applies to whichever agent is run). "
            "Adds up across layers: global, project and profile lists are combined, "
            "never replaced. A single string is accepted as a one-item list."
        ),
    )
    allow_unfree: bool | None = Field(
        default=None,
        examples=[True],
        description=(
            "Shorthand for `flake.allow_unfree`: allow unfree nixpkgs packages in the agent image."
        ),
    )
    permitted_insecure: list[str] | None = Field(
        default=None,
        examples=[["openssl-1.1.1w"]],
        description=(
            "Shorthand for `flake.permitted_insecure`: exact nixpkgs package "
            "versions allowed despite being marked insecure."
        ),
    )
    image_tag: str | None = Field(
        default=None,
        examples=["localhost/pi-sandbox:latest"],
        description="See AgentConfig.image_tag",
    )
    container_name: str | None = Field(
        default=None,
        examples=["pi-sandbox-instance"],
        description="See AgentConfig.container_name",
    )
    container_home: str | None = Field(
        default=None,
        examples=["/sandbox"],
        description="See AgentConfig.container_home",
    )
    tmpfs_mounts: dict[str, str] | None = Field(
        default=None,
        examples=[{"/tmp": "rw,exec,size=512m"}],
        description="See AgentConfig.tmpfs_mounts",
    )
    devices: list[str] | None = Field(
        default=None,
        examples=[["/dev/snd"]],
        description="See AgentConfig.devices",
    )
    passthrough_envs: list[PassthroughEnv] | None = Field(
        default=None,
        examples=[[{"name": "MY_API_KEY", "description": "API key for the my.example service"}]],
        description="See AgentConfig.passthrough_envs",
    )
    prompt: str | None = Field(
        default=None,
        examples=["You are a release engineer; verify builds before merging."],
        description=(
            "See AgentConfig.prompt — optional custom prompt injected into the "
            "generated agent instructions."
        ),
    )
    resources: ResourcesConfig | None = Field(
        default=None,
        examples=[{"cpus": 2, "memory": "4g", "pids": 1024}],
        description=(
            "Container resource limits for every run: `cpus` (`--cpus`), `memory` "
            "(`--memory`, e.g. `4g`), `pids` (`--pids-limit`). Unset means podman's "
            "defaults; fields override separately."
        ),
    )
    task_timeout: Duration | None = Field(
        default=None,
        examples=["45m"],
        description=(
            "Time limit for `ap run --task` (`30s`, `45m`, `2h`; `0` for none). "
            "Default 60m; `--timeout` overrides it."
        ),
    )
    network: NetworkOverrides | None = Field(
        default=None,
        examples=[{"allow": ["api.deepseek.com", "api.scaleway.ai"]}],
        description=(
            "Sandbox egress (see NetworkConfig). `mode` and `allow` override "
            "separately, so a profile can switch `mode` and keep the top-level `allow`."
        ),
    )
    verify: VerifyOverrides | None = Field(
        default=None,
        examples=[{"commands": ["make check", "make test"]}],
        description=(
            "Checks `ap verify` runs on a session branch (see VerifyConfig). "
            "`commands`, `timeout` and `rounds` override separately."
        ),
    )
    review: ReviewOverrides | None = Field(
        default=None,
        examples=[{"profile": "reviewer", "timeout": "20m"}],
        description=(
            "Agent review of a session branch (see ReviewConfig). `profile` and "
            "`timeout` override separately."
        ),
    )

    @field_validator("extra_packages", mode="before")
    @classmethod
    def _coerce_extra_packages(cls, value: object) -> object:
        """Accept a bare string (`extra_packages: uv`) as a one-item list."""
        if isinstance(value, str):
            return [value]
        return value

    def merged_with(self, overlay: "ProfileConfig") -> "ProfileConfig":
        """Deep-merge `overlay` onto self (self is the baseline); a new config.

        `overlay` wins per key. `files` is the one list that appends instead of
        replacing — self's files stay first, overlay's come after — so a profile
        adds mounts without dropping the baseline's (and a later mount at the
        same container path replaces an earlier one).
        """
        merged = deep_merge(
            self.model_dump(exclude_none=True),
            overlay.model_dump(exclude_none=True, exclude_unset=True),
        )
        if overlay.files:
            merged["files"] = [f.model_dump(exclude_none=True) for f in (self.files or [])] + [
                f.model_dump(exclude_none=True) for f in overlay.files
            ]
        return ProfileConfig.model_validate(merged)


class UserConfig(ProfileConfig):
    """User-level sandbox configuration file: shared defaults + named profiles.

    The top-level fields (inherited from ProfileConfig) are the baseline applied
    to EVERY profile; a named profile's fields override that baseline per key.
    Loaded from the user's global config file and the working directory's
    `.agent-pod.yaml` (project layer wins per key), then overridden by CLI flags.
    All fields are optional.
    """

    profile: str | None = Field(
        default=None,
        examples=["fixes"],
        description="Default profile name for `ap run`/`plan`.",
    )
    risk: RiskConfig | None = Field(
        default=None,
        examples=[{"high": ["anything that touches security"], "low": ["docs-only changes"]}],
        description=(
            "Risk rules an agent judges each change against (`ap risk`, and after a "
            "passing `ap run --task --verify`). Top level only, and read from the "
            "mainline branch's copy of the project config — editing it in a working "
            "tree or branch has no effect until it is merged."
        ),
    )
    merge: MergeConfig | None = Field(
        default=None,
        examples=[{"auto": "low"}],
        description=(
            "Which risk tiers `ap merge` / `--merge` land on the mainline unattended. "
            "Top level only, and read from the mainline branch's copy of the project "
            "config, like `risk`."
        ),
    )
    profiles: dict[str, ProfileConfig] = Field(
        default_factory=dict,
        examples=[{"fixes": {"agent": "pi", "extra_args": ["--no-approval"]}}],
        description=(
            "Named profiles: overrides on top of the top-level defaults, plus the "
            "`agent/<profile>/<id>` branch namespace for auto-generated sessions."
        ),
    )

    def effective(self, name: str) -> ProfileConfig:
        """Resolve `name` to its complete config: defaults overlaid with the profile.

        The top-level fields are applied to all configs; `profiles[name]` (if it
        exists, incl. a `default` profile) overrides per key. Result is a full
        `ProfileConfig` that resolves into a concrete `AgentConfig`.
        """
        top_only = {"profile", "profiles", "risk", "merge"}
        baseline = self.model_dump(exclude_none=True, exclude=top_only)
        return ProfileConfig.model_validate(baseline).merged_with(
            self.profiles.get(name, ProfileConfig())
        )

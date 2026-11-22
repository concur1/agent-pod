"""Load and validate agent configurations from YAML files."""

import functools
import logging
from pathlib import Path

import yaml

from agent_pod.types import (
    STATE_DIR,
    AgentConfig,
    ProfileConfig,
    UserConfig,
    union,
)
from agent_pod.types import (
    deep_merge as _deep_merge,
)

logger = logging.getLogger(__name__)

# User-level config files share one name everywhere: a per-user one in the home
# dir plus an optional per-project one in the working directory. They are
# deep-merged (project wins) and then override the bundled agent configs and
# CLI defaults.
CONFIG_NAME = ".agent-pod.yaml"

_warned_legacy: set[Path] = set()


def _config_dir() -> Path:
    """Return the bundled agent config directory (package data)."""
    return Path(__file__).resolve().parent / "agents"


def _project_config_path() -> Path:
    """Return the working-directory user config path."""
    return Path.cwd() / CONFIG_NAME


def get_global_config_path() -> Path:
    """Return the user's global agent-pod config path."""
    return Path.home() / CONFIG_NAME


def _legacy_global_config_path() -> Path:
    """Where the global config lived before it moved to the home dir."""
    return Path.home() / STATE_DIR / CONFIG_NAME


def _global_config_source() -> Path:
    """The global config to read: the home-dir file, else (deprecated) the old one."""
    current, legacy = get_global_config_path(), _legacy_global_config_path()
    if not legacy.exists():
        return current
    if legacy not in _warned_legacy:
        _warned_legacy.add(legacy)
        if current.exists():
            logger.warning("ignoring old global config %s; %s is used instead", legacy, current)
        else:
            logger.warning(
                "the global config moved to %s; reading %s for now. Move it: mv %s %s",
                current,
                legacy,
                legacy,
                current,
            )
    return current if current.exists() else legacy


def get_project_config_path() -> Path:
    """Return the working-directory agent-pod config path."""
    return _project_config_path()


def _config_sources() -> list[Path]:
    """Global then project config paths; one entry when run from the home dir."""
    return list(dict.fromkeys([_global_config_source(), _project_config_path()]))


def user_config_paths() -> list[Path]:
    """User config files that exist, global before project."""
    return [p for p in _config_sources() if p.exists()]


def _load_user_config_file(path: Path) -> UserConfig | None:
    """Load and validate a single user config file, or None if absent.

    Raises:
        yaml.YAMLError: If the file is malformed.
        ValueError: If the file fails validation.
    """
    if not path.exists():
        return None
    try:
        with open(path) as f:
            raw_config = yaml.safe_load(f)
        if raw_config is None:
            return UserConfig()
        return UserConfig.model_validate(raw_config)
    except yaml.YAMLError as e:
        raise yaml.YAMLError(f"Failed to parse {path}: {e}") from e
    except Exception as e:
        raise ValueError(f"Invalid user config in {path}: {e}") from e


def get_global_user_config() -> UserConfig:
    """The global user config alone (no project layer)."""
    return _load_user_config_file(_global_config_source()) or UserConfig()


def get_user_config() -> UserConfig:
    """Merge the global and project user configs (project wins per key).

    Only files that exist are read; if none exist an empty UserConfig is returned.
    An unknown default `agent` is warned about (it fails at run time).

    Raises:
        yaml.YAMLError: If a user config file is malformed.
        ValueError: If a user config file fails validation.
    """
    merged = UserConfig()
    for path in _config_sources():
        config = _load_user_config_file(path)
        if config is None:
            continue
        merged = UserConfig.model_validate(
            _deep_merge(
                merged.model_dump(exclude_none=True),
                config.model_dump(exclude_none=True, exclude_unset=True),
            )
        )

    if merged.agent is not None and merged.agent not in load_agent_configs():
        logger.warning("user config default agent '%s' is unknown.", merged.agent)
    return merged


# ProfileConfig keys that are not AgentConfig fields: run-level options plus the
# flake shorthands handled separately below. Everything else (image_tag, files,
# tmpfs_mounts, ...) maps to AgentConfig one-for-one.
_NON_AGENT_KEYS = {
    "agent",
    "context_files",
    "extra_args",
    "settings_file",
    "session",
    "ephemeral",
    "extra_packages",
    "allow_unfree",
    "permitted_insecure",
    "profile",
    "profiles",
    "risk",
    "merge",
}


def _user_agent_overrides(user_cfg: ProfileConfig) -> dict:
    """Extract AgentConfig-shaped overrides from a resolved user config.

    Every config field maps straight through except run-level keys and the flake
    shorthands: `extra_packages`/`allow_unfree`/`permitted_insecure` land under
    `flake`; the shorthand's packages are added to a directly-nested
    `flake.extra_packages`, its other keys take precedence. Accepts a
    `ProfileConfig` (top-level defaults or an effective profile), which
    `UserConfig` also is.
    """
    result = user_cfg.model_dump(exclude_none=True, exclude=_NON_AGENT_KEYS)
    shorthand = {
        "extra_packages": user_cfg.extra_packages,
        "allow_unfree": user_cfg.allow_unfree,
        "permitted_insecure": user_cfg.permitted_insecure,
    }
    overrides = {key: value for key, value in shorthand.items() if value is not None}
    if overrides:
        flake = result.setdefault("flake", {})
        nested = flake.get("extra_packages")
        if nested is not None and user_cfg.extra_packages is not None:
            overrides["extra_packages"] = union(nested, user_cfg.extra_packages)
        flake.update(overrides)
    return result


def get_effective_agent_config(
    agent_name: str, user_cfg: ProfileConfig | None = None
) -> AgentConfig:
    """Return the validated agent config with user overrides applied.

    `user_cfg` is the resolved config (top-level defaults merged with the
    active profile, see ``UserConfig.effective``); when None the raw user config
    is used, so bundled-agent builds (`ap build`) get the shared defaults. The
    config is merged with the flat overrides (extra_packages, image_tag, flake,
    ...), then re-validated with the same Pydantic strategy as the agent files.
    Overrides apply to whatever agent is requested.

    `files` is the one list that APPENDS instead of replacing: the user's entries
    come after the bundled agent's (preserving mount order and the position of
    agent-owned built-ins before user files).

    Raises:
        KeyError: If the agent name is not found.
    """
    base = get_agent_config(agent_name)
    resolved = user_cfg if user_cfg is not None else get_user_config()
    overrides = _user_agent_overrides(resolved)
    if not overrides:
        return base
    if "files" in overrides:
        overrides["files"] = [f.model_dump(exclude_none=True) for f in base.files] + overrides[
            "files"
        ]
    merged = _deep_merge(base.model_dump(), overrides)
    return AgentConfig.model_validate(merged)


def load_agent_configs() -> dict[str, AgentConfig]:
    """Load all agent configurations from YAML files.

    Raises:
        FileNotFoundError: If the config directory doesn't exist.
        yaml.YAMLError: If a YAML file is malformed.
        ValueError: If a config fails validation.
    """
    config_dir = _config_dir()
    if not config_dir.exists():
        raise FileNotFoundError(f"Agent config directory not found: {config_dir}")

    configs: dict[str, AgentConfig] = {}
    for yaml_file in config_dir.glob("*.yaml"):
        agent_name = yaml_file.stem
        try:
            with open(yaml_file) as f:
                raw_config = yaml.safe_load(f)
            configs[agent_name] = AgentConfig.model_validate(raw_config)
        except yaml.YAMLError as e:
            raise yaml.YAMLError(f"Failed to parse {yaml_file}: {e}") from e
        except Exception as e:
            raise ValueError(f"Invalid config for agent '{agent_name}' in {yaml_file}: {e}") from e

    return configs


@functools.cache
def get_all_agent_names() -> list[str]:
    """Return the available agent names, sorted."""
    return sorted(load_agent_configs())


@functools.cache
def get_agent_config(agent_name: str) -> AgentConfig:
    """Return the validated config for an agent.

    Raises:
        KeyError: If the agent name is not found.
    """
    configs = load_agent_configs()
    if agent_name not in configs:
        available = ", ".join(sorted(configs))
        raise KeyError(f"Unknown agent '{agent_name}'. Available: {available}")

    return configs[agent_name]

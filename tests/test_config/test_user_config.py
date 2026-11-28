"""Tests for user-level config loading and merging."""

from pathlib import Path

import pytest
import yaml

from agent_pod.config import get_effective_agent_config, get_user_config, loader
from agent_pod.config.loader import CONFIG_NAME
from agent_pod.types import PassthroughEnv


@pytest.fixture
def isolated_paths(tmp_path, monkeypatch):
    """Home is tmp_path (global config); the working dir is its `project/` subdir."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(Path, "cwd", lambda: project)
    return tmp_path


def _write(tmp_path, rel: str, text: str) -> Path:
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


class TestGetUserConfig:
    def test_no_config_files_returns_empty(self, isolated_paths):
        cfg = get_user_config()
        assert cfg.agent is None
        assert cfg.session is None
        assert cfg.extra_packages is None

    def test_global_config_loads_run_options(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump(
                {
                    "agent": "opencode",
                    "session": "dev",
                    "context_files": ["docs/notes.md"],
                    "extra_packages": "uv",
                }
            ),
        )
        cfg = get_user_config()
        assert cfg.agent == "opencode"
        assert cfg.session == "dev"
        assert cfg.context_files == ["docs/notes.md"]
        # A bare string is coerced to a one-item list.
        assert cfg.extra_packages == ["uv"]

    def test_extra_packages_accepts_list_and_string(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"extra_packages": ["uv", "jq"]}),
        )
        assert get_user_config().extra_packages == ["uv", "jq"]

    def test_project_config_wins_over_global(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"agent": "opencode", "session": "dev"}),
        )
        _write(isolated_paths, f"project/{CONFIG_NAME}", yaml.safe_dump({"session": "stage"}))
        cfg = get_user_config()
        # Project overrides session but leaves unset global options intact.
        assert cfg.session == "stage"
        assert cfg.agent == "opencode"

    def test_overrides_merge_across_layers(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"extra_packages": ["uv"], "image_tag": "a:1"}),
        )
        _write(isolated_paths, f"project/{CONFIG_NAME}", yaml.safe_dump({"image_tag": "b:2"}))
        cfg = get_user_config()
        assert cfg.extra_packages == ["uv"]
        assert cfg.image_tag == "b:2"

    def test_list_entries_replace_not_append(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"passthrough_envs": [{"name": "A", "description": "var A"}]}),
        )
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"passthrough_envs": [{"name": "B", "description": "var B"}]}),
        )
        assert get_user_config().passthrough_envs == [PassthroughEnv(name="B", description="var B")]

    def test_unknown_default_agent_warns(self, isolated_paths, capsys):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"agent": "nope"}),
        )
        get_user_config()
        assert "default agent 'nope' is unknown" in capsys.readouterr().err

    def test_invalid_config_raises_value_error(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"session": 123}),
        )
        with pytest.raises(ValueError, match="Invalid user config"):
            get_user_config()


class TestGetEffectiveAgentConfig:
    def test_unchanged_without_overrides(self, isolated_paths):
        config = get_effective_agent_config("opencode")
        assert config.image_tag == "localhost/opencode-sandbox:latest"
        # extra_packages moved out of the bundled agent config entirely.
        assert config.flake.extra_packages == []

    def test_extra_packages_map_to_flake(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"extra_packages": ["uv", "jq"]}),
        )
        config = get_effective_agent_config("opencode")
        assert config.flake.extra_packages == ["uv", "jq"]
        # Untouched bundled fields are preserved.
        assert config.flake.dir == "config/agents/opencode"

    def test_flat_overrides_and_bundled_fields_kept(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump(
                {"image_tag": "localhost/custom:latest", "container_name": "my-instance"}
            ),
        )
        config = get_effective_agent_config("opencode")
        assert config.image_tag == "localhost/custom:latest"
        assert config.container_name == "my-instance"
        assert config.flake.dir == "config/agents/opencode"

    def test_overrides_apply_to_any_agent(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"agent": "opencode", "extra_packages": ["uv"]}),
        )
        # The config targets opencode, but overrides still apply to pi.
        config = get_effective_agent_config("pi")
        assert config.flake.extra_packages == ["uv"]

    def test_extra_packages_wins_over_nested_flake(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"extra_packages": ["uv"], "flake": {"dir": "config/agents/pi"}}),
        )
        config = get_effective_agent_config("opencode")
        assert config.flake.dir == "config/agents/pi"
        assert config.flake.extra_packages == ["uv"]

    def test_unfree_shorthands_map_to_flake(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"allow_unfree": True, "permitted_insecure": ["openssl-1.1.1w"]}),
        )
        config = get_effective_agent_config("opencode")
        assert config.flake.allow_unfree is True
        assert config.flake.permitted_insecure == ["openssl-1.1.1w"]

    def test_unfree_shorthands_wins_over_nested_flake(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump(
                {
                    "allow_unfree": True,
                    "flake": {"allow_unfree": False, "permitted_insecure": ["a:1"]},
                }
            ),
        )
        config = get_effective_agent_config("opencode")
        # Top-level shorthand takes precedence over the nested flake field.
        assert config.flake.allow_unfree is True
        assert config.flake.permitted_insecure == ["a:1"]

    def test_unfree_defaults_when_unset(self, isolated_paths):
        config = get_effective_agent_config("opencode")
        assert config.flake.allow_unfree is False
        assert config.flake.permitted_insecure == []

    def test_lists_replace_bundled_values(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump(
                {
                    "passthrough_envs": [
                        {"name": "SCALAWAY_TOKEN", "description": "scalaway access token"}
                    ]
                }
            ),
        )
        config = get_effective_agent_config("opencode")
        # Replace semantics: bundled passthrough list is fully replaced.
        assert config.passthrough_envs == [
            PassthroughEnv(name="SCALAWAY_TOKEN", description="scalaway access token")
        ]

    def test_user_files_append_to_bundled(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump(
                {
                    "files": [
                        {
                            "source": "~/extra/notes.md",
                            "name": "notes.md",
                            "permissions": "ro",
                            "description": "extra notes",
                        }
                    ]
                }
            ),
        )
        config = get_effective_agent_config("opencode")
        # The agent's own entries come first (builtins keep their position) and
        # the user's entries are appended.
        assert any(f.source == "builtin:instructions" for f in config.files)
        assert any(f.source == "builtin:ephemeral-git-workflow" for f in config.files)
        assert config.files[-1].name == "notes.md"
        assert config.files[-1].source == "~/extra/notes.md"
        assert config.files[-1].permissions == "ro"
        assert config.files[-1].description == "extra notes"

    def test_user_files_append_applies_to_any_agent(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump(
                {"files": [{"name": "tools", "permissions": "rw", "description": "tools dir"}]}
            ),
        )
        config = get_effective_agent_config("pi")
        assert config.files[-1].name == "tools"
        # pi's own writable state (auth.json, sessions) is still present.
        assert any(
            f.name == "auth.json" and not f.seed and f.permissions == "rw" for f in config.files
        )

    def test_bad_type_fails_validation(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"extra_packages": [1]}),
        )
        # Bad types fail Pydantic validation (the same strategy as agent files),
        # surfacing as a ValueError from the user config load.
        with pytest.raises(ValueError, match="Input should be a valid string"):
            get_effective_agent_config("opencode")

    def test_passthrough_env_requires_description(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"passthrough_envs": [{"name": "MY_API_KEY"}]}),
        )
        # Every passthrough env must carry a description (it feeds the generated
        # agent instructions), so a bare name is rejected at load time.
        with pytest.raises(ValueError, match="Invalid user config") as exc:
            get_user_config()
        assert "passthrough_envs" in str(exc.value)


class TestProfileEffectiveConfig:
    def test_profile_config_reaches_agent_config(self, isolated_paths):
        """Profile-level passthrough envs, tmpfs, packages and files resolve into
        the AgentConfig an agent actually runs with (top-level defaults merged,
        profile winning per key)."""
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump(
                {
                    # Self-referential overlay; only `env-prod` is resolved here.
                    "profiles": {
                        "env-prod": {
                            "agent": "pi",
                            "passthrough_envs": [
                                {"name": "AWS_ACCESS_KEY_ID", "description": "aws access key"}
                            ],
                            "tmpfs_mounts": {"/root/.cache": "size=512m"},
                            "extra_packages": ["pulumi"],
                            "files": [{"name": "prod-secrets", "permissions": "rw", "seed": True}],
                        }
                    }
                }
            ),
        )
        eff = get_user_config().effective("env-prod")
        config = get_effective_agent_config("pi", eff)
        assert config.passthrough_envs == [
            PassthroughEnv(name="AWS_ACCESS_KEY_ID", description="aws access key")
        ]
        # Profile tmpfs is merged onto the bundled default mount.
        assert config.tmpfs_mounts["/root/.cache"] == "size=512m"
        assert config.flake.extra_packages == ["pulumi"]
        assert config.files[-1].name == "prod-secrets"
        # Mount order preserved: agent builtins first, profile files appended.
        assert any(f.source.startswith("builtin:") for f in config.files)
        assert config.files[-1].seed is True

    def test_top_level_defaults_are_baseline_for_all_profiles(self, isolated_paths):
        """Top-level config is the baseline applied to every profile unless the
        profile overrides that key (files append after the baseline)."""
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump(
                {
                    "passthrough_envs": [{"name": "BASE_TOKEN", "description": "base token"}],
                    "extra_packages": ["curl"],
                    "files": [{"name": "base.md", "permissions": "ro"}],
                    "profiles": {
                        "extended": {
                            "passthrough_envs": [
                                {"name": "EXTRA_TOKEN", "description": "extra token"}
                            ],
                            "files": [{"name": "extra.md", "permissions": "ro"}],
                        }
                    },
                }
            ),
        )
        user_cfg = get_user_config()
        # A profile with no overrides inherits the baseline wholesale.
        bare = get_effective_agent_config("opencode", user_cfg.effective("default"))
        assert bare.passthrough_envs == [
            PassthroughEnv(name="BASE_TOKEN", description="base token")
        ]
        assert bare.flake.extra_packages == ["curl"]
        assert bare.files[-1].name == "base.md"
        # The overriding profile replaces per key, and appends its files after
        # the baseline's.
        extended = get_effective_agent_config("opencode", user_cfg.effective("extended"))
        assert extended.passthrough_envs == [
            PassthroughEnv(name="EXTRA_TOKEN", description="extra token")
        ]  # overridden
        assert extended.flake.extra_packages == ["curl"]  # inherited
        names = [f.name for f in extended.files]
        assert names.index("base.md") < names.index("extra.md")

    def test_unset_profile_keys_fall_back_to_baseline(self, isolated_paths):
        """Any config option is supplyable per profile; keys a profile omits come
        from the top-level baseline (agent config still fully resolves)."""
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump(
                {
                    "image_tag": "v1",
                    "allow_unfree": True,
                    "profiles": {"notes": {"extra_args": ["--pdb"]}},
                }
            ),
        )
        cfg = get_user_config()
        eff = cfg.effective("notes")
        assert eff.image_tag == "v1"
        assert eff.allow_unfree is True
        assert eff.extra_args == ["--pdb"]
        config = get_effective_agent_config("opencode", eff)
        assert config.image_tag == "v1"
        assert config.flake.allow_unfree is True


class TestNetworkRestriction:
    """The network is unrestricted by default; a repo or profile can lock it down."""

    def _network(self, profile: str = "default"):
        return get_effective_agent_config("pi", get_user_config().effective(profile)).network

    def test_unrestricted_by_default(self, isolated_paths):
        _write(isolated_paths, CONFIG_NAME, yaml.safe_dump({"agent": "pi"}))
        assert self._network().mode == "full"

    def test_repo_config_restricts_over_global(self, isolated_paths):
        _write(isolated_paths, CONFIG_NAME, yaml.safe_dump({"network": {"mode": "full"}}))
        _write(
            isolated_paths,
            f"project/{CONFIG_NAME}",
            yaml.safe_dump({"network": {"mode": "allowlist", "allow": ["pypi.org"]}}),
        )
        network = self._network()
        assert network.mode == "allowlist"
        assert network.allow == ["pypi.org"]

    def test_profile_restricts_over_top_level(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            yaml.safe_dump({"profiles": {"locked": {"network": {"mode": "allowlist"}}}}),
        )
        assert self._network().mode == "full"
        assert self._network("locked").mode == "allowlist"


class TestGlobalConfigLocation:
    def test_old_location_is_read_with_a_move_hint(self, isolated_paths, capsys):
        _write(isolated_paths, f".config/container-agents/{CONFIG_NAME}", "agent: opencode\n")
        loader._warned_legacy.clear()

        assert get_user_config().agent == "opencode"
        err = capsys.readouterr().err
        assert "mv " in err and str(isolated_paths / CONFIG_NAME) in err

    def test_new_location_wins_over_the_old_one(self, isolated_paths, capsys):
        _write(isolated_paths, f".config/container-agents/{CONFIG_NAME}", "agent: opencode\n")
        _write(isolated_paths, CONFIG_NAME, "agent: claude\n")
        loader._warned_legacy.clear()

        assert get_user_config().agent == "claude"
        assert "ignoring old global config" in capsys.readouterr().err

    def test_running_from_home_reads_the_file_once(self, isolated_paths, monkeypatch):
        """In the home dir the project and global configs are the same file."""
        monkeypatch.setattr(Path, "cwd", lambda: isolated_paths)
        _write(isolated_paths, CONFIG_NAME, "agent: claude\n")

        assert loader.user_config_paths() == [isolated_paths / CONFIG_NAME]
        assert get_user_config().agent == "claude"


class TestExtraPackagesAddUp:
    """`extra_packages` combines across every layer instead of being replaced."""

    def _packages(self, profile: str = "default") -> list[str]:
        cfg = get_user_config().effective(profile)
        return get_effective_agent_config(cfg.agent or "pi", cfg).flake.extra_packages

    def test_global_project_and_profile_lists_combine(self, isolated_paths):
        _write(isolated_paths, CONFIG_NAME, "extra_packages: [curl]\n")
        _write(
            isolated_paths,
            f"project/{CONFIG_NAME}",
            "extra_packages: [uv, curl]\nprofiles:\n  audio:\n    extra_packages: [sox]\n",
        )
        assert self._packages() == ["curl", "uv"]
        assert self._packages("audio") == ["curl", "uv", "sox"]

    def test_same_profile_in_both_files_combines(self, isolated_paths):
        _write(isolated_paths, CONFIG_NAME, "profiles:\n  p:\n    extra_packages: [jq]\n")
        project = "profiles:\n  p:\n    extra_packages: [uv]\n"
        _write(isolated_paths, f"project/{CONFIG_NAME}", project)
        assert self._packages("p") == ["jq", "uv"]

    def test_shorthand_and_flake_field_combine(self, isolated_paths):
        _write(
            isolated_paths,
            CONFIG_NAME,
            "extra_packages: [uv]\nflake:\n  extra_packages: [jq]\n",
        )
        assert sorted(self._packages()) == ["jq", "uv"]

    def test_other_lists_still_replace(self, isolated_paths):
        _write(isolated_paths, CONFIG_NAME, "extra_args: [--a]\n")
        _write(isolated_paths, f"project/{CONFIG_NAME}", "extra_args: [--b]\n")
        assert get_user_config().extra_args == ["--b"]

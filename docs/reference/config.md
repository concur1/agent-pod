---
title: Config files
---

# Config files

Read from (in order of precedence):

- Global: `~/.agent-pod.yaml`
- Project: `.agent-pod.yaml` in the current working directory

Both files are validated with Pydantic using the same strategy as the bundled
agent configs, so malformed YAML or bad types fail with a clear error. An
unknown default `agent` is warned about and ignored.

<!-- generated:config-keys:start -->
## Config keys

Every key you can set, generated from the Pydantic config models so the reference can't drift from the validator.

### Top-level config and profiles

The top level of a config file accepts every key below; all but `profile`/`profiles` are also valid inside a `profiles.<name>` entry.

| Key | Type | Default | Description |
|---|---|---|---|
| `agent` | `str \| null` | `null` | Default agent for `ap run`/`build`/`sessions` when none is given on the CLI. |
| `context_files` | `list[str] \| null` | `null` | Default `--context-file` entries (HOST_PATH[:NAME]). |
| `files` | `list[FileMount] \| null` | `null` | File/dir mounts appended to the agent's `files` (see AgentConfig.files); a later mount at the same container path replaces an earlier one. |
| `extra_args` | `list[str] \| null` | `null` | Default extra args forwarded to the agent. |
| `settings_file` | `str \| null` | `null` | Default `--settings-file` path. |
| `session` | `str \| null` | `null` | Default --session value. |
| `ephemeral` | `bool` | `true` | Ephemeral git sessions: in a git repo, mount the .git read-only and let the container commit to its own session repo; its `agent/<profile>/<session>/*` branches are copied into your repo as they change — only committed work reaches the host. Default true; `ephemeral: false` (`ap run --no-ephemeral`) mounts the working tree directly at /sandbox. |
| `flake` | `FlakeOverrides \| null` | `null` | Override of the agent's `flake` config (see AgentConfig.flake). |
| `extra_packages` | `list[str] \| null` | `null` | Nix packages to add to the agent's flake image (shorthand for `flake.extra_packages`, so it applies to whichever agent is run). Adds up across layers: global, project and profile lists are combined, never replaced. A single string is accepted as a one-item list. |
| `allow_unfree` | `bool \| null` | `null` | Shorthand for `flake.allow_unfree`: allow unfree nixpkgs packages in the agent image. |
| `permitted_insecure` | `list[str] \| null` | `null` | Shorthand for `flake.permitted_insecure`: exact nixpkgs package versions allowed despite being marked insecure. |
| `image_tag` | `str \| null` | `null` | See AgentConfig.image_tag |
| `container_name` | `str \| null` | `null` | See AgentConfig.container_name |
| `container_home` | `str \| null` | `null` | See AgentConfig.container_home |
| `tmpfs_mounts` | `dict[str, str] \| null` | `null` | See AgentConfig.tmpfs_mounts |
| `devices` | `list[str] \| null` | `null` | See AgentConfig.devices |
| `passthrough_envs` | `list[PassthroughEnv] \| null` | `null` | See AgentConfig.passthrough_envs |
| `prompt` | `str \| null` | `null` | See AgentConfig.prompt — optional custom prompt injected into the generated agent instructions. |
| `resources` | `ResourcesConfig \| null` | `null` | Container resource limits for every run: `cpus` (`--cpus`), `memory` (`--memory`, e.g. `4g`), `pids` (`--pids-limit`). Unset means podman's defaults; fields override separately. |
| `task_timeout` | `str \| null` | `null` | Time limit for `ap run --task` (`30s`, `45m`, `2h`; `0` for none). Default 60m; `--timeout` overrides it. |
| `network` | `NetworkOverrides \| null` | `null` | Sandbox egress (see NetworkConfig). `mode` and `allow` override separately, so a profile can switch `mode` and keep the top-level `allow`. |
| `verify` | `VerifyOverrides \| null` | `null` | Checks `ap verify` runs on a session branch (see VerifyConfig). `commands`, `timeout` and `rounds` override separately. |
| `review` | `ReviewOverrides \| null` | `null` | Agent review of a session branch (see ReviewConfig). `profile` and `timeout` override separately. |
| `profile` | `str \| null` | `null` | Default profile name for `ap run`/`plan`. |
| `risk` | `RiskConfig \| null` | `null` | Risk rules an agent judges each change against (`ap risk`, and after a passing `ap run --task --verify`). Top level only, and read from the mainline branch's copy of the project config — editing it in a working tree or branch has no effect until it is merged. |
| `merge` | `MergeConfig \| null` | `null` | Which risk tiers `ap merge` / `--merge` land on the mainline unattended. Top level only, and read from the mainline branch's copy of the project config, like `risk`. |
| `profiles` | `dict[str, ProfileConfig]` | `{}` | Named profiles: overrides on top of the top-level defaults, plus the `agent/<profile>/<id>` branch namespace for auto-generated sessions. |

### `files` entries

Each entry of the `files` list.

| Key | Type | Default | Description |
|---|---|---|---|
| `source` | `str \| null` | `null` | Host file or folder to mount, or a `builtin:` generator id (`builtin:instructions`, `builtin:ephemeral-git-workflow`, `builtin:agent-pod-config`) for content agent-pod generates at runtime. `~` and `$VAR` are expanded. Omit for a writable state file/dir with no host seed (it is created empty in the session state dir). |
| `name` | `str` | `—` | Mount name; the container path defaults to `<container_home>/<name>`. Slash-separated names nest (e.g. `skills/ephemeral-git-workflow/SKILL.md`). |
| `permissions` | `ro \| rw` | `—` | Mount permissions: read-only (`ro`) or read/write (`rw`). |
| `description` | `str \| null` | `null` | Human-readable description shown by `ap plan`. |
| `target` | `str \| null` | `null` | Absolute container path override; defaults to `<container_home>/<name>` (e.g. opencode's auth.json lives outside its home). |
| `optional` | `bool` | `false` | Skip silently if the host `source` is missing (default False prints a warning and skips). Writable state entries are always created. |
| `context` | `bool` | `false` | Treat the file as a context file: mounted read-only into the shared contexts dir, listed in the generated instructions, and passed to pi as an `@<path>` arg. `--context-file` / the `context_files` config key are sugar for a `context: true` files entry; adding `context: true` here is the generic form. |
| `seed` | `bool` | `false` | For read/write files: copy the host `source` into the session state dir on first run, then mount the copy writable so the host file is never modified. |
| `shared` | `bool` | `false` | For writable state: keep it in the agent's shared state dir (`<agent>/.shared/`) instead of the session's, so it persists across sessions (e.g. logins). `ap sessions --rm` leaves it in place. Mounts nested inside a shared dir are mounted on top of it; an entry whose state already sits at its container path inside one (e.g. a seeded `config/settings.json` under a shared `config` dir) is not mounted separately, so the agent can replace the file atomically. |
| `secret` | `bool` | `false` | Flag the mount as `[secret]` in `ap plan`; values never shown. |
| `type` | `file \| dir \| null` | `null` | Explicit file/dir kind for writable state entries; inferred when omitted (`file` when `seed` is set, otherwise from the source's type or the name's extension). |

### `passthrough_envs` entries

Each entry of the `passthrough_envs` list; every forwarded variable needs a description so the generated agent instructions can say what it grants.

| Key | Type | Default | Description |
|---|---|---|---|
| `name` | `str` | `—` | Environment variable name to forward from the host into the container. |
| `description` | `str` | `—` | Human-readable description of what the variable is for; required, so the generated agent instructions and `ap plan` can tell the agent what each forwarded credential grants and whether it is a secret. |

### `flake` entries

`flake` overrides the agent's flake config.

| Key | Type | Default | Description |
|---|---|---|---|
| `dir` | `str \| null` | `null` | See FlakeConfig.dir |
| `extra_packages` | `list[str] \| null` | `null` | See FlakeConfig.extra_packages |
| `allow_unfree` | `bool \| null` | `null` | See FlakeConfig.allow_unfree |
| `permitted_insecure` | `list[str] \| null` | `null` | See FlakeConfig.permitted_insecure |

### `network` entries

`network` sets the sandbox's egress posture and allowlist.

| Key | Type | Default | Description |
|---|---|---|---|
| `mode` | `allowlist \| full \| none \| null` | `null` | `full` (default): unrestricted outbound network. `allowlist`: the agent has no route out and no DNS; HTTP(S) goes through an egress proxy that only connects to the agent's `required_hosts` plus `allow`, and only to public addresses. `none`: no network at all. |
| `allow` | `list[str] \| null` | `null` | Hosts the agent may reach in `allowlist` mode, on top of its `required_hosts`: exact hostnames or `*.domain` for any subdomain. Empty by default; a blocked request names the host to add here. Replaces (does not extend) the list from a lower layer, so a profile that sets it must repeat the top-level hosts it needs. |

### `risk` entries

`risk` holds the rules an agent judges each change's risk tier against. It is read from the mainline branch's committed `.agent-pod.yaml` (and the global config), never from a working tree or an agent's branch.

| Key | Type | Default | Description |
|---|---|---|---|
| `high` | `list[str]` | `[]` | Plain-language descriptions of changes that are high risk. An agent judges each change against all the rules and picks the tier; with no rules it uses its own judgement. |
| `medium` | `list[str]` | `[]` | Plain-language descriptions of changes that are medium risk. An agent judges each change against all the rules and picks the tier; with no rules it uses its own judgement. |
| `low` | `list[str]` | `[]` | Plain-language descriptions of changes that are low risk. An agent judges each change against all the rules and picks the tier; with no rules it uses its own judgement. |
| `profile` | `str \| null` | `null` | Profile whose agent assesses the risk; default: `review.profile`. It runs locked down like the reviewer, as its own `<session>-risk` session. |
| `timeout` | `str` | `"20m"` | Time limit for one assessment; `0` for none. |

### `merge` entries

`merge` sets which risk tiers `ap merge` / `ap run --task --verify --merge` land on the mainline without a person. Like `risk`, it is read from the mainline branch's committed `.agent-pod.yaml` (and the global config).

| Key | Type | Default | Description |
|---|---|---|---|
| `auto` | `none \| low \| medium \| high` | `"low"` | Highest risk tier merged without a person: a change at or below it is squashed onto the mainline, verified again and fast-forwarded; one above it is left on its branch. `none` turns auto-merge off. |
| `attempts` | `int` | `3` | Times to re-squash and re-verify when the mainline moves mid-merge. |

### `verify` entries

`verify` declares the checks `ap verify` / `ap run --task --verify` run on a session branch.

| Key | Type | Default | Description |
|---|---|---|---|
| `commands` | `list[str] \| null` | `null` | Shell commands `ap verify` runs, in order, on a fresh export of the session branch in a container without the agent (e.g. `make check`, `make test`). Every command runs; verify passes only if all exit 0. Read from the host's config, never from the agent's branch. Unset: `ap verify` refuses to run. |
| `timeout` | `str \| null` | `null` | Time limit for the whole verify run (`30s`, `45m`, `2h`; `0` for none). |
| `rounds` | `int \| null` | `null` | Attempts `ap run --task --verify` makes: after a failed verify the same session is resumed with the failures as its next task, until verify passes, the task fails, or this many rounds ran. `--rounds` overrides it. |

### `review` entries

`review` picks the profile that reviews a session branch, and its time limit.

| Key | Type | Default | Description |
|---|---|---|---|
| `profile` | `str \| null` | `null` | Profile whose agent reviews a session branch (`ap review`, `ap run --task --verify --review`): its agent, model (`extra_args`) and `prompt` apply, but it always runs with network access to its model API only, the code read-only, and its own `<session>-review` state. |
| `timeout` | `str \| null` | `null` | Time limit for one review (`30s`, `45m`, `2h`; `0` for none). |
<!-- generated:config-keys:end -->


Values are merged lowest-to-highest precedence, so more specific layers win:

```text
bundled agent config  <  global config  <  project config  <  CLI flags
```

Merge semantics:

- **dicts merge key-by-key** (e.g. `flake`, `tmpfs_mounts`);
- **lists and scalars are replaced** — a higher layer fully replaces a lower
  layer's list rather than appending — with two exceptions:
- **`files` is appended** to the bundled agent's list, so your file entries
  are added without dropping the agent's own (built-in instruction/skill
  mounts keep their position before your entries);
- **`extra_packages` adds up** across every layer — global, project and
  profile lists (and `flake.extra_packages`) are combined, duplicates dropped.
  A higher layer can add packages but not remove a lower layer's.

Only the fields you set need to appear; the rest fall back to the bundled
agent config / CLI defaults.

## Example

The same config as annotated snippets. The
[`agent-pod.example.yaml`](https://github.com/concur1/agent-pod/blob/main/agent-pod.example.yaml)
at the repo root is the fully-commented, pasteable version.

=== "Run defaults"

    ```yaml
    agent: opencode            # (1)!
    session: dev               # (2)!
    bash: false                # (3)!
    context_files:             # (4)!
      - docs/notes.md
      - docs/api.md:api.md
    settings_file: ~/.pi/settings.json   # (5)!
    extra_args: [--model, sonnet]        # (6)!
    ```

    1. Default agent for `ap run`, `build`, and `sessions`.
    2. Persistent session name used by every run.
    3. Run the agent directly instead of through an interactive bash shell.
    4. Context files mounted read-only and shown to the agent.
    5. Path to pi settings used when building the sandbox image.
    6. Extra arguments forwarded to the agent.

=== "Agent-config overrides"

    Flat top-level keys, applied to whichever agent is run:

    ```yaml
    extra_packages:                              # (1)!
      - uv
      - jq
    allow_unfree: true                           # (2)!
    permitted_insecure: [openssl-1.1.1w]         # (3)!
    passthrough_envs:                           # (4)!
      - name: MY_API_KEY
        description: API key for the my.example service
    image_tag: localhost/opencode-sandbox:latest # (5)!
    tmpfs_mounts:                                # (6)!
      /tmp: rw,exec,size=512m
    ```

    1. Runtime tooling (raw nixpkgs attrs, e.g. `nodejs_22` not `node:22`)
       added to the flake image; shorthand for `flake.extra_packages`. A bare
       string like `uv` is accepted as a one-item list.
    2. Permit unfree-licensed packages (default: deny).
    3. Permit the exact version of a package with known vulnerabilities
       (default: deny — an agent sandbox executes potentially untrusted code).
    4. Opt-in to forwarding these env vars into the sandbox; no vars are
       forwarded by default, so `ap plan` won't list unused API keys unless
       you ask for them. Each entry is a `name` plus a **required**
       `description` (shown in `ap plan` and in the generated agent
       instructions, so the agent understands what each forwarded value is
       for).
    5. Override the built image tag.
    6. Extra tmpfs mounts.

=== "Files"

    `files` entries are appended to the agent's own `files` list:

    ```yaml
    files:
      - source: ~/dotfiles/aliases.sh   # (1)!
        name: .bashrc.d/aliases.sh      # (2)!
        permissions: ro                 # (3)!
        description: shared aliases     # (4)!
      - source: ./docs/spec.md          # (5)!
        name: spec.md
        context: true                   # (6)!
        description: spec shown to every agent run
      - name: scratch                   # (7)!
        permissions: rw
        description: scratch area (writable state dir)
    ```

    1. `source` — host file/folder, or a `builtin:` generator
       (`builtin:instructions`, `builtin:ephemeral-git-workflow`); omit for a writable
       state file/dir.
    2. `name` — mount name; container path defaults to
       `<container_home>/<name>`.
    3. `permissions` — `ro` or `rw`.
    4. `description` — shown by `ap plan`.
    5. `target` (not shown) — absolute container path override; `optional`
       skips silently if the host `source` is missing.
    6. `context` — mount read-only into the shared contexts dir and
       `@`-reference it in instructions + pi args (the generic form of
       `context_files:`/`--context-file`, which are sugar for it).
    7. Writable state entry — no `source`; `type` (`file`|`dir`) inferred;
       `seed` copies host `source` into session state on first run; `secret`
       flags it `[secret]` in `ap plan`.

## Overridable fields

The config can override any `AgentConfig` field as a flat key (`flake`,
`image_tag`, `container_name`, `container_home`, `files`, `tmpfs_mounts`,
`passthrough_envs`, `prompt`). Notably:

- `passthrough_envs` is the opt-in for env forwarding — no vars are forwarded
  by default, and each entry requires a `name` and a `description` (the
  description feeds `ap plan` and the generated agent instructions).
- `prompt` is an optional custom prompt (per profile or top-level) injected
  at the top of the generated agent instructions, so the agent reads its role
  and task before it sees the sandbox grants.
- The generated instructions (mounted as the agent's AGENTS.md) tell the
  agent what it can reach: its mounts (secrets flagged), the forwarded env
  vars with their descriptions, and the network posture.
- `extra_packages` adds runtime tooling (e.g. `uv`) to the agent's flake
  image; it was removed from the bundled agent configs, so the user config is
  the source of truth for it. Overrides apply to whatever agent is run, so a
  config like `extra_packages: uv` gives every agent that package.
- Two nixpkgs safety gates are surfaced as overrides: `allow_unfree` (default
  false) permits unfree-licensed packages (e.g. `unrar`), and
  `permitted_insecure` (default empty) permits the exact version of a package
  with known vulnerabilities — default-deny, since an agent sandbox executes
  potentially untrusted code.

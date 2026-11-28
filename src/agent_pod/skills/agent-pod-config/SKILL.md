---
name: agent-pod-config
description: How to read, write, and edit agent-pod's `.agent-pod.yaml` sandbox config — mounts, profiles, passthrough env vars, network allowlist, nix packages, and the image/flake overrides. Use when a task involves configuring agent-pod itself (creating or editing .agent-pod.yaml, adding a mount or profile, allowing a blocked host, or changing the sandbox's tools/envs).
---

# Configuring agent-pod (`.agent-pod.yaml`)

`.agent-pod.yaml` is the config file that controls how `ap run` builds and
launches a sandbox. Editing it changes what the **next** session gets; it does
not change the session you are in.

Two files are read, and merged (project wins per key):

| Scope | Path |
|---|---|
| Global | `~/.agent-pod.yaml` |
| Project | `./.agent-pod.yaml` in the working directory |

Full precedence:

```text
bundled agent config  <  global  <  project  <  CLI flags
```

Merge semantics: **dicts** (e.g. `flake`, `tmpfs_mounts`) merge key-by-key;
**lists and scalars are replaced** by a higher layer — except `files`, which
**appends** to the bundled agent's entries, and `extra_packages`, which **adds
up** across global, project and profile layers. Only set the keys you care
about.

## Validating an edit

There is no schema command, but the file is validated by pydantic on load, so a
bad type fails `ap run` with a clear message. **Unknown keys are silently
ignored**, though — a typo doesn't warn, it just has no effect. Preview the exact
mounts and env vars an edit produces before launching:

```sh
ap plan <profile>
```

`ap plan` renders the same mount list the runner uses, with secrets flagged and
never shown. `ap init` generates a barebones config interactively if you want a
starting point.

## Top-level keys

Common ones; agent-pod's `docs/reference/config.md` and the annotated
`agent-pod.example.yaml` at its repo root document every key.

| Key | Meaning |
|---|---|
| `agent` | Default harness for `ap run` when none is given (`pi`, `opencode`, `claude`). |
| `session` | Default `--session` value. |
| `ephemeral` | Default `true`: mount the repo's `.git` read-only and let the container commit to its own session repo, whose `agent/<profile>/<session>/*` branches are copied into the host repo as they change. `false` mounts the working tree directly at `/sandbox`. |
| `context_files` | Default `--context-file` entries, `HOST_PATH[:NAME]`. |
| `files` | Extra mounts; appends to the agent's own list. |
| `passthrough_envs` | Host env vars to forward into the sandbox (each needs a `description`). |
| `extra_packages` | Nix packages added to the image (e.g. `uv`, `jq`); shorthand for `flake.extra_packages`. |
| `flake` | Image/flake overrides: `dir`, `extra_packages`, `allow_unfree`, `permitted_insecure`. |
| `prompt` | Custom text injected into the generated agent instructions. |
| `network` | Egress: `mode` (`full` default, `allowlist`, `none`) and `allow` (extra hosts). See below. |
| `resources` | Container limits for every run: `cpus`, `memory` (e.g. `4g`), `pids`. |
| `task_timeout` | Time limit for `ap run --task` runs (`45m`, `2h`; `0` for none; default `60m`). |
| `verify` | Checks `ap verify` / `ap run --task --verify` run on a session branch without the agent: `commands` (e.g. `[make check, make test]`), `timeout` (default `30m`) and `rounds` (attempts with `--verify`, default `3`). They run in the same image, so a check needing a tool (exit `127`) needs it in `extra_packages`. |
| `risk` | Plain-language rules under `high` / `medium` / `low` that an agent judges each change's risk tier against (`ap risk`, and after a passing `--verify` run), plus `profile` and `timeout`. Top level only, and **read from the mainline branch's committed config**: editing it in a session has no effect until the user merges it. |
| `merge` | Which risk tiers land on the mainline unattended (`ap merge`, `ap run --task --verify --merge`): `auto` (`none`/`low`/`medium`/`high`, default `low`) and `attempts`. Read from the mainline's committed config like `risk`; a change that edits `.agent-pod.yaml` is never merged unattended. |
| `review` | Agent review (`ap review`, `ap run --task --verify --review`): `profile` (default `reviewer`, must exist under `profiles`) and `timeout` (default `20m`). The reviewer always runs read-only with model-API-only network, whatever its profile's `network` says. |
| `profile` / `profiles` | Default profile and named profile overlays. |
| `image_tag`, `container_name`, `container_home`, `tmpfs_mounts` | Lower-level container settings. |

## Profiles are overlays

A profile is a delta on top of the top-level keys, not a separate config: the
top level is the baseline for every profile, and `profiles.<name>` overrides per
key. `ap run <profile>` (or the positional argument) selects it.

```yaml
agent: pi
session: dev

profiles:
  readonly:
    agent: claude
    extra_args: [--model, sonnet]
  skills:
    files:
      - source: ~/.agent/skills
        name: skills
        permissions: rw
        seed: true
```

## `files` entries

The most-used key. Each entry mounts a host path (or generated content) into the
sandbox:

```yaml
files:
  - source: ~/dotfiles/aliases.sh   # host file/dir, or a `builtin:` id; omit for empty state
    name: .bashrc.d/aliases.sh      # container path defaults to <container_home>/<name>
    permissions: ro                 # ro | rw
    description: shared aliases     # shown by `ap plan`
  - source: ./docs/spec.md
    name: spec.md
    context: true                   # mount ro + @-reference it in instructions
  - source: ~/.config/myagent/config.json
    name: config.json
    permissions: rw
    seed: true                      # copy host file into session state on first run
    secret: true                    # flag [secret] in `ap plan`
  - name: scratch                   # no source: empty writable state dir/file
    permissions: rw
```

Other entry fields: `target` (absolute container path override), `optional`
(skip silently when `source` is missing), `type` (`file`/`dir` for state), and
`shared` (keep writable state across sessions in the agent's `.shared` dir).

A later entry at the same container path replaces an earlier one — that is how a
profile flips the bundled read-only `~/.agent/skills` mount to read/write.

## Environment variables

Forwarding a host variable requires a description, so the generated sandbox
instructions and `ap plan` can tell the agent what the value grants:

```yaml
passthrough_envs:
  - name: HF_TOKEN
    description: Hugging Face token for model downloads
```

The var is only forwarded when it is set in the launching shell; a missing one
aborts the launch with an error. Credential-looking names are flagged `[secret]`.

## Network access (`network`)

By default (`mode: full`) the sandbox has unrestricted outbound network. With
`network: {mode: allowlist}` it has **no direct route out and no DNS**. HTTP(S)
goes through an egress proxy (`HTTPS_PROXY` is set) that only connects to the
agent's own required hosts (e.g. its model API) plus `network.allow`, and only
to public addresses. Nothing else is allowed — not package registries, not
GitHub.

**Recognising a block:** the request fails with
`403 Blocked by agent-pod: add <host> to network.allow in .agent-pod.yaml`
(often wrapped, e.g. `Tunnel connection failed: 403 ...` or `ProxyError`;
curl shows only `CONNECT tunnel failed, response 403` unless run with `-v`).
Every refusal is also listed in `/run/agent-pod/egress/denied.log` as
`KIND COUNT HOST` — check it whenever a network call fails or hangs:

| Kind | Meaning | Fix |
|---|---|---|
| `BLOCK` | host not allowlisted | add it to `network.allow` |
| `PRIVATE` | host resolves to a loopback/LAN/metadata address | not allowable by design |
| `UNRESOLVED` | host doesn't resolve | check the hostname |

A tool that resolves names itself instead of using the proxy (some SSH/git
transports, raw sockets, tools ignoring `HTTPS_PROXY`) fails with a DNS or
connection error and **never shows up in the log**. Prefer HTTPS remotes and
proxy-aware tools.

**Allowing a host:**

```yaml
network:
  allow:
    - pypi.org
    - "*.pythonhosted.org"   # any subdomain (not the domain itself)
```

Entries are hostnames or `*.domain`; IPs, ports, URLs and a bare `*` are
rejected. **`allow` replaces, not extends**: a profile that sets its own
`network.allow` must repeat the top-level hosts it still needs (setting only
`network.mode` in a profile keeps the top-level `allow`). The change applies to
the **next** session: commit it to the project's `.agent-pod.yaml` (it reaches
the user like any other commit) and tell the user why it's needed — or ask them
to add it. Only allow what the task needs; every allowed host is also a way for
data to leave the sandbox.

Common hosts:

| Need | Hosts |
|---|---|
| Python packages (pip, uv) | `pypi.org`, `files.pythonhosted.org` |
| npm | `registry.npmjs.org` |
| GitHub over HTTPS | `github.com`, `codeload.github.com`, `objects.githubusercontent.com` |
| Nix binary cache | `cache.nixos.org` |
| Hugging Face | `huggingface.co`, plus its download CDN hosts |

Downloads often redirect to CDN hosts not listed here; after a failed run,
`denied.log` names exactly which ones to add.

Switching between `{mode: allowlist}`, `{mode: full}` (no restriction) and
`{mode: none}` (no networking) is the user's call, not something to switch to
quietly.

## Rules

- **Don't invent keys.** Only the documented keys have an effect, and unknown
  keys are silently ignored (no warning) — so a typo looks like it worked. Check
  `agent-pod.example.yaml` at the agent-pod repo root when unsure of a shape.
- **`files` and `extra_packages` append, everything else replaces.** To drop a
  bundled mount, you can't remove it with a config entry — override its
  container path with your own entry instead. A package from a lower layer
  can't be removed either; add packages only where they're needed.
- **`extra_packages` are raw nixpkgs attribute names** (e.g. `nodejs_22`), not
  distro package names. Unfree/insecure packages need `allow_unfree: true` /
  `permitted_insecure: ["<pkg>-<version>"]`.
- **Edits apply to future sessions.** The current sandbox's mounts are fixed at
  launch; there is no reload.

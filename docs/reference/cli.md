---
title: Command line
---

# Command line

The reference for the `ap` command: commands, options, and supported agents.

## Commands

| Command | Description |
|---|---|
| `run [profile]` | Build the image and launch the agent under a profile; with `--task`/`--task-file`, run it unattended (see [Run an agent on a task](../guides/tasks.md)) |
| `logs [session]` | Show a headless task's output (the latest run, or that session's); `-f` keeps streaming until it finishes, `--raw` skips rendering claude's JSON events |
| `verify [session]` | Run the config's `verify.commands` on the session's `agent/<profile>/<session>/main` branch (or `--branch B`) in a container without the agent; exits 0 when all pass, 1 on failure, 124 on timeout (see [Verify the result](../guides/tasks.md#verify-the-result)) |
| `review [session]` | Have the `review.profile` agent review the session's branch (or `--branch B`), read-only and with network access to its model API only; `--task-file` gives the task it was for (default: the session's latest task run). Exits 0 when it approves, 1 when it asks for changes or its findings are unusable, 124 on timeout (see [Have an agent review the change](../guides/tasks.md#have-an-agent-review-the-change)) |
| `risk [session]` | Have an agent judge the session's branch (or `--branch B`) against the `risk:` rules in the mainline branch's `.agent-pod.yaml`, locked down like `review`; prints the tier (`low`/`medium`/`high`), or the whole result with `--json`. Anything unusable is `high` (see [How risky is the change](../guides/tasks.md#how-risky-is-the-change)) |
| `shell [profile]` | Same build, but replace the agent entrypoint with an interactive bash shell. When session containers are open it lists them and attaches to the picked one instead. |
| `build <agent>` | Build the container image without running it |
| `init` | Interactively generate a user config file from the model's options |
| `list` | List configured profiles (active marker, agent, flags); `--agents` lists supported agents |
| `merge [session]` | Assess the session's branch (or `--branch B`) like `ap risk` and, if the tier is within `merge.auto`, squash it onto the mainline as one commit, verify that again and fast-forward the mainline. Exits 0 merged, 3 held for a person (tier too high, or it edits `.agent-pod.yaml`), 1 on a conflict, failed verify or error (see [Merge low-risk changes](../guides/tasks.md#merge-low-risk-changes)) |
| `plan [profile]` | Preview the files, secrets, and env vars the agent will be granted |
| `context [profile]` | Print the generated agent instructions (the AGENTS.md a profile mounts for the agent, with its custom prompt, mounts, forwarded env vars, and network posture) |
| `sessions <agent>` | List sessions and their container status |
| `sessions <agent> --rm <session>` | Remove a session: its container and session state dir (git history stays in the repo's `.git`) |

## `run` options

`run [profile]` selects a named profile. The harness agent comes from the
profile's `agent` (else the config's `agent`), overridable with `--agent`.
Each run gets its own humanized session (e.g. `crisp-lamp`) unless you pass an
explicit `--session`. Define profiles in your [config](config.md):

```yaml title="Defining profiles"
profile: fixes            # (1)!
profiles:                 # (2)!
  fixes:
    agent: pi             # (3)!
    extra_args: ["--no-approval"]
  chores:
    agent: opencode
```

1. `profile` — the default profile used by `ap run` with no argument.
2. `profiles` — a map of profile name to overrides.
3. The harness agent for this profile; falls back to the config's `agent`.

### Flags

- `--agent <name>` — override the harness agent for this run. `ap run` with
  no profile runs the config's default agent under the `default` profile;
  `ap run fixes --agent pi` runs pi under the fixes profile's overrides.
- `--session <name>` — explicit persistent session: isolates state for
  parallel runs. Each session keeps its own state dir under
  `~/.config/container-agents/<agent>/<name>/`. An explicit session maps to a
  stable `agent/<profile>/<name>` branch, so a resumed session checks the same
  branch back out. Without `--session`, each run gets a fresh humanized
  session name (e.g. `crisp-lamp`) and its own branch, so two runs never
  collide.
- `--settings-file HOST_PATH` — pi settings used when building the sandbox
  image (defaults to `~/.pi/settings.json`). Its `packages` list is installed
  into the image at build time.
- `--ephemeral / --no-ephemeral` — override the config's `ephemeral` setting
  for this run: `--no-ephemeral` mounts the working tree directly at
  `/sandbox` instead of the container working in its own branch/worktree.
- `--task TEXT` / `--task-file PATH` — run the task unattended: no TTY, the
  agent's output goes to the run's `output.log` (watch it with `ap logs -f`),
  a host-written `result.json` lands in the run folder, and `ap` exits with the
  agent's exit code (124 on timeout). `ap`'s own messages go to stderr.
- `--timeout DURATION` — time limit for `--task` (`30s`, `45m`, `2h`; `0` for
  none); defaults to the config's `task_timeout`, else 60m.
- `--verify` — after a successful `--task`, run `ap verify` on the session
  branch. While it fails, the session is resumed with the failures as its next
  task, up to `verify.rounds` rounds (default 3); the last verify goes into
  `result.json` and sets the exit code.
- `--rounds N` — `--verify` with at most N rounds (`1`: verify once, no retry).
- `--review` — with `--verify`: once verify passes, the review profile's agent
  reviews the branch; blocker/major findings become the next round's task, and
  `ap` exits 0 only when the review approves.
- `--merge` — with `--verify`: once the run passes (and the review approves),
  assess the risk and land the change on the mainline if `merge.auto` allows,
  as `ap merge` does; the merge sets the exit code (0 merged, 3 held, 1 failed).
- `--context-file HOST_PATH[:NAME]` — mount a file into the agent and
  reference it from the generated instructions. Repeatable. This is sugar for
  a `files:` entry with `context: true` — the generic form, which behaves
  identically (read-only mount into the shared contexts dir,
  `@`-referenced in the instructions, and passed to pi as `@<path>` args).

Any other arguments are forwarded to the agent itself.

## `plan` options

`ap plan [profile]` shows what the agent will be able to reach before you
launch it:

- **Filesystem access** lists each host path with its `read-only` /
  `read/write` mode, the container path it maps to, and any `description`
  from the config's `files` entry, grouped by access type — read/write first
  (in red), then read-only, then tmpfs. Credentials are flagged `[secret]`
  in red and values are never shown.
- **Environment variables** lists agent-pod's own internal vars by default
  (no env vars are forwarded by default); with `passthrough_envs` it lists
  those with a live forwarded/not-forwarded status and their config
  `description`, flagging secret-looking names with `[secret]`.
- **Network & capabilities** truthfully reports the sandbox's posture
  (currently full outbound, host network disabled, podman default
  capabilities).

It accepts an optional profile positional, `--agent`, `--session`,
`--ephemeral`/`--no-ephemeral`, and `--context-file` so you can preview the
exact run.

## `context` options

`ap context [profile]` prints the exact AGENTS.md a run mounts for the agent
(the same inputs as `ap plan` — profile positional, `--agent`, `--session`,
`--ephemeral`/`--no-ephemeral`, `--context-file`). It is the agent's actual starting context, not a summary
screen: the profile's custom `prompt` (if set), the version-control section
(ephemeral mode only), and the context file sections, then the sandbox grants —
mounts with secrets flagged,
forwarded env vars with their `description`s (and a `(not set — not
forwarded)` marker for any that aren't in the current shell), and the network
posture.

## Supported agents

| Agent | Image tag | Persisted state |
|---|---|---|
| `pi` | `localhost/pi-sandbox:latest` | `~/.config/container-agents/pi/` |
| `opencode` | `localhost/opencode-sandbox:latest` | `~/.config/container-agents/opencode/` |
| `claude` | `localhost/claude-sandbox:latest` | `~/.config/container-agents/claude/` |

---
title: How to run an agent on a task
---

# How to run an agent on a task

`ap run --task` runs an agent unattended: no terminal to answer questions, a
time limit, and a machine-readable result at the end. Use it for scripts, for
kicking off work you'll review later, and as the building block for automated
pipelines.

## Run a task

```sh
ap run --task "Fix the flaky test in tests/test_cli.py"
ap run fixes --task-file tasks/0042.md --timeout 45m   # (1)!
```

1. Any profile works; its `extra_args` (e.g. a `--model`) still apply, after
   the harness's own headless arguments.

`ap` prints the launch screen and then waits quietly — the agent's output goes
to a log, not your terminal. In ephemeral mode the agent's commits arrive as
`agent/<profile>/<session>/*` branches while it works, as in any session. When
it finishes:

```text
Task ok (exit 0) in 812s; branches: agent/fixes/crisp-lamp/main (+3)
Result: ~/.config/container-agents/claude/crisp-lamp/.runs/20261121T140512Z/result.json
```

`ap` exits with the agent's exit code, or `124` if it hit the time limit, so
scripts can branch on it. Its own messages go to stderr; stdout is left empty.

## Watch it work

From any terminal, at any point while it runs:

```sh
ap logs -f              # the most recent run
ap logs crisp-lamp -f   # that session's latest run
```

`-f` streams until the task finishes; without it you get the log so far.
claude's output is rendered as its messages and one line per tool call
(`→ Bash: make test`); `--raw` shows the underlying JSON events.

## The run folder

Each run gets `.runs/<UTC timestamp>/` in its session's state dir:

| File | Contents |
|---|---|
| `task.md` | the task as given (also mounted read-only at `/run/agent-pod/task.md`) |
| `output.log` | everything the agent printed |
| `result.json` | what `ap` observed, written by the host — never by the agent |

```json title="result.json"
{
  "status": "ok",
  "exit_code": 0,
  "agent": "claude", "profile": "fixes", "session": "crisp-lamp",
  "started": "2026-11-21T14:05:12Z", "ended": "2026-11-21T14:18:44Z",
  "duration_s": 812.4, "timeout_s": 2700,
  "branches": {"agent/fixes/crisp-lamp/main": {"sha": "3f2c…", "commits": 3}},
  "egress_denied": [{"kind": "BLOCK", "host": "pypi.org", "count": 2}],
  "usage": {"cost_usd": 0.41, "input_tokens": 52031, "output_tokens": 9120, "num_turns": 12}
}
```

- `status` is `ok`, `failed` (non-zero exit), `timeout`, or `interrupted`
  (the terminal closed or `ap` was stopped).
- `branches` are read from your repo after the session's last export, with
  the number of commits beyond where the session started.
- `egress_denied` lists what the network allowlist refused — often why a task
  failed.
- `usage` comes from claude's final report; other agents don't provide one.

## Verify the result

Don't take the agent's word that the tests pass: declare the project's checks
and let `ap` run them itself.

```yaml title=".agent-pod.yaml"
verify:
  commands:          # (1)!
    - make check
    - make test
  timeout: 30m       # (2)!
```

1. Run in order, each in the repo root. Every command runs, even after one
   fails; verify passes only if all exit 0. Profiles can override the list.
2. For the whole verify run; default `30m`, `0` means none.

```sh
ap run --task "Fix the flaky test" --verify   # (1)!
ap verify crisp-lamp                          # (2)!
ap verify --branch agent/fixes/crisp-lamp/main
```

1. Verify straight after a successful task, and retry while it fails (see
   below); `ap` then exits `1` if the last verify failed (`124` on its
   timeout), and `result.json` gets a `verify` section.
2. Any session's `agent/<profile>/<session>/main` branch, at any time; results
   go to `.verify/<UTC timestamp>/` in the session's state dir.

```text
verify: make check … ok (14s)
verify: make test … exit 2 (31s)
Verify failed: agent/fixes/crisp-lamp/main
```

What verify trusts and what it doesn't:

- **The commands come from your config**, never the agent's branch — an
  agent can't change what gets run by editing `.agent-pod.yaml`.
- **The code is the branch's committed tree**, exported with `git archive`
  from your repo: no `.git`, uncommitted work, hooks or agent state reach the
  container. Checks that need git history won't work.
- **The verdict is the exit code podman reports** for each command, not
  anything the checked code prints or writes.
- **It runs in the profile's image** with the same network posture and
  allowlist as the agent (integration tests may need the hosts the agent
  used) and the same `resources` limits, but no mounts besides the source,
  no `passthrough_envs` and no settings. A missing tool exits `127`; add it to
  `extra_packages`.
- It proves the branch's own checks pass, not that they're meaningful: an
  agent can still weaken a test or the Makefile, so review those changes.

`verify.json` (and the `verify` section of `result.json`) records `status`
(`passed`, `failed`, `timeout`, `skipped` when the branch has no commits, or
`error`), the `sha` checked, and each command's `exit_code` and duration;
`verify.log` holds their output.

## Retry until the checks pass

With `--verify`, a failed verify isn't the end: `ap` resumes the same session
with a new task — the original one, which checks passed and failed, and the
last lines of each failing command's output — and verifies again.

```yaml title=".agent-pod.yaml"
verify:
  commands: [make check, make test]
  rounds: 3          # (1)!
```

1. Rounds in all, the first included; default `3`. `--rounds N` overrides it
   per run, `--rounds 1` verifies once without retrying.

```text
verify: make test … exit 2 (31s)
Round 2/3: resuming session 'crisp-lamp' with the verify failures.
verify: make test … ok (29s)
Task ok (exit 0) in 1310s; branches: agent/fixes/crisp-lamp/main (+4)
Verify passed after 2/3 round(s) (passed)
```

- **Later rounds continue the conversation** where the harness supports it
  (`--continue` for claude and pi, `run --continue` for opencode), so the
  agent remembers what it already tried.
- **The loop stops** when verify passes, after the last round, or when a
  round's task itself fails or times out — each round gets the full
  `task_timeout`.
- **Everything stays in one run folder**: `task-<n>.md` holds each later
  round's task, `output.log` and `verify.log` gain a section per round, and
  `result.json` adds `rounds` (each round's status, timing, usage and verify
  result) and `stop_reason` (`passed`, `rounds_exhausted`, `task_failed`, or
  `verify_unavailable` when there was nothing to verify). Its top-level
  `usage` is summed over the rounds. `ap logs -f` follows all rounds.

## Have an agent review the change

Passing checks don't mean the change is right. `--review` adds a second
agent — ideally a different model or harness — that reads the change once
verify passes, and sends its serious findings back to the implementer.

```yaml title=".agent-pod.yaml"
review:
  profile: reviewer       # (1)!
  timeout: 20m
profiles:
  reviewer:
    agent: claude
    extra_args: [--model, claude-opus-5-5]
    prompt: Pay particular attention to error handling.   # (2)!
```

1. Any profile; default `reviewer`. `ap` refuses to start a review when it
   isn't defined.
2. Optional; added to the generated instructions, on top of the built-in review
   prompt.

```sh
ap run --task "Fix the flaky test" --verify --review
ap review crisp-lamp                                   # (1)!
```

1. Review any session branch at any time, against the session's latest task
   (or `--task-file`). Results go to `.review/<UTC timestamp>/` in the
   `<session>-review` state dir.

```text
Review by claude (profile 'reviewer') of agent/fixes/crisp-lamp/main …
Review changes_requested (1 major, 2 nit)
Round 3/3: resuming session 'crisp-lamp' with the verify failures.
```

What the reviewer gets, and what counts:

- **Read-only access**: the branch's committed tree as its working directory,
  and under `/run/agent-pod/review/` the diff from where the session started,
  the task, and the verify result. No `.git`, no session repo, none of the
  implementer's state; its own state lives in a separate `<session>-review`
  session.
- **Network to its model API only** — the harness's `required_hosts` — whatever
  the reviewer profile's `network` says.
- **One output**: `findings.json` in its only writable dir,
  `/run/agent-pod/out/`: a `verdict`, a `summary`, and `findings`, each with a
  `severity` (`blocker`, `major`, `minor`, `nit`), `title`, and optional
  `file`, `line` and `detail`. The host reads it as untrusted input — no
  symlinks, a size limit, no unknown keys — and anything missing or malformed
  makes the review an `error`, never an approval.
- **Only blocker and major findings count**: they make the status
  `changes_requested` and become the next round's task (minor ones are passed
  along as optional); with none, the review is `approved`.

In the loop, review rounds count towards `verify.rounds`. A round whose verify
fails gets no review; the next round fixes the checks first. The loop stops
with `approved`, or with `review_unavailable` when the review errored or timed
out; `result.json` records each round's `review`, and the reviewer's output is
in `output.log` under `=== agent-pod: review (round n) ===`.

## How risky is the change

Before work is merged, `ap` can have an agent judge how risky a change is —
`low`, `medium` or `high` — against rules your project writes in plain
language. The tier is recorded, and [`ap merge`](#merge-low-risk-changes)
uses it to decide what lands on `main` without you.

```yaml title=".agent-pod.yaml"
risk:
  high:
    - anything that touches security: authentication, secrets, permissions
    - any change you're unsure about        # (1)!
  medium:
    - changes to public APIs or the config format
  low:
    - changes that could only affect uptime or performance
    - documentation and tests-only changes
  profile: reviewer                         # (2)!
```

1. There is no fallback tier: a change no rule describes gets the tier the
   agent judges right. Say what you want for the unclear cases as a rule.
2. The agent that judges; default: `review.profile`. It runs locked down like
   the reviewer, as its own `<session>-risk` session.

```sh
ap risk crisp-lamp            # (1)!
ap risk crisp-lamp --json
```

1. Prints the tier on stdout. After a `--verify` run that passed (and whose
   review approved), the same assessment runs on its own — whenever a `risk:`
   block is configured, or `--review` was given — and lands in `result.json`
   as `risk`.

```text
Risk high (rule 1: anything that touches security): src/auth.py:40 — changes token expiry
```

How the tier is decided:

- **The rules come from your mainline branch.** `ap` reads the `risk:` block
  from `main`'s committed `.agent-pod.yaml` (plus your global config), never
  from your working tree or the agent's branch — an agent can't rewrite the
  rules it is judged by, and your own edits count once they're merged.
- **The agent answers with a tier and the rules it applied**, numbered as in
  its prompt, with evidence. `ap` keeps the higher of its tier and the highest
  tier among the rules it cited, so a `low` answer citing a high rule is
  `high`.
- **Anything unusable is `high`**: rules that can't be read, an answer that's
  missing or malformed or cites a rule that doesn't exist, or a timeout.
- **What it can't rule out**: the agent reads a diff the implementing agent
  wrote, which may try to talk it down ("a trivial docs change"). Its prompt
  says to judge what the change does, not what it says about itself, and a
  different model than the implementer's helps — but treat `high` as "a
  person decides".

## Merge low-risk changes

`ap` can land a change on your mainline by itself when its risk tier is low
enough, and leave the rest on their branches for you.

```yaml title=".agent-pod.yaml"
merge:
  auto: low        # (1)!
```

1. The highest tier merged without you: `low` (the default), `medium`, `high`,
   or `none` to turn it off. Like `risk:`, it's read from `main`'s committed
   `.agent-pod.yaml` (plus your global config), so an agent can't widen it.

```sh
ap run --task-file fix.md --verify --merge     # (1)!
ap merge crisp-lamp                            # (2)!
```

1. After the run passes (and, with `--review`, the review approves), the risk
   is assessed and the change merged if its tier allows. The merge sets the
   exit code and lands in `result.json` as `merge`.
2. The same for a branch that's already there: assess its risk, then merge.
   The result goes to `merge.json` under the session's `.merge/` folder.

```text
Risk low (rule 6: documentation, comments and tests-only changes)
Merge merged into main as 3f9c2a1b7d40 (risk low)
```

How a change lands:

- **Held for you** when its tier is above `merge.auto`, the assessment was
  unusable, or the change edits `.agent-pod.yaml` — the file holding the
  merge and risk policy is never changed unattended. `ap` exits 3 and the
  branch stays as it is.
- **One commit per merge.** The assessed commit (not whatever the branch
  points at later) is squashed onto the current tip of `main`, so `git revert`
  undoes the whole change. A single commit keeps its message; several are
  listed. Trailers record the branch, the source commit and the tier.
- **Verified again on top of `main`.** The squashed commit runs
  `verify.commands` like `ap verify`; the run's own verify is reused only when
  squashing left the tree unchanged. A failing check or a conflict leaves
  `main` alone and exits 1.
- **One merge at a time.** A lock in the repo's git dir queues concurrent `ap`
  runs. `main` is fast-forwarded in the worktree that has it checked out, so
  your files update with it; local changes in the way stop the merge with a
  message instead. If `main` moved meanwhile, the merge starts over, up to
  `merge.attempts` times (default 3).

## Set limits

```yaml title=".agent-pod.yaml"
task_timeout: 45m        # (1)!
resources:               # (2)!
  cpus: 2
  memory: 4g
  pids: 1024
```

1. Default `60m`; `--timeout` overrides it per run, `0` means none. On timeout
   the agent gets 10 seconds to stop before it's killed; committed work is
   still exported.
2. Podman's `--cpus`, `--memory` and `--pids-limit`. These apply to every run,
   interactive ones too, and `ap plan` shows them.

## What the agent is told

In a task run, the generated instructions tell the agent that nobody is
watching: work from the task, make reasonable choices instead of asking, commit
everything before finishing, and end with a summary. claude runs with
permission prompts disabled — there's no one to answer them; the sandbox, with
its read-only `.git` and egress allowlist, is the boundary.

Closing the terminal ends the run, as for interactive sessions; run it under
`nohup` or a terminal multiplexer to keep it going.

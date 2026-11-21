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

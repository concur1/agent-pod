# Handoff notes (for the next agent session)

Written 2026-11-21 at the end of a long session on branch
`agent/default/rusty-beacon`. Claude's memory/transcripts are per-session
state in agent-pod, so they don't carry over — this file does. Delete it once
its contents are acted on or moved elsewhere.

## First thing to do

The last commit, `c703bbd` (headless task runs + `--init`), is **unverified**:
the previous sandbox ran out of pids (2041/2048 zombie `git` processes — see
"Environment" below) before the final `make check` / `make test`. Lint, types
and 412 tests passed just before three small follow-up edits:

- `--init` added to the agent `podman run` (`container/runner.py`,
  `_podman_command`) and the export sidecar (`container/session_repo.py`,
  `sidecar_command`);
- `tests/conftest.py`: autouse fixture disabling git background maintenance;
- docs (guides/tasks.md, reference/cli.md, container README, skill, todo).

Run `make format`, `make check`, `make test`, fix anything, commit.

Then ask the user to verify on their host (they run podman; the sandbox can't):

1. `ap run --task "Create hello.txt containing hi and commit it"`, and from
   another terminal `ap logs -f` while it runs; check the printed result line,
   `result.json`, and that the branch arrived.
2. That a long-running session no longer accumulates zombies
   (`--init`): e.g. `podman top <instance>` shows catatonit/init as PID 1.
3. Still open from egress: the orphan sweep — `kill -9` the `ap` process,
   `podman rm -f` the agent if it survived, wait 2 min, launch again → the
   session's `-egress` proxy and `-net` network are gone.

## What was built this session (all on this branch)

- **Session isolation** (`session_repo.py`): host `.git` mounted read-only at
  `/host.git`; per-session bare repo `/repo.git` (alternates to host objects)
  in `<state>/.session-git/<repo hash>/`; agent-less `--network=none` export
  sidecar bundles `agent/<profile>/<session>/*` on each change; host
  `ExportWatcher` validates (namespace-only refs, ≤20, size cap, O_NOFOLLOW
  copy, fsck) and mirrors; recovery of orphan sessions at launch; audit warning
  for pre-existing hooks/risky config. Verified on host.
- **Egress allowlisting** (`egress.py`, `egress_proxy/`): default
  `network.mode: allowlist`; per-session `--internal --disable-dns` network;
  dual-homed stdlib proxy (own nix image) at `<subnet>.200`, public-address
  check + dial-the-checked-IP, 403 fix-it messages, `denied.log` mounted at
  `/run/agent-pod/egress`, exit summary. claude `required_hosts`:
  `api.anthropic.com`, `mcp-proxy.anthropic.com`; telemetry off via
  `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`. Repo allows `api.deepseek.com`,
  `api.scaleway.ai`. Verified on host except the orphan sweep.
  `scripts/spike-egress.sh` is the podman-networking diagnostic.
- **Global config** moved to `~/.agent-pod.yaml` (old path read with a warning).
- **`extra_packages` adds up** across bundled/global/project/profile layers
  (`deep_merge` `APPENDED_KEYS`); other lists still replace.
- **Headless runs** (`run_result.py`, runner, cli): `ap run --task/--task-file
  [--timeout]`, quiet by default, `.runs/<stamp>/{task.md,output.log,result.json}`,
  `ap logs [session] [-f] [--raw]`, `resources` limits, `task_timeout`.

## Next work (see `todo.md` → "Roadmap: software factory")

Next roadmap items, in order: verify step (agent-less container runs the
project's checks on the session branch), implement→verify loop, reviewer
profile, risk gating, auto-merge + merge queue, host-side delivery, intake,
orchestrator, observability.

Open question for the user (affects the feedback channel and how headless runs
report progress): is feedback mainly for sessions they're attached to, or for
agents running in the background with no terminal?

Worth adding to `todo.md`: Claude's `projects` dir (transcripts + auto-memory)
is per-session state, so `claude --resume` and memory don't survive a new
sandbox session. Consider making it (or just the memory dir) shared per repo.

## How the user likes to work

- **Plan before build** for non-trivial/roadmap work: write a concrete plan
  (design, code changes, tests, decisions with a recommendation) and wait for
  "go ahead". They often bring a second AI's review; evaluate it on the merits.
  Small fixes and diagnostics don't need this.
- **Agent self-service:** design features so an agent inside the sandbox can
  diagnose a limitation and fix it itself — error message that names the fix,
  a file it can read, a pointer in the generated AGENTS.md, a section in the
  `agent-pod-config` skill. Prefer minimal defaults over pre-enabling things
  "in case" (e.g. no artifacts/connector hosts until needed).
- Clean up `todo.md` as things complete (remove done items rather than
  ticking them).
- Follow `AGENTS.md` conventions (uv, `make format` → `make check` → `make
  test`, regenerate `docs/reference/config.md` with `make docs-ref`).

## Environment

- **No podman/docker in the sandbox** (no /dev/net/tun, /dev/fuse, or
  CAP_SYS_ADMIN). Anything needing containers: write a self-contained script
  printing PASS/FAIL/INFO (with the failing command's output), commit it, and
  ask the user to run it and paste the output.
- **User's host:** rootless podman 6.1.4, netavark, pasta; NetBird VPN
  (resolv.conf search `netbird.cloud`); home router 192.168.1.254 (it returns
  403 for HTTPS to 1.1.1.1 by IP — harmless).
- The sandbox has no `sed`/`awk`/`curl`; use `uv run python` for scripted edits.
- **Zombie warning:** until a session runs with `--init`, every `git commit`/
  `fetch` leaks a zombie (detached auto-maintenance, PID 1 doesn't reap).
  Check `/sys/fs/cgroup/pids.current` vs `pids.max` if things start failing
  with "can't start new thread"; run git as
  `git -c maintenance.auto=false -c gc.auto=0 …` to avoid adding more.
- The user's `ap` has been stale twice (an old install ignoring new commits):
  if behaviour doesn't match the code, ask them to `uv tool install
  --reinstall .` first.

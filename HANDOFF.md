# Handoff notes (for the next agent session)

Written 2026-11-21 at the end of a long session on branch
`agent/default/rusty-beacon`. Claude's memory/transcripts are per-session
state in agent-pod, so they don't carry over — this file does. Delete it once
its contents are acted on or moved elsewhere.

## Verified since

`c703bbd` passes `make check` / `make test`; `--init` confirmed (PID 1 is
`podman-init`, no zombie buildup); the egress orphan sweep, headless
`ap run --task` and `ap logs -f` confirmed on the host.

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
  `api.scaleway.ai`. Verified on host.
  `scripts/spike-egress.sh` is the podman-networking diagnostic.
- **Global config** moved to `~/.agent-pod.yaml` (old path read with a warning).
- **`extra_packages` adds up** across bundled/global/project/profile layers
  (`deep_merge` `APPENDED_KEYS`); other lists still replace.
- **Headless runs** (`run_result.py`, runner, cli): `ap run --task/--task-file
  [--timeout]`, quiet by default, `.runs/<stamp>/{task.md,output.log,result.json}`,
  `ap logs [session] [-f] [--raw]`, `resources` limits, `task_timeout`.

## Next work (see `todo.md` → "Roadmap: software factory")

The verify step is built (`ap verify`, `ap run --task --verify`,
`container/verify.py`) and `scripts/check-verify.sh` passes on the user's
host. The implement→verify loop is built (`--verify` retries up to
`verify.rounds`, `container/loop.py`); `scripts/check-loop.sh` still has to
pass on the user's host. The reviewer is built (`ap review`, `--review`,
`container/review.py`, `container/agent_output.py`); `scripts/check-review.sh`
still has to pass on the user's host. Risk is assessed by an agent against
plain-language `risk:` rules from `main`'s `.agent-pod.yaml` (`ap risk`,
`container/risk.py`); `scripts/check-risk.sh` still has to pass on the user's
host. The merge queue acts on the tier (`ap merge`, `ap run --task --verify
--merge`, `container/merge.py`): within `merge.auto` (default low, read from
main's committed config) the assessed commit is squashed onto main, verified
again and fast-forwarded under a lock; anything else is held (exit 3), and a
change editing `.agent-pod.yaml` is always held. `scripts/check-merge.sh` still
has to pass on the user's host. Next roadmap items, in order: host-side
delivery (PRs for held medium/high changes), intake, orchestrator,
observability.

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

# agent-pod todo

## CLI / UX

- [ ] `ap doctor` / preflight command: run the podman / rootless / git / network / nix-in-docker checks the build path already performs, with actionable messages — so the first `ap run` fails with "install podman" rather than a slow build dying at step 3; the checks exist scattered in the build path
- [ ] shell into a live session: `ap exec <agent> <session> -- <cmd>` (attach only to a running container; dead sessions go via `sessions --rm`, re-entering a session's state is `run --session <name>` again)
- [ ] interactive session picker — [ui/ux needs thought] `ap shell` already lists open session containers and attaches to the picked one; extend it to a fuzzy list of profiles with a live-session indicator per profile, then choose re-enter a live session or start a new one under that profile
- [ ] config to choose the shell in a profile
- [ ] check for profile name conflicts (with agent names, subcommand names, session names)

## Config & profiles

- [ ] discover the project config at every directory level: walk up from the cwd and merge each `.agent-pod.yaml` found (nearest wins per key) — today only `./.agent-pod.yaml` in the working directory is read
(`loader._project_config_path()` returns `Path.cwd() / CONFIG_NAME`)
- [ ] config override for the sandbox git identity — today it is seeded from the host's `user.name`/`user.email`, falling back to the image's `AI Agent` default
- [ ] research profile: create one (e.g. an example `research:` profile — agent + context files for web-research work, alongside `audit`/`daily` in the docs)
- [ ] allow configuring the agent's JSON settings inline in a profile (a `settings:` dict), not just via a `settings_file` host path
- [ ] per-profile flake overrides: profiles only allow run-level keys (agent, context_files, files, extra_args, settings_file, session) — add `allow_unfree`, `permitted_insecure`, `extra_packages` to ProfileConfig so a profile can build with unfree/insecure gates open
- [ ] ADR on how profile settings merge: should profiles be self-contained, or inherit settings from elsewhere?

## Features

- [ ] analytics agent = a bundled profile, not new code — a profile that mounts session state read-only (`~/.config/container-agents/<agent>/<session>/` state dirs + `agent/<profile>/<session>` branches) and a prompt file to cluster recurring errors from transcripts. Deliver: (a) analyst prompt file, (b) example `analytics:` profile in docs/init. Transcripts now persist as session state for pi, claude (`projects`) and opencode (`data`)
- [ ] transcript scanner = the small parser that feeds the analytics item above: parse session JSONL (pi `~/.pi/agent/sessions/<session>/*.jsonl` — `message`/`toolCall`/`toolResult`/`fetch`/`search` events; claude `~/.claude/projects/<cwd>/<session>.jsonl`) and cluster recurring tool failures / errors into ranked optimisation candidates (e.g. repeated `find: command not found` → add findutils to the image). A tiny stdlib script + prompt, no framework
- [ ] pi extensions in a named volume to improve startup time? — open question; runtime extensions now bake into the image, so a volume likely only helps the nix/buildah cache instead

## Docs & maintenance

- [ ] `docs/reference/cli.md` still lists the removed `ap worktree keep|integrate` commands — drop them
- [ ] further simplify the code, needs manual review

## Tests

- [ ] prune redundant/duplicate tests (overlapping config, plan, and container suites) as part of the code-simplification pass
- [ ] integration test(s) that run podman and/or docker — should be runnable inside a sandbox (might need switching to docker for docker-in-docker)

## Roadmap: software factory

Long-term direction: turn `ap` into the workcell primitive of an unattended
pipeline (intake → implement → verify → review → gate → merge). Keep the
orchestration as a thin layer on top of `ap` rather than spread through
`runner.py`. Roughly in dependency order:

- [ ] **isolate the container from the host `.git`** (security, do first) — ephemeral mode mounts the host's real `.git` read/write, so the agent can plant `.git/hooks/*` or set `core.fsmonitor`/`core.pager`/`core.sshCommand` in `.git/config`, which then execute on the host the next time git runs there (`ap`'s own prune/sweep, or the user's `git merge`). Mount the host `.git` read-only and give the container its own per-session repo in session state (borrowing host objects via alternates); never run host git inside that repo: the session branch comes back as a `git bundle` made by a throwaway agent-less export container, which the host fetches with fsck on
- [ ] **continuous export** — while a session runs, an agent-less `--network=none` sidecar watches the session repo and writes a fresh bundle on each ref change; the host imports it into the `agent/<profile>/<session>/*` namespace (so stacked branches appear as the agent creates them), skipping a branch that's checked out on the host. Background import logs, never prints over the agent's TUI
- [ ] **feedback channel to a running agent** — host-written `inbox/` mounted read-only, delivered by per-harness adapters (claude hook, pi extension, opencode plugin) that inject new messages into the agent's next turn; agent questions/status out via the result folder. Later: forge PR review comments relayed into the inbox, so stacked PRs get line-level feedback
- [ ] **egress allowlisting** — replace the hardcoded `SANDBOX_NETWORK = "full"` with a per-profile `network: {mode: allowlist, allow: [...]}`: agent on a `podman network create --internal` network (no route out, fails closed), a proxy container on both networks allowing CONNECT/SNI only to listed hosts, `HTTPS_PROXY` injected as a convenience. Bundled agent yamls supply their API host; `ap plan`/`ap context` show the posture; proxy CONNECT log saved with the session. Check DNS doesn't leak off the internal network and that rootless netavark supports it. Default allowlist is empty apart from each agent's `required_hosts`; a block returns `403 Blocked by agent-pod: add <host> to network.allow…`, is logged to a read-only file the agent can read, and is summarised on exit. Proxy must: resolve allowed names and refuse any non-public address (loopback/private/link-local/metadata), then dial the checked IP (no SSRF to host/LAN even with `*`); listen only on its internal-network address; cap its log; never run without a lifetime/cleanup. Spike: `scripts/spike-egress.sh` — passed 18/18 on rootless podman 6.1.4 + netavark + pasta (2026-11-21). Confirmed: agent network must be `--internal --disable-dns` (aardvark never forwards for internal networks, and `--dns` only sets its upstreams); the network then has no gateway, so give the proxy a static IP from the subnet and point `HTTPS_PROXY` at that IP; the dual-homed proxy resolves via pasta's 169.254.1.1 forwarder with no `--dns`; the agent has no DNS at all, so tools that resolve locally instead of using the proxy fail — document it
- [ ] **headless runs** — `ap run --task "<prompt>"` / `--task-file`, non-TTY (no `-it`), per-harness headless invocation in the agent yaml (`claude -p`, `opencode run`, pi print mode), timeouts, per-profile `--cpus`/`--memory`/`--pids-limit`
- [ ] **result folder** — per-session `out/` mounted at `/out`, copied out after exit with a hostile-input walk (regular files only via `O_NOFOLLOW`, file count/size caps, allowlisted names, no traversal, perms stripped). Host-written `result.json` holds measured facts (exit code, duration, commit range, verify results, tokens/cost); agent-written `agent-report.json` is strictly parsed (`extra="forbid"`) and display-only — never drives a gate
- [ ] **token / cost budget** — a limit per task and per pipeline that kills the run when reached; differs per harness
- [ ] **verify step** — check the session branch out in a fresh agent-less container and run the project's declared checks (`make check`, `make test`); gate on exit code, not on the agent's claim
- [ ] **implement → verify loop** — on failure resume the same `--session` with the failure output, capped at N rounds
- [ ] **reviewer profile** — separate run (not inside the implementer's task), read-only diff + spec, model API egress only, ideally a different model/harness; structured findings into its `out/`. Runs after verify passes. In-task self-review stays as a cheap pre-check. Also covers the old "review/merge-conflict bundled profile" idea
- [ ] **risk gating** — host computes the tier deterministically from a policy file (e.g. `.agent-pod/risk.yaml`, path globs → tiers) **read from `main`, never the agent's branch**; auto-high for changes to the policy, CI, deps/lockfiles, mounts/secrets/network code, weakened/deleted tests, or diffs over a size threshold. The reviewer can only raise the tier. Low → auto-merge, medium → auto-PR awaiting approval, high → mandatory human review
- [ ] **auto-merge + merge queue** — serialise: rebase onto current `main`, re-run verify on the rebased result, fast-forward, one revertable commit per merge. Start with docs/tests-only as the low tier and widen as metrics allow
- [ ] **host-side delivery** — push and PR creation from the host after gates pass; the sandbox never holds forge credentials
- [ ] **intake** — task sources (labelled GitHub issues, a `tasks/` dir) turned into specs with an acceptance-criteria section
- [ ] **orchestrator** — `ap factory`/`ap dispatch`: pull tasks, concurrency limit, retries with backoff, declarative `pipelines:` in config where each stage references a profile + prompt template
- [ ] **observability** — status view across jobs (extend `ap sessions`), stored transcripts/logs, metrics: pass rate per profile/model, rounds-to-green, human rejection rate
- [ ] **scale (later)** — remote podman / k8s backends, shared nix and image cache

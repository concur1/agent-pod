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
- [ ] share claude's `projects` dir (transcripts + auto-memory) per repo, or at least its `memory/` subdir — today it is per-session state, so `claude --resume` and memory don't survive a new sandbox session (the handoff had to go through a committed HANDOFF.md)
- [ ] sandbox can't run `make check`/`make test` under the default allowlist: uv needs pypi.org + files.pythonhosted.org for deps, and `.python-version` (3.11) isn't in the image (python3 is 3.14), so uv tries to download from github.com. Options: pre-seed the venv/uv cache in the image, bundle a PyPI allowlist preset, or loosen `.python-version`
- [ ] pi extensions in a named volume to improve startup time? — open question; runtime extensions now bake into the image, so a volume likely only helps the nix/buildah cache instead

## Docs & maintenance

- [ ] further simplify the code, needs manual review

## Tests

- [ ] prune redundant/duplicate tests (overlapping config, plan, and container suites) as part of the code-simplification pass
- [ ] integration test(s) that run podman and/or docker — should be runnable inside a sandbox (might need switching to docker for docker-in-docker)

## Roadmap: software factory

Long-term direction: turn `ap` into the workcell primitive of an unattended
pipeline (intake → implement → verify → review → gate → merge). Keep the
orchestration as a thin layer on top of `ap` rather than spread through
`runner.py`. Roughly in dependency order:

- [ ] **egress: verify the orphan sweep on a real host** — everything else was confirmed on rootless podman 6.1.4 (2026-11-21): no route/DNS out, allowlist + 403 fix-it message, private-address refusals, `denied.log`, exit summary, claude and pi (DeepSeek) through the proxy, network `Internal=true DNSEnabled=false`, clean teardown on exit and on closing the terminal (zellij tab, SIGHUP). Remaining: `kill -9` the `ap` process, `podman rm -f` the agent if it survived, wait 2 min, launch again → the session's `-egress` proxy and `-net` network are gone. `scripts/spike-egress.sh` stays as the podman-networking diagnostic. Not done, by choice: SNI/Host checks (domain fronting is documented as a residual risk)
- [ ] **feedback channel to a running agent** — host-written `inbox/` mounted read-only, delivered by per-harness adapters (claude hook, pi extension, opencode plugin) that inject new messages into the agent's next turn; agent questions/status out via the result folder. Later: forge PR review comments relayed into the inbox, so stacked PRs get line-level feedback
- [ ] **agent-written results** — the host-side half exists (`.runs/<stamp>/result.json`, written by `ap` from what it measured). Still to do: an agent-written `/out` report (summary, risks, questions), copied out after exit with a hostile-input walk (regular files only via `O_NOFOLLOW`, file count/size caps, allowlisted names, no traversal, perms stripped) and strictly parsed (`extra="forbid"`) — display-only, never drives a gate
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

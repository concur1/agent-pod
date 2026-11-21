---
title: Git sessions
---

# Git sessions

How agent-pod handles your repository — ephemeral sessions vs direct mode.

## Ephemeral vs direct

The `ephemeral` field (default on, overridable per run with
`--ephemeral`/`--no-ephemeral`) selects where the agent works:

- **Direct (`ephemeral: false`, or not a git repo):** your working directory
  is mounted at `/sandbox`, and edits are immediately visible to the host.
- **Ephemeral git sessions (`ephemeral: true`, inside a git repo with at
  least one commit):** `ap` mounts your repo's **`.git` directory read-only**
  at `/host.git` — not your working tree — and gives the session its **own
  repo** at `/repo.git`, kept in the session's state dir. The container's
  entrypoint creates that repo on first run, borrowing your objects through
  git alternates (nothing is copied), and checks out
  `agent/<profile>/<session>/main` at a private worktree, forked from your
  current HEAD.

The agent can read all of your `.git` — every branch, stash, and its config —
but can write none of it. **Only committed work in the session's branch
namespace ever reaches the host**: uncommitted edits, untracked files, and any
other branch or tag the agent creates stay inside the sandbox.

Enable it, and fold a session's branches back in on the host, per the
[How to work in git](../guides/git.md) guide.

## The trust boundary

The host never runs git inside a repo the agent can write to: a repo's hooks
and config (`core.fsmonitor`, filter drivers, `core.pager`, …) run programs,
so a planted one would execute on your machine the next time git touched it.
Instead, commits cross the boundary only as **bundle files**:

1. An **export sidecar** — the same image, but with no agent, no network, and
   both repos mounted read-only — runs alongside the agent. Every few seconds
   it checks the session's `agent/<profile>/<session>/*` refs and, when they
   change, writes a bundle of them (plus a snapshot of the refs) to an export
   dir, the only place it can write.
2. A background thread in `ap` picks each new bundle up and **validates** it:
   every ref must be a plain branch inside the session's namespace (at most
   20), the file must be a regular file under a size cap, and its objects are
   fsck'd as they're fetched. A bundle that fails is rejected whole.
3. The namespace is **mirrored** into your repo: new and moved branches are
   updated, and branches the agent deleted are deleted. `main`, tags, and
   other sessions' branches can't be touched. A branch you have checked out on
   the host is skipped (git refuses to move it) and picked up by a later
   export once you switch away.

What isn't checked is what the commits *contain*. Merging, checking out, or
running a session branch is where you start trusting the agent's code, so
review it first.

On launch, `ap` also warns once if your `.git` already contains hooks or
program-running config, since earlier versions mounted `.git` read-write.

## Branches appear as the agent commits

Because the sidecar runs for the whole session, branches show up in your repo
within seconds of each commit — you can diff, review, or open PRs while the
agent keeps working. The agent can create any number of branches under its
namespace (e.g. `agent/fixes/dev/part-2`), which suits stacked PRs. A branch
still at the session's starting commit isn't exported.

When the agent exits — normally, on Ctrl-C, or when the terminal closes —
`ap` stops the sidecar, whose last pass exports any final commits, imports
it, and prunes namespace branches that add nothing to `main`. If `ap` itself
is killed, the next `ap run`/`ap shell` in the repo recovers: it stops any
orphaned sidecar, and re-exports a session repo whose refs are newer than its
last import. Each launch also sweeps leftover `agent/*` branches that add
nothing to `main`.

Explicit sessions (`--session dev`) resume their session repo and branches;
the session repo is keyed by your repo's path, so one session name used in
two repos never shares state. If you remove a session's state with
`ap sessions <agent> --rm <session>`, its exported branches stay in your repo,
and a later session of the same name starts from them. Auto sessions (fresh
`adjective-noun` names) each fork their own namespace from your then-current
HEAD.

Older agent-pod versions used a single `agent/<profile>/<session>` branch;
git can't hold that and `agent/<profile>/<session>/*` at once, so resuming
such a session asks you to merge or rename the old branch first.

## Git identity inside the sandbox

The runtime `.gitconfig` is seeded per session from your host git identity
(`git config --global user.name`/`user.email`, honoring `[include]`), falling
back to the image default, so commits in the container work off the shelf. It
is bind-mounted into the container at `/root/.gitconfig`, which means
`git config --global` can't rewrite it in place (rename onto a mounted file
fails with "Device or resource busy") — set additional settings with
repo-local config or environment variables instead.

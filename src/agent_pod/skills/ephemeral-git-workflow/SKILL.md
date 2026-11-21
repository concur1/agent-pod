---
name: ephemeral-git-workflow
description: Committing delivery to the host in ephemeral mode, where the sandbox owns a private session repo and its agent/<profile>/<session>/* branches. Only relevant when ephemeral mode is active.
---

# Ephemeral Git Workflow

This skill applies **only in ephemeral mode** — when the host repo's `.git` is
mounted **read-only** at `/host.git`, your session's own repo is at
`/repo.git`, and `/sandbox` is a private per-session worktree of it, checked
out on `agent/<profile>/<session>/main` (e.g. `agent/default/crisp-lamp/main`),
created by the entrypoint when you start. If you are working directly in the
host's tree (ephemeral off), none of this applies — edit and commit as you
normally would.

## Commits are the only way your work reaches the host

Every branch under your session's namespace, `agent/<profile>/<session>/*`, is
copied into the host repo within seconds of each commit, where the user can
review it while you keep working. Nothing else leaves the sandbox: other
branches, tags, and uncommitted edits stay here, and uncommitted edits are
destroyed when the container exits — never treat the working tree as a source
of truth. Committing is therefore **mandatory**:

- Do not ask "want me to commit?" — commit when a change is complete; one task per commit.
- Never call a task done with uncommitted files in the tree: if it isn't committed, the user has not received it.
- Before finishing, run `git status` and confirm the tree is clean and every intended change landed in a commit.

## Workflow

1. Make and commit your changes:
   ```
   git add <files>
   git commit -m "<message>"
   ```
2. Done — keep the tree clean for the host to review. Do not merge into
   `main`.

## Stacked branches

To split work into separately reviewable pieces (e.g. stacked PRs), create more
branches **inside your namespace** — anything outside it is never exported:

```
git switch -c agent/<profile>/<session>/<name>   # e.g. .../crisp-lamp/part-2
```

Stack each piece on the previous one. A branch with no commits beyond the
session's starting point is not exported. Deleting a namespace branch removes
it from the host too.

## Rules

- **Do not push** — there is no SSH/token access in the container; the host
  picks your branches up itself.
- **Do not check out `main`/`master`**, and keep every branch you create under
  `agent/<profile>/<session>/`.
- Work on one task per commit.
- **Git identity is preset** (seeded from the host), so `git commit` works as
  is. Do not run `git config --global`: `/root/.gitconfig` is bind-mounted and
  cannot be rewritten in place ("Device or resource busy"). Use repository-local
  `git config` or environment variables if you truly need other settings.
- The host repo is the `host` remote (read-only). To catch up with the host's
  latest `main`: `git fetch host main` then `git rebase host/main`.

## Quick Reference

| Task | Command |
|---|---|
| Status | `git status` |
| Log | `git log --oneline` |
| Stage | `git add <files>` |
| Commit | `git commit -m "<message>"` |
| Diff | `git diff` |
| New stacked branch | `git switch -c agent/<profile>/<session>/<name>` |
| Host's main | `git fetch host main && git log host/main` |

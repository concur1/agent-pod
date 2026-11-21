---
title: How to work in git
---

# How to work in git

For git repos, agent-pod keeps the agent on its own private branches so your
`main` and working tree are never touched. It's on by default; to set it
explicitly:

```yaml title=".agent-pod.yaml"
ephemeral: true     # (1)!
```

1. Requires being inside a git repo with at least one commit.

The agent commits to `agent/<profile>/<session>/main` — plus any stacked
branches it creates under `agent/<profile>/<session>/` — and those branches
appear in your repo as it commits. **Only committed work ever reaches the
host.** List a session's branches while it runs:

```sh
git branch --list 'agent/fixes/dev/*'
```

To fold a session's work back in, merge its branch:

```sh
git merge agent/fixes/dev/main
```

For a stack, merge or open a PR per branch in order. Avoid checking a live
session's branch out on the host — it stops updating until you switch away.

See [Git sessions](../explanation/git-sessions.md) for exactly how the two
modes work, and why the agent can't change anything in your repo beyond its
own branches.

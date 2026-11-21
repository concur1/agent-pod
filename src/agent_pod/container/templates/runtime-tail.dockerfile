# dockerTools images have no $HOME dir (root's home is /root in /etc/passwd,
# but /root is not created); make it before git needs to write ~/.gitconfig.
RUN mkdir -p /root && \
    git config --global user.name 'AI Agent' && \
    git config --global user.email 'agent@localhost'
# Ephemeral git runs mount the host .git read-only at /host.git and the session's
# own repo read-write at /repo.git (AP_BRANCH/AP_NAMESPACE/AP_BASE/AP_WORKTREE set
# by the runner). A new session repo borrows the host objects via alternates and
# picks up any of the namespace's branches the host already has. The branch is
# checked out at AP_WORKTREE — a per-session subfolder of /sandbox — forked from
# AP_BASE the first time. Without AP_BRANCH (non-ephemeral or not a git repo) the
# agent just runs in the /sandbox working tree.
RUN cat > /usr/local/bin/agent-pod-entrypoint <<'SH'
#!/bin/sh
set -eu
if [ -n "${AP_BRANCH:-}" ]; then
  if [ ! -f /repo.git/HEAD ]; then
    git init -q --bare /repo.git
    echo /host.git/objects > /repo.git/objects/info/alternates
    git --git-dir=/repo.git remote add host /host.git
    git --git-dir=/repo.git fetch -q host "+refs/heads/$AP_NAMESPACE/*:refs/heads/$AP_NAMESPACE/*"
  fi
  git --git-dir=/repo.git worktree prune
  mkdir -p /sandbox
  if git --git-dir=/repo.git rev-parse -q --verify "refs/heads/$AP_BRANCH" >/dev/null; then
    git --git-dir=/repo.git worktree add -q --force "$AP_WORKTREE" "$AP_BRANCH"
  else
    git --git-dir=/repo.git worktree add -q -b "$AP_BRANCH" "$AP_WORKTREE" "$AP_BASE"
  fi || {
    echo "agent-pod: cannot check out $AP_BRANCH (objects gone from the host repo?); start a new session" >&2
    exit 1
  }
  cd "$AP_WORKTREE"
fi
exec "@AGENT_CMD@" "$@"
SH
# Export sidecar (run agent-less, --network=none, with /repo.git read-only): on
# each change to the session's branch namespace, write a bundle of it plus the
# refs snapshot it reflects into /out, atomically; the host imports them. SIGTERM
# triggers one final pass; --once runs a single pass.
RUN cat > /usr/local/bin/agent-pod-export <<'SH'
#!/bin/sh
set -u
g() { git -c safe.directory='*' --git-dir=/repo.git "$@"; }
last=""
seq=0
snapshot() {
  refs=$(g for-each-ref --format='%(objectname) %(refname)' "refs/heads/$AP_NAMESPACE/" 2>/dev/null) || return 0
  [ -n "$refs" ] && [ "$refs" != "$last" ] || return 0
  n=$(printf '%06d' $((seq + 1)))
  { printf '%s\n' "$refs" | cut -d' ' -f2; echo "^$AP_BASE"; } \
    | g bundle create -q "/out/.bundle-$n" --stdin 2>/dev/null || { rm -f "/out/.bundle-$n"; return 0; }
  printf '%s\n' "$refs" > "/out/.refs-$n"
  mv "/out/.refs-$n" "/out/refs-$n.txt"
  mv "/out/.bundle-$n" "/out/bundle-$n.bundle"
  seq=$((seq + 1))
  last=$refs
}
if [ "${1:-}" = "--once" ]; then
  snapshot
  exit 0
fi
stop=0
trap 'stop=1' TERM INT
while [ "$stop" = 0 ]; do
  snapshot
  sleep "${AP_EXPORT_INTERVAL:-5}" &
  wait $! || true
done
snapshot
SH
RUN chmod +x /usr/local/bin/agent-pod-entrypoint /usr/local/bin/agent-pod-export
WORKDIR /sandbox
ENTRYPOINT ["/usr/local/bin/agent-pod-entrypoint"]

"""Merge queue: land a gated session branch on the mainline as one revertable commit.

Only a change whose risk tier is at or below `merge.auto` (read from the mainline's
committed config, like the risk rules) is merged. Merges are serialised by a lock in
the repo's git dir. The assessed commit is squashed onto the mainline's current tip
with `git merge-tree` (no working tree is touched), the result is verified again,
and the mainline is fast-forwarded to it: in the worktree that has it checked out,
else by a compare-and-swap ref update. If the mainline moved meanwhile, it starts
over, up to `merge.attempts` times.
"""

import fcntl
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import ValidationError

from agent_pod.config.loader import CONFIG_NAME
from agent_pod.container.run_result import MergeResult
from agent_pod.types import TIERS, AutoMerge, MergeConfig, Tier, deep_merge

MERGE_DIR = ".merge"
MERGE_FILE = "merge.json"
LOCK_FILE = "agent-pod-merge.lock"
HELD_EXIT_CODE = 3


class MergeError(Exception):
    """The merge can't go ahead: bad policy, git failure, a worktree in the way."""


def merge_policy(global_merge: dict | None, main_config: dict | None) -> MergeConfig:
    """The global `merge:` block overlaid with the mainline's (mainline wins per key)."""
    main_merge = (main_config or {}).get("merge") or {}
    if not isinstance(main_merge, dict):
        raise MergeError("`merge` in the mainline config must be a mapping")
    try:
        return MergeConfig.model_validate(deep_merge(global_merge or {}, main_merge))
    except ValidationError as error:
        raise MergeError(f"invalid `merge` config: {error.errors()[0]['msg']}") from None


def hold_reason(tier: Tier, auto: AutoMerge, changed: list[str]) -> str | None:
    """Why the change needs a person instead of merging; None when it may merge."""
    if any(Path(path).name == CONFIG_NAME for path in changed):
        return f"it changes {CONFIG_NAME}, which holds the merge and risk policy"
    if auto == "none":
        return "auto-merge is off (`merge.auto: none`)"
    if TIERS.index(tier) > TIERS.index(auto):
        return f"risk {tier} is above `merge.auto: {auto}`"
    return None


def merge_exit_code(result: MergeResult) -> int:
    """0 merged, 3 held for a person, 1 when it failed."""
    if result.status == "merged":
        return 0
    return HELD_EXIT_CODE if result.status == "held" else 1


def _git(cwd: Path, *args: str, input: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, input=input
    )


def _out(cwd: Path, *args: str, input: str | None = None) -> str:
    out = _git(cwd, *args, input=input)
    if out.returncode != 0:
        raise MergeError(f"git {args[0]} failed: {out.stderr.strip()}")
    return out.stdout.strip()


def rev(cwd: Path, ref: str) -> str:
    return _out(cwd, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")


def base_of(cwd: Path, a: str, b: str) -> str:
    return _out(cwd, "merge-base", a, b)


def tree(cwd: Path, ref: str) -> str:
    return _out(cwd, "rev-parse", f"{ref}^{{tree}}")


def changed_files(cwd: Path, base: str, sha: str) -> list[str]:
    """Paths `sha` changes relative to `base`, renames counted at both ends."""
    out = _out(cwd, "diff", "--name-only", "--no-renames", "-z", base, sha)
    return [path for path in out.split("\0") if path]


def merge_message(cwd: Path, base: str, source: str, branch: str, tier: Tier) -> str:
    """One commit's message as is, or a summary of several; trailers name the source."""
    subjects = _out(cwd, "log", "--reverse", "--format=%s", f"{base}..{source}").splitlines()
    if len(subjects) == 1:
        message = _out(cwd, "log", "-1", "--format=%B", source)
    else:
        message = f"Merge {branch}\n\n" + "\n".join(f"- {s}" for s in subjects)
    trailers = [
        f"Agent-Pod-Branch: {branch}",
        f"Agent-Pod-Source: {source}",
        f"Agent-Pod-Risk: {tier}",
    ]
    args = [arg for trailer in trailers for arg in ("--trailer", trailer)]
    return _out(cwd, "interpret-trailers", *args, input=message + "\n") + "\n"


def squash(cwd: Path, onto: str, source: str, message: str) -> str | None:
    """A commit on `onto` with `source`'s changes merged in; None when they conflict."""
    merged = _git(cwd, "merge-tree", "--write-tree", "--no-messages", onto, source)
    if merged.returncode == 1:
        return None
    if merged.returncode != 0:
        raise MergeError(f"git merge-tree failed: {merged.stderr.strip()}")
    new_tree = merged.stdout.split()[0]
    if new_tree == tree(cwd, onto):
        raise MergeError("the mainline already has these changes")
    return _out(cwd, "commit-tree", new_tree, "-p", onto, "-F", "-", input=message)


def checked_out_at(cwd: Path, branch: str) -> Path | None:
    """The worktree that has `branch` checked out, if any."""
    path: Path | None = None
    for line in _out(cwd, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = Path(line.removeprefix("worktree "))
        elif line == f"branch refs/heads/{branch}":
            return path
    return None


def advance(cwd: Path, branch: str, old: str, new: str) -> bool:
    """Fast-forward `branch` from `old` to `new`; False when it no longer is at `old`."""
    worktree = checked_out_at(cwd, branch)
    if worktree is None:
        updated = _git(cwd, "update-ref", "-m", "agent-pod merge", f"refs/heads/{branch}", new, old)
        return updated.returncode == 0
    if rev(worktree, "HEAD") != old:
        return False
    merged = _git(worktree, "merge", "--ff-only", "--quiet", new)
    if merged.returncode != 0:
        raise MergeError(
            f"could not fast-forward {branch} in {worktree} (local changes in the way?): "
            f"{merged.stderr.strip()} — the merge commit is {new[:12]}"
        )
    return True


@contextmanager
def queue_lock(cwd: Path) -> Iterator[None]:
    """Hold the repo's merge lock, waiting for another `ap` merging into it."""
    git_dir = Path(cwd, _out(cwd, "rev-parse", "--git-common-dir"))
    with open(git_dir / LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("merge: waiting for another merge into this repo …", file=sys.stderr)
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield

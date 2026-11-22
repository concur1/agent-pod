"""Tests for the merge queue: the policy, the git steps, and `run_merge` end to end."""

import json
import subprocess
from pathlib import Path

import pytest

from agent_pod.config import get_effective_agent_config
from agent_pod.container.merge import (
    MERGE_FILE,
    MergeError,
    advance,
    hold_reason,
    merge_exit_code,
    merge_message,
    merge_policy,
    queue_lock,
    squash,
)
from agent_pod.container.run_result import RiskResult, VerifyResult, now
from agent_pod.container.runner import run_merge
from agent_pod.types import ProfileConfig, UserConfig

BRANCH = "agent/fixes/dev/main"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, content in files.items():
        (repo / name).write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """main with a merge policy; BRANCH fixes a docs typo; main is checked out."""
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "t")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "t@example.com")
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _commit(
        path,
        {".agent-pod.yaml": "merge:\n  auto: low\n", "README.md": "A libary\n", "a.py": "x = 1\n"},
        "init",
    )
    _git(path, "checkout", "-qb", BRANCH)
    _commit(path, {"README.md": "A library\n"}, "Fix typo\n\nCo-Authored-By: a <a@b>")
    _git(path, "checkout", "-q", "main")
    return path


def _sha(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", ref)


def _risk(repo: Path, tier="low", status="assessed") -> RiskResult:
    moment = now()
    return RiskResult(
        status=status,
        tier=tier,
        branch=BRANCH,
        sha=_sha(repo, BRANCH),
        rules_source="main:.agent-pod.yaml",
        started=moment,
        ended=moment,
        duration_s=0,
        timeout_s=60,
    )


def _verify(sha: str | None, status="passed") -> VerifyResult:
    moment = now()
    return VerifyResult(
        status=status,
        branch=BRANCH,
        sha=sha,
        started=moment,
        ended=moment,
        duration_s=0,
        timeout_s=0,
        log_file="verify.log",
        commands=[],
    )


class TestPolicy:
    def test_mainline_wins_per_key(self):
        policy = merge_policy({"auto": "medium", "attempts": 5}, {"merge": {"auto": "none"}})
        assert (policy.auto, policy.attempts) == ("none", 5)

    def test_defaults_to_low(self):
        assert merge_policy(None, None).auto == "low"

    @pytest.mark.parametrize("main", [{"merge": "low"}, {"merge": {"auto": "always"}}])
    def test_invalid(self, main):
        with pytest.raises(MergeError):
            merge_policy(None, main)

    @pytest.mark.parametrize(
        ("tier", "auto", "changed", "held"),
        [
            ("low", "low", ["README.md"], None),
            ("medium", "high", ["a.py"], None),
            ("medium", "low", ["a.py"], "risk medium is above"),
            ("low", "none", ["a.py"], "auto-merge is off"),
            ("low", "high", ["sub/.agent-pod.yaml"], "changes .agent-pod.yaml"),
        ],
    )
    def test_hold_reason(self, tier, auto, changed, held):
        reason = hold_reason(tier, auto, changed)
        assert reason == held if held is None else held in (reason or "")


class TestGit:
    def test_squash_is_one_commit_on_main(self, repo):
        main = _sha(repo, "main")
        commit = squash(repo, main, _sha(repo, BRANCH), "msg\n")
        assert commit is not None
        assert _git(repo, "rev-parse", f"{commit}^") == main
        assert _git(repo, "show", f"{commit}:README.md") == "A library"

    def test_squash_conflict_is_none(self, repo):
        _commit(repo, {"README.md": "Another libary\n"}, "main edit")
        assert squash(repo, _sha(repo, "main"), _sha(repo, BRANCH), "msg\n") is None

    def test_squash_of_a_change_main_has_raises(self, repo):
        _commit(repo, {"README.md": "A library\n"}, "same fix on main")
        with pytest.raises(MergeError, match="already has"):
            squash(repo, _sha(repo, "main"), _sha(repo, BRANCH), "msg\n")

    def test_message_keeps_a_single_commit_and_adds_trailers(self, repo):
        base = _sha(repo, "main")
        message = merge_message(repo, base, _sha(repo, BRANCH), BRANCH, "low")
        assert message.startswith("Fix typo\n\n")
        trailers = message.split("\n\n")[-1].splitlines()
        assert trailers[0] == "Co-Authored-By: a <a@b>"
        assert f"Agent-Pod-Branch: {BRANCH}" in trailers and "Agent-Pod-Risk: low" in trailers

    def test_message_lists_several_commits(self, repo):
        base = _sha(repo, "main")
        _git(repo, "checkout", "-q", BRANCH)
        _commit(repo, {"a.py": "x = 2\n"}, "Bump x")
        message = merge_message(repo, base, _sha(repo, "HEAD"), BRANCH, "low")
        assert message.startswith(f"Merge {BRANCH}\n\n- Fix typo\n- Bump x\n")

    def test_advance_fast_forwards_the_checked_out_worktree(self, repo):
        main = _sha(repo, "main")
        commit = squash(repo, main, _sha(repo, BRANCH), "msg\n")
        assert commit is not None
        assert advance(repo, "main", main, commit)
        assert _sha(repo, "main") == commit
        assert (repo / "README.md").read_text() == "A library\n"
        assert _git(repo, "status", "--porcelain") == ""

    def test_advance_without_a_worktree_is_compare_and_swap(self, repo):
        _git(repo, "checkout", "-q", "--detach")
        main = _sha(repo, "main")
        commit = squash(repo, main, _sha(repo, BRANCH), "msg\n")
        assert commit is not None
        assert not advance(repo, "main", _sha(repo, BRANCH), commit)
        assert _sha(repo, "main") == main
        assert advance(repo, "main", main, commit) and _sha(repo, "main") == commit

    def test_advance_refuses_when_main_moved(self, repo):
        main = _sha(repo, "main")
        commit = squash(repo, main, _sha(repo, BRANCH), "msg\n")
        assert commit is not None
        _commit(repo, {"a.py": "x = 3\n"}, "moved")
        assert not advance(repo, "main", main, commit)

    def test_advance_blocked_by_local_changes_raises(self, repo):
        main = _sha(repo, "main")
        commit = squash(repo, main, _sha(repo, BRANCH), "msg\n")
        assert commit is not None
        (repo / "README.md").write_text("my edit\n")
        with pytest.raises(MergeError, match="local changes"):
            advance(repo, "main", main, commit)
        assert _sha(repo, "main") == main

    def test_queue_lock(self, repo):
        with queue_lock(repo):
            assert (repo / ".git" / "agent-pod-merge.lock").exists()


class TestRunMerge:
    """`run_merge` against a real repo, with the verify container stubbed."""

    def _run(self, monkeypatch, repo, tmp_path, risk, *, verified=None, statuses=("passed",)):
        monkeypatch.setattr(
            "agent_pod.container.runner.get_global_user_config", lambda: UserConfig()
        )
        verified_shas = []

        def fake_verify(**kw):
            verified_shas.append(kw["sha"])
            return _verify(kw["sha"], statuses[len(verified_shas) - 1])

        monkeypatch.setattr("agent_pod.container.runner.run_verify", fake_verify)
        out = tmp_path / "merge"
        result = run_merge(
            config=get_effective_agent_config("claude", ProfileConfig()),
            cwd=repo,
            branch=BRANCH,
            risk=risk,
            verified=verified,
            out_dir=out,
            instance="ap-claude-dev",
        )
        assert json.loads((out / MERGE_FILE).read_text())["status"] == result.status
        return result, verified_shas

    def test_low_is_merged_and_reverified(self, monkeypatch, repo, tmp_path):
        main = _sha(repo, "main")
        result, shas = self._run(monkeypatch, repo, tmp_path, _risk(repo))
        assert (result.status, merge_exit_code(result)) == ("merged", 0)
        assert _sha(repo, "main") == result.commit == shas[0]
        assert _git(repo, "rev-parse", "main^") == main == result.onto
        assert "Agent-Pod-Risk: low" in _git(repo, "log", "-1", "--format=%B")

    def test_a_passing_verify_of_the_same_tree_is_reused(self, monkeypatch, repo, tmp_path):
        verified = _verify(_sha(repo, BRANCH))
        result, shas = self._run(monkeypatch, repo, tmp_path, _risk(repo), verified=verified)
        assert result.status == "merged" and shas == [] and result.verify == verified

    def test_reverified_when_main_moved(self, monkeypatch, repo, tmp_path):
        verified = _verify(_sha(repo, BRANCH))
        _commit(repo, {"a.py": "x = 2\n"}, "main moved")
        result, shas = self._run(monkeypatch, repo, tmp_path, _risk(repo), verified=verified)
        assert result.status == "merged" and shas == [result.commit]
        assert _git(repo, "show", "main:a.py") == "x = 2"

    def test_medium_is_held(self, monkeypatch, repo, tmp_path):
        main = _sha(repo, "main")
        result, shas = self._run(monkeypatch, repo, tmp_path, _risk(repo, "medium"))
        assert (result.status, merge_exit_code(result), shas) == ("held", 3, [])
        assert "above `merge.auto: low`" in (result.message or "")
        assert _sha(repo, "main") == main

    def test_an_unusable_assessment_is_held(self, monkeypatch, repo, tmp_path):
        result, _ = self._run(monkeypatch, repo, tmp_path, _risk(repo, "high", "error"))
        assert result.status == "held"

    def test_failing_reverify_leaves_main(self, monkeypatch, repo, tmp_path):
        main = _sha(repo, "main")
        result, _ = self._run(monkeypatch, repo, tmp_path, _risk(repo), statuses=("failed",))
        assert (result.status, merge_exit_code(result)) == ("verify_failed", 1)
        assert _sha(repo, "main") == main

    def test_conflict(self, monkeypatch, repo, tmp_path):
        _commit(repo, {"README.md": "Another libary\n"}, "main edit")
        result, shas = self._run(monkeypatch, repo, tmp_path, _risk(repo))
        assert (result.status, shas) == ("conflict", [])

    def test_policy_comes_from_main(self, monkeypatch, repo, tmp_path):
        _commit(repo, {".agent-pod.yaml": "merge:\n  auto: none\n"}, "off")
        result, _ = self._run(monkeypatch, repo, tmp_path, _risk(repo))
        assert result.status == "held" and result.auto == "none"

    def test_changing_the_config_is_held(self, monkeypatch, repo, tmp_path):
        _git(repo, "checkout", "-q", BRANCH)
        _commit(repo, {".agent-pod.yaml": "merge:\n  auto: high\n"}, "widen")
        _git(repo, "checkout", "-q", "main")
        result, _ = self._run(monkeypatch, repo, tmp_path, _risk(repo))
        assert result.status == "held" and ".agent-pod.yaml" in (result.message or "")

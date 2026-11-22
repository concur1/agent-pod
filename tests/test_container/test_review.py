"""Tests for the agent review: out-file reading, the bundle, statuses, and the reviewer run."""

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_pod.config import get_effective_agent_config
from agent_pod.container.agent_output import (
    MAX_OUT_BYTES,
    OutFileError,
    parse_out_json,
    read_out_file,
)
from agent_pod.container.egress import Egress
from agent_pod.container.loop import final_exit_code, next_task, review_feedback, stop_reason
from agent_pod.container.review import (
    DIFF_FILE,
    FINDINGS_FILE,
    OUT_CONTAINER,
    REVIEW_CONTAINER,
    REVIEW_FILE,
    SPEC_FILE,
    ReviewDirs,
    locked_down,
    prepare_bundle,
    read_findings,
    review_status,
    review_task,
)
from agent_pod.container.run_result import (
    Finding,
    Findings,
    ReviewResult,
    RoundResult,
    VerifyResult,
)
from agent_pod.container.runner import Assessor, build_mounts, resolve_reviewer, run_review
from agent_pod.types import NetworkOverrides, ProfileConfig, ReviewConfig, UserConfig

NOW = datetime.now(UTC)
LOCKED_CLAUDE = locked_down(ProfileConfig(agent="claude"))


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    (path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "init")
    _git(path, "checkout", "-qb", "agent/fixes/dev/main")
    (path / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    _git(path, "commit", "-qam", "break add")
    _git(path, "checkout", "-q", "main")
    return path


def _findings(*severities: str, verdict="request_changes") -> Findings:
    return Findings(
        verdict=verdict,
        summary="s",
        findings=[
            Finding(severity=s, title=f"{s} issue", file="calc.py", line=2) for s in severities
        ],
    )


def _review(status, findings=None) -> ReviewResult:
    return ReviewResult(
        status=status,
        branch="b",
        sha="abc",
        started=NOW,
        ended=NOW,
        duration_s=0,
        timeout_s=0,
        agent="claude",
        profile="reviewer",
        exit_code=0,
        findings=findings,
    )


def _verify(status="passed") -> VerifyResult:
    return VerifyResult(
        status=status,
        branch="b",
        sha="abc",
        started=NOW,
        ended=NOW,
        duration_s=0,
        timeout_s=0,
        log_file="l",
        commands=[],
    )


def _round(n=1, verify=None, review=None) -> RoundResult:
    return RoundResult(
        round=n,
        status="ok",
        exit_code=0,
        started=NOW,
        ended=NOW,
        duration_s=0,
        task_file="t",
        egress_denied=[],
        verify=verify,
        review=review,
    )


class TestOutFile:
    def test_reads_a_regular_file(self, tmp_path):
        (tmp_path / "f.json").write_text("{}")
        assert read_out_file(tmp_path, "f.json") == b"{}"

    def test_missing(self, tmp_path):
        with pytest.raises(OutFileError, match="was not written"):
            read_out_file(tmp_path, "f.json")

    def test_symlink_is_not_followed(self, tmp_path):
        secret = tmp_path / "secret"
        secret.write_text("{}")
        out = tmp_path / "out"
        out.mkdir()
        (out / "f.json").symlink_to(secret)
        with pytest.raises(OutFileError, match="regular file"):
            read_out_file(out, "f.json")

    def test_fifo_does_not_block(self, tmp_path):
        os.mkfifo(tmp_path / "f.json")
        with pytest.raises(OutFileError, match="not a regular file"):
            read_out_file(tmp_path, "f.json")

    def test_directory(self, tmp_path):
        (tmp_path / "f.json").mkdir()
        with pytest.raises(OutFileError):
            read_out_file(tmp_path, "f.json")

    def test_oversize(self, tmp_path):
        (tmp_path / "f.json").write_bytes(b" " * (MAX_OUT_BYTES + 1))
        with pytest.raises(OutFileError, match="larger than"):
            read_out_file(tmp_path, "f.json")

    @pytest.mark.parametrize(
        "content",
        [
            "not json",
            '{"verdict": "approve"}',
            '{"verdict": "approve", "summary": "s", "extra": 1}',
            '{"verdict": "maybe", "summary": "s"}',
            json.dumps({"verdict": "approve", "summary": "s", "findings": [{"severity": "low"}]}),
            json.dumps({"verdict": "approve", "summary": "x" * 5000}),
        ],
    )
    def test_strict_parse(self, tmp_path, content):
        (tmp_path / "f.json").write_text(content)
        with pytest.raises(OutFileError, match="invalid"):
            parse_out_json(tmp_path, "f.json", Findings)

    def test_control_characters_are_stripped(self, tmp_path):
        (tmp_path / "f.json").write_text(json.dumps({"verdict": "approve", "summary": "a\x1b[2Jb"}))
        assert parse_out_json(tmp_path, "f.json", Findings).summary == "a[2Jb"


class TestStatus:
    @pytest.mark.parametrize(
        ("findings", "timed_out", "status"),
        [
            (None, False, "error"),
            (None, True, "timeout"),
            (_findings(verdict="approve"), False, "approved"),
            (_findings("minor", "nit"), False, "approved"),
            (_findings("minor", "major"), False, "changes_requested"),
            (_findings("blocker", verdict="approve"), False, "changes_requested"),
        ],
    )
    def test_only_blocker_or_major_requests_changes(self, findings, timed_out, status):
        assert review_status(findings, timed_out) == status

    def test_read_findings_reports_why(self, tmp_path):
        assert read_findings(tmp_path) == (None, f"{FINDINGS_FILE} was not written")


class TestBundle:
    def test_bundle_has_the_diff_task_and_tree(self, repo, tmp_path):
        dirs = ReviewDirs(tmp_path / "review-1")
        sha = _git(repo, "rev-parse", "agent/fixes/dev/main")
        prepare_bundle(repo, dirs, _git(repo, "rev-parse", "main"), sha, "Fix add", _verify())
        diff = (dirs.bundle / DIFF_FILE).read_text()
        assert "-    return a + b" in diff and "+    return a - b" in diff
        assert (dirs.bundle / SPEC_FILE).read_text() == "Fix add"
        assert json.loads((dirs.bundle / "verify.json").read_text())["status"] == "passed"
        assert (dirs.src / "calc.py").read_text().endswith("a - b\n")
        assert not (dirs.src / ".git").exists()
        assert list(dirs.out.iterdir()) == []

    def test_task_names_the_files_and_the_schema(self):
        task = review_task("agent/fixes/dev/main", "a" * 40, "b" * 40)
        assert f"{REVIEW_CONTAINER}/{DIFF_FILE}" in task
        assert f"{OUT_CONTAINER}/{FINDINGS_FILE}" in task
        assert '"verdict": "approve" | "request_changes"' in task


class TestLockdown:
    def test_network_is_model_api_only_whatever_the_profile_says(self):
        profile = ProfileConfig(
            agent="claude", ephemeral=True, network=NetworkOverrides(mode="full", allow=["x.org"])
        )
        config = get_effective_agent_config("claude", locked_down(profile))
        assert config.network.mode == "allowlist"
        assert config.allowed_hosts == config.required_hosts
        assert locked_down(profile).ephemeral is False

    def test_missing_profile_names_the_fix(self, monkeypatch, capsys):
        monkeypatch.setattr(
            "agent_pod.container.runner.get_user_config",
            UserConfig,
        )
        with pytest.raises(SystemExit) as excinfo:
            resolve_reviewer(ReviewConfig())
        assert excinfo.value.code == 2
        assert "profiles:\n  reviewer:\n    agent: claude" in capsys.readouterr().err

    def test_resolves_the_profile(self, monkeypatch):
        user = UserConfig.model_validate(
            {"profiles": {"rev": {"agent": "claude", "extra_args": ["--model", "m"]}}}
        )
        monkeypatch.setattr("agent_pod.container.runner.get_user_config", lambda: user)
        reviewer = resolve_reviewer(ReviewConfig(profile="rev", timeout="5m"))
        assert (reviewer.agent, reviewer.timeout_s) == ("claude", 300)
        assert reviewer.user_cfg.network == NetworkOverrides(mode="allowlist", allow=[])


class TestMounts:
    def test_review_mounts_are_read_only_but_out(self, tmp_path):
        dirs = ReviewDirs(tmp_path / "review-1")
        config = get_effective_agent_config("claude", locked_down(ProfileConfig()))
        mounts = build_mounts(
            agent_name="claude",
            config=config,
            cwd=tmp_path / "repo",
            agent_host_dir=tmp_path / "state",
            prompts_dir=tmp_path / "prompts",
            review_dirs=dirs,
        )
        by_target = {m.container_path: m for m in mounts if not m.tmpfs}
        assert (by_target["/sandbox"].host_path, by_target["/sandbox"].mode) == (dirs.src, "ro")
        assert by_target[REVIEW_CONTAINER].mode == "ro"
        out = by_target[OUT_CONTAINER]
        assert (out.host_path, out.mode) == (dirs.out, "rw")
        assert all(m.host_path != tmp_path / "repo" for m in mounts)
        assert "/host.git" not in by_target and "/repo.git" not in by_target
        instructions = (tmp_path / "prompts" / "claude-instructions.md").read_text()
        assert "## Review" in instructions and "## Version control" not in instructions


class TestLoopWithReview:
    @pytest.mark.parametrize(
        ("round_result", "reason"),
        [
            (_round(verify=_verify(), review=None), "review_unavailable"),
            (_round(verify=_verify(), review=_review("error")), "review_unavailable"),
            (_round(verify=_verify(), review=_review("timeout")), "review_unavailable"),
            (_round(verify=_verify(), review=_review("approved")), "approved"),
            (_round(verify=_verify(), review=_review("changes_requested")), None),
            (_round(3, verify=_verify(), review=_review("changes_requested")), "rounds_exhausted"),
            (_round(verify=_verify("failed")), None),
        ],
    )
    def test_stop_reason(self, round_result, reason):
        assert stop_reason(round_result, 3, review=True) == reason

    @pytest.mark.parametrize(
        ("review", "code"),
        [("approved", 0), ("changes_requested", 1), ("error", 1), ("timeout", 124)],
    )
    def test_exit_code_follows_the_review(self, review, code):
        assert final_exit_code(_round(verify=_verify(), review=_review(review))) == code

    def test_failed_verify_exits_1_before_any_review(self):
        assert final_exit_code(_round(verify=_verify("failed"))) == 1

    def test_feedback_lists_blocking_then_optional(self, tmp_path):
        review = _review("changes_requested", _findings("major", "nit"))
        task = review_feedback("Fix add.", review, 2, 3)
        assert task.startswith("Fix add.\n") and "Round 2 of 3" in task
        fix, optional = task.split("Optional")
        assert "**major**: major issue (`calc.py`:2)" in fix
        assert "**nit**: nit issue" in optional
        passed = _round(verify=_verify(), review=review)
        assert next_task("Fix add.", passed, tmp_path, 2, 3) == task


class TestRunReview:
    """`run_review` with podman stubbed: the fake reviewer writes to the mounted out dir."""

    def _run(self, monkeypatch, repo, tmp_path, findings_text: str | None, timed_out=False):
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda n: None)
        monkeypatch.setattr("agent_pod.container.runner.container_running", lambda n: False)
        monkeypatch.setattr("agent_pod.container.runner.image_exists", lambda t: True)
        monkeypatch.setattr("agent_pod.container.runner.ensure_egress_image", lambda: None)
        started = []

        def fake_start(instance, allowed, log_dir):
            log_dir.mkdir(parents=True, exist_ok=True)
            started.append(allowed)
            return Egress(instance, f"{instance}-net", f"{instance}-egress", "10.89.0.200", log_dir)

        monkeypatch.setattr("agent_pod.container.runner.start_egress", fake_start)
        monkeypatch.setattr("agent_pod.container.runner.stop_egress", lambda e: None)
        captured = {}

        def fake_run_task(command, instance_name, log_path, timeout_s):
            captured.update(command=command, instance=instance_name)
            volumes = [command[i + 1] for i, a in enumerate(command) if a == "-v"]
            out = next(v.split(":")[0] for v in volumes if f":{OUT_CONTAINER}:" in v)
            if findings_text is not None:
                Path(out, FINDINGS_FILE).write_text(findings_text)
            with open(log_path, "a") as log:
                log.write("reviewing\n")
            return (124, True) if timed_out else (0, False)

        monkeypatch.setattr("agent_pod.container.runner._run_task", fake_run_task)
        config = get_effective_agent_config("claude", locked_down(ProfileConfig(agent="claude")))
        reviewer = Assessor("review", "reviewer", "claude", LOCKED_CLAUDE, 60)
        dirs = ReviewDirs(tmp_path / "run" / "review-1")
        result = run_review(
            reviewer=reviewer,
            cwd=repo,
            branch="agent/fixes/dev/main",
            base=None,
            task="Fix add",
            verify=_verify(),
            dirs=dirs,
            session="dev",
            log_path=tmp_path / "run" / "output.log",
            header="=== review ===\n",
        )
        return result, captured, dirs, started, config

    def test_changes_requested(self, monkeypatch, repo, tmp_path):
        findings = _findings("blocker").model_dump_json()
        result, captured, dirs, started, config = self._run(monkeypatch, repo, tmp_path, findings)
        assert result.status == "changes_requested" and result.blocking[0].file == "calc.py"
        assert result.sha == _git(repo, "rev-parse", "agent/fixes/dev/main")
        assert captured["instance"] == "claude-sandbox-instance-dev-review"
        assert started == [config.required_hosts]
        cmd = captured["command"]
        assert "-it" not in cmd and "--network" in cmd
        assert json.loads((dirs.root / REVIEW_FILE).read_text())["status"] == "changes_requested"
        assert not dirs.src.exists()
        log = (tmp_path / "run" / "output.log").read_text()
        assert log == "=== review ===\nreviewing\n"

    def test_garbage_is_an_error_not_an_approval(self, monkeypatch, repo, tmp_path):
        result, *_ = self._run(monkeypatch, repo, tmp_path, '{"verdict": "approve"}')
        assert result.status == "error" and "invalid" in (result.message or "")

    def test_no_findings_file(self, monkeypatch, repo, tmp_path):
        result, *_ = self._run(monkeypatch, repo, tmp_path, None)
        assert result.status == "error" and "was not written" in (result.message or "")

    def test_timeout(self, monkeypatch, repo, tmp_path):
        findings = _findings(verdict="approve").model_dump_json()
        result, *_ = self._run(monkeypatch, repo, tmp_path, findings, timed_out=True)
        assert result.status == "timeout"

    def test_unknown_branch(self, monkeypatch, repo, tmp_path):
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        reviewer = Assessor("review", "reviewer", "claude", LOCKED_CLAUDE, 60)
        result = run_review(
            reviewer=reviewer,
            cwd=repo,
            branch="nope",
            base=None,
            task=None,
            verify=None,
            dirs=ReviewDirs(tmp_path / "r"),
            session="dev",
            log_path=tmp_path / "r" / "output.log",
        )
        assert result.status == "error" and "not found" in (result.message or "")

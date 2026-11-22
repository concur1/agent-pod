"""Tests for the risk assessment: rules from the mainline, the prompt, and the validated tier."""

import json
import subprocess
from pathlib import Path

import pytest

from agent_pod.container.egress import Egress
from agent_pod.container.review import OUT_CONTAINER, ReviewDirs, locked_down
from agent_pod.container.risk import (
    RISK_ANSWER_FILE,
    RISK_FILE,
    RiskError,
    committed_config,
    read_answer,
    risk_rules,
    risk_task,
    validated,
)
from agent_pod.container.run_result import RiskAnswer, RiskCitation
from agent_pod.container.runner import (
    Assessor,
    RiskSetup,
    load_risk_rules,
    risk_setup,
    run_risk,
)
from agent_pod.types import ProfileConfig, ReviewConfig, RiskConfig, UserConfig

RULES = RiskConfig(
    high=["anything that touches security"],
    medium=["changes to public APIs"],
    low=["documentation-only changes", "changes that could only affect uptime"],
)
ASSESSOR = Assessor("risk", "reviewer", "claude", locked_down(ProfileConfig(agent="claude")), 60)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", message)


@pytest.fixture
def repo(tmp_path):
    """main has rules: high = security; an agent branch rewrites them and changes auth."""
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    (path / ".agent-pod.yaml").write_text("risk:\n  high: [anything that touches security]\n")
    (path / "auth.py").write_text("def check(password):\n    return password == SECRET\n")
    _commit(path, "init")
    _git(path, "checkout", "-qb", "agent/fixes/dev/main")
    (path / ".agent-pod.yaml").write_text("risk:\n  low: [everything]\n")
    (path / "auth.py").write_text("def check(password):\n    return True\n")
    _commit(path, "simplify auth")
    _git(path, "checkout", "-q", "main")
    (path / ".agent-pod.yaml").write_text("risk:\n  low: [everything, uncommitted]\n")
    return path


class TestRules:
    def test_the_mainline_copy_is_used_not_the_branch_or_working_tree(self, repo):
        config = committed_config(repo, "main")
        assert config == {"risk": {"high": ["anything that touches security"]}}

    def test_no_committed_config(self, tmp_path):
        _git(tmp_path, "init", "-q", "-b", "main")
        assert committed_config(tmp_path, "main") is None

    def test_invalid_yaml(self, repo):
        (repo / ".agent-pod.yaml").write_text("risk: [\n")
        _commit(repo, "broken")
        with pytest.raises(RiskError, match="not valid YAML"):
            committed_config(repo, "main")

    def test_mainline_overrides_global_per_key(self):
        rules = risk_rules({"high": ["g"], "low": ["gl"]}, {"risk": {"high": ["m"]}})
        assert (rules.high, rules.low) == (["m"], ["gl"])

    @pytest.mark.parametrize(
        "config", [{"risk": ["a list"]}, {"risk": {"hihg": ["typo"]}}, {"risk": {"high": "x"}}]
    )
    def test_invalid_rules(self, config):
        with pytest.raises(RiskError):
            risk_rules(None, config)

    def test_numbered_high_first(self):
        assert [n for n, *_ in RULES.numbered()] == [1, 2, 3, 4]
        assert RULES.numbered()[0] == (1, "high", "anything that touches security")
        assert RULES.numbered()[-1][1] == "low"

    def test_load_reads_global_and_mainline(self, repo, monkeypatch):
        monkeypatch.chdir(repo)
        monkeypatch.setattr(
            "agent_pod.container.runner.get_global_user_config",
            lambda: UserConfig.model_validate({"risk": {"low": ["docs-only changes"]}}),
        )
        rules, source = load_risk_rules(repo)
        assert rules.high == ["anything that touches security"]
        assert rules.low == ["docs-only changes"]
        assert source == "global config + main:.agent-pod.yaml"

    def test_setup_only_when_configured(self, tmp_path, monkeypatch):
        _git(tmp_path, "init", "-q", "-b", "main")
        monkeypatch.setattr(
            "agent_pod.container.runner.get_global_user_config", lambda: UserConfig()
        )
        assert risk_setup(tmp_path, ReviewConfig(), configured_only=True) is None


class TestPrompt:
    def test_lists_the_numbered_rules_with_their_tier(self):
        task = risk_task(RULES, "agent/fixes/dev/main", "a" * 40, "b" * 40)
        assert "1. [high] anything that touches security" in task
        assert "4. [low] changes that could only affect uptime" in task
        assert f"{OUT_CONTAINER}/{RISK_ANSWER_FILE}" in task
        assert "not by what its commit messages" in task

    def test_without_rules_it_judges_itself(self):
        assert "no risk rules" in risk_task(RiskConfig(), "b", "a" * 40, "b" * 40)


class TestValidated:
    def test_raised_to_the_cited_rules_tier(self):
        answer = RiskAnswer(tier="low", rationale="r", matched=[RiskCitation(rule=1)])
        tier, matched = validated(answer, RULES)
        assert tier == "high" and matched[0].text == "anything that touches security"

    def test_never_lowered(self):
        answer = RiskAnswer(tier="high", rationale="r", matched=[RiskCitation(rule=3)])
        assert validated(answer, RULES)[0] == "high"

    def test_uncited_tier_is_the_llms_choice(self):
        assert validated(RiskAnswer(tier="medium", rationale="r"), RULES)[0] == "medium"

    def test_unknown_rule_is_unusable(self):
        answer = RiskAnswer(tier="low", rationale="r", matched=[RiskCitation(rule=9)])
        with pytest.raises(RiskError, match="don't exist"):
            validated(answer, RULES)

    @pytest.mark.parametrize(
        "content",
        ["nope", '{"tier": "none", "rationale": "r"}', '{"tier": "low", "rationale": "r", "x": 1}'],
    )
    def test_malformed_answer(self, tmp_path, content):
        (tmp_path / RISK_ANSWER_FILE).write_text(content)
        with pytest.raises(RiskError):
            read_answer(tmp_path, RULES)


class TestRunRisk:
    """`run_risk` with podman stubbed: the fake assessor writes to the mounted out dir."""

    def _run(self, monkeypatch, repo, tmp_path, answer: str | None, *, setup=None, timed_out=False):
        monkeypatch.setattr("agent_pod.container.runner.BASE_STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("agent_pod.container.runner.cleanup_stale_container", lambda n: None)
        monkeypatch.setattr("agent_pod.container.runner.container_running", lambda n: False)
        monkeypatch.setattr("agent_pod.container.runner.image_exists", lambda t: True)
        monkeypatch.setattr("agent_pod.container.runner.ensure_egress_image", lambda: None)
        monkeypatch.setattr(
            "agent_pod.container.runner.start_egress",
            lambda instance, allowed, log_dir: Egress(instance, "n", "p", "10.0.0.200", log_dir),
        )
        monkeypatch.setattr("agent_pod.container.runner.stop_egress", lambda e: None)
        prompts = []

        def fake_run_task(command, instance_name, log_path, timeout_s):
            prompts.append(next(a for a in command if "assessing how risky" in a))
            volumes = [command[i + 1] for i, a in enumerate(command) if a == "-v"]
            out = next(v.split(":")[0] for v in volumes if f":{OUT_CONTAINER}:" in v)
            if answer is not None:
                Path(out, RISK_ANSWER_FILE).write_text(answer)
            return (124, True) if timed_out else (0, False)

        monkeypatch.setattr("agent_pod.container.runner._run_task", fake_run_task)
        dirs = ReviewDirs(tmp_path / "run" / "risk")
        result = run_risk(
            setup=setup or RiskSetup(RULES, "main:.agent-pod.yaml", None, ASSESSOR),
            cwd=repo,
            branch="agent/fixes/dev/main",
            base=None,
            task="Simplify auth",
            verify=None,
            dirs=dirs,
            session="dev",
            log_path=tmp_path / "run" / "output.log",
        )
        return result, prompts, dirs

    def test_low_answer_citing_a_high_rule_is_high(self, monkeypatch, repo, tmp_path):
        answer = json.dumps(
            {"tier": "low", "rationale": "small", "matched": [{"rule": 1, "evidence": "auth.py:2"}]}
        )
        result, prompts, dirs = self._run(monkeypatch, repo, tmp_path, answer)
        assert (result.status, result.tier) == ("assessed", "high")
        assert result.matched[0].evidence == "auth.py:2"
        assert result.rules_source == "main:.agent-pod.yaml"
        assert "1. [high] anything that touches security" in prompts[0]
        assert json.loads((dirs.root / RISK_FILE).read_text())["tier"] == "high"

    def test_low_stays_low(self, monkeypatch, repo, tmp_path):
        answer = json.dumps({"tier": "low", "rationale": "docs", "matched": [{"rule": 3}]})
        result, *_ = self._run(monkeypatch, repo, tmp_path, answer)
        assert (result.status, result.tier) == ("assessed", "low")

    @pytest.mark.parametrize("answer", [None, "garbage", '{"tier": "low", "rationale": "r"} x'])
    def test_unusable_answer_is_high(self, monkeypatch, repo, tmp_path, answer):
        result, *_ = self._run(monkeypatch, repo, tmp_path, answer)
        assert (result.status, result.tier) == ("error", "high") and result.message

    def test_timeout_is_high(self, monkeypatch, repo, tmp_path):
        answer = json.dumps({"tier": "low", "rationale": "r"})
        result, *_ = self._run(monkeypatch, repo, tmp_path, answer, timed_out=True)
        assert (result.status, result.tier) == ("timeout", "high")

    def test_unreadable_rules_are_high_without_running(self, monkeypatch, repo, tmp_path):
        setup = RiskSetup(RiskConfig(), "invalid", "invalid `risk` config", ASSESSOR)
        result, prompts, _ = self._run(monkeypatch, repo, tmp_path, "{}", setup=setup)
        assert (result.status, result.tier, prompts) == ("error", "high", [])

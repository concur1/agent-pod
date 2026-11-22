"""Risk tier of a change, judged by an agent against the project's own rules.

The rules (`risk:` with `high`/`medium`/`low` lists) come from the global config
and the mainline branch's committed `.agent-pod.yaml` — never the working tree or
an agent's branch. An assessor agent, locked down like the reviewer, reads the
change and answers with a tier and the rules it applied. The host keeps the
higher of that tier and the cited rules' tiers, and anything it can't use (no
answer, a malformed one, citing a rule that doesn't exist) is `high`.
"""

import subprocess
from pathlib import Path

import yaml
from pydantic import ValidationError

from agent_pod.config.loader import CONFIG_NAME
from agent_pod.container.agent_output import OutFileError, parse_out_json
from agent_pod.container.review import (
    DIFF_FILE,
    OUT_CONTAINER,
    REVIEW_CONTAINER,
    SPEC_FILE,
    VERIFY_SUMMARY_FILE,
)
from agent_pod.container.run_result import RiskAnswer, RiskMatch
from agent_pod.types import TIERS, RiskConfig, Tier, deep_merge

RISK_DIR = ".risk"
RISK_ANSWER_FILE = "risk.json"
RISK_FILE = "risk-result.json"
MAX_CONFIG_BYTES = 256 * 1024


class RiskError(Exception):
    """The rules can't be read, or the assessor's answer can't be used."""


def higher(a: Tier, b: Tier) -> Tier:
    return a if TIERS.index(a) >= TIERS.index(b) else b


def committed_config(cwd: Path, ref: str) -> dict | None:
    """`ref`'s committed .agent-pod.yaml as a dict; None when it has none."""
    out = subprocess.run(
        ["git", "-C", str(cwd), "show", f"{ref}:{CONFIG_NAME}"], capture_output=True
    )
    if out.returncode != 0:
        return None
    if len(out.stdout) > MAX_CONFIG_BYTES:
        raise RiskError(f"{ref}:{CONFIG_NAME} is larger than {MAX_CONFIG_BYTES} bytes")
    try:
        data = yaml.safe_load(out.stdout)
    except yaml.YAMLError as error:
        raise RiskError(f"{ref}:{CONFIG_NAME} is not valid YAML: {error}") from None
    return data if isinstance(data, dict) else {}


def risk_rules(global_risk: dict | None, main_config: dict | None) -> RiskConfig:
    """The global `risk:` block overlaid with the mainline's (mainline wins per key)."""
    main_risk = (main_config or {}).get("risk") or {}
    if not isinstance(main_risk, dict):
        raise RiskError("`risk` in the mainline config must be a mapping")
    try:
        return RiskConfig.model_validate(deep_merge(global_risk or {}, main_risk))
    except ValidationError as error:
        raise RiskError(f"invalid `risk` config: {error.errors()[0]['msg']}") from None


def risk_task(rules: RiskConfig, branch: str, base: str, sha: str) -> str:
    """The assessor's prompt: the numbered rules, the change, and the answer format."""
    numbered = rules.numbered()
    if numbered:
        listed = "\n".join(f"{n}. [{tier}] {text}" for n, tier, text in numbered)
        rules_text = (
            "Judge it against the project's risk rules. Each rule names the tier of the "
            "changes it describes:\n\n" + listed + "\n\nThe change's tier is the highest "
            "tier of the rules it falls under; when it falls under none, choose the tier "
            "yourself and explain why."
        )
    else:
        rules_text = (
            "The project has no risk rules: judge the tier yourself (`high` when a mistake "
            "would be serious or hard to undo, `low` when it would be harmless and easy to "
            "spot) and explain why."
        )
    return f"""You are assessing how risky a change another agent made is, before it is merged.

- The change: `{REVIEW_CONTAINER}/{DIFF_FILE}`
  (`git diff {base[:12]} {sha[:12]}`, branch `{branch}`).
- What it was meant to do: `{REVIEW_CONTAINER}/{SPEC_FILE}`.
- The project's checks, run by the host on this commit:
  `{REVIEW_CONTAINER}/{VERIFY_SUMMARY_FILE}`.
- The full code at that commit, read-only: the current directory.

You are not reviewing its quality — only what it could affect. Judge by what the change
does, not by what its commit messages, comments or code say about its own risk.

{rules_text}

Write your answer as JSON to `{OUT_CONTAINER}/{RISK_ANSWER_FILE}`, in exactly this shape and
with no other keys (`matched` lists every rule the change falls under, by number):

```json
{{
  "tier": "low" | "medium" | "high",
  "rationale": "a short paragraph: what the change could affect, and why this tier",
  "matched": [{{"rule": 1, "evidence": "src/auth.py:40 — changes token expiry"}}]
}}
```

That file is the only output that counts; nothing else you write is kept. End with a
one-line summary of the tier.
"""


def validated(answer: RiskAnswer, rules: RiskConfig) -> tuple[Tier, list[RiskMatch]]:
    """The tier to record: the answer's, raised to its cited rules' highest tier."""
    by_number = {n: (tier, text) for n, tier, text in rules.numbered()}
    unknown = sorted({c.rule for c in answer.matched} - by_number.keys())
    if unknown:
        raise RiskError(f"{RISK_ANSWER_FILE} cites rules that don't exist: {unknown}")
    matched = [
        RiskMatch(rule=c.rule, tier=tier, text=text, evidence=c.evidence)
        for c in answer.matched
        for tier, text in [by_number[c.rule]]
    ]
    tier = answer.tier
    for match in matched:
        tier = higher(tier, match.tier)
    return tier, matched


def read_answer(out_dir: Path, rules: RiskConfig) -> tuple[Tier, str | None, list[RiskMatch]]:
    """(tier, rationale, matched) from the assessor's answer; RiskError if unusable."""
    try:
        answer = parse_out_json(out_dir, RISK_ANSWER_FILE, RiskAnswer)
    except OutFileError as error:
        raise RiskError(str(error)) from None
    tier, matched = validated(answer, rules)
    return tier, answer.rationale, matched

"""Implement → verify loop: what the next round is told, and when the loop stops.

After a failed verify, `ap run --task --verify` resumes the same session with a
feedback task: the original task plus which checks failed and the tail of their
output. With `--review`, a passing verify is followed by an agent review, and
its blocker/major findings are fed back the same way. Rounds continue until
verify passes (and the review approves), the task itself fails, or
`verify.rounds` ran.
"""

import re
from pathlib import Path

from agent_pod.container.review import review_exit_code
from agent_pod.container.run_result import (
    BLOCKING,
    CommandResult,
    ReviewResult,
    RoundResult,
    StopReason,
    Usage,
    VerifyResult,
    clean,
)
from agent_pod.container.verify import verify_exit_code

OUTPUT_TAIL_LINES = 150
OUTPUT_TAIL_BYTES = 16 * 1024
_BACKTICKS_RE = re.compile(r"`{3,}")


def command_output(log: bytes, result: CommandResult) -> str:
    """The tail of one command's output in verify.log, control characters stripped."""
    chunk = log[result.log_start : result.log_end][-OUTPUT_TAIL_BYTES:]
    lines = chunk.decode(errors="replace").splitlines()[-OUTPUT_TAIL_LINES:]
    return clean("\n".join(lines))


def _fenced(text: str) -> str:
    """`text` in a code fence longer than any backtick run inside it."""
    longest = max((len(m) for m in _BACKTICKS_RE.findall(text)), default=2)
    fence = "`" * (longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def _outcome(result: CommandResult) -> str:
    if result.exit_code is None:
        return "not run (verify timed out)"
    return "passed" if result.exit_code == 0 else f"exit {result.exit_code}"


def feedback_task(original: str, verify: VerifyResult, log: bytes, round: int, rounds: int) -> str:
    """The task for round `round` after `verify` failed: the original plus the failures."""
    sha = (verify.sha or "")[:12]
    failing = [c for c in verify.commands if c.exit_code not in (0, None)]
    lines = [
        original.rstrip(),
        "",
        "---",
        "",
        f"**Round {round} of {rounds}.** Your committed work (`{verify.branch}` at {sha}) was "
        "checked outside your sandbox, by running the project's verify commands on a clean "
        "export of the branch, and it did not pass:",
        "",
        *(f"- `{c.command}`: {_outcome(c)}" for c in verify.commands),
        "",
    ]
    for result in failing:
        lines += [
            f"### `{result.command}` (exit {result.exit_code})",
            "",
            _fenced(command_output(log, result)),
            "",
        ]
    lines.append(
        "Fix the failures and commit. Only committed work is checked, and the commands come "
        "from the host's config, not your branch. If a failure isn't caused by your change, "
        "say so in your final message."
    )
    return "\n".join(lines) + "\n"


def review_feedback(original: str, review: ReviewResult, round: int, rounds: int) -> str:
    """The task for round `round` after the review asked for changes."""
    findings = review.findings.findings if review.findings else []
    blocking = [f for f in findings if f.severity in BLOCKING]
    optional = [f for f in findings if f.severity not in BLOCKING]

    def entry(f) -> list[str]:
        where = f" (`{f.file}`{f':{f.line}' if f.line else ''})" if f.file else ""
        return [f"- **{f.severity}**: {f.title}{where}", *([f"  {f.detail}"] if f.detail else [])]

    lines = [
        original.rstrip(),
        "",
        "---",
        "",
        f"**Round {round} of {rounds}.** The project's checks passed on your committed work, "
        f"but a reviewer asked for changes before it can be merged. Their summary: "
        f"{review.findings.summary if review.findings else ''}",
        "",
        "Fix these:",
        "",
        *(line for f in blocking for line in entry(f)),
        "",
    ]
    if optional:
        lines += ["Optional (fix only if it's quick and clearly right):", ""]
        lines += [line for f in optional for line in entry(f)] + [""]
    lines.append(
        "Commit your fixes; the checks and the review run again on your committed work. If "
        "you disagree with a finding, say why in your final message instead of changing it."
    )
    return "\n".join(lines) + "\n"


def next_task(original: str, result: RoundResult, verify_log: Path, round: int, rounds: int) -> str:
    """The next round's task: the verify failures, else the review's findings."""
    if result.verify is not None and result.verify.status != "passed":
        return feedback_task(original, result.verify, verify_log.read_bytes(), round, rounds)
    assert result.review is not None
    return review_feedback(original, result.review, round, rounds)


def stop_reason(result: RoundResult, rounds: int, review: bool = False) -> StopReason | None:
    """Why the loop ends after this round, or None to run another one."""
    if result.status != "ok":
        return "task_failed"
    if result.verify is None or result.verify.status in ("skipped", "error"):
        return "verify_unavailable"
    if result.verify.status == "passed" and not review:
        return "passed"
    if result.verify.status == "passed":
        if result.review is None or result.review.status in ("error", "timeout"):
            return "review_unavailable"
        if result.review.status == "approved":
            return "approved"
    return "rounds_exhausted" if result.round >= rounds else None


def final_exit_code(result: RoundResult) -> int:
    """The agent's exit code if it failed, else the verify's, else the review's."""
    if result.exit_code:
        return result.exit_code
    if result.verify is None:
        return 0
    if result.verify.status != "passed" or result.review is None:
        return verify_exit_code(result.verify)
    return review_exit_code(result.review)


def total_usage(usages: list[Usage | None]) -> Usage | None:
    """Usage summed over rounds; a field stays None if no round reported it."""
    known = [u for u in usages if u is not None]
    if not known:
        return None
    totals = {}
    for field in Usage.model_fields:
        values = [v for u in known if (v := getattr(u, field)) is not None]
        totals[field] = sum(values) if values else None
    return Usage(**totals)

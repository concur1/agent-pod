"""Implement → verify loop: what the next round is told, and when the loop stops.

After a failed verify, `ap run --task --verify` resumes the same session with a
feedback task: the original task plus which checks failed and the tail of their
output. Rounds continue until verify passes, the task itself fails, or
`verify.rounds` ran.
"""

import re

from agent_pod.container.run_result import (
    CommandResult,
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


def stop_reason(result: RoundResult, rounds: int) -> StopReason | None:
    """Why the loop ends after this round, or None to run another one."""
    if result.status != "ok":
        return "task_failed"
    if result.verify is None or result.verify.status in ("skipped", "error"):
        return "verify_unavailable"
    if result.verify.status == "passed":
        return "passed"
    return "rounds_exhausted" if result.round >= rounds else None


def final_exit_code(result: RoundResult) -> int:
    """The agent's exit code if it failed, else the verify result's."""
    if result.exit_code:
        return result.exit_code
    return verify_exit_code(result.verify) if result.verify is not None else 0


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

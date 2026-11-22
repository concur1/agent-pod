"""Tests for the implement → verify loop (container/loop.py)."""

from datetime import UTC, datetime

import pytest

from agent_pod.container.loop import (
    OUTPUT_TAIL_LINES,
    command_output,
    feedback_task,
    final_exit_code,
    stop_reason,
    total_usage,
)
from agent_pod.container.run_result import (
    CommandResult,
    DeniedEntry,
    RoundResult,
    Usage,
    VerifyResult,
    merge_denials,
)

NOW = datetime.now(UTC)


def _verify(status="failed", commands=()) -> VerifyResult:
    return VerifyResult(
        status=status,
        branch="agent/fixes/dev/main",
        sha="0123456789abcdef",
        started=NOW,
        ended=NOW,
        duration_s=0,
        timeout_s=0,
        log_file="verify.log",
        commands=list(commands),
    )


def _round(n=1, status="ok", exit_code=0, verify=None) -> RoundResult:
    return RoundResult(
        round=n,
        status=status,
        exit_code=exit_code,
        started=NOW,
        ended=NOW,
        duration_s=0,
        task_file="task.md",
        egress_denied=[],
        verify=verify,
    )


def _log(*sections: tuple[str, str]) -> tuple[bytes, list[CommandResult]]:
    """A verify.log with one section per (command, output), and its CommandResults."""
    log = b""
    results = []
    for i, (command, output) in enumerate(sections):
        log += f"==> {command}\n".encode()
        start = len(log)
        log += output.encode()
        results.append(
            CommandResult(
                command=command, exit_code=i, duration_s=0, log_start=start, log_end=len(log)
            )
        )
        log += b"==> exit\n\n"
    return log, results


class TestCommandOutput:
    def test_slices_one_command(self):
        log, results = _log(("make check", "lint ok\n"), ("make test", "FAILED x\n"))
        assert command_output(log, results[1]) == "FAILED x"

    def test_keeps_the_tail_and_strips_control_chars(self):
        output = "".join(f"line {i}\n" for i in range(500)) + "\x1b[31mred\n"
        log, results = _log(("make test", output))
        text = command_output(log, results[0])
        lines = text.splitlines()
        assert len(lines) == OUTPUT_TAIL_LINES and lines[-1] == "[31mred"


class TestFeedbackTask:
    def test_has_the_task_results_and_failing_output(self):
        log, results = _log(("make check", "ok\n"), ("make test", "AssertionError\n"))
        results.append(CommandResult(command="make e2e", exit_code=None, duration_s=0))
        task = feedback_task("Fix the bug.", _verify(commands=results), log, 2, 3)
        assert task.startswith("Fix the bug.\n")
        assert "Round 2 of 3" in task and "0123456789ab" in task
        assert "- `make check`: passed" in task
        assert "- `make test`: exit 1" in task
        assert "- `make e2e`: not run (verify timed out)" in task
        assert "### `make test` (exit 1)\n\n```text\nAssertionError\n```" in task
        assert "### `make check`" not in task

    def test_fence_outlasts_backticks_in_the_output(self):
        log, results = _log(("a", ""), ("make test", "```\ninjected\n````\n"))
        task = feedback_task("t", _verify(commands=results), log, 2, 3)
        assert "`````text\n" in task


class TestStopReason:
    @pytest.mark.parametrize(
        ("round_result", "rounds", "reason"),
        [
            (_round(status="failed", exit_code=1), 3, "task_failed"),
            (_round(status="timeout", exit_code=124), 3, "task_failed"),
            (_round(verify=None), 3, "verify_unavailable"),
            (_round(verify=_verify("skipped")), 3, "verify_unavailable"),
            (_round(verify=_verify("error")), 3, "verify_unavailable"),
            (_round(verify=_verify("passed")), 3, "passed"),
            (_round(n=3, verify=_verify("failed")), 3, "rounds_exhausted"),
            (_round(n=2, verify=_verify("timeout")), 3, None),
            (_round(n=1, verify=_verify("failed")), 3, None),
        ],
    )
    def test_reasons(self, round_result, rounds, reason):
        assert stop_reason(round_result, rounds) == reason


class TestExitAndTotals:
    @pytest.mark.parametrize(
        ("round_result", "code"),
        [
            (_round(status="failed", exit_code=3), 3),
            (_round(verify=_verify("passed")), 0),
            (_round(verify=_verify("failed")), 1),
            (_round(verify=_verify("timeout")), 124),
            (_round(), 0),
        ],
    )
    def test_final_exit_code(self, round_result, code):
        assert final_exit_code(round_result) == code

    def test_total_usage(self):
        total = total_usage([Usage(cost_usd=0.5, num_turns=3), None, Usage(cost_usd=0.25)])
        assert total == Usage(cost_usd=0.75, num_turns=3)
        assert total_usage([None]) is None

    def test_merge_denials(self):
        a = DeniedEntry(kind="BLOCK", host="x.org", count=2)
        b = DeniedEntry(kind="BLOCK", host="y.org", count=1)
        merged = merge_denials([[a], [a.model_copy(update={"count": 3}), b]])
        assert merged == [a.model_copy(update={"count": 5}), b]

"""Tests for headless task runs: substitution, results, log rendering and following."""

import io
import json
import subprocess
import threading
import time
from datetime import UTC, datetime

import pytest

from agent_pod.container.run_result import (
    RESULT_FILE,
    RUNS_DIR,
    TASK_FILE,
    branch_results,
    clean,
    find_runs,
    follow,
    parse_usage,
    render_log_line,
    run_dir_for,
    status_for,
    substitute_task,
)

RESULT_EVENT = {
    "type": "result",
    "subtype": "success",
    "num_turns": 12,
    "total_cost_usd": 0.4123,
    "usage": {
        "input_tokens": 52031,
        "output_tokens": 9120,
        "cache_read_input_tokens": 1000,
        "cache_creation_input_tokens": 50,
    },
}


class TestTask:
    def test_task_stays_one_argument(self):
        task = 'Fix "the bug"; then $(rm -rf /)\nand {task} twice'
        args = substitute_task(["-p", "{task}", "--verbose"], task)
        # Inserted verbatim: a `{task}` inside the task itself isn't expanded again.
        assert args == ["-p", task, "--verbose"]

    @pytest.mark.parametrize(
        ("code", "timed_out", "status"),
        [
            (0, False, "ok"),
            (3, False, "failed"),
            (124, True, "timeout"),
            (None, False, "interrupted"),
        ],
    )
    def test_status(self, code, timed_out, status):
        assert status_for(code, timed_out) == status

    def test_run_dir_is_a_utc_timestamp(self, tmp_path):
        started = datetime(2026, 11, 21, 14, 5, 12, tzinfo=UTC)
        assert run_dir_for(tmp_path, started) == tmp_path / RUNS_DIR / "20261121T140512Z"


class TestUsage:
    def test_reads_claudes_final_result_event(self):
        log = "\n".join(['{"type": "system"}', "plain text", json.dumps(RESULT_EVENT)])
        usage = parse_usage(log)
        assert usage is not None
        assert usage.cost_usd == pytest.approx(0.4123)
        assert (usage.input_tokens, usage.output_tokens, usage.num_turns) == (52031, 9120, 12)

    def test_ignores_wrongly_typed_fields(self):
        event = {"type": "result", "total_cost_usd": "lots", "num_turns": True, "usage": [1]}
        usage = parse_usage(json.dumps(event))
        assert usage is not None
        assert usage.cost_usd is None and usage.num_turns is None and usage.input_tokens is None

    def test_none_without_a_result_event(self):
        assert parse_usage("pi says hello\n{not json\n") is None


class TestRender:
    def test_assistant_text_and_tool_calls(self):
        event = {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "Looking at the tests.\nOne is flaky."},
                    {"type": "tool_use", "name": "Bash", "input": {"command": "make  test\n-k x"}},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "/sandbox/a.py"}},
                ]
            },
        }
        assert render_log_line(json.dumps(event)) == [
            "Looking at the tests.",
            "One is flaky.",
            "→ Bash: make test -k x",
            "→ Read: /sandbox/a.py",
        ]

    def test_result_and_noise(self):
        finished = ["[finished: success, 12 turns, $0.41]"]
        assert render_log_line(json.dumps(RESULT_EVENT)) == finished
        assert render_log_line('{"type": "user", "message": {}}') == []
        assert render_log_line("plain output\n") == ["plain output"]

    def test_terminal_control_characters_are_stripped(self):
        assert clean("\x1b]0;pwned\x07red\x1b[31m") == "]0;pwnedred[31m"
        content = [{"type": "text", "text": "\x1b[2Jx"}]
        event = {"type": "assistant", "message": {"content": content}}
        assert render_log_line(json.dumps(event)) == ["[2Jx"]


def _run(root, agent, session, stamp):
    base = root / agent if session == "default" else root / agent / session
    run = base / RUNS_DIR / stamp
    run.mkdir(parents=True)
    (run / TASK_FILE).write_text("t")
    return run


class TestFindRuns:
    def test_orders_and_filters(self, tmp_path):
        old = _run(tmp_path, "pi", "crisp-lamp", "20261121T100000Z")
        new = _run(tmp_path, "claude", "default", "20261121T120000Z")
        mid = _run(tmp_path, "claude", "dev", "20261121T110000Z")
        (tmp_path / "pi" / "junk" / RUNS_DIR / "x").mkdir(parents=True)  # no task.md

        assert find_runs(tmp_path) == [old, mid, new]
        assert find_runs(tmp_path, agent="claude") == [mid, new]
        assert find_runs(tmp_path, session="dev") == [mid]
        assert find_runs(tmp_path, session="default") == [new]
        assert find_runs(tmp_path / "missing") == []


class TestFollow:
    def test_prints_existing_output_when_finished(self, tmp_path):
        log = tmp_path / "output.log"
        log.write_text("one\n" + json.dumps(RESULT_EVENT) + "\n")
        out = io.StringIO()
        follow(log, lambda: True, out)
        assert out.getvalue() == "one\n[finished: success, 12 turns, $0.41]\n"

    def test_streams_until_the_run_finishes(self, tmp_path):
        log = tmp_path / "output.log"
        done = tmp_path / RESULT_FILE

        def agent():
            time.sleep(0.05)
            log.write_text("starting\n")
            time.sleep(0.05)
            with open(log, "a") as handle:
                handle.write("half a li")
                handle.flush()
                time.sleep(0.05)
                handle.write("ne\nlast line, no newline")
            done.write_text("{}")

        thread = threading.Thread(target=agent)
        thread.start()
        out = io.StringIO()
        follow(log, done.exists, out, poll_seconds=0.01)
        thread.join()
        assert out.getvalue() == "starting\nhalf a line\nlast line, no newline\n"

    def test_raw_skips_rendering(self, tmp_path):
        log = tmp_path / "output.log"
        log.write_text(json.dumps(RESULT_EVENT) + "\n")
        out = io.StringIO()
        follow(log, lambda: True, out, raw=True)
        assert json.loads(out.getvalue()) == RESULT_EVENT


def test_branch_results_counts_commits_beyond_base(tmp_path, monkeypatch):
    for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(key, "t@t")

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "base")
    base = git("rev-parse", "HEAD")
    git("switch", "-q", "-c", "agent/p/s/main")
    git("commit", "-q", "--allow-empty", "-m", "one")
    git("commit", "-q", "--allow-empty", "-m", "two")
    git("branch", "agent/p/s/empty", base)

    results = branch_results(tmp_path, "agent/p/s", base)

    assert results["agent/p/s/main"].commits == 2
    assert results["agent/p/s/main"].sha == git("rev-parse", "HEAD")
    assert results["agent/p/s/empty"].commits == 0
    assert "main" not in results

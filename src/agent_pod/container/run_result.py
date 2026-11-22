"""Headless task runs (`ap run --task`): the run folder, result.json, and logs.

Each run gets `<session state>/.runs/<UTC timestamp>/` holding `task.md`, the
agent's combined output (`output.log`) and a host-written `result.json` of
facts the host measured itself. The agent's output is untrusted: usage figures
are read from it best-effort and type-checked, and rendered log lines are
stripped of terminal control characters.
"""

import json
import re
import subprocess
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal, TextIO

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from agent_pod.types import Tier

RUNS_DIR = ".runs"
TASK_FILE = "task.md"
OUTPUT_LOG = "output.log"
RESULT_FILE = "result.json"
TASK_CONTAINER = "/run/agent-pod/task.md"
TIMEOUT_EXIT_CODE = 124
_STAMP = "%Y%m%dT%H%M%SZ"
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\x9b]")


def clean(text: str) -> str:
    """Text from the agent made safe for a terminal: no control characters."""
    return _CONTROL_RE.sub("", text)


Status = Literal["ok", "failed", "timeout", "interrupted"]
VerifyStatus = Literal["passed", "failed", "timeout", "skipped", "error"]


class BranchResult(BaseModel):
    sha: str
    commits: int


class DeniedEntry(BaseModel):
    kind: str
    host: str
    count: int


class Usage(BaseModel):
    cost_usd: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    num_turns: int | None = None


class CommandResult(BaseModel):
    command: str
    exit_code: int | None  # None: not run, the verify timeout came first
    duration_s: float
    log_start: int = 0  # byte range of the command's output in verify.log
    log_end: int = 0


class VerifyResult(BaseModel):
    status: VerifyStatus
    branch: str
    sha: str | None
    started: datetime
    ended: datetime
    duration_s: float
    timeout_s: int
    log_file: str
    commands: list[CommandResult]
    message: str | None = None
    egress_denied: list[DeniedEntry] = []


StopReason = Literal[
    "passed",
    "approved",
    "rounds_exhausted",
    "task_failed",
    "verify_unavailable",
    "review_unavailable",
]
Severity = Literal["blocker", "major", "minor", "nit"]
ReviewStatus = Literal["approved", "changes_requested", "error", "timeout"]
BLOCKING: frozenset[Severity] = frozenset({"blocker", "major"})


# Bounded strings from agent output, terminal control characters removed.
ShortText = Annotated[str, Field(max_length=200), AfterValidator(clean)]
PathText = Annotated[str, Field(max_length=500), AfterValidator(clean)]
LongText = Annotated[str, Field(max_length=4000), AfterValidator(clean)]


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    severity: Severity
    title: ShortText
    file: PathText | None = None
    line: int | None = Field(default=None, ge=1)
    detail: LongText = ""


class Findings(BaseModel):
    """The reviewer's `findings.json`: untrusted, parsed strictly."""

    model_config = ConfigDict(extra="forbid")

    verdict: Literal["approve", "request_changes"]
    summary: LongText
    findings: list[Finding] = Field(default_factory=list, max_length=100)


class RiskCitation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule: int = Field(ge=1)
    evidence: LongText = ""


class RiskAnswer(BaseModel):
    """The assessor's `risk.json`: untrusted, parsed strictly."""

    model_config = ConfigDict(extra="forbid")

    tier: Tier
    rationale: LongText
    matched: list[RiskCitation] = Field(default_factory=list, max_length=50)


class RiskMatch(BaseModel):
    rule: int
    tier: Tier
    text: str
    evidence: str


class RiskResult(BaseModel):
    status: Literal["assessed", "error", "timeout"]
    tier: Tier  # "high" whenever the assessment can't be used
    branch: str
    sha: str | None
    rules_source: str
    rationale: str | None = None
    matched: list[RiskMatch] = []
    message: str | None = None
    agent: str | None = None
    profile: str | None = None
    started: datetime
    ended: datetime
    duration_s: float
    timeout_s: int
    exit_code: int | None = None
    egress_denied: list[DeniedEntry] = []


MergeStatus = Literal["merged", "held", "conflict", "verify_failed", "error"]


class MergeResult(BaseModel):
    status: MergeStatus
    branch: str
    source_sha: str | None  # the assessed commit that was merged
    target: str | None  # the mainline branch
    onto: str | None = None  # its tip the change was squashed onto
    commit: str | None = None  # the squashed commit (on the mainline when merged)
    tier: Tier
    auto: str
    attempts: int = 0
    verify: VerifyResult | None = None
    message: str | None = None
    started: datetime
    ended: datetime
    duration_s: float


class ReviewResult(BaseModel):
    status: ReviewStatus
    branch: str
    sha: str | None
    started: datetime
    ended: datetime
    duration_s: float
    timeout_s: int
    agent: str
    profile: str
    exit_code: int | None
    findings: Findings | None = None
    message: str | None = None
    egress_denied: list[DeniedEntry] = []

    @property
    def blocking(self) -> list[Finding]:
        findings = self.findings.findings if self.findings else []
        return [f for f in findings if f.severity in BLOCKING]


class RoundResult(BaseModel):
    round: int
    status: Status
    exit_code: int | None
    started: datetime
    ended: datetime
    duration_s: float
    task_file: str
    egress_denied: list[DeniedEntry]
    usage: Usage | None = None
    verify: VerifyResult | None = None
    review: ReviewResult | None = None


class RunResult(BaseModel):
    status: Status
    exit_code: int | None
    agent: str
    profile: str
    session: str
    started: datetime
    ended: datetime
    duration_s: float
    timeout_s: int
    task_file: str
    log_file: str
    branches: dict[str, BranchResult]
    egress_denied: list[DeniedEntry]
    usage: Usage | None = None
    verify: VerifyResult | None = None
    review: ReviewResult | None = None
    risk: RiskResult | None = None
    merge: MergeResult | None = None
    rounds: list[RoundResult] = []
    stop_reason: StopReason | None = None


def stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(_STAMP)


def merge_denials(rounds: list[list[DeniedEntry]]) -> list[DeniedEntry]:
    """Egress denials over several rounds, counts summed per (kind, host)."""
    counts: dict[tuple[str, str], int] = {}
    for entries in rounds:
        for entry in entries:
            counts[(entry.kind, entry.host)] = counts.get((entry.kind, entry.host), 0) + entry.count
    return [DeniedEntry(kind=k, host=h, count=c) for (k, h), c in counts.items()]


def run_dir_for(state_dir: Path, started: datetime) -> Path:
    return state_dir / RUNS_DIR / stamp(started)


def substitute_task(args: list[str], task: str) -> list[str]:
    """Headless args with `{task}` replaced — each stays exactly one argument."""
    return [arg.replace("{task}", task) for arg in args]


def status_for(exit_code: int | None, timed_out: bool) -> Status:
    if timed_out:
        return "timeout"
    if exit_code is None:
        return "interrupted"
    return "ok" if exit_code == 0 else "failed"


def _number(value: object, kind: type[int] | type[float]) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return kind(value)


def parse_usage(log_text: str) -> Usage | None:
    """Usage from claude's final `stream-json` result event, if the log has one."""
    for line in reversed(log_text.splitlines()):
        event = _json_object(line)
        if event is None or event.get("type") != "result":
            continue
        tokens = event.get("usage")
        tokens = tokens if isinstance(tokens, dict) else {}
        return Usage(
            cost_usd=_number(event.get("total_cost_usd"), float),
            input_tokens=_number(tokens.get("input_tokens"), int),
            output_tokens=_number(tokens.get("output_tokens"), int),
            cache_read_input_tokens=_number(tokens.get("cache_read_input_tokens"), int),
            cache_creation_input_tokens=_number(tokens.get("cache_creation_input_tokens"), int),
            num_turns=_number(event.get("num_turns"), int),
        )
    return None


def _json_object(line: str) -> dict | None:
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        value = json.loads(line)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _tool_summary(block: dict) -> str:
    tool_input = block.get("input")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    detail = next(
        (
            str(tool_input[key])
            for key in ("command", "file_path", "path", "pattern", "url", "description")
            if key in tool_input
        ),
        "",
    )
    detail = " ".join(detail.split())
    detail = detail if len(detail) <= 100 else detail[:97] + "..."
    return f"→ {block.get('name', 'tool')}" + (f": {detail}" if detail else "")


def render_log_line(line: str) -> list[str]:
    """Readable lines for one log line: claude events summarised, other text as is."""
    event = _json_object(line)
    if event is None:
        return [clean(line.rstrip("\n"))]
    kind = event.get("type")
    if kind == "assistant":
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        lines = []
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                lines += [clean(text) for text in block["text"].splitlines()]
            elif block.get("type") == "tool_use":
                lines.append(clean(_tool_summary(block)))
        return lines
    if kind == "result":
        usage = parse_usage(line)
        parts = [str(event.get("subtype", "done"))]
        if usage and usage.num_turns is not None:
            parts.append(f"{usage.num_turns} turns")
        if usage and usage.cost_usd is not None:
            parts.append(f"${usage.cost_usd:.2f}")
        return [clean(f"[finished: {', '.join(parts)}]")]
    return []


def branch_results(cwd: Path, namespace: str, base: str) -> dict[str, BranchResult]:
    """The session's exported branches in the host repo, with commits beyond `base`."""
    out = subprocess.run(
        [
            "git",
            "-C",
            str(cwd),
            "for-each-ref",
            "--format=%(objectname) %(refname:short)",
            f"refs/heads/{namespace}/",
        ],
        capture_output=True,
        text=True,
    )
    results = {}
    for line in out.stdout.splitlines() if out.returncode == 0 else []:
        sha, _, branch = line.partition(" ")
        count = subprocess.run(
            ["git", "-C", str(cwd), "rev-list", "--count", f"{base}..{sha}"],
            capture_output=True,
            text=True,
        )
        commits = int(count.stdout.strip()) if count.returncode == 0 else 0
        results[branch] = BranchResult(sha=sha, commits=commits)
    return results


def find_runs(state_root: Path, agent: str | None = None, session: str | None = None) -> list[Path]:
    """Run dirs, oldest first; filtered by agent and session name when given."""
    if not state_root.is_dir():
        return []
    agents = (
        [state_root / agent] if agent else sorted(p for p in state_root.iterdir() if p.is_dir())
    )
    runs = []
    for agent_dir in agents:
        candidates = [agent_dir / RUNS_DIR] if session in (None, "default") else []
        if session is None:
            candidates += list(agent_dir.glob(f"*/{RUNS_DIR}"))
        elif session != "default":
            candidates.append(agent_dir / session / RUNS_DIR)
        for runs_dir in candidates:
            runs += [p for p in runs_dir.glob("*") if (p / TASK_FILE).exists()]
    return sorted(runs, key=lambda p: p.name)


def follow(
    log_path: Path,
    finished: Callable[[], bool],
    out: TextIO,
    *,
    raw: bool = False,
    poll_seconds: float = 0.5,
) -> None:
    """Print the log so far, then new lines as they arrive, until the run finishes."""
    while not log_path.exists():
        if finished():
            return
        time.sleep(poll_seconds)
    with open(log_path, encoding="utf-8", errors="replace") as handle:
        for line in _lines_until(handle, finished, poll_seconds):
            for shown in [clean(line.rstrip("\n"))] if raw else render_log_line(line):
                out.write(shown + "\n")
            out.flush()


def _lines_until(
    handle: TextIO, finished: Callable[[], bool], poll_seconds: float
) -> Iterator[str]:
    partial = ""
    while True:
        chunk = handle.readline()
        if chunk:
            partial += chunk
            if partial.endswith("\n"):
                yield partial
                partial = ""
            continue
        if finished():
            # Drain what was written between the last read and the finish.
            rest = partial + handle.read()
            yield from rest.splitlines(keepends=True)
            return
        time.sleep(poll_seconds)


def now() -> datetime:
    return datetime.now(UTC)

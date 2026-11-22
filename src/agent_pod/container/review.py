"""Agent review of a session branch: the bundle the reviewer reads and what it returns.

The reviewer gets the branch's committed tree (exported like verify's, mounted
read-only at /sandbox), a bundle with the diff, the task and the verify result
(read-only), and one writable out dir. Its only output that counts is
`findings.json` there, parsed strictly (see agent_output.py); anything missing or
malformed is an `error`, never an approval. Only blocker/major findings ask for
another round.
"""

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from agent_pod.container.agent_output import OutFileError, parse_out_json
from agent_pod.container.run_result import (
    BLOCKING,
    TIMEOUT_EXIT_CODE,
    Findings,
    ReviewResult,
    ReviewStatus,
    VerifyResult,
)
from agent_pod.container.verify import VerifyError, export_tree
from agent_pod.types import NetworkOverrides, ProfileConfig

REVIEW_DIR = ".review"
REVIEW_CONTAINER = "/run/agent-pod/review"
OUT_CONTAINER = "/run/agent-pod/out"
FINDINGS_FILE = "findings.json"
REVIEW_FILE = "review.json"
DIFF_FILE = "diff.patch"
SPEC_FILE = "task.md"
VERIFY_SUMMARY_FILE = "verify.json"


@dataclass(frozen=True)
class ReviewDirs:
    """Host dirs of one review: `bundle` (ro), `src` (ro workspace), `out` (rw)."""

    root: Path

    @property
    def bundle(self) -> Path:
        return self.root / "bundle"

    @property
    def src(self) -> Path:
        return self.root / "src"

    @property
    def out(self) -> Path:
        return self.root / "out"


def review_session(session: str) -> str:
    return f"{session}-review"


def locked_down(profile: ProfileConfig) -> ProfileConfig:
    """The reviewer profile as it runs: model API egress only, no session repo."""
    return profile.model_copy(
        update={"network": NetworkOverrides(mode="allowlist", allow=[]), "ephemeral": False}
    )


def merge_base(cwd: Path, sha: str) -> str | None:
    out = subprocess.run(
        ["git", "-C", str(cwd), "merge-base", "HEAD", sha], capture_output=True, text=True
    )
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def prepare_bundle(
    cwd: Path, dirs: ReviewDirs, base: str, sha: str, task: str | None, verify: VerifyResult | None
) -> None:
    """Write the review bundle and export the tree; an empty out dir for the findings."""
    shutil.rmtree(dirs.root, ignore_errors=True)
    dirs.bundle.mkdir(parents=True)
    dirs.out.mkdir()
    with open(dirs.bundle / DIFF_FILE, "wb") as diff:
        result = subprocess.run(
            ["git", "-C", str(cwd), "diff", "--no-color", "--no-ext-diff", base, sha],
            stdout=diff,
            stderr=subprocess.PIPE,
        )
    if result.returncode != 0:
        raise VerifyError(f"git diff {base} {sha} failed: {result.stderr.decode().strip()}")
    (dirs.bundle / SPEC_FILE).write_text(task or "(no task was given for this change)\n")
    summary = verify.model_dump(mode="json", include={"status", "commands"}) if verify else None
    (dirs.bundle / VERIFY_SUMMARY_FILE).write_text(json.dumps(summary, indent=2) + "\n")
    export_tree(cwd, sha, dirs.src)


_SCHEMA = """{
  "verdict": "approve" | "request_changes",
  "summary": "one paragraph: what the change does and your overall assessment",
  "findings": [
    {"severity": "blocker" | "major" | "minor" | "nit",
     "title": "short statement of the problem",
     "file": "path/relative/to/the/repo.py", "line": 42,
     "detail": "why it's a problem and what to do instead"}
  ]
}"""


def review_task(branch: str, base: str, sha: str) -> str:
    """The reviewer's prompt: where everything is, what to look for, how to answer."""
    return f"""You are reviewing a change another agent made, before it is merged.

- The change: `{REVIEW_CONTAINER}/{DIFF_FILE}`
  (`git diff {base[:12]} {sha[:12]}`, branch `{branch}`).
- What it was meant to do: `{REVIEW_CONTAINER}/{SPEC_FILE}`.
- The project's checks, run by the host on this commit:
  `{REVIEW_CONTAINER}/{VERIFY_SUMMARY_FILE}`.
- The full code at that commit, read-only: the current directory.

Review the change for:
- correctness against the task, and bugs in edge cases;
- missing or weak tests for new behaviour, and tests or checks that were weakened or deleted;
- security problems, and changes outside the task's scope.

Severity: `blocker` — wrong behaviour, data loss or a security hole, must be fixed; `major` —
should be fixed before merging (likely bug, untested new behaviour); `minor` and `nit` are
optional improvements. Only blocker and major findings are sent back to be fixed, so be
specific about what to change. Use `approve` when there are none.

Write your result as JSON to `{OUT_CONTAINER}/{FINDINGS_FILE}`, in exactly this shape and
with no other keys:

```json
{_SCHEMA}
```

That file is the only output that counts; nothing else you write is kept. Don't try to
change the code — it is read-only. End with a one-line summary of your verdict.
"""


def review_status(findings: Findings | None, timed_out: bool) -> ReviewStatus:
    if timed_out:
        return "timeout"
    if findings is None:
        return "error"
    blocking = any(f.severity in BLOCKING for f in findings.findings)
    return "changes_requested" if blocking else "approved"


def read_findings(out_dir: Path) -> tuple[Findings | None, str | None]:
    """(findings, None), or (None, why they can't be used)."""
    try:
        return parse_out_json(out_dir, FINDINGS_FILE, Findings), None
    except OutFileError as error:
        return None, str(error)


def review_exit_code(result: ReviewResult) -> int:
    if result.status == "approved":
        return 0
    return TIMEOUT_EXIT_CODE if result.status == "timeout" else 1

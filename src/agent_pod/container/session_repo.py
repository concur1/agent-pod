"""Ephemeral git sessions: the per-session repo, its export sidecar, and the import.

Trust boundary: the agent container sees the host `.git` read-only and commits
to its own session repo; the host never runs git inside that repo. Session
branches (`agent/<profile>/<session>/*`) come back only as bundles written by
an agent-less, network-less sidecar, and are validated and fsck'd on import.
"""

import hashlib
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel

from agent_pod.container.cleanup import container_running

logger = logging.getLogger(__name__)

HOST_GITDIR_CONTAINER = "/host.git"
SESSION_REPO_CONTAINER = "/repo.git"
EXPORT_DIR_CONTAINER = "/out"
EXPORT_ENTRYPOINT = "/usr/local/bin/agent-pod-export"
SIDECAR_SUFFIX = "-export"
# Dot-prefixed so `ap sessions` never lists it as a session of the default state dir.
SESSION_GIT_DIR = ".session-git"

MAX_EXPORT_REFS = 20
MAX_BUNDLE_BYTES = 2 * 1024**3
SIDECAR_STOP_TIMEOUT = 30
WATCH_INTERVAL_SECONDS = 1.0

_BUNDLE_RE = re.compile(r"^bundle-(\d{6,})\.bundle$")
_REFS_RE = re.compile(r"^refs-(\d{6,})\.txt$")
_OID_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_REF_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# Repo-local config that makes host git run a program: planted by an agent that
# once had write access to `.git`, it executes on the host's next git command.
_RISKY_CONFIG_RE = re.compile(
    r"^(core\.(fsmonitor|hookspath|pager|sshcommand|editor|askpass|gitproxy)"
    r"|sequence\.editor|gpg(\.\w+)?\.program|credential\..*helper"
    r"|filter\..+\.(clean|smudge|process)|diff\..+\.(textconv|command)|merge\..+\.driver"
    r"|include\.path|includeif\..+\.path|alias\..+)$"
)

RefMap = dict[str, str]


class SessionRecord(BaseModel):
    """Host-written metadata for a session repo; never mounted into a container."""

    repo: Path
    namespace: str
    base: str
    image_tag: str
    instance: str


@dataclass(frozen=True)
class EphemeralRepo:
    """How an ephemeral git run exposes the repo to the container.

    The host `.git` is mounted read-only; the container commits to its own
    session repo and checks the branch out in a subfolder of /sandbox, so only
    committed work in the session's branch namespace ever reaches the host.
    """

    host_gitdir: Path
    session_dir: Path
    namespace: str  # agent/<profile>/<session>
    base: str  # host HEAD commit a new branch forks from (AP_BASE)
    worktree: str  # container path the branch is checked out at (AP_WORKTREE)

    @property
    def branch(self) -> str:
        return f"{self.namespace}/main"

    @property
    def session_repo(self) -> Path:
        return self.session_dir / "repo.git"

    @property
    def export_dir(self) -> Path:
        return self.session_dir / "export"

    @property
    def record_path(self) -> Path:
        return self.session_dir / "session.json"

    @property
    def exported_refs_path(self) -> Path:
        return self.session_dir / "exported-refs"

    @property
    def log_path(self) -> Path:
        return self.session_dir / "export.log"


def session_dir_for(state_dir: Path, repo: Path) -> Path:
    """Per-host-repo session dir, so one session name used in two repos never collides."""
    digest = hashlib.sha256(str(repo.resolve()).encode()).hexdigest()[:16]
    return state_dir / SESSION_GIT_DIR / digest


def sidecar_name(instance: str) -> str:
    return instance + SIDECAR_SUFFIX


def entrypoint_env(repo: EphemeralRepo) -> dict[str, str]:
    """The AP_* env vars the image entrypoint reads to set up the worktree."""
    return {
        "AP_BRANCH": repo.branch,
        "AP_NAMESPACE": repo.namespace,
        "AP_BASE": repo.base,
        "AP_WORKTREE": repo.worktree,
    }


# --- pure validation -------------------------------------------------------------


def valid_export_ref(ref: str, namespace: str) -> bool:
    """A conservative allowlist: a plain branch inside the session namespace."""
    prefix = f"refs/heads/{namespace}/"
    if not ref.startswith(prefix):
        return False
    components = ref[len(prefix) :].split("/")
    return all(
        _REF_COMPONENT_RE.match(c) and ".." not in c and not c.endswith((".", ".lock"))
        for c in components
    )


def parse_ref_lines(text: str) -> RefMap:
    """`<oid> <ref>` lines (bundle heads, for-each-ref output) to {ref: oid}."""
    refs: RefMap = {}
    for line in text.splitlines():
        oid, _, ref = line.strip().partition(" ")
        if ref:
            refs[ref] = oid
    return refs


def bundle_problem(heads: RefMap, namespace: str) -> str | None:
    """Why a bundle's heads must be rejected, or None when they are acceptable."""
    if not heads:
        return "bundle has no refs"
    if len(heads) > MAX_EXPORT_REFS:
        return f"bundle has {len(heads)} refs (limit {MAX_EXPORT_REFS})"
    for ref, oid in heads.items():
        if not _OID_RE.match(oid):
            return f"invalid object id for {ref!r}"
        if not valid_export_ref(ref, namespace):
            return f"ref {ref!r} is outside refs/heads/{namespace}/"
    return None


def stale_refs(host: RefMap, wanted: RefMap, keep: set[str]) -> list[str]:
    """Host namespace refs the export no longer carries (mirror deletions)."""
    return sorted(ref for ref in host if ref not in wanted and ref not in keep)


def without_base(refs: RefMap, base: str) -> RefMap:
    """Refs that carry work: a branch still at the base commit is never exported."""
    return {ref: oid for ref, oid in refs.items() if oid != base}


# --- host git (trusted repo only) ------------------------------------------------


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)


def host_namespace_refs(cwd: Path, namespace: str) -> RefMap:
    out = _git(cwd, "for-each-ref", "--format=%(objectname) %(refname)", f"refs/heads/{namespace}/")
    return parse_ref_lines(out.stdout) if out.returncode == 0 else {}


def checked_out_branches(cwd: Path) -> set[str]:
    """Branches checked out in any host worktree: git refuses to fetch into them."""
    out = _git(cwd, "worktree", "list", "--porcelain")
    if out.returncode != 0:
        return set()
    prefix = "branch "
    return {line[len(prefix) :] for line in out.stdout.splitlines() if line.startswith(prefix)}


def legacy_branch_exists(cwd: Path, namespace: str) -> bool:
    """A pre-namespace `agent/<profile>/<session>` branch blocks `<namespace>/*` refs."""
    return _git(cwd, "rev-parse", "--verify", "--quiet", f"refs/heads/{namespace}").returncode == 0


# --- export files ----------------------------------------------------------------


@dataclass(frozen=True)
class Export:
    seq: int
    bundle: Path
    refs: Path


def _regular_files(directory: Path) -> Iterator[os.DirEntry[str]]:
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        if entry.is_file(follow_symlinks=False):
            yield entry


def latest_export(export_dir: Path) -> Export | None:
    """The newest complete export (bundle + refs snapshot) the sidecar wrote."""
    bundles: dict[int, Path] = {}
    refs: dict[int, Path] = {}
    for entry in _regular_files(export_dir):
        if match := _BUNDLE_RE.match(entry.name):
            bundles[int(match.group(1))] = Path(entry.path)
        elif match := _REFS_RE.match(entry.name):
            refs[int(match.group(1))] = Path(entry.path)
    complete = sorted(set(bundles) & set(refs))
    if not complete:
        return None
    seq = complete[-1]
    return Export(seq=seq, bundle=bundles[seq], refs=refs[seq])


def clear_exports(export_dir: Path, up_to: int | None = None) -> None:
    """Delete export files (all, or those at or below sequence `up_to`)."""
    for entry in list(os.scandir(export_dir)) if export_dir.is_dir() else []:
        match = _BUNDLE_RE.match(entry.name) or _REFS_RE.match(entry.name)
        seq = int(match.group(1)) if match else None
        if up_to is not None and (seq is None or seq > up_to):
            continue
        if entry.is_dir(follow_symlinks=False):
            continue
        Path(entry.path).unlink(missing_ok=True)


def _read_small(path: Path, limit: int = 64 * 1024) -> str | None:
    """Read a container-written text file without following symlinks."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return None
        return handle.read(limit).decode("utf-8", errors="replace")


# --- import ------------------------------------------------------------------------


@dataclass(frozen=True)
class ImportResult:
    imported: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # checked out on the host
    problem: str | None = None  # rejection or fetch failure


def _copy_bundle(source: Path, dest: Path) -> str | None:
    """Copy a container-written bundle to a host-private path; why not, if refused.

    Git then reads the copy, so the sidecar can't swap the file for a symlink
    between this check and git opening it.
    """
    try:
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        return f"unreadable bundle: {error}"
    with os.fdopen(fd, "rb") as src:
        info = os.fstat(src.fileno())
        if not stat.S_ISREG(info.st_mode):
            return "bundle is not a regular file"
        if info.st_size > MAX_BUNDLE_BYTES:
            return f"bundle is {info.st_size} bytes (limit {MAX_BUNDLE_BYTES})"
        with open(dest, "wb") as out:
            shutil.copyfileobj(src, out)
    return None


def import_bundle(cwd: Path, bundle: Path, namespace: str, scratch: Path) -> ImportResult:
    """Validate a sidecar bundle and mirror its refs into the host namespace.

    `scratch` is a host-private file path the bundle is copied to first.
    """
    problem = _copy_bundle(bundle, scratch)
    if problem is not None:
        return ImportResult(problem=problem)
    try:
        return _import_copied(cwd, scratch, namespace)
    finally:
        scratch.unlink(missing_ok=True)


def _import_copied(cwd: Path, bundle: Path, namespace: str) -> ImportResult:
    listed = _git(cwd, "bundle", "list-heads", str(bundle))
    if listed.returncode != 0:
        return ImportResult(problem=f"unreadable bundle: {listed.stderr.strip()}")
    heads = parse_ref_lines(listed.stdout)
    problem = bundle_problem(heads, namespace)
    if problem is not None:
        return ImportResult(problem=f"rejected: {problem}")

    busy = checked_out_branches(cwd)
    wanted = {ref: oid for ref, oid in heads.items() if ref not in busy}
    skipped = sorted(set(heads) - set(wanted))
    if wanted:
        fetched = _git(
            cwd,
            "-c",
            "transfer.fsckObjects=true",
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-write-fetch-head",
            str(bundle),
            *(f"+{ref}:{ref}" for ref in wanted),
        )
        if fetched.returncode != 0:
            return ImportResult(skipped=skipped, problem=f"fetch failed: {fetched.stderr.strip()}")

    deleted = stale_refs(host_namespace_refs(cwd, namespace), heads, busy)
    for ref in deleted:
        _git(cwd, "update-ref", "-d", ref)
    return ImportResult(sorted(wanted), deleted, skipped)


def import_latest(cwd: Path, repo: EphemeralRepo) -> ImportResult | None:
    """Import the newest export, then drop it and everything older."""
    export = latest_export(repo.export_dir)
    if export is None:
        return None
    result = import_bundle(cwd, export.bundle, repo.namespace, repo.session_dir / "import.bundle")
    if result.problem is None or result.problem.startswith("rejected"):
        snapshot = _read_small(export.refs) or ""
        repo.exported_refs_path.write_text(snapshot)
        clear_exports(repo.export_dir, up_to=export.seq)
    return result


def _export_logger(log_path: Path) -> logging.Logger:
    """A file-only logger: the agent's TUI owns the terminal while the watcher runs."""
    file_logger = logging.getLogger(f"agent_pod_export.{log_path}")
    file_logger.propagate = False
    file_logger.setLevel(logging.INFO)
    if not file_logger.handlers:
        handler = logging.FileHandler(log_path)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        file_logger.addHandler(handler)
    return file_logger


def _log_result(file_logger: logging.Logger, result: ImportResult) -> None:
    if result.problem:
        file_logger.warning(result.problem)
    if result.imported:
        file_logger.info("imported %s", ", ".join(result.imported))
    if result.deleted:
        file_logger.info("deleted %s", ", ".join(result.deleted))
    if result.skipped:
        file_logger.info("skipped (checked out on host): %s", ", ".join(result.skipped))


class ExportWatcher:
    """Background thread importing sidecar exports while the agent runs."""

    def __init__(self, cwd: Path, repo: EphemeralRepo) -> None:
        self._cwd = cwd
        self._repo = repo
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._log = _export_logger(repo.log_path)
        self._failed_seq: int | None = None
        self.problems: list[str] = []

    def start(self) -> "ExportWatcher":
        self._thread.start()
        return self

    def _tick(self, retry_failed: bool = False) -> None:
        export = latest_export(self._repo.export_dir)
        if export is None or (export.seq == self._failed_seq and not retry_failed):
            return
        result = import_latest(self._cwd, self._repo)
        if result is None:
            return
        _log_result(self._log, result)
        if result.problem:
            self.problems.append(result.problem)
            self._failed_seq = export.seq

    def _loop(self) -> None:
        while not self._stop.wait(WATCH_INTERVAL_SECONDS):
            try:
                self._tick()
            except Exception:
                self._log.exception("import failed")

    def stop(self) -> None:
        """Stop the thread, then import whatever the sidecar's final pass wrote."""
        self._stop.set()
        self._thread.join()
        try:
            self._tick(retry_failed=True)
        except Exception:
            self._log.exception("final import failed")


# --- sidecar -------------------------------------------------------------------------


def sidecar_command(
    *, image_tag: str, instance: str, repo: EphemeralRepo, once: bool = False
) -> list[str]:
    """podman args for the export sidecar: no agent, no network, only /out writable."""
    # --init reaps the orphans of git's detached auto-maintenance.
    cmd = ["podman", "run", "--rm", "--init", "--pull=never", "--network=none"]
    if not once:
        cmd += ["-d", "--stop-timeout", str(SIDECAR_STOP_TIMEOUT)]
    cmd += [
        "--name",
        sidecar_name(instance),
        "--entrypoint",
        EXPORT_ENTRYPOINT,
        "-v",
        f"{repo.host_gitdir}:{HOST_GITDIR_CONTAINER}:ro,z",
        "-v",
        f"{repo.session_repo}:{SESSION_REPO_CONTAINER}:ro,z",
        "-v",
        f"{repo.export_dir}:{EXPORT_DIR_CONTAINER}:rw,z",
        "-e",
        f"AP_NAMESPACE={repo.namespace}",
        "-e",
        f"AP_BASE={repo.base}",
        image_tag,
    ]
    return [*cmd, "--once"] if once else cmd


def start_sidecar(image_tag: str, instance: str, repo: EphemeralRepo) -> bool:
    try:
        result = subprocess.run(
            sidecar_command(image_tag=image_tag, instance=instance, repo=repo),
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return False
    if result.returncode != 0:
        logger.warning("could not start the export sidecar: %s", result.stderr.strip())
    return result.returncode == 0


def stop_sidecar(instance: str) -> None:
    """SIGTERM the sidecar so its final pass exports the last commits."""
    subprocess.run(
        ["podman", "stop", "-t", str(SIDECAR_STOP_TIMEOUT), "--ignore", sidecar_name(instance)],
        capture_output=True,
        text=True,
        timeout=SIDECAR_STOP_TIMEOUT + 15,
    )


# --- session lifecycle -------------------------------------------------------------


def prepare_session(repo: EphemeralRepo, record: SessionRecord) -> None:
    """Create the session dirs and record, dropping exports a past run left behind."""
    repo.session_repo.mkdir(parents=True, exist_ok=True)
    repo.export_dir.mkdir(parents=True, exist_ok=True)
    clear_exports(repo.export_dir)
    repo.record_path.write_text(record.model_dump_json(indent=2) + "\n")


def prune_namespace(cwd: Path, namespace: str) -> None:
    """Drop exported branches that add nothing to the mainline."""
    from agent_pod.container.runner import prune_matching_branch

    for ref in host_namespace_refs(cwd, namespace):
        prune_matching_branch(cwd, ref.removeprefix("refs/heads/"))


def finish_session(
    cwd: Path, instance: str, repo: EphemeralRepo, watcher: ExportWatcher | None
) -> None:
    """Teardown: final sidecar pass, final import, prune; immune to terminal hangup."""
    previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGHUP, signal.SIGTERM)}
    try:
        if watcher is not None:
            try:
                stop_sidecar(instance)
            except (subprocess.TimeoutExpired, FileNotFoundError) as error:
                logger.warning("export sidecar did not stop cleanly: %s", error)
            watcher.stop()
        prune_namespace(cwd, repo.namespace)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    for problem in watcher.problems if watcher is not None else []:
        logger.warning("session export: %s (see %s)", problem, repo.log_path)


# --- recovery ----------------------------------------------------------------------


def _read_ref_file(path: Path) -> str | None:
    text = _read_small(path, limit=256)
    oid = text.strip() if text else ""
    return oid if _OID_RE.match(oid) else None


def session_repo_refs(session_repo: Path, namespace: str) -> RefMap:
    """Read the session repo's namespace refs as plain data, without running git."""
    refs: RefMap = {}
    packed = _read_small(session_repo / "packed-refs", limit=4 * 1024 * 1024) or ""
    for line in packed.splitlines():
        if line.startswith(("#", "^")):
            continue
        oid, _, ref = line.partition(" ")
        if ref.startswith(f"refs/heads/{namespace}/") and _OID_RE.match(oid):
            refs[ref] = oid
    root = session_repo / "refs" / "heads" / namespace
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            path = Path(dirpath) / name
            oid = _read_ref_file(path)
            if oid is not None:
                refs["refs/" + str(path.relative_to(session_repo / "refs"))] = oid
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
    return refs


def needs_export(repo: EphemeralRepo) -> bool:
    """Whether the session repo holds work the last import didn't carry."""
    exported = parse_ref_lines(_read_small(repo.exported_refs_path) or "")
    current = session_repo_refs(repo.session_repo, repo.namespace)
    return without_base(current, repo.base) != without_base(exported, repo.base)


def _session_records(state_root: Path) -> Iterator[tuple[Path, SessionRecord]]:
    for pattern in (f"*/{SESSION_GIT_DIR}/*/session.json", f"*/*/{SESSION_GIT_DIR}/*/session.json"):
        for path in state_root.glob(pattern):
            try:
                yield path.parent, SessionRecord.model_validate_json(path.read_text())
            except (OSError, ValueError):
                continue


def recover_orphan_sessions(cwd: Path, state_root: Path) -> None:
    """Import work from sessions of this repo whose agent is gone but whose export isn't.

    Covers an `ap` that was killed outright, or a host crash: the orphan sidecar
    is stopped (its final pass exports), and a session repo with refs newer than
    the last import gets one fresh export pass.
    """
    here = cwd.resolve()
    for session_dir, record in _session_records(state_root):
        if record.repo != here or container_running(record.instance):
            continue
        repo = EphemeralRepo(
            host_gitdir=here / ".git",
            session_dir=session_dir,
            namespace=record.namespace,
            base=record.base,
            worktree="",
        )
        _recover(cwd, record, repo)


def _recover(cwd: Path, record: SessionRecord, repo: EphemeralRepo) -> None:
    if container_running(sidecar_name(record.instance)):
        try:
            stop_sidecar(record.instance)
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return
    if latest_export(repo.export_dir) is None and needs_export(repo):
        once = sidecar_command(
            image_tag=record.image_tag, instance=record.instance, repo=repo, once=True
        )
        try:
            subprocess.run(once, capture_output=True, text=True)
        except FileNotFoundError:
            return
    result = import_latest(cwd, repo)
    if result is None:
        return
    if result.problem:
        logger.warning("recovering %s: %s", record.namespace, result.problem)
    elif result.imported:
        print(f"Recovered {len(result.imported)} branch(es) from {record.namespace}.")
    prune_namespace(cwd, repo.namespace)


# --- host .git audit ----------------------------------------------------------------


def host_git_findings(cwd: Path) -> list[str]:
    """Hooks and program-running config in the host repo worth a human look."""
    findings: list[str] = []
    hooks = cwd / ".git" / "hooks"
    for entry in sorted(_regular_files(hooks), key=lambda e: e.name):
        if not entry.name.endswith(".sample"):
            findings.append(f"hook .git/hooks/{entry.name}")
    out = _git(cwd, "config", "--local", "--list")
    for line in out.stdout.splitlines() if out.returncode == 0 else []:
        key, _, value = line.partition("=")
        if _RISKY_CONFIG_RE.match(key.lower()):
            findings.append(f"config {key} = {value}")
    return findings


def _fingerprint(cwd: Path, findings: list[str]) -> str:
    digest = hashlib.sha256("\n".join(findings).encode())
    for entry in sorted(_regular_files(cwd / ".git" / "hooks"), key=lambda e: e.name):
        if not entry.name.endswith(".sample"):
            digest.update(Path(entry.path).read_bytes())
    return digest.hexdigest()


def audit_host_git(cwd: Path, state_root: Path) -> None:
    """Warn (once per distinct state) about hooks/config that run code on the host.

    Before sessions mounted `.git` read-only, an agent could have planted them.
    """
    findings = host_git_findings(cwd)
    if not findings:
        return
    seen = state_root / "git-audit" / hashlib.sha256(str(cwd.resolve()).encode()).hexdigest()[:16]
    fingerprint = _fingerprint(cwd, findings)
    if seen.exists() and seen.read_text() == fingerprint:
        return
    logger.warning(
        "this repo's .git has hooks/config that run programs on the host; earlier agent-pod "
        "versions gave agents write access to .git, so check these are yours:\n  %s",
        "\n  ".join(findings),
    )
    seen.parent.mkdir(parents=True, exist_ok=True)
    seen.write_text(fingerprint)

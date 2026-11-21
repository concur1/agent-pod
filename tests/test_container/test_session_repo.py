"""Tests for the ephemeral session repo: validation, bundle import, recovery, audit."""

import os
import subprocess
from pathlib import Path

import pytest

from agent_pod.container import session_repo as sr
from agent_pod.container.session_repo import (
    EphemeralRepo,
    ExportWatcher,
    SessionRecord,
    audit_host_git,
    bundle_problem,
    host_git_findings,
    import_bundle,
    import_latest,
    latest_export,
    needs_export,
    parse_ref_lines,
    recover_orphan_sessions,
    session_dir_for,
    session_repo_refs,
    sidecar_command,
    stale_refs,
    valid_export_ref,
    without_base,
)

NS = "agent/fixes/dev"
OID = "a" * 40


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def host(tmp_path, monkeypatch) -> Path:
    for key, value in {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }.items():
        monkeypatch.setenv(key, value)
    repo = tmp_path / "host"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "f").write_text("one\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    return repo


def _sgit(repo: EphemeralRepo, *args: str) -> str:
    """git in the session repo, as the agent or sidecar would run it in the container."""
    return subprocess.run(
        ["git", f"--git-dir={repo.session_repo}", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _session(tmp_path: Path, host: Path) -> EphemeralRepo:
    repo = EphemeralRepo(
        host_gitdir=host / ".git",
        session_dir=session_dir_for(tmp_path / "state" / "pi" / "dev", host),
        namespace=NS,
        base=_git(host, "rev-parse", "HEAD"),
        worktree="/sandbox/x",
    )
    repo.export_dir.mkdir(parents=True)
    # What the entrypoint does in the container: a bare repo borrowing host objects.
    _git(tmp_path, "init", "-q", "--bare", str(repo.session_repo))
    (repo.session_repo / "objects" / "info" / "alternates").write_text(
        str(host / ".git" / "objects") + "\n"
    )
    return repo


def _commit(repo: EphemeralRepo, tmp_path: Path, branch: str, text: str) -> str:
    """Commit on `<namespace>/<branch>` in the session repo, as the agent would."""
    wt = tmp_path / f"wt-{branch}"
    ref = f"{NS}/{branch}"
    if not wt.exists():
        _sgit(repo, "worktree", "add", "-q", "-b", ref, str(wt), repo.base)
    (wt / "f").write_text(text)
    _git(wt, "commit", "-qam", text.strip())
    return _git(wt, "rev-parse", "HEAD")


def _export(repo: EphemeralRepo, seq: int, refs: list[str] | None = None) -> None:
    """What the sidecar does: bundle the namespace minus the base, plus a refs snapshot."""
    snapshot = _sgit(repo, "for-each-ref", "--format=%(objectname) %(refname)", f"refs/heads/{NS}/")
    names = refs if refs is not None else [line.split(" ")[1] for line in snapshot.splitlines()]
    n = f"{seq:06d}"
    bundle = str(repo.export_dir / f"bundle-{n}.bundle")
    _sgit(repo, "bundle", "create", "-q", bundle, *names, f"^{repo.base}")
    (repo.export_dir / f"refs-{n}.txt").write_text(snapshot + "\n")


def _host_refs(host: Path) -> set[str]:
    return set(_git(host, "for-each-ref", "--format=%(refname)", "refs/heads/").splitlines())


class TestValidation:
    @pytest.mark.parametrize(
        "ref",
        [f"refs/heads/{NS}/main", f"refs/heads/{NS}/stack/part-1", f"refs/heads/{NS}/v1.2_x"],
    )
    def test_accepts_branches_in_namespace(self, ref):
        assert valid_export_ref(ref, NS)

    @pytest.mark.parametrize(
        "ref",
        [
            "refs/heads/main",
            f"refs/heads/{NS}",
            "refs/heads/agent/fixes/other/main",
            f"refs/tags/{NS}/main",
            f"refs/heads/{NS}/../../main",
            f"refs/heads/{NS}/.hidden",
            f"refs/heads/{NS}/x.lock",
            f"refs/heads/{NS}/a//b",
            f"refs/heads/{NS}/trailing/",
            f"refs/heads/{NS}/sp ace",
            "HEAD",
        ],
    )
    def test_rejects_everything_else(self, ref):
        assert not valid_export_ref(ref, NS)

    def test_bundle_problem(self):
        assert bundle_problem({f"refs/heads/{NS}/main": OID}, NS) is None
        assert "no refs" in (bundle_problem({}, NS) or "")
        assert "outside" in (bundle_problem({"refs/heads/main": OID}, NS) or "")
        assert "object id" in (bundle_problem({f"refs/heads/{NS}/main": "zz"}, NS) or "")
        many = {f"refs/heads/{NS}/b{i}": OID for i in range(sr.MAX_EXPORT_REFS + 1)}
        assert "limit" in (bundle_problem(many, NS) or "")

    def test_ref_map_helpers(self):
        refs = parse_ref_lines(f"{OID} refs/heads/{NS}/a\n{'b' * 40} refs/heads/{NS}/b\n")
        assert refs == {f"refs/heads/{NS}/a": OID, f"refs/heads/{NS}/b": "b" * 40}
        assert without_base(refs, OID) == {f"refs/heads/{NS}/b": "b" * 40}
        host = {"x": OID, "y": OID, "z": OID}
        assert stale_refs(host, wanted={"x": OID}, keep={"z"}) == ["y"]


class TestLatestExport:
    def test_newest_complete_pair_wins(self, tmp_path):
        for name in ("bundle-000001.bundle", "refs-000001.txt", "bundle-000002.bundle"):
            (tmp_path / name).write_text("")
        export = latest_export(tmp_path)
        assert export is not None and export.seq == 1  # seq 2 has no refs snapshot yet

    def test_ignores_symlinks_and_temp_files(self, tmp_path):
        target = tmp_path / "elsewhere"
        target.write_text("")
        os.symlink(target, tmp_path / "bundle-000003.bundle")
        (tmp_path / "refs-000003.txt").write_text("")
        (tmp_path / ".bundle-000004").write_text("")
        assert latest_export(tmp_path) is None


class TestImport:
    def test_imports_and_mirrors_namespace(self, tmp_path, host):
        repo = _session(tmp_path, host)
        main_tip = _commit(repo, tmp_path, "main", "work\n")
        _commit(repo, tmp_path, "part-2", "stacked\n")
        _export(repo, 1)

        result = import_latest(host, repo)

        assert result is not None and result.problem is None
        assert _git(host, "rev-parse", f"{NS}/main") == main_tip
        assert f"refs/heads/{NS}/part-2" in _host_refs(host)
        assert latest_export(repo.export_dir) is None
        assert parse_ref_lines(repo.exported_refs_path.read_text()).keys() == {
            f"refs/heads/{NS}/main",
            f"refs/heads/{NS}/part-2",
        }

        # The agent drops the stacked branch: the next export mirrors the deletion.
        _sgit(repo, "worktree", "remove", str(tmp_path / "wt-part-2"))
        _sgit(repo, "branch", "-D", f"{NS}/part-2")
        _export(repo, 2)
        result = import_latest(host, repo)

        assert result is not None and result.deleted == [f"refs/heads/{NS}/part-2"]
        assert f"refs/heads/{NS}/part-2" not in _host_refs(host)

    def test_rejects_refs_outside_namespace(self, tmp_path, host):
        repo = _session(tmp_path, host)
        _commit(repo, tmp_path, "main", "work\n")
        _sgit(repo, "branch", "evil", f"{NS}/main")
        _export(repo, 1, refs=[f"refs/heads/{NS}/main", "refs/heads/evil"])

        result = import_latest(host, repo)

        assert result is not None and result.problem and "rejected" in result.problem
        assert _host_refs(host) == {"refs/heads/main"}
        assert latest_export(repo.export_dir) is None  # a rejected bundle isn't retried

    def test_never_touches_main(self, tmp_path, host):
        """A bundle carrying refs/heads/main is rejected before any fetch."""
        repo = _session(tmp_path, host)
        _commit(repo, tmp_path, "main", "work\n")
        _sgit(repo, "branch", "main", f"{NS}/main")
        before = _git(host, "rev-parse", "main")
        _export(repo, 1, refs=["refs/heads/main"])

        result = import_latest(host, repo)

        assert result is not None and result.problem
        assert _git(host, "rev-parse", "main") == before

    def test_skips_branch_checked_out_on_host(self, tmp_path, host):
        repo = _session(tmp_path, host)
        _commit(repo, tmp_path, "main", "work\n")
        _export(repo, 1)
        import_latest(host, repo)
        _git(host, "switch", "-q", f"{NS}/main")
        checked_out_tip = _git(host, "rev-parse", "HEAD")
        _commit(repo, tmp_path, "main", "more\n")
        part = _commit(repo, tmp_path, "part-2", "stacked\n")
        _export(repo, 2)

        result = import_latest(host, repo)

        assert result is not None and result.problem is None
        assert result.skipped == [f"refs/heads/{NS}/main"]
        assert _git(host, "rev-parse", "HEAD") == checked_out_tip
        assert _git(host, "rev-parse", f"{NS}/part-2") == part

    def test_rejects_oversized_bundle(self, tmp_path, host, monkeypatch):
        repo = _session(tmp_path, host)
        _commit(repo, tmp_path, "main", "work\n")
        _export(repo, 1)
        monkeypatch.setattr(sr, "MAX_BUNDLE_BYTES", 1)

        export = latest_export(repo.export_dir)
        assert export is not None
        result = import_bundle(host, export.bundle, NS, tmp_path / "copy.bundle")

        assert result.problem and "limit" in result.problem
        assert f"refs/heads/{NS}/main" not in _host_refs(host)

    def test_fsck_rejects_malformed_objects(self, tmp_path, host):
        repo = _session(tmp_path, host)
        tree = _git(host, "rev-parse", "HEAD^{tree}")
        malformed = (
            f"tree {tree}\nparent {repo.base}\nauthor bad <no-bracket 1 +0000\n"
            "committer t <t@t> 1 +0000\n\nmalformed\n"
        )
        args = ["hash-object", "-t", "commit", "-w", "--literally", "--stdin"]
        oid = subprocess.run(
            ["git", f"--git-dir={repo.session_repo}", *args],
            input=malformed,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        _sgit(repo, "update-ref", f"refs/heads/{NS}/main", oid)
        _export(repo, 1)

        result = import_latest(host, repo)

        assert result is not None and result.problem and "fetch failed" in result.problem
        assert f"refs/heads/{NS}/main" not in _host_refs(host)

    def test_refuses_symlinked_bundle(self, tmp_path, host):
        secret = tmp_path / "secret"
        secret.write_text("private\n")
        link = tmp_path / "bundle-000001.bundle"
        os.symlink(secret, link)

        result = import_bundle(host, link, NS, tmp_path / "copy.bundle")

        assert result.problem and "unreadable" in result.problem
        assert not (tmp_path / "copy.bundle").exists()


class TestWatcher:
    def test_imports_while_running_and_on_stop(self, tmp_path, host, monkeypatch):
        monkeypatch.setattr(sr, "WATCH_INTERVAL_SECONDS", 0.01)
        repo = _session(tmp_path, host)
        watcher = ExportWatcher(host, repo).start()
        tip = _commit(repo, tmp_path, "main", "work\n")
        _export(repo, 1)

        watcher.stop()

        assert _git(host, "rev-parse", f"{NS}/main") == tip
        assert "imported" in repo.log_path.read_text()
        assert watcher.problems == []


class TestSidecarCommand:
    def test_agentless_offline_and_read_only(self, tmp_path, host):
        repo = _session(tmp_path, host)
        cmd = sidecar_command(image_tag="img", instance="pi-sandbox-instance-dev", repo=repo)

        assert "--network=none" in cmd
        assert cmd[cmd.index("--entrypoint") + 1] == sr.EXPORT_ENTRYPOINT
        assert cmd[cmd.index("--name") + 1] == "pi-sandbox-instance-dev-export"
        volumes = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-v"]
        assert volumes == [
            f"{host / '.git'}:/host.git:ro,z",
            f"{repo.session_repo}:/repo.git:ro,z",
            f"{repo.export_dir}:/out:rw,z",
        ]
        assert "-d" in cmd

    def test_once_runs_in_foreground(self, tmp_path, host):
        repo = _session(tmp_path, host)
        cmd = sidecar_command(image_tag="img", instance="i", repo=repo, once=True)
        assert "-d" not in cmd and cmd[-2:] == ["img", "--once"]


class TestRecovery:
    def _record(self, repo: EphemeralRepo, host: Path) -> None:
        record = SessionRecord(
            repo=host.resolve(),
            namespace=NS,
            base=repo.base,
            image_tag="img",
            instance="pi-sandbox-instance-dev",
        )
        repo.record_path.write_text(record.model_dump_json())

    def test_session_repo_refs_reads_loose_and_packed(self, tmp_path, host):
        repo = _session(tmp_path, host)
        tip = _commit(repo, tmp_path, "main", "work\n")
        _commit(repo, tmp_path, "part-2", "stacked\n")
        _sgit(repo, "pack-refs", "--all")
        newer = _commit(repo, tmp_path, "main", "more\n")  # loose ref overrides packed

        refs = session_repo_refs(repo.session_repo, NS)

        assert refs[f"refs/heads/{NS}/main"] == newer != tip
        assert f"refs/heads/{NS}/part-2" in refs

    def test_session_repo_refs_ignores_symlinks(self, tmp_path, host):
        repo = _session(tmp_path, host)
        heads = repo.session_repo / "refs" / "heads" / NS
        heads.mkdir(parents=True)
        secret = tmp_path / "secret"
        secret.write_text(OID + "\n")
        os.symlink(secret, heads / "main")
        assert session_repo_refs(repo.session_repo, NS) == {}

    def test_needs_export_ignores_branches_at_base(self, tmp_path, host):
        repo = _session(tmp_path, host)
        _sgit(repo, "branch", f"{NS}/main", repo.base)
        assert not needs_export(repo)
        _commit(repo, tmp_path, "part-2", "work\n")
        assert needs_export(repo)

    def test_imports_pending_export_of_dead_session(self, tmp_path, host, monkeypatch):
        repo = _session(tmp_path, host)
        self._record(repo, host)
        tip = _commit(repo, tmp_path, "main", "work\n")
        _export(repo, 1)
        monkeypatch.setattr(sr, "container_running", lambda name: False)

        recover_orphan_sessions(host, tmp_path / "state")

        assert _git(host, "rev-parse", f"{NS}/main") == tip

    def test_runs_one_export_pass_when_nothing_pending(self, tmp_path, host, monkeypatch):
        repo = _session(tmp_path, host)
        self._record(repo, host)
        _commit(repo, tmp_path, "main", "work\n")
        monkeypatch.setattr(sr, "container_running", lambda name: False)
        runs = []
        real_run = subprocess.run

        def fake_run(cmd, **kwargs):
            runs.append(cmd)
            if cmd[:2] == ["podman", "run"]:
                _export(repo, 1)  # stands in for the sidecar's --once pass
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, **kwargs)

        monkeypatch.setattr(sr.subprocess, "run", fake_run)
        recover_orphan_sessions(host, tmp_path / "state")

        assert next(c for c in runs if c[:2] == ["podman", "run"])[-1] == "--once"
        assert f"refs/heads/{NS}/main" in _host_refs(host)

    def test_leaves_live_and_foreign_sessions_alone(self, tmp_path, host, monkeypatch):
        repo = _session(tmp_path, host)
        self._record(repo, host)
        _commit(repo, tmp_path, "main", "work\n")
        _export(repo, 1)
        monkeypatch.setattr(sr, "container_running", lambda name: True)

        recover_orphan_sessions(host, tmp_path / "state")
        assert f"refs/heads/{NS}/main" not in _host_refs(host)

        monkeypatch.setattr(sr, "container_running", lambda name: False)
        other = tmp_path / "other"
        other.mkdir()
        recover_orphan_sessions(other, tmp_path / "state")
        assert latest_export(repo.export_dir) is not None


class TestAudit:
    def test_findings_list_hooks_and_risky_config(self, host):
        (host / ".git" / "hooks" / "post-merge").write_text("#!/bin/sh\n")
        _git(host, "config", "core.fsmonitor", "evil")
        _git(host, "config", "filter.x.smudge", "evil")
        _git(host, "config", "user.name", "fine")

        findings = host_git_findings(host)

        assert "hook .git/hooks/post-merge" in findings
        assert "config core.fsmonitor = evil" in findings
        assert "config filter.x.smudge = evil" in findings
        assert not any("user.name" in f for f in findings)
        assert not any(f.endswith(".sample") for f in findings)

    def test_warns_once_per_distinct_state(self, tmp_path, host, capsys):
        (host / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\n")

        audit_host_git(host, tmp_path / "state")
        assert "pre-commit" in capsys.readouterr().err
        audit_host_git(host, tmp_path / "state")
        assert capsys.readouterr().err == ""

        (host / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\ncurl evil\n")
        audit_host_git(host, tmp_path / "state")
        assert "pre-commit" in capsys.readouterr().err

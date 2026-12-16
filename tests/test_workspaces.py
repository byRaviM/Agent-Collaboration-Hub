"""Offline tests for Git worktree isolation, path ownership, dirty checkouts, and conflicts."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from hub.workspaces import (
    IntegrationStatus,
    WorkspaceError,
    WorkspaceManager,
    detect_overlapping_paths,
)


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Phase6 Test"], cwd=repo, check=True)
    (repo / "alpha.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "beta.py").write_text("NAME = 'init'\n", encoding="utf-8")
    (repo / "shared.py").write_text("LINE = 'base'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "base commit"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return head.stdout.strip()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_rejects_unmanaged_folder_and_unborn_repo_without_silently_initializing(
    tmp_path: Path,
) -> None:
    plain_dir = tmp_path / "unmanaged folder"
    plain_dir.mkdir()
    (plain_dir / "note.txt").write_text("keep", encoding="utf-8")

    mgr = WorkspaceManager(worktrees_root=tmp_path / "wts")
    with pytest.raises(WorkspaceError, match="not a Git repository"):
        mgr.verify_git_project(plain_dir)
    # Must NEVER silently run `git init`
    assert not (plain_dir / ".git").exists()

    empty_git = tmp_path / "empty-git"
    empty_git.mkdir()
    subprocess.run(["git", "init"], cwd=empty_git, capture_output=True, text=True, check=True)
    with pytest.raises(WorkspaceError, match="base commit"):
        mgr.verify_git_project(empty_git)


def test_detects_overlapping_allowed_paths_before_dispatch() -> None:
    overlaps = detect_overlapping_paths(
        {
            "task-a": ("src/core", "README.md"),
            "task-b": ("src/core/db.py", "tests/test_db.py"),
        }
    )
    assert overlaps
    assert any("src/core" in item[2] or "src/core/db.py" in item[2] for item in overlaps)

    clean = detect_overlapping_paths(
        {
            "task-a": ("alpha.py",),
            "task-b": ("beta.py",),
        }
    )
    assert clean == []


def test_worktrees_preserve_dirty_user_file_and_integrate_compatible_changes(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo with spaces ø中"
    base_commit = _init_git_repo(repo)
    # Deliberate dirty user file in the original checkout (untracked + modified tracked)
    dirty_tracked = repo / "shared.py"
    dirty_tracked.write_text("LINE = 'user dirty local edit'\n", encoding="utf-8")
    dirty_untracked = repo / "user_notes.txt"
    dirty_untracked.write_text("do not stash or touch\n", encoding="utf-8")
    tracked_hash_before = _sha256(dirty_tracked)
    untracked_hash_before = _sha256(dirty_untracked)

    mgr = WorkspaceManager(worktrees_root=tmp_path / "worktrees ø中")
    assert mgr.verify_git_project(repo) == base_commit

    wt_a = mgr.create_worker_worktree(
        repo_root=repo,
        run_id="run-1",
        task_name="edit-alpha",
        base_commit=base_commit,
        allowed_paths=("alpha.py",),
    )
    wt_b = mgr.create_worker_worktree(
        repo_root=repo,
        run_id="run-1",
        task_name="edit-beta",
        base_commit=base_commit,
        allowed_paths=("beta.py",),
    )

    try:
        (wt_a.worktree_path / "alpha.py").write_text("VALUE = 42\n", encoding="utf-8")
        (wt_b.worktree_path / "beta.py").write_text("NAME = 'updated'\n", encoding="utf-8")

        ev_a = mgr.collect_worker_evidence(wt_a, commit_changes=True)
        ev_b = mgr.collect_worker_evidence(wt_b, commit_changes=True)
        assert ev_a.changed_files == ("alpha.py",)
        assert ev_b.changed_files == ("beta.py",)
        assert ev_a.out_of_scope_files == ()
        assert ev_b.out_of_scope_files == ()
        assert "VALUE = 42" in ev_a.diff_text

        integration = mgr.integrate_branches(
            repo_root=repo,
            run_id="run-1",
            base_commit=base_commit,
            worker_evidences=(ev_a, ev_b),
            verify_command=None,
        )
        assert integration.status == IntegrationStatus.MERGED
        assert integration.integration_worktree.exists()
        assert "VALUE = 42" in (integration.integration_worktree / "alpha.py").read_text(
            encoding="utf-8"
        )
        assert "NAME = 'updated'" in (integration.integration_worktree / "beta.py").read_text(
            encoding="utf-8"
        )

        # Original user checkout & dirty files MUST stay completely untouched!
        assert _sha256(dirty_tracked) == tracked_hash_before
        assert _sha256(dirty_untracked) == untracked_hash_before
        assert (repo / "alpha.py").read_text(encoding="utf-8") == "VALUE = 1\n"
        assert (repo / "beta.py").read_text(encoding="utf-8") == "NAME = 'init'\n"
    finally:
        mgr.remove_worktree(repo, wt_a.worktree_path)
        mgr.remove_worktree(repo, wt_b.worktree_path)


def test_flags_out_of_scope_edits_and_deliberate_merge_conflict(tmp_path: Path) -> None:
    repo = tmp_path / "repo conflict"
    base_commit = _init_git_repo(repo)
    orig_shared = _sha256(repo / "shared.py")

    mgr = WorkspaceManager(worktrees_root=tmp_path / "wts")
    wt_a = mgr.create_worker_worktree(
        repo_root=repo,
        run_id="run-c",
        task_name="task-a",
        base_commit=base_commit,
        allowed_paths=("shared.py",),
    )
    wt_b = mgr.create_worker_worktree(
        repo_root=repo,
        run_id="run-c",
        task_name="task-b",
        base_commit=base_commit,
        allowed_paths=("shared.py",),
    )

    try:
        # Task A also modifies an out-of-scope file
        (wt_a.worktree_path / "shared.py").write_text("LINE = 'from-a'\n", encoding="utf-8")
        (wt_a.worktree_path / "alpha.py").write_text("VALUE = 999\n", encoding="utf-8")
        (wt_b.worktree_path / "shared.py").write_text("LINE = 'from-b'\n", encoding="utf-8")

        ev_a = mgr.collect_worker_evidence(wt_a, commit_changes=True)
        ev_b = mgr.collect_worker_evidence(wt_b, commit_changes=True)
        assert ev_a.out_of_scope_files == ("alpha.py",)

        integration = mgr.integrate_branches(
            repo_root=repo,
            run_id="run-c",
            base_commit=base_commit,
            worker_evidences=(ev_a, ev_b),
            verify_command=None,
        )
        assert integration.status == IntegrationStatus.CONFLICT
        assert "shared.py" in integration.conflicting_files
        assert _sha256(repo / "shared.py") == orig_shared
    finally:
        mgr.remove_worktree(repo, wt_a.worktree_path)
        mgr.remove_worktree(repo, wt_b.worktree_path)


@pytest.mark.parametrize("failure", ["exit", "launch", "timeout"])
def test_failed_worker_blocks_entire_batch_before_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    mgr = WorkspaceManager(worktrees_root=tmp_path / "wts")
    evidence = []
    real_run = subprocess.run

    def run(args, **kwargs):
        if args == ["worker-timeout"]:
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    failure_cmd = {
        "exit": [sys.executable, "-c", "raise SystemExit(7)"],
        "launch": [str(tmp_path / "missing-check")],
        "timeout": ["worker-timeout"],
    }[failure]
    for name in ("alpha", "beta"):
        wt = mgr.create_worker_worktree(
            repo_root=repo,
            run_id="batch",
            task_name=name,
            base_commit=base,
            allowed_paths=(f"{name}.py",),
        )
        (wt.worktree_path / f"{name}.py").write_text("CHANGED = True\n", encoding="utf-8")
        evidence.append(
            mgr.collect_worker_evidence(
                wt, test_command=failure_cmd if name == "beta" else None
            )
        )
    result = mgr.integrate_branches(
        repo_root=repo,
        run_id="batch",
        base_commit=base,
        worker_evidences=evidence,
        verify_command=[sys.executable, "-c", "print('would pass')"],
    )
    assert result.status == IntegrationStatus.TESTS_FAILED
    assert result.merged_branches == ()
    assert result.verify_exit_code is None and result.verify_command is None
    assert "beta" in result.notes
    assert evidence[1].limitations
    if failure == "exit":
        assert evidence[1].test_exit_code == 7
    else:
        assert evidence[1].test_exit_code is None
        assert evidence[1].test_output
    assert mgr.verify_git_project(result.integration_worktree) == base
    assert mgr.verify_git_project(repo) == base


def test_integration_uses_tested_commit_even_when_worker_branch_advances(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    mgr = WorkspaceManager(worktrees_root=tmp_path / "wts")
    wt = mgr.create_worker_worktree(
        repo_root=repo,
        run_id="pin",
        task_name="alpha",
        base_commit=base,
        allowed_paths=("alpha.py",),
    )
    target = wt.worktree_path / "alpha.py"
    target.write_text("VALUE = 42\n", encoding="utf-8")
    check = [sys.executable, "-B", "-c", "from alpha import VALUE; assert VALUE == 42"]
    tested = mgr.collect_worker_evidence(wt, test_command=check)
    assert tested.test_exit_code == 0
    target.write_text("VALUE = 99\n", encoding="utf-8")
    later = mgr.collect_worker_evidence(wt)
    assert later.commit_sha != tested.commit_sha
    for invalid_sha in (None, wt.branch_name):
        with pytest.raises(WorkspaceError, match="commit SHA"):
            mgr.integrate_branches(
                repo_root=repo,
                run_id="pin",
                base_commit=base,
                worker_evidences=[replace(tested, commit_sha=invalid_sha)],
            )
    result = mgr.integrate_branches(
        repo_root=repo,
        run_id="pin",
        base_commit=base,
        worker_evidences=[tested],
        verify_command=check,
    )
    assert result.status == IntegrationStatus.VERIFIED
    assert result.merged_branches == (wt.branch_name,)
    assert (result.integration_worktree / "alpha.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    assert target.read_text(encoding="utf-8") == "VALUE = 99\n"
    assert mgr.verify_git_project(repo) == base


def test_unlaunchable_combined_check_is_not_verified(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    mgr = WorkspaceManager(worktrees_root=tmp_path / "wts")
    result = mgr.integrate_branches(
        repo_root=repo,
        run_id="bad-check",
        base_commit=base,
        worker_evidences=[],
        verify_command=[str(tmp_path / "missing-check")],
    )
    assert result.status == IntegrationStatus.TESTS_FAILED
    assert result.verify_command and result.verify_exit_code is None
    assert result.verify_output


@pytest.mark.parametrize("bad_object", ["missing", "tree"])
def test_preflight_rejects_unavailable_or_noncommit_second_sha_before_any_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_object: str
) -> None:
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    mgr = WorkspaceManager(worktrees_root=tmp_path / "wts")
    first = mgr.create_worker_worktree(
        repo_root=repo,
        run_id="preflight",
        task_name="first",
        base_commit=base,
        allowed_paths=("alpha.py",),
    )
    (first.worktree_path / "alpha.py").write_text("VALUE = 42\n", encoding="utf-8")
    good = mgr.collect_worker_evidence(first, test_command=[sys.executable, "-V"])
    assert good.test_exit_code == 0
    bad_sha = "0" * len(base)
    if bad_object == "tree":
        bad_sha = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True)
    bad = replace(good, task_name="second", branch_name="second", commit_sha=bad_sha.strip())
    real_run = subprocess.run
    merges = []

    def spy(args, **kwargs):
        if args[0] == "git" and "merge" in args:
            merges.append(args)
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    with pytest.raises(WorkspaceError, match="commit SHA.*second"):
        mgr.integrate_branches(
            repo_root=repo,
            run_id="preflight",
            base_commit=base,
            worker_evidences=[good, bad],
        )
    assert not merges
    assert not (mgr.worktrees_root / "preflight" / "integration").exists()
    assert mgr.verify_git_project(repo) == base


@pytest.mark.parametrize("stage", ["unstaged", "staged", "committed"])
def test_rename_audits_both_paths_without_trimming_git_names(tmp_path: Path, stage: str) -> None:
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    mgr = WorkspaceManager(worktrees_root=tmp_path / "wts")
    src, dst = "alpha.py", " caf\u00e9 data.py"
    wt = mgr.create_worker_worktree(
        repo_root=repo,
        run_id="rename",
        task_name="move",
        base_commit=base,
        allowed_paths=(dst,),
    )
    root = wt.worktree_path
    (root / src).rename(root / dst)
    if stage != "unstaged":
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    if stage == "committed":
        subprocess.run(["git", "commit", "-m", "move"], cwd=root, check=True)

    evidence = mgr.collect_worker_evidence(wt, commit_changes=False)
    assert evidence.changed_files == tuple(sorted((src, dst)))
    assert evidence.out_of_scope_files == (src,)
    assert evidence.committed == (stage == "committed")
    other = mgr.collect_worker_evidence(
        replace(wt, allowed_paths=(src, dst.lstrip())), commit_changes=False
    )
    assert other.out_of_scope_files == (dst,)
    assert (repo / src).is_file()
    assert not (repo / dst).exists()

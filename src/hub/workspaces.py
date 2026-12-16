"""Git worktree isolation, ownership overlap checks, diff collection, and safe integration."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class WorkspaceError(ValueError):
    """Raised when Git project requirements, path ownership, or worktree ops fail."""


class CheckInterruption(StrEnum):
    """Why a requested check did not produce an exit code."""

    TIMEOUT = "timed out"
    LAUNCH_FAILED = "could not start"


class IntegrationStatus(StrEnum):
    """Outcome of integrating worker branches into an isolated integration worktree."""

    MERGED = "merged"
    VERIFIED = "verified"
    TESTS_FAILED = "tests_failed"
    CONFLICT = "conflict"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class WorkerWorktree:
    """Isolated Git worktree and branch assigned to a single writer."""

    run_id: str
    task_name: str
    branch_name: str
    base_commit: str
    worktree_path: Path
    allowed_paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WorkerEvidence:
    """Collected diff, changed paths, scope audit, and optional test outcome from one writer."""

    task_name: str
    branch_name: str
    worktree_path: Path
    changed_files: tuple[str, ...]
    out_of_scope_files: tuple[str, ...]
    diff_text: str
    committed: bool
    commit_sha: str | None = None
    test_command: str | None = None
    test_exit_code: int | None = None
    test_output: str = ""
    limitations: tuple[str, ...] = ()
    test_interruption: CheckInterruption | None = None

    @property
    def check_summary(self) -> str:
        """Describe the check without copying its command, error details or output."""
        if self.test_interruption is not None:
            return self.test_interruption.value
        if self.test_exit_code is not None:
            return "passed" if self.test_exit_code == 0 else f"failed (exit {self.test_exit_code})"
        return "not configured" if self.test_command is None else "did not complete"


@dataclass(frozen=True, slots=True)
class IntegrationResult:
    """Result of combining worker branches inside an isolated integration worktree."""

    status: IntegrationStatus
    integration_worktree: Path
    integration_branch: str
    merged_branches: tuple[str, ...]
    conflicting_files: tuple[str, ...] = ()
    verify_command: str | None = None
    verify_exit_code: int | None = None
    verify_output: str = ""
    notes: str = ""


def _normalize_rel(raw: str) -> str:
    cleaned = raw.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def _paths_overlap(a: str, b: str) -> bool:
    na = _normalize_rel(a)
    nb = _normalize_rel(b)
    if na in ("", ".") or nb in ("", "."):
        return True
    if na == nb:
        return True
    return na.startswith(nb + "/") or nb.startswith(na + "/")


def detect_overlapping_paths(
    task_allowed_paths: Mapping[str, Sequence[str]],
) -> list[tuple[str, str, str]]:
    """Return list of (task_a, task_b, overlap_desc) for overlapping path ownership."""
    items = list(task_allowed_paths.items())
    overlaps: list[tuple[str, str, str]] = []
    for i in range(len(items)):
        name_a, paths_a = items[i]
        for j in range(i + 1, len(items)):
            name_b, paths_b = items[j]
            for pa in paths_a:
                for pb in paths_b:
                    if _paths_overlap(pa, pb):
                        overlaps.append((name_a, name_b, f"{pa!r} overlaps {pb!r}"))
    return overlaps


def is_path_within_allowed(rel_path: str, allowed_paths: Sequence[str]) -> bool:
    """Return True if rel_path matches or is inside one of allowed_paths."""
    norm = _normalize_rel(rel_path)
    for allowed in allowed_paths:
        na = _normalize_rel(allowed)
        if na in ("", "."):
            return True
        if norm == na or norm.startswith(na + "/"):
            return True
    return False


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")
    return cleaned or "task"


def _run_git(
    args: Sequence[str],
    *,
    cwd: Path,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and res.returncode != 0:
        raise WorkspaceError(
            f"git {' '.join(args)} failed (exit {res.returncode}): "
            f"{res.stderr.strip() or res.stdout.strip()}"
        )
    return res


def _run_check(
    command: Sequence[str], *, cwd: Path, timeout: int
) -> tuple[int | None, str, CheckInterruption | None]:
    """Record failed launches and timeouts without inventing a process exit code."""
    try:
        result = subprocess.run(
            list(command),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None, f"Check timed out after {timeout} seconds.", CheckInterruption.TIMEOUT
    except OSError as exc:
        return None, f"Could not start check: {exc}"[:4000], CheckInterruption.LAUNCH_FAILED
    return result.returncode, (result.stdout + "\n" + result.stderr).strip()[:4000], None


def _rm_tree_readonly(path: Path) -> None:
    def _onexc(func, target, exc_info):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if path.exists():
        shutil.rmtree(path, onexc=_onexc)


class WorkspaceManager:
    """Manages isolated Git worktrees, evidence capture, and safe integration merges."""

    def __init__(self, *, worktrees_root: Path | str) -> None:
        self._worktrees_root = Path(worktrees_root).resolve()
        self._worktrees_root.mkdir(parents=True, exist_ok=True)

    @property
    def worktrees_root(self) -> Path:
        return self._worktrees_root

    def verify_git_project(self, repo_root: Path | str) -> str:
        """Verify repo_root is an existing Git repo with a valid HEAD commit (never git init)."""
        root = Path(repo_root).resolve()
        if not root.is_dir():
            raise WorkspaceError(f"project root is not a directory: {root}")
        if not (root / ".git").exists():
            raise WorkspaceError(
                f"{root} is not a Git repository; "
                "parallel writes are disabled for unmanaged folders"
            )
        probe = _run_git(["rev-parse", "--show-toplevel"], cwd=root, check=False)
        if probe.returncode != 0 or not probe.stdout.strip():
            raise WorkspaceError(
                f"{root} is not a Git repository; "
                "parallel writes are disabled for unmanaged folders"
            )
        if Path(os.path.realpath(probe.stdout.strip())) != Path(os.path.realpath(root)):
            raise WorkspaceError(
                f"{root} is not a Git repository root; "
                "parallel writes require an explicit repository root"
            )
        head = _run_git(["rev-parse", "--verify", "HEAD"], cwd=root, check=False)
        if head.returncode != 0 or not head.stdout.strip():
            raise WorkspaceError(
                f"Git repository {root} has no known base commit (HEAD is unborn)"
            )
        return head.stdout.strip()

    def create_worker_worktree(
        self,
        *,
        repo_root: Path | str,
        run_id: str,
        task_name: str,
        base_commit: str,
        allowed_paths: Sequence[str],
    ) -> WorkerWorktree:
        """Create a dedicated branch and worktree from base_commit without touching user edits."""
        root = Path(repo_root).resolve()
        run_slug = _slug(run_id)
        task_slug = _slug(task_name)
        branch_name = f"hub/{run_slug}/{task_slug}"
        wt_path = self._worktrees_root / run_slug / task_slug
        wt_path.parent.mkdir(parents=True, exist_ok=True)

        _run_git(
            ["worktree", "add", "-b", branch_name, str(wt_path), base_commit],
            cwd=root,
            check=True,
        )
        return WorkerWorktree(
            run_id=run_id,
            task_name=task_name,
            branch_name=branch_name,
            base_commit=base_commit,
            worktree_path=wt_path,
            allowed_paths=tuple(_normalize_rel(p) for p in allowed_paths),
        )

    def collect_worker_evidence(
        self,
        worktree: WorkerWorktree,
        *,
        commit_changes: bool = True,
        test_command: Sequence[str] | None = None,
    ) -> WorkerEvidence:
        """Inspect changed files, enforce allowed_paths audit, optionally commit & run tests."""
        wt = worktree.worktree_path
        status = _run_git(["status", "--porcelain=v1", "-uall"], cwd=wt, check=True)
        changed: list[str] = []
        for raw_line in status.stdout.splitlines():
            if len(raw_line) >= 4:
                rel = raw_line[3:].strip()
                if " -> " in rel:
                    rel = rel.split(" -> ", 1)[1].strip()
                rel = _normalize_rel(rel.strip('"'))
                if rel:
                    changed.append(rel)

        # Also include files already committed on this worker branch since base_commit
        committed_diff = _run_git(
            ["diff", "--name-only", f"{worktree.base_commit}..HEAD"],
            cwd=wt,
            check=True,
        )
        for line in committed_diff.stdout.splitlines():
            rel = _normalize_rel(line.strip().strip('"'))
            if rel and rel not in changed:
                changed.append(rel)

        changed_sorted = tuple(sorted(set(changed)))
        out_of_scope = tuple(
            p for p in changed_sorted if not is_path_within_allowed(p, worktree.allowed_paths)
        )

        # Capture diff including untracked files before committing
        diff_res = _run_git(["diff", worktree.base_commit], cwd=wt, check=True)
        diff_text = diff_res.stdout

        committed = False
        commit_sha: str | None = None
        if commit_changes and status.stdout.strip():
            _run_git(["add", "-A"], cwd=wt, check=True)
            _run_git(
                [
                    "-c",
                    "user.name=Agent Hub Worker",
                    "-c",
                    "user.email=worker@local.invalid",
                    "commit",
                    "-m",
                    f"hub({worktree.run_id}): {worktree.task_name}",
                ],
                cwd=wt,
                check=True,
            )
            diff_text = _run_git(
                ["diff", f"{worktree.base_commit}..HEAD"],
                cwd=wt,
                check=True,
            ).stdout
            commit_sha = _run_git(["rev-parse", "HEAD"], cwd=wt, check=True).stdout.strip()
            committed = True
        elif changed_sorted:
            head_sha = _run_git(["rev-parse", "HEAD"], cwd=wt, check=True).stdout.strip()
            if head_sha != worktree.base_commit:
                committed = True
                commit_sha = head_sha

        test_cmd_str: str | None = None
        test_exit: int | None = None
        test_output = ""
        interruption = None
        if test_command:
            test_cmd_str = " ".join(test_command)
            test_exit, test_output, interruption = _run_check(test_command, cwd=wt, timeout=120)

        limitations: list[str] = []
        if out_of_scope:
            limitations.append(
                f"Worker modified files outside allowed_paths: {', '.join(out_of_scope)}"
            )
        if test_cmd_str is not None and test_exit is None:
            limitations.append(test_output)
        elif test_exit is not None and test_exit != 0:
            limitations.append(f"Worker test command failed with exit code {test_exit}")

        return WorkerEvidence(
            task_name=worktree.task_name,
            branch_name=worktree.branch_name,
            worktree_path=wt,
            changed_files=changed_sorted,
            out_of_scope_files=out_of_scope,
            diff_text=diff_text,
            committed=committed,
            commit_sha=commit_sha,
            test_command=test_cmd_str,
            test_exit_code=test_exit,
            test_output=test_output,
            limitations=tuple(limitations),
            test_interruption=interruption,
        )

    def integrate_branches(
        self,
        *,
        repo_root: Path | str,
        run_id: str,
        base_commit: str,
        worker_evidences: Sequence[WorkerEvidence],
        verify_command: Sequence[str] | None = None,
    ) -> IntegrationResult:
        """Combine only the recorded worker commits in an isolated worktree."""
        root = Path(repo_root).resolve()
        # Validate the whole batch against the target repository before creating
        # an integration branch: a well-formed ID may be missing or name a tree.
        commits: list[tuple[str, str]] = []
        for ev in worker_evidences:
            if not ev.committed:
                continue
            if not ev.commit_sha or not re.fullmatch(
                r"[0-9a-f]{40}(?:[0-9a-f]{24})?", ev.commit_sha
            ):
                raise WorkspaceError(f"Missing or invalid commit SHA for {ev.task_name}")
            probe = _run_git(["cat-file", "-t", ev.commit_sha], cwd=root, check=False)
            if probe.returncode != 0 or probe.stdout.strip() != "commit":
                raise WorkspaceError(
                    f"Unavailable or non-commit SHA for {ev.task_name}: {ev.commit_sha}"
                )
            commits.append((ev.branch_name, ev.commit_sha))

        run_slug = _slug(run_id)
        int_branch = f"hub/{run_slug}/integration"
        int_wt = self._worktrees_root / run_slug / "integration"
        int_wt.parent.mkdir(parents=True, exist_ok=True)

        _run_git(
            ["worktree", "add", "-b", int_branch, str(int_wt), base_commit],
            cwd=root,
            check=True,
        )

        # Gate the whole batch before the first merge. Keep the clean integration
        # worktree available for review, but never let a combined check mask a red worker.
        failures = [
            f"{ev.task_name}: {ev.check_summary}"
            for ev in worker_evidences
            if ev.test_interruption is not None
            or (ev.test_exit_code is not None and ev.test_exit_code != 0)
            or (ev.test_command is not None and ev.test_exit_code is None)
        ]
        if failures:
            return IntegrationResult(
                status=IntegrationStatus.TESTS_FAILED,
                integration_worktree=int_wt,
                integration_branch=int_branch,
                merged_branches=(),
                notes=f"Worker checks failed: {'; '.join(failures)}; no branches merged.",
            )

        merged: list[str] = []
        for branch, sha in commits:
            merge_res = _run_git(
                [
                    "-c",
                    "user.name=Agent Hub Integrator",
                    "-c",
                    "user.email=integrator@local.invalid",
                    "merge",
                    "--no-ff",
                    "--no-edit",
                    sha,
                ],
                cwd=int_wt,
                check=False,
            )
            if merge_res.returncode != 0:
                conf = _run_git(
                    ["diff", "--name-only", "--diff-filter=U"],
                    cwd=int_wt,
                    check=False,
                )
                conflicts = tuple(
                    sorted(
                        _normalize_rel(line.strip())
                        for line in conf.stdout.splitlines()
                        if line.strip()
                    )
                )
                _run_git(["merge", "--abort"], cwd=int_wt, check=False)
                return IntegrationResult(
                    status=IntegrationStatus.CONFLICT,
                    integration_worktree=int_wt,
                    integration_branch=int_branch,
                    merged_branches=tuple(merged),
                    conflicting_files=conflicts,
                    notes=(
                        f"Merge conflict applying {branch}: "
                        f"{merge_res.stderr.strip() or merge_res.stdout.strip()}"
                    ),
                )
            merged.append(branch)

        if verify_command:
            cmd_str = " ".join(verify_command)
            exit_code, out_txt, _ = _run_check(verify_command, cwd=int_wt, timeout=180)
            if exit_code is None:
                notes = "Combined integration verification did not complete."
            elif exit_code != 0:
                notes = f"Combined integration verification failed (exit {exit_code})."
            else:
                notes = "Integration worktree retained for review; user branch untouched."
            return IntegrationResult(
                status=(
                    IntegrationStatus.VERIFIED
                    if exit_code == 0
                    else IntegrationStatus.TESTS_FAILED
                ),
                integration_worktree=int_wt,
                integration_branch=int_branch,
                merged_branches=tuple(merged),
                verify_command=cmd_str,
                verify_exit_code=exit_code,
                verify_output=out_txt,
                notes=notes,
            )

        return IntegrationResult(
            status=IntegrationStatus.MERGED,
            integration_worktree=int_wt,
            integration_branch=int_branch,
            merged_branches=tuple(merged),
            notes="Integration worktree retained for review; user branch untouched.",
        )

    def remove_worktree(self, repo_root: Path | str, worktree_path: Path | str) -> None:
        """Remove a disposable worktree cleanly."""
        root = Path(repo_root).resolve()
        wt = Path(worktree_path).resolve()
        _run_git(["worktree", "remove", "--force", str(wt)], cwd=root, check=False)
        _rm_tree_readonly(wt)
        _run_git(["worktree", "prune"], cwd=root, check=False)

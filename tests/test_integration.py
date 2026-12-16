"""Offline integration tests for parallel editing, overlap timing, conflicts, and cancellation."""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from hub.adapters.base import CapabilityError
from hub.contracts import (
    BillingMode,
    ErrorCategory,
    EventKind,
    ModelProfile,
    NormalizedEvent,
    PermissionScope,
    ProfileLimits,
    TurnOutcomeStatus,
    TurnRequest,
    TurnResult,
)
from hub.db import HubStore
from hub.report import render_report_markdown
from hub.scheduler import HubScheduler, ParallelWriteTask, SchedulerConfig
from hub.workspaces import IntegrationStatus, WorkspaceError, WorkspaceManager
from tests.fakes.adapter import FakeAdapter


class _EditingFakeAdapter(FakeAdapter):
    """FakeAdapter running a workspace edit callback with mid-edit cancellation."""

    def __init__(
        self,
        *,
        adapter_id: str = "fake-editor",
        edit_hooks: dict[str, Callable[[TurnRequest, asyncio.Event], object]] | None = None,
    ) -> None:
        super().__init__(
            adapter_id=adapter_id,
            available_models=("editor-m1",),
        )
        self._edit_hooks = edit_hooks or {}

    async def start_turn(self, request: TurnRequest, on_event=None) -> TurnResult:
        hook = self._edit_hooks.get(request.attempt_id)
        if hook is None:
            return await super().start_turn(request, on_event=on_event)

        cancel_ev = asyncio.Event()
        self._cancel_events[request.attempt_id] = cancel_ev
        try:
            maybe = hook(request, cancel_ev)
            if asyncio.iscoroutine(maybe):
                await maybe
            if cancel_ev.is_set():
                return TurnResult(
                    status=TurnOutcomeStatus.CANCELLED,
                    error_category=ErrorCategory.CANCELLED,
                    error_message="cancelled mid-edit",
                    events=[
                        NormalizedEvent(
                            kind=EventKind.TURN_CANCELLED,
                            attempt_id=request.attempt_id,
                            message="cancelled mid-edit",
                        )
                    ],
                )
            return TurnResult(
                status=TurnOutcomeStatus.COMPLETED,
                answer=f"Completed edit for {request.attempt_id}",
                events=[
                    NormalizedEvent(
                        kind=EventKind.TURN_COMPLETED,
                        attempt_id=request.attempt_id,
                    )
                ],
            )
        finally:
            self._cancel_events.pop(request.attempt_id, None)


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Phase6"], cwd=repo, check=True)
    (repo / "mod_a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (repo / "mod_b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    (repo / "shared.py").write_text("X = 'base'\n", encoding="utf-8")
    (repo / "check_combined.py").write_text(
        "import mod_a, mod_b\nassert mod_a.a() == 10 and mod_b.b() == 20\nprint('COMBINED_OK')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _editor_profile(profile_id: str = "editor-1", adapter_id: str = "fake-editor") -> ModelProfile:
    return ModelProfile(
        profile_id=profile_id,
        adapter_id=adapter_id,
        model="editor-m1" if adapter_id == "fake-editor" else None,
        billing_mode=BillingMode.SUBSCRIPTION,
        limits=ProfileLimits(),
    )


async def test_parallel_writers_overlap_in_time_preserve_dirty_checkout_and_verify(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "project with spaces ø中"
    _init_repo(repo)

    # Deliberately dirty user file in the original checkout
    dirty_file = repo / "shared.py"
    dirty_file.write_text("X = 'dirty user edit'\n", encoding="utf-8")
    dirty_hash = _sha(dirty_file)
    orig_a_hash = _sha(repo / "mod_a.py")
    orig_b_hash = _sha(repo / "mod_b.py")

    both_started = asyncio.Event()
    started_count = 0

    async def edit_a(req: TurnRequest, _cancel: asyncio.Event) -> None:
        nonlocal started_count
        started_count += 1
        if started_count == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=5.0)
        (Path(req.workspace_root) / "mod_a.py").write_text(
            "def a():\n    return 10\n",
            encoding="utf-8",
        )

    async def edit_b(req: TurnRequest, _cancel: asyncio.Event) -> None:
        nonlocal started_count
        started_count += 1
        if started_count == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=5.0)
        (Path(req.workspace_root) / "mod_b.py").write_text(
            "def b():\n    return 20\n",
            encoding="utf-8",
        )

    editor = _EditingFakeAdapter(edit_hooks={"att-a": edit_a, "att-b": edit_b})
    prof = _editor_profile()
    wt_mgr = WorkspaceManager(worktrees_root=tmp_path / "worktrees ø中")

    with HubStore(tmp_path / "hub.sqlite") as store:
        store.register_project(project_id="p1", name="P1", canonical_root=str(repo), trusted=True)
        store.upsert_profile(prof)
        store.create_run(
            run_id="r-par",
            project_id="p1",
            config_revision=1,
            lead_profile_id=prof.profile_id,
            objective="Parallel edit A and B",
        )

        scheduler = HubScheduler(
            store=store,
            adapters={"fake-editor": editor},
            config=SchedulerConfig(max_concurrent_workers=2, max_requests_per_run=10),
        )
        outcome = await scheduler.run_parallel_edits(
            project_id="p1",
            run_id="r-par",
            repo_root=repo,
            workspace_manager=wt_mgr,
            tasks=[
                ParallelWriteTask(
                    task_name="task-a",
                    profile=prof,
                    prompt="Update mod_a",
                    allowed_paths=("mod_a.py",),
                    attempt_id="att-a",
                ),
                ParallelWriteTask(
                    task_name="task-b",
                    profile=prof,
                    prompt="Update mod_b",
                    allowed_paths=("mod_b.py",),
                    attempt_id="att-b",
                ),
            ],
            verify_command=[sys.executable, "check_combined.py"],
        )

        assert outcome.overlapped_in_time is True
        assert outcome.integration is not None
        assert outcome.integration.status == IntegrationStatus.VERIFIED
        assert outcome.integration.verify_exit_code == 0
        assert "COMBINED_OK" in outcome.integration.verify_output
        assert outcome.integration.integration_worktree.exists()

        # Original checkout and dirty user file MUST remain untouched
        assert _sha(dirty_file) == dirty_hash
        assert _sha(repo / "mod_a.py") == orig_a_hash
        assert _sha(repo / "mod_b.py") == orig_b_hash

        # Consolidated report produced
        assert outcome.report.run_id == "r-par"
        assert len(scheduler.reports_for_run("p1", "r-par")) == 1


async def test_blocks_overlapping_paths_and_handles_deliberate_conflict(tmp_path: Path) -> None:
    repo = tmp_path / "repo conflict"
    _init_repo(repo)
    orig_shared = _sha(repo / "shared.py")

    async def edit_s1(req: TurnRequest, _c: asyncio.Event) -> None:
        (Path(req.workspace_root) / "shared.py").write_text("X = 'one'\n", encoding="utf-8")

    async def edit_s2(req: TurnRequest, _c: asyncio.Event) -> None:
        (Path(req.workspace_root) / "shared.py").write_text("X = 'two'\n", encoding="utf-8")

    editor = _EditingFakeAdapter(edit_hooks={"att-s1": edit_s1, "att-s2": edit_s2})
    restricted = FakeAdapter.restricted()
    prof = _editor_profile()
    restricted_prof = _editor_profile(profile_id="restricted-1", adapter_id="fake-restricted")
    wt_mgr = WorkspaceManager(worktrees_root=tmp_path / "wts")

    with HubStore(tmp_path / "hub.sqlite") as store:
        store.register_project(project_id="p1", name="P1", canonical_root=str(repo), trusted=True)
        store.upsert_profile(prof)
        store.upsert_profile(restricted_prof)
        store.create_run(
            run_id="r-conf",
            project_id="p1",
            config_revision=1,
            lead_profile_id=prof.profile_id,
            objective="Conflict and capability checks",
        )
        scheduler = HubScheduler(
            store=store,
            adapters={"fake-editor": editor, "fake-restricted": restricted},
        )

        # Reject adapter without workspace_editing capability
        with pytest.raises(CapabilityError):
            await scheduler.run_parallel_edits(
                project_id="p1",
                run_id="r-conf",
                repo_root=repo,
                workspace_manager=wt_mgr,
                tasks=[
                    ParallelWriteTask(
                        task_name="no-edit",
                        profile=restricted_prof,
                        prompt="Edit",
                        allowed_paths=("mod_a.py",),
                    )
                ],
            )

        # Default rejects overlapping ownership BEFORE dispatch
        with pytest.raises(WorkspaceError, match="overlapping"):
            await scheduler.run_parallel_edits(
                project_id="p1",
                run_id="r-conf",
                repo_root=repo,
                workspace_manager=wt_mgr,
                tasks=[
                    ParallelWriteTask(
                        task_name="s1",
                        profile=prof,
                        prompt="Edit 1",
                        allowed_paths=("shared.py",),
                        attempt_id="att-s1",
                    ),
                    ParallelWriteTask(
                        task_name="s2",
                        profile=prof,
                        prompt="Edit 2",
                        allowed_paths=("shared.py",),
                        attempt_id="att-s2",
                    ),
                ],
            )

        # Explicitly permitting overlap to test merge conflict detection during integration
        outcome = await scheduler.run_parallel_edits(
            project_id="p1",
            run_id="r-conf",
            repo_root=repo,
            workspace_manager=wt_mgr,
            tasks=[
                ParallelWriteTask(
                    task_name="s1",
                    profile=prof,
                    prompt="Edit 1",
                    allowed_paths=("shared.py",),
                    attempt_id="att-s1",
                ),
                ParallelWriteTask(
                    task_name="s2",
                    profile=prof,
                    prompt="Edit 2",
                    allowed_paths=("shared.py",),
                    attempt_id="att-s2",
                ),
            ],
            allow_overlapping_paths=True,
        )
        assert outcome.integration is not None
        assert outcome.integration.status == IntegrationStatus.CONFLICT
        assert "shared.py" in outcome.integration.conflicting_files
        assert any("conflict" in d.lower() for d in outcome.report.remaining_decisions)
        assert _sha(repo / "shared.py") == orig_shared


async def test_cancel_one_writer_preserves_partial_files_and_sibling_completes(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo cancel"
    _init_repo(repo)
    partial_written = asyncio.Event()

    async def slow_cancelled_writer(req: TurnRequest, cancel_ev: asyncio.Event) -> None:
        (Path(req.workspace_root) / "mod_a.py").write_text(
            "# PARTIAL_WORK_IN_PROGRESS\n",
            encoding="utf-8",
        )
        partial_written.set()
        try:
            await asyncio.wait_for(cancel_ev.wait(), timeout=5.0)
        except TimeoutError:
            pass

    async def fast_sibling_writer(req: TurnRequest, _cancel_ev: asyncio.Event) -> None:
        await asyncio.wait_for(partial_written.wait(), timeout=5.0)
        (Path(req.workspace_root) / "mod_b.py").write_text(
            "def b():\n    return 20\n",
            encoding="utf-8",
        )

    editor = _EditingFakeAdapter(
        edit_hooks={"att-cancel": slow_cancelled_writer, "att-sibling": fast_sibling_writer}
    )
    prof = _editor_profile()
    wt_mgr = WorkspaceManager(worktrees_root=tmp_path / "wts")

    with HubStore(tmp_path / "hub.sqlite") as store:
        store.register_project(project_id="p1", name="P1", canonical_root=str(repo), trusted=True)
        store.upsert_profile(prof)
        store.create_run(
            run_id="r-cancel",
            project_id="p1",
            config_revision=1,
            lead_profile_id=prof.profile_id,
            objective="Cancel one writer midway",
        )
        scheduler = HubScheduler(
            store=store,
            adapters={"fake-editor": editor},
            config=SchedulerConfig(max_concurrent_workers=2, max_requests_per_run=10),
        )

        run_task = asyncio.create_task(
            scheduler.run_parallel_edits(
                project_id="p1",
                run_id="r-cancel",
                repo_root=repo,
                workspace_manager=wt_mgr,
                tasks=[
                    ParallelWriteTask(
                        task_name="writer-cancel",
                        profile=prof,
                        prompt="Partial edit",
                        allowed_paths=("mod_a.py",),
                        attempt_id="att-cancel",
                    ),
                    ParallelWriteTask(
                        task_name="writer-sibling",
                        profile=prof,
                        prompt="Complete edit",
                        allowed_paths=("mod_b.py",),
                        attempt_id="att-sibling",
                    ),
                ],
            )
        )

        await asyncio.wait_for(partial_written.wait(), timeout=5.0)
        await editor.cancel("att-cancel")
        outcome = await run_task

        # Cancelled writer's partial file MUST survive in its worktree!
        assert len(outcome.incomplete_tasks) == 1
        inc = outcome.incomplete_tasks[0]
        assert inc.task_name == "writer-cancel"
        partial_path = inc.worktree_path / "mod_a.py"
        assert partial_path.exists()
        assert "PARTIAL_WORK_IN_PROGRESS" in partial_path.read_text(encoding="utf-8")

        # Sibling writer completed and integrated cleanly
        assert any(ev.task_name == "writer-sibling" for ev in outcome.completed_evidences)
        assert outcome.integration is not None
        assert outcome.integration.status == IntegrationStatus.MERGED
        assert "return 20" in (outcome.integration.integration_worktree / "mod_b.py").read_text(
            encoding="utf-8"
        )

        # Final consolidated report explicitly names the incomplete work
        assert any("writer-cancel" in d for d in outcome.report.remaining_decisions)
        assert PermissionScope.WORKSPACE_WRITE.value == "workspace_write"


async def test_all_worker_check_outcomes_reach_report_without_commands_or_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    editor = _EditingFakeAdapter()
    prof = _editor_profile()
    mgr = WorkspaceManager(worktrees_root=tmp_path / "wts")
    real_run = subprocess.run

    def run(args, **kwargs):
        if args[0] == "private-check":
            if args[1] == "timeout":
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            if args[1] == "launch":
                raise OSError("private-error")
            code = 7 if args[1] == "exit" else 0
            return subprocess.CompletedProcess(args, code, "private-output", "private-stderr")
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    expected = {
        "exit": "failed (exit 7)",
        "launch": "could not start",
        "timeout": "timed out",
        "green": "passed",
        "none": "not configured",
    }
    with HubStore(tmp_path / "hub.sqlite") as store:
        store.register_project(project_id="p", name="P", canonical_root=str(repo), trusted=True)
        store.upsert_profile(prof)
        store.create_run(
            run_id="checks",
            project_id="p",
            config_revision=1,
            lead_profile_id=prof.profile_id,
            objective="Check worker summaries",
        )
        scheduler = HubScheduler(store=store, adapters={"fake-editor": editor})
        outcome = await scheduler.run_parallel_edits(
            project_id="p",
            run_id="checks",
            repo_root=repo,
            workspace_manager=mgr,
            tasks=[
                ParallelWriteTask(
                    task_name=name,
                    profile=prof,
                    prompt="Inspect files",
                    allowed_paths=(name + ".py",),
                    test_command=("private-check", name) if name != "none" else None,
                )
                for name in expected
            ],
        )
        report = scheduler.latest_report("p", "checks")
        assert report is not None
        structured = report.to_dict()
        markdown = render_report_markdown(report)

    assert outcome.integration is not None
    assert outcome.integration.status == IntegrationStatus.TESTS_FAILED
    assert outcome.integration.merged_branches == ()
    assert mgr.verify_git_project(outcome.integration.integration_worktree) == base
    for name, result in expected.items():
        note = next(line for line in structured["evidence"] if line.startswith(name + " ("))
        assert f"check: {result}" in note
        assert note in markdown
        if name in ("exit", "launch", "timeout"):
            assert f"{name}: {result}" in outcome.integration.notes
    assert "private-" not in str(structured)
    assert "private-" not in markdown


@pytest.mark.parametrize("allow_source", [False, True])
async def test_scheduler_integrates_rename_only_when_both_paths_owned(
    tmp_path: Path, allow_source: bool
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    src, dst = "mod_a.py", "mod_c.py"

    def rename(req: TurnRequest, _cancel: asyncio.Event) -> None:
        subprocess.run(["git", "mv", src, dst], cwd=req.workspace_root, check=True)

    editor = _EditingFakeAdapter(edit_hooks={"move": rename})
    profile = _editor_profile()
    with HubStore(tmp_path / "hub.sqlite") as store:
        store.register_project(project_id="p", name="P", canonical_root=str(repo), trusted=True)
        store.upsert_profile(profile)
        store.create_run(
            run_id="r",
            project_id="p",
            config_revision=1,
            lead_profile_id=profile.profile_id,
            objective="Move a file",
        )
        scheduler = HubScheduler(store=store, adapters={"fake-editor": editor})
        result = await scheduler.run_parallel_edits(
            project_id="p",
            run_id="r",
            repo_root=repo,
            workspace_manager=WorkspaceManager(worktrees_root=tmp_path / "wts"),
            tasks=[
                ParallelWriteTask(
                    task_name="move",
                    profile=profile,
                    prompt="Move module",
                    allowed_paths=(src, dst) if allow_source else (dst,),
                    attempt_id="move",
                )
            ],
            verify_command=[sys.executable, "-V"],
        )
    (evidence,) = result.completed_evidences
    assert evidence.changed_files == (src, dst)
    if allow_source:
        assert not evidence.out_of_scope_files
        assert result.integration is not None
        assert result.integration.status == IntegrationStatus.VERIFIED
        assert not (result.integration.integration_worktree / src).exists()
        assert (result.integration.integration_worktree / dst).is_file()
    else:
        assert evidence.out_of_scope_files == (src,)
        assert result.integration is None
        assert result.report.stop_reason == "skipped"
        assert any(src in note for note in result.report.dissent)
    assert (repo / src).is_file() and not (repo / dst).exists()

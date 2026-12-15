"""Deterministic bounded scheduler enforcing per-session serialization, concurrency, and budgets."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from hub.adapters.base import AgentAdapter, CapabilityError
from hub.config import ConfigError
from hub.contracts import (
    ErrorCategory,
    ModelProfile,
    PermissionScope,
    Role,
    TurnOutcomeStatus,
    TurnRequest,
    TurnResult,
)
from hub.db import HubStore, StoreError
from hub.discussion import (
    DiscussionConfig,
    DiscussionEngine,
    DiscussionOutcome,
    StopReason,
)
from hub.policy import PolicyError
from hub.report import ConsolidatedReport
from hub.workspaces import (
    IntegrationResult,
    IntegrationStatus,
    WorkerEvidence,
    WorkspaceError,
    WorkspaceManager,
    detect_overlapping_paths,
)


class BudgetExceededError(RuntimeError):
    """Raised when a run exceeds its configured delegated request budget."""


@dataclass(frozen=True, slots=True)
class SchedulerConfig:
    """Editable default bounds for concurrency and delegated requests."""

    max_concurrent_workers: int = 2
    max_requests_per_run: int = 20


@dataclass(frozen=True, slots=True)
class ParallelWriteTask:
    """Specification for one isolated parallel writer task."""

    task_name: str
    profile: ModelProfile
    prompt: str
    allowed_paths: tuple[str, ...]
    attempt_id: str | None = None
    test_command: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class IncompleteWriteTask:
    """Preserved record of a cancelled, failed, or interrupted writer task."""

    task_name: str
    attempt_id: str
    status: TurnOutcomeStatus
    worktree_path: Path
    branch_name: str
    partial_files: tuple[str, ...]
    reason: str


@dataclass(frozen=True, slots=True)
class ParallelEditOutcome:
    """Consolidated outcome of a parallel editing batch and its integration."""

    base_commit: str
    overlapped_in_time: bool
    completed_evidences: tuple[WorkerEvidence, ...]
    incomplete_tasks: tuple[IncompleteWriteTask, ...]
    integration: IntegrationResult | None
    report: ConsolidatedReport


class HubScheduler:
    """Coordinates adapter turns with session serialization, concurrency caps, and budgets."""

    def __init__(
        self,
        *,
        store: HubStore,
        adapters: Mapping[str, AgentAdapter],
        config: SchedulerConfig | None = None,
    ) -> None:
        self._store = store
        self._adapters = adapters
        self._config = config or SchedulerConfig()
        self._semaphore: asyncio.Semaphore | None = None
        self._session_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._request_counts: dict[tuple[str, str], int] = {}
        self._reports: dict[tuple[str, str], list[ConsolidatedReport]] = {}

    def _get_semaphore(self) -> asyncio.Semaphore:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self._config.max_concurrent_workers)
        return self._semaphore

    def _session_lock(self, adapter_id: str, native_session_id: str) -> asyncio.Lock:
        key = (adapter_id, native_session_id)
        lock = self._session_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[key] = lock
        return lock

    def request_count(self, project_id: str, run_id: str) -> int:
        """Return total delegated requests (including retries) counted for a run."""
        return self._request_counts.get((project_id, run_id), 0)

    @property
    def max_requests_per_run(self) -> int:
        """Return configured maximum delegated requests per run."""
        return self._config.max_requests_per_run

    def reports_for_run(self, project_id: str, run_id: str) -> tuple[ConsolidatedReport, ...]:
        """Return stored user-facing reports for a run."""
        return tuple(self._reports.get((project_id, run_id), ()))

    def latest_report(self, project_id: str, run_id: str) -> ConsolidatedReport | None:
        """Return the consolidated report for a run, if any."""
        reports = self._reports.get((project_id, run_id))
        return reports[-1] if reports else None

    async def execute_turn(
        self,
        adapter: AgentAdapter,
        request: TurnRequest,
        resuming: bool,
    ) -> TurnResult:
        """Execute one turn under budget, concurrency, and per-session serialization."""
        run_key = (request.project_id, request.run_id)
        used = self._request_counts.get(run_key, 0)
        if used >= self._config.max_requests_per_run:
            raise BudgetExceededError(
                f"run {request.run_id!r} reached max_requests_per_run="
                f"{self._config.max_requests_per_run}"
            )
        self._request_counts[run_key] = used + 1

        sem = self._get_semaphore()
        if resuming and request.session_ref is not None:
            lock = self._session_lock(adapter.adapter_id, request.session_ref.native_session_id)
            async with lock, sem:
                return await adapter.resume_session(request)

        async with sem:
            return await adapter.start_turn(request)

    async def run_consult_discussion(
        self,
        *,
        project_id: str,
        run_id: str,
        task_name: str,
        lead_profile: ModelProfile,
        reviewer_profile: ModelProfile,
        workspace_root: str,
        permission_scope: PermissionScope,
        objective: str,
        constraints: Sequence[str] = (),
        context_excerpts: Sequence[str] = (),
        lead_preferred_answer: str | None = None,
        config: DiscussionConfig | None = None,
    ) -> DiscussionOutcome:
        """Run a budgeted consult/discussion and retain one consolidated report per run."""

        async def _guarded_exec(
            adapter: AgentAdapter,
            request: TurnRequest,
            resuming: bool,
        ) -> TurnResult:
            try:
                return await self.execute_turn(adapter, request, resuming)
            except BudgetExceededError as exc:
                return TurnResult(
                    status=TurnOutcomeStatus.FAILED,
                    error_category=ErrorCategory.QUOTA,
                    error_message=str(exc),
                )

        engine = DiscussionEngine(
            store=self._store,
            adapters=self._adapters,
            turn_executor=_guarded_exec,
        )
        outcome = await engine.run_consult_discussion(
            project_id=project_id,
            run_id=run_id,
            task_name=task_name,
            lead_profile=lead_profile,
            reviewer_profile=reviewer_profile,
            workspace_root=workspace_root,
            permission_scope=permission_scope,
            objective=objective,
            constraints=constraints,
            context_excerpts=context_excerpts,
            lead_preferred_answer=lead_preferred_answer,
            config=config,
        )
        # Enforce exactly one consolidated user-facing report stored per run
        if outcome.stop_reason == StopReason.FAILED and any(
            "max_requests_per_run" in d for d in outcome.report.remaining_decisions
        ):
            adjusted = ConsolidatedReport(
                run_id=outcome.report.run_id,
                project_id=outcome.report.project_id,
                objective=outcome.report.objective,
                lead_profile_id=outcome.report.lead_profile_id,
                contributors=outcome.report.contributors,
                stop_reason=StopReason.BUDGET_EXHAUSTED.value,
                recommendation=outcome.report.recommendation,
                evidence=outcome.report.evidence,
                dissent=outcome.report.dissent,
                remaining_decisions=outcome.report.remaining_decisions,
                exchanges=outcome.report.exchanges,
                usage_summary=outcome.report.usage_summary,
            )
            outcome = DiscussionOutcome(
                stop_reason=StopReason.BUDGET_EXHAUSTED,
                report=adjusted,
                reviewer_session_ids=outcome.reviewer_session_ids,
                lead_session_ids=outcome.lead_session_ids,
                initial_reviewer_prompt=outcome.initial_reviewer_prompt,
                rounds_completed=outcome.rounds_completed,
            )

        self._reports[(project_id, run_id)] = [outcome.report]
        return outcome

    async def run_parallel_edits(
        self,
        *,
        project_id: str,
        run_id: str,
        repo_root: Path | str,
        workspace_manager: WorkspaceManager,
        tasks: Sequence[ParallelWriteTask],
        verify_command: Sequence[str] | None = None,
        allow_overlapping_paths: bool = False,
    ) -> ParallelEditOutcome:
        """Run isolated parallel writers in separate Git worktrees and integrate safely."""
        if not tasks:
            raise WorkspaceError("at least one ParallelWriteTask is required")

        proj = self._store.get_project(project_id)
        if proj is None:
            raise StoreError(f"unregistered project: {project_id!r}")
        if not proj.trusted:
            raise PolicyError(f"project {project_id!r} is untrusted; parallel writes blocked")

        run = self._store.get_run(project_id, run_id)
        if run is None:
            raise StoreError(f"run {run_id!r} not found in project {project_id!r}")

        base_commit = workspace_manager.verify_git_project(repo_root)

        # Fail closed if any writer adapter cannot safely edit workspaces
        for t in tasks:
            adapter = self._adapters.get(t.profile.adapter_id)
            if adapter is None:
                raise ConfigError(f"adapter {t.profile.adapter_id!r} is not registered")
            if not adapter.capabilities.workspace_editing:
                raise CapabilityError(
                    f"adapter {t.profile.adapter_id!r} does not support workspace_editing"
                )

        overlaps = detect_overlapping_paths({t.task_name: t.allowed_paths for t in tasks})
        if overlaps and not allow_overlapping_paths:
            desc = "; ".join(f"{a} vs {b}: {msg}" for a, b, msg in overlaps)
            raise WorkspaceError(f"overlapping path ownership detected before dispatch: {desc}")

        worktrees = [
            workspace_manager.create_worker_worktree(
                repo_root=repo_root,
                run_id=run_id,
                task_name=t.task_name,
                base_commit=base_commit,
                allowed_paths=t.allowed_paths,
            )
            for t in tasks
        ]

        intervals: list[tuple[float, float]] = []

        async def _run_one(
            task: ParallelWriteTask,
            wt_idx: int,
        ) -> tuple[ParallelWriteTask, TurnResult, str]:
            wt = worktrees[wt_idx]
            asgn_id = f"par-{run_id}-{task.task_name}-{uuid.uuid4().hex[:6]}"
            att_id = task.attempt_id or f"att-{task.task_name}-{uuid.uuid4().hex[:6]}"
            idem = f"idem-{att_id}"
            self._store.create_assignment(
                assignment_id=asgn_id,
                project_id=project_id,
                run_id=run_id,
                task_name=task.task_name,
                role=Role.WORKER,
                assigned_profile_id=task.profile.profile_id,
                workspace_root=str(wt.worktree_path),
                permission_scope=PermissionScope.WORKSPACE_WRITE,
            )
            self._store.dispatch_attempt(
                attempt_id=att_id,
                project_id=project_id,
                run_id=run_id,
                assignment_id=asgn_id,
                profile_id=task.profile.profile_id,
                model=task.profile.model,
                workspace_root=str(wt.worktree_path),
                permission_scope=PermissionScope.WORKSPACE_WRITE,
                idempotency_key=idem,
                base_commit=base_commit,
            )
            adapter = self._adapters[task.profile.adapter_id]
            req = TurnRequest(
                project_id=project_id,
                run_id=run_id,
                task_id=asgn_id,
                attempt_id=att_id,
                idempotency_key=idem,
                profile=task.profile,
                workspace_root=str(wt.worktree_path),
                permission_scope=PermissionScope.WORKSPACE_WRITE,
                prompt=task.prompt,
                deadline_seconds=task.profile.limits.turn_timeout_seconds,
            )
            t_start = time.monotonic()
            res = await self.execute_turn(adapter, req, resuming=False)
            t_end = time.monotonic()
            intervals.append((t_start, t_end))

            self._store.record_turn_completion(
                project_id=project_id,
                attempt_id=att_id,
                result=res,
                author_role=Role.WORKER,
                author_profile_id=task.profile.profile_id,
            )
            return task, res, att_id

        results = await asyncio.gather(
            *(_run_one(task, idx) for idx, task in enumerate(tasks))
        )

        overlapped = False
        for i in range(len(intervals)):
            s1, e1 = intervals[i]
            for j in range(i + 1, len(intervals)):
                s2, e2 = intervals[j]
                if max(s1, s2) < min(e1, e2):
                    overlapped = True

        completed_evidences: list[WorkerEvidence] = []
        integratable_evidences: list[WorkerEvidence] = []
        incomplete_tasks: list[IncompleteWriteTask] = []
        evidence_notes: list[str] = []
        dissent_notes: list[str] = []
        remaining_decisions: list[str] = []

        for idx, (task, res, att_id) in enumerate(results):
            wt = worktrees[idx]
            if res.status == TurnOutcomeStatus.COMPLETED:
                ev = workspace_manager.collect_worker_evidence(
                    wt,
                    commit_changes=True,
                    test_command=task.test_command,
                )
                completed_evidences.append(ev)
                evidence_notes.append(
                    f"{task.task_name} ({wt.branch_name}): changed "
                    f"{', '.join(ev.changed_files) or 'no files'}"
                )
                if ev.out_of_scope_files:
                    dissent_notes.append(
                        f"{task.task_name} edited out-of-scope paths: "
                        f"{', '.join(ev.out_of_scope_files)}"
                    )
                    remaining_decisions.append(
                        f"Review out-of-scope edits from {task.task_name} before integrating."
                    )
                else:
                    integratable_evidences.append(ev)
            else:
                # Preserve partial files without committing or deleting the worktree
                partial_ev = workspace_manager.collect_worker_evidence(
                    wt,
                    commit_changes=False,
                    test_command=None,
                )
                inc = IncompleteWriteTask(
                    task_name=task.task_name,
                    attempt_id=att_id,
                    status=res.status,
                    worktree_path=wt.worktree_path,
                    branch_name=wt.branch_name,
                    partial_files=partial_ev.changed_files,
                    reason=res.error_message or res.status.value,
                )
                incomplete_tasks.append(inc)
                remaining_decisions.append(
                    f"Incomplete work from {task.task_name} ({res.status.value}) preserved at "
                    f"{wt.worktree_path} (partial files: "
                    f"{', '.join(partial_ev.changed_files) or 'none'})."
                )

        integration: IntegrationResult | None = None
        if integratable_evidences:
            integration = workspace_manager.integrate_branches(
                repo_root=repo_root,
                run_id=run_id,
                base_commit=base_commit,
                worker_evidences=integratable_evidences,
                verify_command=verify_command,
            )
            if integration.status == IntegrationStatus.CONFLICT:
                dissent_notes.append(
                    f"Merge conflict in: {', '.join(integration.conflicting_files)}"
                )
                remaining_decisions.append(
                    "Resolve conflicting changes before merging into user branch: "
                    + ", ".join(integration.conflicting_files)
                )
            elif integration.status == IntegrationStatus.TESTS_FAILED:
                remaining_decisions.append(
                    "Combined integration verification failed "
                    f"(exit {integration.verify_exit_code})."
                )
            else:
                evidence_notes.append(
                    f"Integration worktree ready for review at {integration.integration_worktree} "
                    f"(branch {integration.integration_branch}, status {integration.status.value})."
                )

        contributors = tuple(
            dict.fromkeys([run.lead_profile_id, *(t.profile.profile_id for t in tasks)])
        )
        stop_label = (
            integration.status.value
            if integration is not None
            else ("incomplete" if incomplete_tasks else "skipped")
        )
        recommendation = (
            f"Review integration worktree {integration.integration_worktree} "
            f"(status: {integration.status.value}); original checkout untouched."
            if integration is not None
            else "No branches integrated; inspect incomplete or out-of-scope worker worktrees."
        )
        report = ConsolidatedReport(
            run_id=run_id,
            project_id=project_id,
            objective=run.objective,
            lead_profile_id=run.lead_profile_id,
            contributors=contributors,
            stop_reason=stop_label,
            recommendation=recommendation,
            evidence=tuple(evidence_notes),
            dissent=tuple(dissent_notes),
            remaining_decisions=tuple(remaining_decisions),
        )
        self._reports[(project_id, run_id)] = [report]

        return ParallelEditOutcome(
            base_commit=base_commit,
            overlapped_in_time=overlapped,
            completed_evidences=tuple(completed_evidences),
            incomplete_tasks=tuple(incomplete_tasks),
            integration=integration,
            report=report,
        )

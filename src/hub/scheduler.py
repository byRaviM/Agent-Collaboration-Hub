"""Deterministic bounded scheduler enforcing per-session serialization, concurrency, and budgets."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from hub.adapters.base import AgentAdapter
from hub.contracts import (
    ErrorCategory,
    ModelProfile,
    PermissionScope,
    TurnOutcomeStatus,
    TurnRequest,
    TurnResult,
)
from hub.db import HubStore
from hub.discussion import (
    DiscussionConfig,
    DiscussionEngine,
    DiscussionOutcome,
    StopReason,
)
from hub.report import ConsolidatedReport


class BudgetExceededError(RuntimeError):
    """Raised when a run exceeds its configured delegated request budget."""


@dataclass(frozen=True, slots=True)
class SchedulerConfig:
    """Editable default bounds for concurrency and delegated requests."""

    max_concurrent_workers: int = 2
    max_requests_per_run: int = 20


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

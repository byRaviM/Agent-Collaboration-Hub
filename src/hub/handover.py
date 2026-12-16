"""Leadership handover snapshots, acknowledgement verification, atomic transfer, and attach."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from hub.adapters.base import AgentAdapter
from hub.config import ConfigError
from hub.contracts import (
    ModelProfile,
    PermissionScope,
    TaskStatus,
    TurnOutcomeStatus,
    TurnRequest,
    TurnResult,
)
from hub.db import HubStore, RunRecord, StoreError
from hub.scheduler import HubScheduler


def _extract_pending_questions(messages: Sequence[Any]) -> list[str]:
    pending: list[str] = []
    for m in messages:
        body = str(m.body)
        if (
            body.startswith("[ask_question]")
            or "USER_DECISION_NEEDED:" in body
            or "QUESTION:" in body
        ):
            pending.append(body)
    return pending


class HandoverManager:
    """Coordinates leadership snapshots, acknowledgements, atomic commits, and run attach."""

    def __init__(
        self,
        *,
        store: HubStore,
        scheduler: HubScheduler,
        adapters: Mapping[str, AgentAdapter],
        profiles: Mapping[str, ModelProfile],
    ) -> None:
        self._store = store
        self._scheduler = scheduler
        self._adapters = adapters
        self._profiles = profiles
        self._ack_turns: set[asyncio.Task[TurnResult]] = set()
        # The service loop is the sole writer. Never infer abandonment just from
        # a pending ledger entry: another acknowledged turn may still be live.
        self._interrupted: dict[tuple[str, str], tuple[str, int]] = {}

    def _release_ack(self, turn: asyncio.Task[TurnResult]) -> None:
        self._ack_turns.discard(turn)
        if not turn.cancelled():
            turn.exception()  # Observe late errors even if the caller already timed out.

    async def _await_ack(self, adapter: AgentAdapter, request: TurnRequest) -> TurnResult:
        """Bound queue + execution time without waiting for a provider to accept cancellation."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + request.deadline_seconds
        turn = asyncio.create_task(self._scheduler.execute_turn(adapter, request, resuming=False))
        self._ack_turns.add(turn)
        turn.add_done_callback(self._release_ack)
        try:
            done, _ = await asyncio.wait({turn}, timeout=request.deadline_seconds)
            # A delayed event loop can deliver the result and timer together.
            if not done or loop.time() >= deadline:
                raise TimeoutError("acknowledgement timed out")
            return turn.result()
        finally:
            if not turn.done():
                turn.cancel()

    def build_snapshot(
        self,
        *,
        project_id: str,
        run_id: str,
        to_profile_id: str,
        constraints: Sequence[str] = (),
        branch_references: Sequence[str] = (),
        test_results: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Build a portable handover snapshot from durable store + scheduler state."""
        run = self._store.get_run(project_id, run_id)
        if run is None:
            raise StoreError(f"run {run_id!r} not found in project {project_id!r}")

        decisions = self._store.list_decisions(project_id, run_id=run_id)
        assignments = self._store.list_assignments(project_id, run_id=run_id)
        attempts = [
            a for a in self._store.list_attempts(project_id) if a.run_id == run_id
        ]
        messages = self._store.list_messages(project_id, run_id=run_id)

        running_jobs = [
            {
                "attempt_id": a.attempt_id,
                "assignment_id": a.assignment_id,
                "profile_id": a.profile_id,
                "status": a.status.value,
                "workspace_root": a.workspace_root,
            }
            for a in attempts
            if a.status == TaskStatus.RUNNING
        ]
        owners = [
            {
                "assignment_id": asgn.assignment_id,
                "task_name": asgn.task_name,
                "owner_profile_id": asgn.assigned_profile_id,
                "role": asgn.role.value,
                "status": asgn.status.value,
            }
            for asgn in assignments
        ]
        pending_questions = _extract_pending_questions(messages)
        remaining_budget = max(
            0,
            self._scheduler.max_requests_per_run
            - self._scheduler.request_count(project_id, run_id),
        )

        return {
            "reconstructed": True,
            "project_id": project_id,
            "run_id": run_id,
            "objective": run.objective,
            "constraints": list(constraints),
            "from_lead_profile_id": run.lead_profile_id,
            "to_lead_profile_id": to_profile_id,
            "leadership_generation": run.leadership_generation,
            "decisions": [
                {
                    "decision_id": d.decision_id,
                    "title": d.title,
                    "rationale": d.rationale,
                    "author_profile_id": d.author_profile_id,
                }
                for d in decisions
            ],
            "pending_questions": pending_questions,
            "owners": owners,
            "running_jobs": running_jobs,
            "branch_references": list(branch_references),
            "test_results": list(test_results),
            "remaining_budget": remaining_budget,
        }

    def attach_view(self, *, project_id: str, run_id: str) -> dict[str, Any]:
        """Return portable run state for a newly attached interface without starting work."""
        run = self._store.get_run(project_id, run_id)
        if run is None:
            raise StoreError(f"run {run_id!r} not found in project {project_id!r}")

        decisions = self._store.list_decisions(project_id, run_id=run_id)
        assignments = self._store.list_assignments(project_id, run_id=run_id)
        attempts = [a for a in self._store.list_attempts(project_id) if a.run_id == run_id]
        messages = self._store.list_messages(project_id, run_id=run_id)
        handovers = self._store.list_handovers(project_id, run_id)
        latest_report = self._scheduler.latest_report(project_id, run_id)

        pending_questions = _extract_pending_questions(messages)
        active_work = [
            {
                "attempt_id": a.attempt_id,
                "assignment_id": a.assignment_id,
                "profile_id": a.profile_id,
                "status": a.status.value,
            }
            for a in attempts
            if a.status in (TaskStatus.RUNNING, TaskStatus.QUEUED, TaskStatus.WAITING_INPUT)
        ]

        next_step = (
            "Answer pending questions before dispatching new tasks."
            if pending_questions
            else (
                "Monitor active background work."
                if active_work
                else "Ready for next instruction."
            )
        )
        return {
            "reconstructed": True,
            "run": {
                "run_id": run.run_id,
                "project_id": run.project_id,
                "lead_profile_id": run.lead_profile_id,
                "leadership_generation": run.leadership_generation,
                "objective": run.objective,
                "status": run.status,
                "paused_for_handover": run.paused_for_handover,
            },
            "decisions": [
                {
                    "decision_id": d.decision_id,
                    "title": d.title,
                    "rationale": d.rationale,
                    "author_profile_id": d.author_profile_id,
                }
                for d in decisions
            ],
            "owners": [
                {
                    "assignment_id": a.assignment_id,
                    "task_name": a.task_name,
                    "owner_profile_id": a.assigned_profile_id,
                    "status": a.status.value,
                }
                for a in assignments
            ],
            "active_work": active_work,
            "pending_questions": pending_questions,
            "handovers": [
                {
                    "handover_id": h.handover_id,
                    "from_profile_id": h.from_profile_id,
                    "to_profile_id": h.to_profile_id,
                    "from_generation": h.from_generation,
                    "to_generation": h.to_generation,
                    "status": h.status,
                    "reason": h.reason,
                }
                for h in handovers
            ],
            "latest_report": latest_report.to_dict() if latest_report else None,
            "next_step": next_step,
        }

    async def transfer_leadership(
        self,
        *,
        project_id: str,
        run_id: str,
        to_profile_id: str,
        workspace_root: str,
        idempotency_key: str,
        constraints: Sequence[str] = (),
        branch_references: Sequence[str] = (),
        test_results: Sequence[str] = (),
        ack_attempt_id: str | None = None,
        timeout_seconds: int = 90,
        authorized_run: RunRecord | None = None,
    ) -> dict[str, Any]:
        """Pause assignments, request new-lead acknowledgement, and atomically commit or abort."""
        # An RPC request must not substitute newer leadership for the state
        # against which policy authorized it, even when generation was omitted.
        run = authorized_run if authorized_run is not None else self._store.get_run(
            project_id, run_id
        )
        if run is None or run.project_id != project_id or run.run_id != run_id:
            raise StoreError(f"run {run_id!r} not found in project {project_id!r}")

        target_profile = self._profiles.get(to_profile_id)
        if target_profile is None:
            raise ConfigError(f"unknown target profile {to_profile_id!r}")
        adapter = self._adapters.get(target_profile.adapter_id)
        if adapter is None:
            raise ConfigError(f"adapter {target_profile.adapter_id!r} is not loaded")

        key = (project_id, run_id)
        proposal, created = self._store.create_handover_proposal(
            handover_id=f"ho-{uuid.uuid4().hex[:10]}",
            project_id=project_id,
            run_id=run_id,
            from_profile_id=run.lead_profile_id,
            to_profile_id=to_profile_id,
            from_generation=run.leadership_generation,
            idempotency_key=idempotency_key,
            interrupted_owner=self._interrupted.get(key),
            snapshot=lambda: self.build_snapshot(
                project_id=project_id,
                run_id=run_id,
                to_profile_id=to_profile_id,
                constraints=constraints,
                branch_references=branch_references,
                test_results=test_results,
            ),
        )
        # Clear only after the recovery/admission transaction actually committed.
        self._interrupted.pop(key, None)
        snapshot = proposal.snapshot
        if not created:
            latest_run = self._store.get_run(project_id, run_id)
            assert latest_run is not None
            return {
                "handover_id": proposal.handover_id,
                "status": proposal.status,
                "deduplicated": True,
                "lead_profile_id": latest_run.lead_profile_id,
                "leadership_generation": latest_run.leadership_generation,
                "snapshot": proposal.snapshot,
                "ack_message": proposal.ack_message,
                "reason": proposal.reason,
            }

        # Ask proposed lead to acknowledge the reconstructed handover snapshot
        ack_id = ack_attempt_id or f"ho-ack-{uuid.uuid4().hex[:8]}"
        ack_prompt = (
            "You are being asked to assume leadership of an active run via a reconstructed "
            "handover snapshot (private reasoning from prior sessions was not transferred).\n\n"
            f"Handover snapshot JSON:\n{json.dumps(snapshot, indent=2)}\n\n"
            "If you accept leadership and acknowledge the active jobs and constraints, reply "
            "with `ACK:` and a brief confirmation. Otherwise start with `REJECT:` and explain."
        )
        reason: str | None = None
        cancelled: asyncio.CancelledError | None = None
        try:
            ack_req = TurnRequest(
                project_id=project_id,
                run_id=run_id,
                task_id=proposal.handover_id,
                attempt_id=ack_id,
                idempotency_key=f"idem-{ack_id}",
                profile=target_profile,
                workspace_root=workspace_root,
                permission_scope=PermissionScope.READ_ONLY,
                prompt=ack_prompt,
                deadline_seconds=timeout_seconds,
            )
            ack_res = await self._await_ack(adapter, ack_req)
        except asyncio.CancelledError as exc:
            cancelled = exc
            reason = "acknowledgement cancelled"
        except Exception as exc:
            reason = f"acknowledgement error: {exc}"
        else:
            answer = ack_res.answer.strip()
            prefix, _, confirmation = answer.partition(":")
            if ack_res.status != TurnOutcomeStatus.COMPLETED:
                reason = ack_res.error_message or f"proposed lead returned {ack_res.status.value}"
            elif answer.upper().startswith("REJECT:"):
                reason = answer
            elif prefix != "ACK" or not confirmation.strip():
                reason = "expected ACK: followed by a non-empty confirmation"

        try:
            if reason is not None:
                final = self._store.abort_handover(
                    project_id=project_id,
                    run_id=run_id,
                    handover_id=proposal.handover_id,
                    reason=reason,
                )
            else:
                final = self._store.commit_handover_atomic(
                    project_id=project_id,
                    run_id=run_id,
                    handover_id=proposal.handover_id,
                    expected_from_generation=proposal.from_generation,
                    to_profile_id=to_profile_id,
                    ack_message=answer,
                )
        except sqlite3.Error as exc:
            # The database may still be locked. Remember only the failed owner,
            # not the ACK, so the next request can interrupt but never reapply it.
            self._interrupted[key] = (proposal.handover_id, proposal.from_generation)
            if cancelled is not None:
                raise cancelled from exc
            raise StoreError(
                f"handover finalization failed: {exc}; retry the same idempotency key "
                "after storage recovers to reconcile the pause"
            ) from exc
        if cancelled is not None:
            raise cancelled
        return {
            "handover_id": proposal.handover_id,
            "status": "failed" if reason is not None else "committed",
            "deduplicated": False,
            "lead_profile_id": final.lead_profile_id,
            "leadership_generation": final.leadership_generation,
            "snapshot": snapshot,
            **({"reason": reason} if reason is not None else {"ack_message": answer}),
        }

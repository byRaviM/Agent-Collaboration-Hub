"""Offline tests for HubScheduler session serialization, budgets, role reversal, and reporting."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from hub.contracts import (
    BillingMode,
    ModelProfile,
    PermissionScope,
    ProfileLimits,
    TurnOutcomeStatus,
    TurnRequest,
)
from hub.db import HubStore
from hub.discussion import DiscussionConfig, StopReason
from hub.scheduler import BudgetExceededError, HubScheduler, SchedulerConfig
from hub.service import connect_or_start_service
from tests.fakes.adapter import FakeAdapter, FakeTurnSpec


def _pair_profiles() -> tuple[ModelProfile, ModelProfile]:
    alpha = ModelProfile(
        profile_id="alpha-prof",
        adapter_id="alpha",
        model="alpha-m1",
        reasoning_effort="low",
        billing_mode=BillingMode.SUBSCRIPTION,
        limits=ProfileLimits(max_discussion_rounds=3),
    )
    beta = ModelProfile(
        profile_id="beta-prof",
        adapter_id="beta",
        model="beta-m1",
        reasoning_effort="low",
        billing_mode=BillingMode.SUBSCRIPTION,
        limits=ProfileLimits(max_discussion_rounds=3),
    )
    return alpha, beta


async def test_scheduler_serializes_same_session_and_caps_concurrency(tmp_path: Path) -> None:
    db_path = tmp_path / "sched.sqlite"
    root = tmp_path / "repo"
    root.mkdir()
    alpha_prof, _ = _pair_profiles()

    alpha = FakeAdapter(adapter_id="alpha", available_models=("alpha-m1",))
    alpha.queue_outcome("s1", FakeTurnSpec(mode="slow", delay_seconds=0.2, answer="one"))
    alpha.queue_outcome("s2", FakeTurnSpec(mode="slow", delay_seconds=0.2, answer="two"))

    with HubStore(db_path) as store:
        scheduler = HubScheduler(
            store=store,
            adapters={"alpha": alpha},
            config=SchedulerConfig(max_concurrent_workers=2, max_requests_per_run=10),
        )
        first = await scheduler.execute_turn(
            alpha,
            TurnRequest(
                project_id="p1",
                run_id="r1",
                task_id="t1",
                attempt_id="init",
                idempotency_key="init",
                profile=alpha_prof,
                workspace_root=str(root),
                permission_scope=PermissionScope.READ_ONLY,
                prompt="start",
            ),
            resuming=False,
        )
        assert first.session_ref is not None

        t0 = time.monotonic()
        r1, r2 = await asyncio.gather(
            scheduler.execute_turn(
                alpha,
                TurnRequest(
                    project_id="p1",
                    run_id="r1",
                    task_id="t1",
                    attempt_id="s1",
                    idempotency_key="s1",
                    profile=alpha_prof,
                    workspace_root=str(root),
                    permission_scope=PermissionScope.READ_ONLY,
                    prompt="first",
                    session_ref=first.session_ref,
                ),
                resuming=True,
            ),
            scheduler.execute_turn(
                alpha,
                TurnRequest(
                    project_id="p1",
                    run_id="r1",
                    task_id="t1",
                    attempt_id="s2",
                    idempotency_key="s2",
                    profile=alpha_prof,
                    workspace_root=str(root),
                    permission_scope=PermissionScope.READ_ONLY,
                    prompt="second",
                    session_ref=first.session_ref,
                ),
                resuming=True,
            ),
        )
        elapsed = time.monotonic() - t0
        assert r1.status == TurnOutcomeStatus.COMPLETED
        assert r2.status == TurnOutcomeStatus.COMPLETED
        # Serialized on the same session: 0.2s + 0.2s >= 0.35s
        assert elapsed >= 0.35


async def test_scheduler_counts_retries_against_budget_and_stops_cleanly(tmp_path: Path) -> None:
    db_path = tmp_path / "budget.sqlite"
    root = tmp_path / "repo"
    root.mkdir()
    alpha_prof, _ = _pair_profiles()
    alpha = FakeAdapter(adapter_id="alpha", available_models=("alpha-m1",))

    with HubStore(db_path) as store:
        scheduler = HubScheduler(
            store=store,
            adapters={"alpha": alpha},
            config=SchedulerConfig(max_concurrent_workers=2, max_requests_per_run=2),
        )
        for i in range(2):
            res = await scheduler.execute_turn(
                alpha,
                TurnRequest(
                    project_id="p1",
                    run_id="r-budget",
                    task_id="t1",
                    attempt_id=f"a-{i}",
                    idempotency_key=f"k-{i}",
                    profile=alpha_prof,
                    workspace_root=str(root),
                    permission_scope=PermissionScope.READ_ONLY,
                    prompt=f"try {i}",
                ),
                resuming=False,
            )
            assert res.status == TurnOutcomeStatus.COMPLETED

        assert scheduler.request_count("p1", "r-budget") == 2

        with pytest.raises(BudgetExceededError):
            await scheduler.execute_turn(
                alpha,
                TurnRequest(
                    project_id="p1",
                    run_id="r-budget",
                    task_id="t1",
                    attempt_id="a-3",
                    idempotency_key="k-3",
                    profile=alpha_prof,
                    workspace_root=str(root),
                    permission_scope=PermissionScope.READ_ONLY,
                    prompt="over budget",
                ),
                resuming=False,
            )


async def test_role_reversal_produces_single_consolidated_report_each_direction(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "reverse.sqlite"
    root = tmp_path / "repo"
    root.mkdir()
    alpha_prof, beta_prof = _pair_profiles()

    alpha = FakeAdapter(adapter_id="alpha", available_models=("alpha-m1",))
    beta = FakeAdapter(adapter_id="beta", available_models=("beta-m1",))

    # Direction 1: alpha leads, beta reviews (2 follow-ups)
    beta.queue_outcome("dir1-rev-1", FakeTurnSpec(answer="FINDING: Both tasks edit scheduler.py."))
    alpha.queue_outcome(
        "dir1-lead-1",
        FakeTurnSpec(answer="CHALLENGE: What about separate branches?"),
    )
    beta.queue_outcome(
        "dir1-rev-2",
        FakeTurnSpec(answer="QUESTION: Do edits touch the same function?"),
    )
    alpha.queue_outcome("dir1-lead-2", FakeTurnSpec(answer="ANSWER: Yes, dispatch()."))
    beta.queue_outcome("dir1-rev-3", FakeTurnSpec(answer="AGREED: Serialize both tasks."))
    alpha.queue_outcome("dir1-lead-final", FakeTurnSpec(answer="RECOMMENDATION: Serialize tasks."))

    # Direction 2: beta leads, alpha reviews (2 follow-ups)
    alpha.queue_outcome("dir2-rev-1", FakeTurnSpec(answer="FINDING: Both tasks edit scheduler.py."))
    beta.queue_outcome("dir2-lead-1", FakeTurnSpec(answer="CHALLENGE: Can worktrees isolate them?"))
    alpha.queue_outcome("dir2-rev-2", FakeTurnSpec(answer="QUESTION: Same lines in dispatch()?"))
    beta.queue_outcome("dir2-lead-2", FakeTurnSpec(answer="ANSWER: Yes, overlapping lines."))
    alpha.queue_outcome("dir2-rev-3", FakeTurnSpec(answer="AGREED: Run sequentially."))
    beta.queue_outcome("dir2-lead-final", FakeTurnSpec(answer="RECOMMENDATION: Run sequentially."))

    with HubStore(db_path) as store:
        store.register_project(project_id="p1", name="P1", canonical_root=str(root), trusted=True)
        store.upsert_profile(alpha_prof)
        store.upsert_profile(beta_prof)
        store.create_run(
            run_id="run-dir1",
            project_id="p1",
            config_revision=1,
            lead_profile_id=alpha_prof.profile_id,
            objective="Direction 1 consult",
        )
        store.create_run(
            run_id="run-dir2",
            project_id="p1",
            config_revision=1,
            lead_profile_id=beta_prof.profile_id,
            objective="Direction 2 consult",
        )

        scheduler = HubScheduler(
            store=store,
            adapters={"alpha": alpha, "beta": beta},
        )
        out1 = await scheduler.run_consult_discussion(
            project_id="p1",
            run_id="run-dir1",
            task_name="conflict-review",
            lead_profile=alpha_prof,
            reviewer_profile=beta_prof,
            workspace_root=str(root),
            permission_scope=PermissionScope.READ_ONLY,
            objective="Evaluate concurrent edits to scheduler.py",
            constraints=("Task 1 edits scheduler.py", "Task 2 edits scheduler.py"),
            config=DiscussionConfig(max_rounds=3, attempt_prefix="dir1"),
        )
        out2 = await scheduler.run_consult_discussion(
            project_id="p1",
            run_id="run-dir2",
            task_name="conflict-review",
            lead_profile=beta_prof,
            reviewer_profile=alpha_prof,
            workspace_root=str(root),
            permission_scope=PermissionScope.READ_ONLY,
            objective="Evaluate concurrent edits to scheduler.py",
            constraints=("Task 1 edits scheduler.py", "Task 2 edits scheduler.py"),
            config=DiscussionConfig(max_rounds=3, attempt_prefix="dir2"),
        )

        assert out1.stop_reason == StopReason.AGREED
        assert out2.stop_reason == StopReason.AGREED
        assert len(set(out1.reviewer_session_ids)) == 1
        assert len(set(out2.reviewer_session_ids)) == 1
        assert out1.report.lead_profile_id == "alpha-prof"
        assert out2.report.lead_profile_id == "beta-prof"
        # Exactly one user-facing consolidated report stored per run
        assert len(scheduler.reports_for_run("p1", "run-dir1")) == 1
        assert len(scheduler.reports_for_run("p1", "run-dir2")) == 1


def test_service_run_discussion_and_export_report_integration(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()

    fake = FakeAdapter()
    fake.queue_outcome("svc-disc-rev-1", FakeTurnSpec(answer="AGREED: Looks solid."))
    fake.queue_outcome(
        "svc-disc-lead-final",
        FakeTurnSpec(answer="RECOMMENDATION: Proceed with the plan."),
    )

    client, service = connect_or_start_service(
        state_dir,
        adapter_factory=lambda: {"fake": fake},
    )
    assert service is not None
    try:
        client.register_project(project_id="p1", name="P1", root_path=str(proj_dir), trusted=True)
        client.open_run(
            run_id="r1",
            project_id="p1",
            lead_profile_id="fake-lead",
            objective="Service discussion test",
        )
        res = client.run_discussion(
            project_id="p1",
            run_id="r1",
            reviewer_profile_id="fake-reviewer",
            task_name="review-1",
            objective="Check design",
            constraints=["No silent API fallback"],
            max_rounds=2,
            attempt_prefix="svc-disc",
        )
        assert res["stop_reason"] == "agreed"
        assert "Proceed with the plan" in res["report"]["recommendation"]

        exported = client.export_report(project_id="p1", run_id="r1")
        assert exported["consolidated_report"]["stop_reason"] == "agreed"
        assert "Recommendation" in exported["markdown"]
    finally:
        client.close()
        service.stop()

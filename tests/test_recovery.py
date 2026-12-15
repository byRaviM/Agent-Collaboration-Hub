"""Tests for service restart recovery during leadership transfer and active writes."""

from __future__ import annotations

from pathlib import Path

from hub.contracts import (
    BillingMode,
    ModelProfile,
    PermissionScope,
    ProfileLimits,
    Role,
    TaskStatus,
)
from hub.db import HubStore
from hub.service import connect_or_start_service
from tests.fakes.adapter import FakeAdapter


def _profiles() -> list[ModelProfile]:
    return [
        ModelProfile(
            profile_id="lead-1",
            adapter_id="fake",
            model="fake-model-a",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
        ModelProfile(
            profile_id="lead-2",
            adapter_id="fake",
            model="fake-model-b",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
    ]


def test_restart_during_handover_and_active_write_recovers_safely_without_replay(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    db_path = state_dir / "hub.sqlite"
    profs = _profiles()

    # Simulate an abrupt crash mid-handover AND mid-workspace-write by writing in-flight DB rows
    with HubStore(db_path) as store:
        store.register_project(
            project_id="p1",
            name="P1",
            canonical_root=str(proj_dir),
            trusted=True,
        )
        for p in profs:
            store.upsert_profile(p)
        store.create_run(
            run_id="r-crash",
            project_id="p1",
            config_revision=1,
            lead_profile_id="lead-1",
            objective="Recover cleanly after crash",
        )
        store.create_assignment(
            assignment_id="asgn-write",
            project_id="p1",
            run_id="r-crash",
            task_name="edit-file",
            role=Role.WORKER,
            assigned_profile_id="lead-2",
            workspace_root=str(proj_dir),
            permission_scope=PermissionScope.WORKSPACE_WRITE,
        )
        store.dispatch_attempt(
            attempt_id="att-uncertain-write",
            project_id="p1",
            run_id="r-crash",
            assignment_id="asgn-write",
            profile_id="lead-2",
            model="fake-model-b",
            workspace_root=str(proj_dir),
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            idempotency_key="idem-write-1",
        )
        # Mid-handover proposal pauses new assignments
        store.create_handover_proposal(
            handover_id="ho-mid-crash",
            project_id="p1",
            run_id="r-crash",
            from_profile_id="lead-1",
            to_profile_id="lead-2",
            from_generation=1,
            idempotency_key="ho-idem-crash",
            snapshot={"objective": "Recover cleanly after crash"},
        )
        run_before = store.get_run("p1", "r-crash")
        assert run_before is not None and run_before.paused_for_handover is True

    # Start a fresh HubService on the same state_dir -> automatic reconciliation must run!
    client, service = connect_or_start_service(
        state_dir,
        adapter_factory=lambda: {"fake": FakeAdapter()},
        profiles=profs,
    )
    assert service is not None
    try:
        # 1. Exactly one authoritative lead retained (lead-1, gen 1), unpaused
        run_after = service.store.get_run("p1", "r-crash")
        assert run_after is not None
        assert run_after.lead_profile_id == "lead-1"
        assert run_after.leadership_generation == 1
        assert run_after.paused_for_handover is False

        handovers = service.store.list_handovers("p1", "r-crash")
        assert len(handovers) == 1
        assert handovers[0].status == "interrupted"

        # 2. Uncertain active write marked INTERRUPTED, never silently replayed
        att_after = service.store.get_attempt("p1", "att-uncertain-write")
        assert att_after is not None
        assert att_after.status == TaskStatus.INTERRUPTED

        # Re-dispatching the same idempotency_key returns existing interrupted record (no replay)
        replayed, created = service.store.dispatch_attempt(
            attempt_id="att-replay-attempt",
            project_id="p1",
            run_id="r-crash",
            assignment_id="asgn-write",
            profile_id="lead-2",
            model="fake-model-b",
            workspace_root=str(proj_dir),
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            idempotency_key="idem-write-1",
        )
        assert created is False
        assert replayed.attempt_id == "att-uncertain-write"
        assert replayed.status == TaskStatus.INTERRUPTED
    finally:
        client.close()
        service.stop()

"""Tests for SQLite durable store, migrations, project isolation, and idempotency."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hub.contracts import (
    ArtifactRef,
    ModelProfile,
    PermissionScope,
    Role,
    TaskStatus,
    TurnRequest,
    UsageMetrics,
)
from hub.db import HubStore, StoreError
from tests.fakes.adapter import FakeAdapter, FakeTurnSpec


def _seed_project(
    store: HubStore,
    *,
    project_id: str,
    root: Path,
    run_id: str,
    assignment_id: str,
    task_name: str = "review-architecture",
    profile: ModelProfile | None = None,
) -> ModelProfile:
    prof = profile or ModelProfile(
        profile_id="fake-fast",
        adapter_id="fake",
        model="fake-model-a",
        reasoning_effort="low",
    )
    store.register_project(
        project_id=project_id,
        name=f"Project {project_id}",
        canonical_root=str(root),
    )
    store.upsert_profile(prof)
    store.create_run(
        run_id=run_id,
        project_id=project_id,
        config_revision=1,
        lead_profile_id=prof.profile_id,
        objective=f"Objective for {project_id}",
    )
    store.create_assignment(
        assignment_id=assignment_id,
        project_id=project_id,
        run_id=run_id,
        task_name=task_name,
        role=Role.REVIEWER,
        assigned_profile_id=prof.profile_id,
        workspace_root=str(root),
        permission_scope=PermissionScope.READ_ONLY,
    )
    return prof


async def test_two_projects_with_identical_task_names_stay_isolated(tmp_path: Path) -> None:
    db_path = tmp_path / "hub.sqlite"
    root_a = tmp_path / "proj-a"
    root_b = tmp_path / "proj-b"
    root_a.mkdir()
    root_b.mkdir()

    adapter = FakeAdapter()

    with HubStore(db_path) as store:
        prof = _seed_project(
            store,
            project_id="proj-a",
            root=root_a,
            run_id="run-a",
            assignment_id="asgn-a",
            task_name="review-architecture",
        )
        _seed_project(
            store,
            project_id="proj-b",
            root=root_b,
            run_id="run-b",
            assignment_id="asgn-b",
            task_name="review-architecture",
            profile=prof,
        )

        # Cross-project dispatch referencing proj-b's run from proj-a must fail
        with pytest.raises(StoreError):
            store.dispatch_attempt(
                attempt_id="att-bad",
                project_id="proj-a",
                run_id="run-b",
                assignment_id="asgn-a",
                profile_id=prof.profile_id,
                model=prof.model,
                workspace_root=str(root_a),
                permission_scope=PermissionScope.READ_ONLY,
                idempotency_key="idem-bad",
            )

        att_a, created_a = store.dispatch_attempt(
            attempt_id="att-a",
            project_id="proj-a",
            run_id="run-a",
            assignment_id="asgn-a",
            profile_id=prof.profile_id,
            model=prof.model,
            workspace_root=str(root_a),
            permission_scope=PermissionScope.READ_ONLY,
            idempotency_key="shared-idem",
        )
        att_b, created_b = store.dispatch_attempt(
            attempt_id="att-b",
            project_id="proj-b",
            run_id="run-b",
            assignment_id="asgn-b",
            profile_id=prof.profile_id,
            model=prof.model,
            workspace_root=str(root_b),
            permission_scope=PermissionScope.READ_ONLY,
            idempotency_key="shared-idem",
        )
        assert created_a is True and created_b is True
        assert att_a.attempt_id != att_b.attempt_id

        adapter.queue_outcome(
            "att-a",
            FakeTurnSpec(answer="Findings for A only"),
        )
        adapter.queue_outcome(
            "att-b",
            FakeTurnSpec(answer="Findings for B only"),
        )

        res_a = await adapter.start_turn(
            TurnRequest(
                project_id="proj-a",
                run_id="run-a",
                task_id="asgn-a",
                attempt_id="att-a",
                idempotency_key="shared-idem",
                profile=prof,
                workspace_root=str(root_a),
                permission_scope=PermissionScope.READ_ONLY,
                prompt="Review A",
            )
        )
        res_a.artifacts.append(ArtifactRef(path="notes-a.md", kind="report"))

        res_b = await adapter.start_turn(
            TurnRequest(
                project_id="proj-b",
                run_id="run-b",
                task_id="asgn-b",
                attempt_id="att-b",
                idempotency_key="shared-idem",
                profile=prof,
                workspace_root=str(root_b),
                permission_scope=PermissionScope.READ_ONLY,
                prompt="Review B",
            )
        )
        res_b.artifacts.append(ArtifactRef(path="notes-b.md", kind="report"))

        store.record_turn_completion(
            project_id="proj-a",
            attempt_id="att-a",
            result=res_a,
            author_role=Role.REVIEWER,
            author_profile_id=prof.profile_id,
        )
        store.record_turn_completion(
            project_id="proj-b",
            attempt_id="att-b",
            result=res_b,
            author_role=Role.REVIEWER,
            author_profile_id=prof.profile_id,
        )

        assert [a.assignment_id for a in store.list_assignments("proj-a")] == ["asgn-a"]
        assert [a.assignment_id for a in store.list_assignments("proj-b")] == ["asgn-b"]
        assert [a.attempt_id for a in store.list_attempts("proj-a")] == ["att-a"]
        assert [a.attempt_id for a in store.list_attempts("proj-b")] == ["att-b"]
        assert [s.native_session_id for s in store.list_sessions("proj-a")] == [
            res_a.session_ref.native_session_id
        ]
        assert [s.native_session_id for s in store.list_sessions("proj-b")] == [
            res_b.session_ref.native_session_id
        ]
        assert [m.body for m in store.list_messages("proj-a")] == ["Findings for A only"]
        assert [m.body for m in store.list_messages("proj-b")] == ["Findings for B only"]
        assert [art.path for art in store.list_artifacts("proj-a")] == ["notes-a.md"]
        assert [art.path for art in store.list_artifacts("proj-b")] == ["notes-b.md"]
        assert all(ev.attempt_id == "att-a" for ev in store.list_events("proj-a"))
        assert all(ev.attempt_id == "att-b" for ev in store.list_events("proj-b"))


async def test_persists_turn_and_keeps_schema_unchanged_after_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "persist.sqlite"
    root = tmp_path / "repo"
    root.mkdir()
    adapter = FakeAdapter()

    with HubStore(db_path) as store:
        assert store.foreign_keys_enabled() is True
        initial_schema = store.schema_snapshot()
        prof = _seed_project(
            store,
            project_id="proj-1",
            root=root,
            run_id="run-1",
            assignment_id="asgn-1",
        )
        store.dispatch_attempt(
            attempt_id="att-1",
            project_id="proj-1",
            run_id="run-1",
            assignment_id="asgn-1",
            profile_id=prof.profile_id,
            model=prof.model,
            workspace_root=str(root),
            permission_scope=PermissionScope.READ_ONLY,
            idempotency_key="k-1",
        )
        adapter.queue_outcome(
            "att-1",
            FakeTurnSpec(
                answer="Verified report",
                usage=UsageMetrics(input_tokens=120, output_tokens=30, total_tokens=150),
            ),
        )
        result = await adapter.start_turn(
            TurnRequest(
                project_id="proj-1",
                run_id="run-1",
                task_id="asgn-1",
                attempt_id="att-1",
                idempotency_key="k-1",
                profile=prof,
                workspace_root=str(root),
                permission_scope=PermissionScope.READ_ONLY,
                prompt="Run review",
            )
        )
        store.record_turn_completion(
            project_id="proj-1",
            attempt_id="att-1",
            result=result,
            author_role=Role.REVIEWER,
            author_profile_id=prof.profile_id,
        )
        original_events = [(ev.event_id, ev.kind, ev.message) for ev in store.list_events("proj-1")]

    # Reopen on a fresh HubStore instance
    with HubStore(db_path) as reopened:
        assert reopened.foreign_keys_enabled() is True
        assert reopened.schema_snapshot() == initial_schema

        attempts = reopened.list_attempts("proj-1")
        assert len(attempts) == 1
        assert attempts[0].status == TaskStatus.COMPLETED
        assert attempts[0].answer == "Verified report"
        assert attempts[0].native_session_id == result.session_ref.native_session_id
        assert attempts[0].usage.total_tokens == 150
        assert attempts[0].usage.thinking_tokens is None

        reopened_events = [
            (ev.event_id, ev.kind, ev.message) for ev in reopened.list_events("proj-1")
        ]
        assert reopened_events == original_events
        assert [ev[1] for ev in reopened_events] == [
            "turn.started",
            "message.delta",
            "turn.completed",
        ]


def test_concurrent_duplicate_idempotency_race_creates_one_attempt(tmp_path: Path) -> None:
    db_path = tmp_path / "race.sqlite"
    root = tmp_path / "repo"
    root.mkdir()

    with HubStore(db_path) as store:
        prof = _seed_project(
            store,
            project_id="proj-race",
            root=root,
            run_id="run-race",
            assignment_id="asgn-race",
        )

    barrier = threading.Barrier(2)

    def _worker(attempt_id: str) -> tuple[str, bool]:
        with HubStore(db_path) as local_store:
            barrier.wait(timeout=5)
            attempt, created = local_store.dispatch_attempt(
                attempt_id=attempt_id,
                project_id="proj-race",
                run_id="run-race",
                assignment_id="asgn-race",
                profile_id=prof.profile_id,
                model=prof.model,
                workspace_root=str(root),
                permission_scope=PermissionScope.READ_ONLY,
                idempotency_key="same-key-001",
            )
            return attempt.attempt_id, created

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker, "att-race-1")
        f2 = pool.submit(_worker, "att-race-2")
        id1, created1 = f1.result(timeout=10)
        id2, created2 = f2.result(timeout=10)

    assert id1 == id2
    assert sorted([created1, created2]) == [False, True]

    with HubStore(db_path) as store:
        attempts = store.list_attempts("proj-race")
        assert len(attempts) == 1
        assert attempts[0].attempt_id == id1

        # Also enforce single active WORKSPACE_WRITE attempt per workspace_root
        store.create_assignment(
            assignment_id="asgn-w1",
            project_id="proj-race",
            run_id="run-race",
            task_name="edit-1",
            role=Role.WORKER,
            assigned_profile_id=prof.profile_id,
            workspace_root=str(root),
            permission_scope=PermissionScope.WORKSPACE_WRITE,
        )
        store.create_assignment(
            assignment_id="asgn-w2",
            project_id="proj-race",
            run_id="run-race",
            task_name="edit-2",
            role=Role.WORKER,
            assigned_profile_id=prof.profile_id,
            workspace_root=str(root),
            permission_scope=PermissionScope.WORKSPACE_WRITE,
        )
        store.dispatch_attempt(
            attempt_id="att-w1",
            project_id="proj-race",
            run_id="run-race",
            assignment_id="asgn-w1",
            profile_id=prof.profile_id,
            model=prof.model,
            workspace_root=str(root),
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            idempotency_key="w1",
        )
        with pytest.raises(StoreError, match="active writer"):
            store.dispatch_attempt(
                attempt_id="att-w2",
                project_id="proj-race",
                run_id="run-race",
                assignment_id="asgn-w2",
                profile_id=prof.profile_id,
                model=prof.model,
                workspace_root=str(root),
                permission_scope=PermissionScope.WORKSPACE_WRITE,
                idempotency_key="w2",
            )

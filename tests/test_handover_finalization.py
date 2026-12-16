"""Offline regression tests for interrupted handover finalization and ownership."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from hub.contracts import PermissionScope, Role, TurnOutcomeStatus, TurnRequest, TurnResult
from hub.db import HubStore, StoreError
from hub.handover import HandoverManager
from hub.service import RpcError, connect_or_start_service
from tests.fakes.adapter import FakeAdapter
from tests.test_handover import _transfer, handover_setup  # noqa: F401


@pytest.mark.parametrize("reply", ["ACK: Ready", "REJECT: Later"])
def test_locked_terminal_write_recovers_on_retry_without_redispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reply: str,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    adapter = FakeAdapter()
    calls = []

    with closing(sqlite3.connect(state / "hub.sqlite", check_same_thread=False)) as writer:

        async def hold_lock(request: TurnRequest) -> TurnResult:
            calls.append(request.attempt_id)
            if len(calls) == 1:
                writer.execute("BEGIN IMMEDIATE")
                return TurnResult(status=TurnOutcomeStatus.COMPLETED, answer=reply)
            return TurnResult(status=TurnOutcomeStatus.COMPLETED, answer="ACK: Retry")

        monkeypatch.setattr(adapter, "start_turn", hold_lock)
        client, service = connect_or_start_service(state, adapter_factory=lambda: {"fake": adapter})
        assert service is not None
        try:
            client.register_project(project_id="p", name="P", root_path=str(tmp_path), trusted=True)
            client.open_run(
                project_id="p", run_id="r", lead_profile_id="fake-lead", objective="Test"
            )
            service.store._conn.execute("PRAGMA busy_timeout = 30")

            def transfer(key: str) -> dict:
                return client.transfer_leadership(
                    project_id="p",
                    run_id="r",
                    to_profile_id="fake-reviewer",
                    idempotency_key=key,
                    ack_attempt_id=f"ack-{key}",
                )

            with pytest.raises(RpcError, match="locked.*retry the same idempotency key"):
                transfer("first")
            with pytest.raises(RpcError, match="locked"):
                transfer("first")
            writer.rollback()
            replay = transfer("first")
            assert replay["deduplicated"] and replay["status"] == "interrupted"
            assert replay["leadership_generation"] == 1
            assert not client.attach_run(project_id="p", run_id="r")["run"]["paused_for_handover"]
            assert transfer("fresh")["leadership_generation"] == 2
            assert transfer("first")["status"] == "interrupted"
            assert transfer("fresh")["deduplicated"]
            assert calls == ["ack-first", "ack-fresh"]
            assert len(service.store.list_decisions("p", run_id="r")) == 1
        finally:
            writer.rollback()
            client.close()
            service.stop()


async def test_cancelled_write_and_concurrent_retries_keep_new_owner_paused(
    tmp_path: Path,
    handover_setup: tuple[HubStore, HandoverManager, FakeAdapter],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, manager, adapter = handover_setup
    store._conn.execute("PRAGMA busy_timeout = 30")
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def hold(request: TurnRequest) -> TurnResult:
        calls.append(request.attempt_id)
        started.set()
        await release.wait()
        return TurnResult(status=TurnOutcomeStatus.COMPLETED, answer="ACK: Ready")

    monkeypatch.setattr(adapter, "start_turn", hold)
    old = asyncio.create_task(_transfer(manager, tmp_path, "old"))
    await asyncio.wait_for(started.wait(), timeout=3)
    with closing(sqlite3.connect(tmp_path / "handover.sqlite")) as writer:
        writer.execute("BEGIN IMMEDIATE")
        old.cancel()
        with pytest.raises(asyncio.CancelledError):
            await old

    started.clear()
    fresh = asyncio.create_task(_transfer(manager, tmp_path, "fresh"))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        retries = await asyncio.gather(
            _transfer(manager, tmp_path, "old"),
            _transfer(manager, tmp_path, "fresh"),
            _transfer(manager, tmp_path, "competitor"),
            return_exceptions=True,
        )
        assert retries[0]["status"] == "interrupted" and retries[0]["deduplicated"]
        assert retries[1]["status"] == "proposed" and retries[1]["deduplicated"]
        assert isinstance(retries[2], StoreError) and "already pending" in str(retries[2])
        assert store.get_run("p1", "r1").paused_for_handover
        assert calls == ["ack-old", "ack-fresh"]
    finally:
        release.set()
        result = await fresh
    assert result["status"] == "committed" and result["leadership_generation"] == 2
    assert len(store.list_decisions("p1", run_id="r1")) == 1


@pytest.mark.parametrize("failure", ["ABORT, 'decision unavailable'", "IGNORE"])
async def test_lost_decision_rolls_back_lead_and_recovery_cannot_abort_a_new_owner(
    tmp_path: Path,
    failure: str,
    handover_setup: tuple[HubStore, HandoverManager, FakeAdapter],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, manager, adapter = handover_setup

    async def accept(request: TurnRequest) -> TurnResult:
        return TurnResult(status=TurnOutcomeStatus.COMPLETED, answer="ACK: Ready")

    monkeypatch.setattr(adapter, "start_turn", accept)
    store._conn.execute(
        "CREATE TEMP TRIGGER fail_decision BEFORE INSERT ON decisions "
        f"BEGIN SELECT RAISE({failure}); END"
    )
    with pytest.raises(StoreError, match="decision"):
        await _transfer(manager, tmp_path, "old")
    original = store.get_run("p1", "r1")
    assert original.leadership_generation == 1 and original.lead_profile_id == "lead-a"
    assert not store.list_decisions("p1", run_id="r1")
    (old,) = store.list_handovers("p1", "r1")
    store.reconcile_after_restart()
    store.create_handover_proposal(
        handover_id="new-proposal",
        project_id="p1",
        run_id="r1",
        from_profile_id="lead-a",
        to_profile_id="lead-b",
        from_generation=1,
        idempotency_key="new",
        snapshot={},
    )
    assert (await _transfer(manager, tmp_path, "old"))["status"] == "interrupted"
    with pytest.raises(StoreError):
        store.abort_handover(
            project_id="p1", run_id="r1", handover_id=old.handover_id, reason="late"
        )
    with pytest.raises(StoreError):
        store.commit_handover_atomic(
            project_id="p1",
            run_id="r1",
            handover_id=old.handover_id,
            expected_from_generation=1,
            to_profile_id="lead-b",
            ack_message="ACK: late",
        )
    assert store.get_run("p1", "r1").paused_for_handover
    assert (await _transfer(manager, tmp_path, "new"))["status"] == "proposed"


async def test_assignment_admitted_before_pause_is_in_the_acknowledged_snapshot(
    tmp_path: Path,
    handover_setup: tuple[HubStore, HandoverManager, FakeAdapter],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, manager, adapter = handover_setup
    propose = store.create_handover_proposal

    def admit_assignment_first(**kwargs):
        # A concurrent service request wins the writer lock just before proposal admission.
        with HubStore(tmp_path / "handover.sqlite") as other:
            other.create_assignment(
                project_id="p1",
                run_id="r1",
                assignment_id="a",
                task_name="Review",
                role=Role.WORKER,
                assigned_profile_id="rev-a",
                workspace_root=str(tmp_path),
                permission_scope=PermissionScope.READ_ONLY,
            )
            other.dispatch_attempt(
                project_id="p1",
                run_id="r1",
                assignment_id="a",
                attempt_id="worker-1",
                profile_id="rev-a",
                model="model-a2",
                workspace_root=str(tmp_path),
                permission_scope=PermissionScope.READ_ONLY,
                idempotency_key="worker-key",
            )
        return propose(**kwargs)

    async def accept(request: TurnRequest) -> TurnResult:
        assert "worker-1" in request.prompt
        return TurnResult(status=TurnOutcomeStatus.COMPLETED, answer="ACK: I see the worker")

    monkeypatch.setattr(store, "create_handover_proposal", admit_assignment_first)
    monkeypatch.setattr(adapter, "start_turn", accept)
    result = await _transfer(manager, tmp_path, "snapshot")
    assert result["status"] == "committed"
    assert result["snapshot"]["running_jobs"][0]["attempt_id"] == "worker-1"
    assert result["snapshot"] == store.list_handovers("p1", "r1")[0].snapshot


@pytest.mark.parametrize("explicit_generation", [True, False])
@pytest.mark.parametrize("reuse_key", [True, False])
def test_handover_uses_the_leadership_observed_at_rpc_authorization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    explicit_generation: bool,
    reuse_key: bool,
) -> None:
    state = tmp_path / "state"
    adapter = FakeAdapter()
    calls = []
    authorized, resume = threading.Event(), threading.Event()

    async def acknowledge(request: TurnRequest) -> TurnResult:
        calls.append(request.attempt_id)
        return TurnResult(status=TurnOutcomeStatus.COMPLETED, answer="ACK: Ready")

    monkeypatch.setattr(adapter, "start_turn", acknowledge)
    c1, service = connect_or_start_service(state, adapter_factory=lambda: {"fake": adapter})
    assert service is not None
    c2, _ = connect_or_start_service(state)
    authorize = service._require_project_and_run

    def gate(principal, operation, *args, **kwargs):
        result = authorize(principal, operation, *args, **kwargs)
        if operation == "transfer_leadership" and not authorized.is_set():
            authorized.set()
            if not resume.wait(5):
                raise AssertionError("test could not release the authorization barrier")
        return result

    try:
        c1.register_project(project_id="p", name="P", root_path=str(tmp_path), trusted=True)
        c1.open_run(project_id="p", run_id="r", lead_profile_id="fake-lead", objective="Test")
        monkeypatch.setattr(service, "_require_project_and_run", gate)

        def send_first() -> dict:
            return c1.transfer_leadership(
                project_id="p",
                run_id="r",
                to_profile_id="fake-reviewer",
                idempotency_key="winning-key" if reuse_key else "a-key",
                ack_attempt_id="ack-a",
                leadership_generation=1 if explicit_generation else None,
            )

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(send_first)
            try:
                assert authorized.wait(5)
                winner = c2.transfer_leadership(
                    project_id="p",
                    run_id="r",
                    to_profile_id="fake-reviewer",
                    idempotency_key="winning-key",
                    ack_attempt_id="ack-b",
                    leadership_generation=1,
                )
                assert winner["status"] == "committed" and winner["leadership_generation"] == 2
            finally:
                resume.set()

            if reuse_key:
                replay = future.result(timeout=5)
                assert replay["deduplicated"] and replay["handover_id"] == winner["handover_id"]
            else:
                with pytest.raises(RpcError, match="stale leadership generation 1 != 2"):
                    future.result(timeout=5)

        assert calls == ["ack-b"]
        assert service.store.get_run("p", "r").leadership_generation == 2
        assert len(service.store.list_decisions("p", run_id="r")) == 1
        if not reuse_key:
            retry = c1.transfer_leadership(
                project_id="p",
                run_id="r",
                to_profile_id="fake-lead",
                idempotency_key="a-key",
                ack_attempt_id="ack-retry",
                leadership_generation=2,
            )
            assert retry["status"] == "committed" and retry["leadership_generation"] == 3
            assert calls == ["ack-b", "ack-retry"]
    finally:
        c1.close()
        c2.close()
        service.stop()

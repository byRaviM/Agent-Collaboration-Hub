"""Offline tests for leadership handover, generation fencing, rollback, attach, and profiles."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from hub.adapters.base import CapabilityError
from hub.contracts import (
    BillingMode,
    ErrorCategory,
    ModelProfile,
    PermissionScope,
    ProfileLimits,
    Role,
    TurnOutcomeStatus,
    TurnRequest,
    TurnResult,
)
from hub.db import HubStore, StoreError
from hub.handover import HandoverManager
from hub.scheduler import HubScheduler, SchedulerConfig
from hub.service import RpcError, connect_or_start_service
from tests.fakes.adapter import FakeAdapter, FakeTurnSpec


def _profiles() -> list[ModelProfile]:
    return [
        ModelProfile(
            profile_id="lead-a",
            adapter_id="adapter-a",
            model="model-a1",
            reasoning_effort="low",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
        ModelProfile(
            profile_id="lead-b",
            adapter_id="adapter-b",
            model="model-b1",
            reasoning_effort="low",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
        ModelProfile(
            profile_id="rev-a",
            adapter_id="adapter-a",
            model="model-a2",
            reasoning_effort="medium",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
    ]


def test_handover_during_active_worker_fences_old_lead_and_delivers_once(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()

    ad_a = FakeAdapter(adapter_id="adapter-a", available_models=("model-a1", "model-a2"))
    ad_b = FakeAdapter(adapter_id="adapter-b", available_models=("model-b1",))

    # Slow worker stays running across the handover
    ad_a.queue_outcome(
        "att-slow-worker",
        FakeTurnSpec(mode="slow", delay_seconds=0.8, answer="Worker completed safely."),
    )
    ad_b.queue_outcome(
        "ho-ack-1",
        FakeTurnSpec(answer="  ACK: Taking lead at generation 2 with active worker tracked.\n"),
    )
    ad_a.queue_outcome(
        "ho-ack-return",
        FakeTurnSpec(answer="ACK: Returning leadership to lead-a at generation 3."),
    )

    client, service = connect_or_start_service(
        state_dir,
        adapter_factory=lambda: {"adapter-a": ad_a, "adapter-b": ad_b},
        profiles=_profiles(),
    )
    assert service is not None
    try:
        client.register_project(project_id="p1", name="P1", root_path=str(proj_dir), trusted=True)
        client.open_run(
            run_id="r1",
            project_id="p1",
            lead_profile_id="lead-a",
            objective="Ship safe handover",
        )
        service.store.record_decision(
            decision_id="dec-1",
            project_id="p1",
            run_id="r1",
            title="Use read-only review",
            rationale="Prevent unreviewed edits",
            author_profile_id="lead-a",
        )

        # Start slow worker under generation 1
        dispatched = client.delegate(
            project_id="p1",
            run_id="r1",
            profile_id="rev-a",
            task_name="slow-audit",
            prompt="Audit module",
            permission_scope=PermissionScope.READ_ONLY.value,
            attempt_id="att-slow-worker",
            idempotency_key="idem-slow-worker",
            leadership_generation=1,
        )
        assert dispatched["status"] == "running"

        # Transfer leadership from lead-a -> lead-b while slow worker is running
        ho1 = client.transfer_leadership(
            project_id="p1",
            run_id="r1",
            to_profile_id="lead-b",
            idempotency_key="ho-idem-1",
            constraints=["No paid API fallback"],
            branch_references=["main@abc123"],
            test_results=["pytest: 64 passed"],
            ack_attempt_id="ho-ack-1",
        )
        assert ho1["status"] == "committed"
        assert ho1["ack_message"] == "ACK: Taking lead at generation 2 with active worker tracked."
        assert ho1["lead_profile_id"] == "lead-b"
        assert ho1["leadership_generation"] == 2
        snap = ho1["snapshot"]
        assert snap["reconstructed"] is True
        assert snap["objective"] == "Ship safe handover"
        assert snap["constraints"] == ["No paid API fallback"]
        assert any(d["title"] == "Use read-only review" for d in snap["decisions"])
        assert any(j["attempt_id"] == "att-slow-worker" for j in snap["running_jobs"])
        assert snap["branch_references"] == ["main@abc123"]
        assert snap["test_results"] == ["pytest: 64 passed"]
        assert snap["remaining_budget"] >= 0

        # Duplicate handover request with same idempotency_key does not re-transfer
        ho1_dup = client.transfer_leadership(
            project_id="p1",
            run_id="r1",
            to_profile_id="lead-b",
            idempotency_key="ho-idem-1",
            ack_attempt_id="ho-ack-1",
        )
        assert ho1_dup["deduplicated"] is True
        assert ho1_dup["leadership_generation"] == 2

        # Old lead trying to assign with stale generation 1 MUST be rejected
        with pytest.raises(RpcError, match="stale leadership generation"):
            client.delegate(
                project_id="p1",
                run_id="r1",
                profile_id="rev-a",
                task_name="stale-task",
                prompt="Should fail",
                permission_scope=PermissionScope.READ_ONLY.value,
                idempotency_key="idem-stale-gen",
                leadership_generation=1,
            )

        # New lead assigns with generation 2 cleanly
        new_job = client.delegate(
            project_id="p1",
            run_id="r1",
            profile_id="rev-a",
            task_name="gen2-task",
            prompt="Proceed under new lead",
            permission_scope=PermissionScope.READ_ONLY.value,
            idempotency_key="idem-gen2",
            leadership_generation=2,
        )
        assert new_job["created"] is True

        # Wait for the original slow worker to finish and verify single delivery to lead-b (gen 2)
        deadline = time.monotonic() + 5.0
        att = None
        while time.monotonic() < deadline:
            rec = service.store.get_attempt("p1", "att-slow-worker")
            if rec is not None and rec.status.value == "completed":
                att = rec
                break
            time.sleep(0.05)
        assert att is not None
        assert att.delivered_to_profile_id == "lead-b"
        assert att.delivered_generation == 2

        # Verify duplicate delivery marking returns False (delivered exactly once)
        assert (
            service.store.mark_attempt_delivered_once(
                project_id="p1",
                attempt_id="att-slow-worker",
                lead_profile_id="lead-b",
                leadership_generation=2,
            )
            is False
        )

        # Return leadership back to lead-a (gen 2 -> gen 3)
        ho_back = client.transfer_leadership(
            project_id="p1",
            run_id="r1",
            to_profile_id="lead-a",
            idempotency_key="ho-idem-return",
            ack_attempt_id="ho-ack-return",
        )
        assert ho_back["status"] == "committed"
        assert ho_back["lead_profile_id"] == "lead-a"
        assert ho_back["leadership_generation"] == 3
    finally:
        client.close()
        service.stop()


@pytest.fixture
def handover_setup(tmp_path: Path) -> Iterator[tuple[HubStore, HandoverManager, FakeAdapter]]:
    profs = _profiles()
    target = FakeAdapter(adapter_id="adapter-b", available_models=("model-b1",))
    adapters = {
        "adapter-a": FakeAdapter(adapter_id="adapter-a", available_models=("model-a1", "model-a2")),
        "adapter-b": target,
    }
    with HubStore(tmp_path / "handover.sqlite") as store:
        store.register_project(
            project_id="p1", name="P1", canonical_root=str(tmp_path), trusted=True
        )
        for profile in profs:
            store.upsert_profile(profile)
        store.create_run(
            run_id="r1",
            project_id="p1",
            config_revision=1,
            lead_profile_id="lead-a",
            objective="Test rollback",
        )
        scheduler = HubScheduler(
            store=store,
            adapters=adapters,
            config=SchedulerConfig(max_concurrent_workers=2, max_requests_per_run=10),
        )
        mgr = HandoverManager(
            store=store,
            scheduler=scheduler,
            adapters=adapters,
            profiles={p.profile_id: p for p in profs},
        )
        yield store, mgr, target


def _assert_aborted(store: HubStore) -> None:
    run = store.get_run("p1", "r1")
    assert run is not None
    assert run.lead_profile_id == "lead-a"
    assert run.leadership_generation == 1
    assert run.paused_for_handover is False
    (proposal,) = store.list_handovers("p1", "r1")
    assert proposal.status == "failed"
    assert proposal.reason
    assert not store.list_decisions("p1", run_id="r1")


@pytest.mark.parametrize(
    ("spec", "reason"),
    [
        (
            FakeTurnSpec(
                mode="failed",
                error_category=ErrorCategory.TIMEOUT,
                error_message="proposed lead timed out before acknowledging",
            ),
            "timed out",
        ),
        (FakeTurnSpec(answer="  REJECT: Missing context.  "), "Missing context"),
        (FakeTurnSpec(answer="I need more context."), "ACK:"),
        (FakeTurnSpec(answer="Not yet. ACK: perhaps later"), "ACK:"),
        (FakeTurnSpec(answer="ack: wrong prefix"), "ACK:"),
        (FakeTurnSpec(answer="ACK:  \n"), "ACK:"),
        (FakeTurnSpec(answer=""), "ACK:"),
    ],
)
async def test_failed_acknowledgement_retains_original_lead_and_records_reason(
    tmp_path: Path,
    handover_setup: tuple[HubStore, HandoverManager, FakeAdapter],
    spec: FakeTurnSpec,
    reason: str,
) -> None:
    store, mgr, target = handover_setup
    target.queue_outcome("ho-fail-ack", spec)
    res = await mgr.transfer_leadership(
        project_id="p1",
        run_id="r1",
        to_profile_id="lead-b",
        workspace_root=str(tmp_path),
        idempotency_key="ho-fail-1",
        ack_attempt_id="ho-fail-ack",
    )
    assert res["status"] == "failed"
    assert res["lead_profile_id"] == "lead-a"
    assert res["leadership_generation"] == 1
    assert reason in res["reason"]
    assert store.list_handovers("p1", "r1")[0].reason == res["reason"]
    _assert_aborted(store)


async def test_invalid_acknowledgement_request_does_not_leave_run_paused(
    tmp_path: Path,
    handover_setup: tuple[HubStore, HandoverManager, FakeAdapter],
) -> None:
    store, mgr, _ = handover_setup
    res = await mgr.transfer_leadership(
        project_id="p1",
        run_id="r1",
        to_profile_id="lead-b",
        workspace_root=str(tmp_path),
        idempotency_key="invalid-1",
        timeout_seconds=0,
    )
    assert res["status"] == "failed"
    assert "deadline_seconds" in res["reason"]
    _assert_aborted(store)


async def test_cancelling_acknowledgement_unpauses_run_and_propagates(
    tmp_path: Path,
    handover_setup: tuple[HubStore, HandoverManager, FakeAdapter],
) -> None:
    store, mgr, target = handover_setup
    target.queue_outcome("slow-ack", FakeTurnSpec(delay_seconds=60, answer="ACK: Ready"))
    task = asyncio.create_task(
        mgr.transfer_leadership(
            project_id="p1",
            run_id="r1",
            to_profile_id="lead-b",
            workspace_root=str(tmp_path),
            idempotency_key="cancel-1",
            ack_attempt_id="slow-ack",
        )
    )
    await asyncio.sleep(0)  # Let the task run until the fake adapter waits.
    run = store.get_run("p1", "r1")
    assert run is not None and run.paused_for_handover
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _assert_aborted(store)
    assert "cancelled" in store.list_handovers("p1", "r1")[0].reason


async def _transfer(
    mgr: HandoverManager,
    root: Path,
    key: str,
    *,
    run: str = "r1",
    timeout: int = 90,
) -> dict:
    return await mgr.transfer_leadership(
        project_id="p1",
        run_id=run,
        to_profile_id="lead-b",
        workspace_root=str(root),
        idempotency_key=key,
        ack_attempt_id=f"ack-{key}",
        timeout_seconds=timeout,
    )


async def test_competing_transfer_cannot_release_another_proposals_pause(
    tmp_path: Path,
    handover_setup: tuple[HubStore, HandoverManager, FakeAdapter],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, mgr, target = handover_setup
    started, release = asyncio.Event(), asyncio.Event()
    dispatched = []

    async def hold_ack(request: TurnRequest) -> TurnResult:
        dispatched.append(request.attempt_id)
        started.set()
        await release.wait()
        return TurnResult(status=TurnOutcomeStatus.COMPLETED, answer="ACK: Ready")

    monkeypatch.setattr(target, "start_turn", hold_ack)
    first = asyncio.create_task(_transfer(mgr, tmp_path, "first"))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        replay = await _transfer(mgr, tmp_path, "first")
        assert replay["deduplicated"] and replay["status"] == "proposed"

        # Cancellation previously aborted the second request and unpaused the first.
        other = asyncio.create_task(_transfer(mgr, tmp_path, "other"))
        await asyncio.sleep(0)
        other.cancel()
        with pytest.raises(StoreError, match="handover already pending"):
            await other
        assert dispatched == ["ack-first"]
        (pending,) = store.list_handovers("p1", "r1")
        assert pending.handover_id == replay["handover_id"]
        assert pending.status == "proposed"
        run = store.get_run("p1", "r1")
        assert run is not None and run.paused_for_handover
        assert not store.list_decisions("p1", run_id="r1")
    finally:
        release.set()
        result = await first
    assert result["status"] == "committed" and result["leadership_generation"] == 2
    assert len(store.list_decisions("p1", run_id="r1")) == 1


async def test_late_success_times_out_and_retry_does_not_dispatch(
    tmp_path: Path,
    handover_setup: tuple[HubStore, HandoverManager, FakeAdapter],
) -> None:
    store, mgr, target = handover_setup
    target.queue_outcome("ack-late", FakeTurnSpec(delay_seconds=1.2, answer="ACK: Ready"))
    result = await _transfer(mgr, tmp_path, "late", timeout=1)
    assert result["status"] == "failed" and "timed out" in result["reason"]
    replay = await _transfer(mgr, tmp_path, "late")
    assert replay["deduplicated"] and replay["reason"] == result["reason"]
    _assert_aborted(store)

    target.queue_outcome("ack-retry", FakeTurnSpec(answer="ACK: Ready"))
    accepted = await _transfer(mgr, tmp_path, "retry")
    assert accepted["status"] == "committed" and accepted["leadership_generation"] == 2


async def test_ack_budget_includes_scheduler_queue(
    tmp_path: Path,
    handover_setup: tuple[HubStore, HandoverManager, FakeAdapter],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, mgr, target = handover_setup
    busy, release = asyncio.Event(), asyncio.Event()
    dispatched = set()

    async def hold_slot(request: TurnRequest) -> TurnResult:
        dispatched.add(request.run_id)
        if len(dispatched) == 2:
            busy.set()
        await release.wait()
        return TurnResult(status=TurnOutcomeStatus.COMPLETED, answer="ACK: Ready")

    monkeypatch.setattr(target, "start_turn", hold_slot)
    # Saturate both worker slots with independent runs, not a second handover on r1.
    tasks = []
    for run in ("r2", "r3"):
        store.create_run(
            run_id=run,
            project_id="p1",
            config_revision=1,
            lead_profile_id="lead-a",
            objective="Occupy a scheduler slot",
        )
        tasks.append(asyncio.create_task(_transfer(mgr, tmp_path, run, run=run)))
    try:
        await asyncio.wait_for(busy.wait(), timeout=3)
        result = await asyncio.wait_for(_transfer(mgr, tmp_path, "queued", timeout=1), timeout=3)
        assert result["status"] == "failed" and "timed out" in result["reason"]
        _assert_aborted(store)
    finally:
        release.set()
        results = await asyncio.gather(*tasks)
    assert all(r["status"] == "committed" for r in results)
    assert dispatched == {"r2", "r3"}


async def test_provider_ignoring_cancellation_cannot_pin_pause_or_commit_late(
    tmp_path: Path,
    handover_setup: tuple[HubStore, HandoverManager, FakeAdapter],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, mgr, target = handover_setup
    release, returned = asyncio.Event(), asyncio.Event()

    async def delayed_ack(request: TurnRequest) -> TurnResult:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Return a success only after the manager has already released the pause.
            await asyncio.wait_for(release.wait(), timeout=3)
        returned.set()
        return TurnResult(status=TurnOutcomeStatus.COMPLETED, answer="ACK: Too late")

    monkeypatch.setattr(target, "start_turn", delayed_ack)
    try:
        result = await asyncio.wait_for(_transfer(mgr, tmp_path, "late", timeout=1), timeout=3)
        assert result["status"] == "failed" and not returned.is_set()
        _assert_aborted(store)
    finally:
        release.set()
    await asyncio.wait_for(returned.wait(), timeout=3)
    _assert_aborted(store)


def test_cross_interface_attach_shows_state_without_duplicate_execution(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()

    ad_a = FakeAdapter(adapter_id="adapter-a", available_models=("model-a1", "model-a2"))
    ad_b = FakeAdapter(adapter_id="adapter-b", available_models=("model-b1",))

    c1, service = connect_or_start_service(
        state_dir,
        adapter_factory=lambda: {"adapter-a": ad_a, "adapter-b": ad_b},
        profiles=_profiles(),
    )
    assert service is not None
    try:
        c1.register_project(project_id="p1", name="P1", root_path=str(proj_dir), trusted=True)
        c1.open_run(
            run_id="r-attach",
            project_id="p1",
            lead_profile_id="lead-a",
            objective="Continue seamlessly across interfaces",
        )
        service.store.record_decision(
            decision_id="d-1",
            project_id="p1",
            run_id="r-attach",
            title="Keep SQLite local",
            rationale="Single-user Windows desktop",
            author_profile_id="lead-a",
        )
        service.store.append_message(
            project_id="p1",
            run_id="r-attach",
            assignment_id=None,
            attempt_id=None,
            author_role=Role.WORKER,
            author_profile_id="rev-a",
            body="[ask_question] Should retention default to 30 days?",
        )
        # Close Client 1 completely (simulate closing first desktop interface)
        c1.close()

        # Client 2 connects (simulate opening second interface) and attaches
        c2, svc2 = connect_or_start_service(state_dir)
        assert svc2 is None
        try:
            attached = c2.attach_run(project_id="p1", run_id="r-attach")
            assert attached["run"]["lead_profile_id"] == "lead-a"
            assert any(d["title"] == "Keep SQLite local" for d in attached["decisions"])
            assert any("30 days" in q for q in attached["pending_questions"])
            # Attaching must NOT launch any duplicate execution
            assert service.store.list_attempts("p1") == []
        finally:
            c2.close()
    finally:
        service.stop()


async def test_switching_profile_keeps_earlier_native_session_isolated(tmp_path: Path) -> None:
    ad_a = FakeAdapter(adapter_id="adapter-a", available_models=("model-a1", "model-a2"))
    prof1, _, prof2 = _profiles()

    res1 = await ad_a.start_turn(
        TurnRequest(
            project_id="p1",
            run_id="r1",
            task_id="t1",
            attempt_id="a1",
            idempotency_key="k1",
            profile=prof1,
            workspace_root=str(tmp_path),
            permission_scope=PermissionScope.READ_ONLY,
            prompt="Review with profile 1",
        )
    )
    assert res1.session_ref is not None
    assert res1.session_ref.profile_id == prof1.profile_id

    # New review under profile 2 creates an independent session
    res2 = await ad_a.start_turn(
        TurnRequest(
            project_id="p1",
            run_id="r1",
            task_id="t2",
            attempt_id="a2",
            idempotency_key="k2",
            profile=prof2,
            workspace_root=str(tmp_path),
            permission_scope=PermissionScope.READ_ONLY,
            prompt="Review with profile 2",
        )
    )
    assert res2.session_ref is not None
    assert res2.session_ref.profile_id == prof2.profile_id
    assert res2.session_ref.native_session_id != res1.session_ref.native_session_id

    # Resuming profile 1's session under profile 2 MUST fail closed
    with pytest.raises(CapabilityError):
        await ad_a.resume_session(
            TurnRequest(
                project_id="p1",
                run_id="r1",
                task_id="t2",
                attempt_id="a3",
                idempotency_key="k3",
                profile=prof2,
                workspace_root=str(tmp_path),
                permission_scope=PermissionScope.READ_ONLY,
                prompt="Cross-profile resume attempt",
                session_ref=res1.session_ref,
            )
        )

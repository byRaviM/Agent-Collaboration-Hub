"""Regression cases for atomic admission of consult/delegate across a leadership change."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hub import service as service_module
from hub.service import RpcError, connect_existing_client, connect_or_start_service
from tests.fakes.adapter import FakeAdapter, FakeTurnSpec


@pytest.mark.parametrize(
    ("method", "generation", "during_ack"),
    [("delegate", 1, False), ("consult", None, False), ("delegate", 1, True)],
)
def test_dispatch_must_still_own_run_at_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    generation: int | None,
    during_ack: bool,
) -> None:
    """Hold client A after authorization while client B pauses or transfers the run."""
    checked, admit = threading.Event(), threading.Event()
    ack_started, release_ack = threading.Event(), threading.Event()
    calls = []
    adapter = FakeAdapter()
    adapter.queue_outcome("ack", FakeTurnSpec(answer="ACK: Taking the lead."))
    original_turn = adapter.start_turn
    original_path = service_module.ensure_path_within_project

    async def turn(request, on_event=None):
        calls.append(request.attempt_id)
        if request.attempt_id == "ack":
            ack_started.set()
            assert await asyncio.to_thread(release_ack.wait, 10)
        return await original_turn(request, on_event)

    def hold_dispatch(*args, **kwargs):
        path = original_path(*args, **kwargs)
        checked.set()
        assert admit.wait(10)
        return path

    monkeypatch.setattr(adapter, "start_turn", turn)
    monkeypatch.setattr(service_module, "ensure_path_within_project", hold_dispatch)
    state = tmp_path / "state"
    client, service = connect_or_start_service(state, adapter_factory=lambda: {"fake": adapter})
    assert service is not None
    ids = dict(project_id="p", run_id="r")
    params = dict(
        **ids,
        profile_id="fake-reviewer",
        task_name="Review",
        prompt="Read only",
        idempotency_key="work",
        action_id="action",
        attempt_id="worker",
    )
    try:
        client.register_project(project_id="p", name="P", root_path=str(tmp_path))
        client.open_run(**ids, lead_profile_id="fake-lead", objective="Test handover")
        dispatch = getattr(client, method)
        with connect_existing_client(state) as second, ThreadPoolExecutor(2) as pool:
            try:
                work = pool.submit(dispatch, **params, leadership_generation=generation)
                assert checked.wait(5)
                transfer = pool.submit(
                    second.transfer_leadership,
                    **ids,
                    to_profile_id="fake-reviewer",
                    idempotency_key="ho",
                    ack_attempt_id="ack",
                )
                assert ack_started.wait(5)
                if not during_ack:
                    release_ack.set()
                    assert transfer.result(timeout=5)["status"] == "committed"
                admit.set()
                reason = "paused" if during_ack else "stale leadership generation"
                with pytest.raises(RpcError, match=reason) as error:
                    work.result(timeout=5)
                assert error.value.code == "policy_denied"
            finally:
                admit.set()
                release_ack.set()
            result = transfer.result(timeout=5)
            assert result["status"] == "committed"
            assert result["snapshot"]["running_jobs"] == []
            assert result["snapshot"]["owners"] == []
            status = client.inspect_status(**ids)
            assert status["assignments"] == status["attempts"] == []
            assert calls == ["ack"]
            # The denied request consumed neither the action nor the idempotency key.
            assert dispatch(**params, leadership_generation=2)["created"]
            assert len(second.inspect_status(**ids)["assignments"]) == 1
    finally:
        client.close()
        service.stop()


def test_dispatch_replay_and_attempt_failure_leave_no_phantom_assignments(tmp_path: Path) -> None:
    client, service = connect_or_start_service(
        tmp_path / "state", adapter_factory=lambda: {"fake": FakeAdapter()}
    )
    assert service is not None
    ids = dict(project_id="p", run_id="r")
    job = dict(**ids, profile_id="fake-reviewer", task_name="Review", prompt="Check")
    try:
        client.register_project(project_id="p", name="P", root_path=str(tmp_path))
        client.open_run(**ids, lead_profile_id="fake-lead", objective="Keep one assignment")
        first = client.consult(**job, idempotency_key="first", attempt_id="worker")
        replay = client.consult(**job, idempotency_key="first")
        assert not replay["created"]
        assert replay["assignment_id"] == first["assignment_id"]
        assert replay["attempt_id"] == first["attempt_id"]
        with pytest.raises(RpcError, match="failed to dispatch"):
            client.consult(**job, idempotency_key="next", action_id="act", attempt_id="worker")
        status = client.inspect_status(**ids)
        assert len(status["assignments"]) == len(status["attempts"]) == 1
        assert client.consult(**job, idempotency_key="next", action_id="act")["created"]
    finally:
        client.close()
        service.stop()


def test_concurrent_retries_admit_one_job_and_share_the_assignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = FakeAdapter()
    started, release = threading.Event(), threading.Event()
    calls = []
    original_turn = adapter.start_turn

    async def hold_turn(request, on_event=None):
        calls.append(request.attempt_id)
        started.set()
        assert await asyncio.to_thread(release.wait, 10)
        return await original_turn(request, on_event)

    monkeypatch.setattr(adapter, "start_turn", hold_turn)
    state = tmp_path / "state"
    client, service = connect_or_start_service(state, adapter_factory=lambda: {"fake": adapter})
    assert service is not None
    ids = dict(project_id="p", run_id="r")
    job = dict(
        **ids,
        profile_id="fake-reviewer",
        task_name="Review",
        prompt="Check",
        idempotency_key="same",
        leadership_generation=1,
    )
    barrier = threading.Barrier(2)

    def send(c):
        barrier.wait(5)
        return c.delegate(**job)

    try:
        client.register_project(project_id="p", name="P", root_path=str(tmp_path))
        client.open_run(**ids, lead_profile_id="fake-lead", objective="One pending assignment")
        with connect_existing_client(state) as second, ThreadPoolExecutor(2) as pool:
            jobs = list(pool.map(send, [client, second]))
            assert started.wait(5)
            assert sorted(reply["created"] for reply in jobs) == [False, True]
            assert {reply["attempt_id"] for reply in jobs} == {calls[0]}
            assert len({reply["assignment_id"] for reply in jobs}) == 1
            status = client.inspect_status(**ids)
            assert len(status["assignments"]) == len(status["attempts"]) == len(calls) == 1
            assert status["attempts"][0]["status"] == "running"
            # Idempotency keys are unique per project, not reusable for a different run.
            client.open_run(
                project_id="p", run_id="r2", lead_profile_id="fake-lead", objective="Separate run"
            )
            with pytest.raises(RpcError, match="different run"):
                second.delegate(**{**job, "run_id": "r2"})
            assert not second.inspect_status(project_id="p", run_id="r2")["assignments"]
    finally:
        release.set()
        client.close()
        service.stop()


@pytest.mark.parametrize("method", ["consult", "delegate"])
@pytest.mark.parametrize("bad_prompt", [{"prompt": ""}, {"prompt": None}, {}])
def test_invalid_turn_does_not_reserve_job_or_action(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    bad_prompt: dict[str, str | None],
) -> None:
    calls: list[str] = []
    started = threading.Event()
    adapter = FakeAdapter()
    original_turn = adapter.start_turn

    async def turn(request, on_event=None):
        calls.append(request.attempt_id)
        started.set()
        return await original_turn(request, on_event)

    monkeypatch.setattr(adapter, "start_turn", turn)
    client, service = connect_or_start_service(
        tmp_path / "state", adapter_factory=lambda: {"fake": adapter}
    )
    assert service is not None
    ids = dict(project_id="p", run_id="r")
    job = dict(
        **ids,
        profile_id="fake-reviewer",
        task_name="Review",
        idempotency_key="retry",
        action_id="action",
        attempt_id="worker",
    )
    try:
        client.register_project(project_id="p", name="P", root_path=str(tmp_path))
        client.open_run(**ids, lead_profile_id="fake-lead", objective="Validate on admission")
        dispatch = getattr(client, method)
        with pytest.raises(RpcError, match="prompt") as error:
            client.call(method, {**job, **bad_prompt})
        assert error.value.code == "invalid_request"
        status = client.inspect_status(**ids)
        assert status["assignments"] == status["attempts"] == []
        assert not started.is_set()

        response = dispatch(**job, prompt="Corrected")
        assert response["created"]
        assert response["attempt_id"] == "worker"
        assert started.wait(5)
        replay = dispatch(**{**job, "action_id": None}, prompt="Corrected")
        assert not replay["created"]
        assert replay["assignment_id"] == response["assignment_id"]
        assert replay["attempt_id"] == response["attempt_id"]
        assert calls == ["worker"]
    finally:
        client.close()
        service.stop()

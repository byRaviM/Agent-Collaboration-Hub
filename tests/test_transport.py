"""Tests for Windows named-pipe IPC, single-service lock, auth, policy, and mid-job cancel."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hub.contracts import BillingMode, ModelProfile, PermissionScope, ProfileLimits
from hub.service import (
    HubClient,
    HubService,
    RpcError,
    connect_or_start_service,
)
from hub.transport import NamedPipeClient
from tests.fakes.adapter import FakeAdapter, FakeTurnSpec


def _fake_profiles() -> list[ModelProfile]:
    return [
        ModelProfile(
            profile_id="fake-lead",
            adapter_id="fake",
            model="fake-model-a",
            reasoning_effort="low",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
        ModelProfile(
            profile_id="fake-reviewer",
            adapter_id="fake",
            model="fake-model-b",
            reasoning_effort="medium",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
    ]


def test_concurrent_dual_client_startup_shares_single_service(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    proj_dir = tmp_path / "proj-shared"
    proj_dir.mkdir()

    barrier = threading.Barrier(2)
    services: list[HubService] = []
    clients: list[HubClient] = []
    lock = threading.Lock()

    def _connect() -> tuple[str, bool]:
        barrier.wait(timeout=5)
        client, service = connect_or_start_service(
            state_dir,
            adapter_factory=lambda: {"fake": FakeAdapter()},
            profiles=_fake_profiles(),
        )
        ping = client.ping()
        with lock:
            clients.append(client)
            if service is not None:
                services.append(service)
        return ping["service_id"], service is not None

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_connect)
            f2 = pool.submit(_connect)
            sid1, owner1 = f1.result(timeout=10)
            sid2, owner2 = f2.result(timeout=10)

        assert sid1 == sid2
        assert sorted([owner1, owner2]) == [False, True]
        assert len(services) == 1

        c1, c2 = clients
        assert c1.pipe_name.startswith("\\\\.\\pipe\\")

        reg = c1.register_project(
            project_id="proj-1",
            name="Shared Repo",
            root_path=str(proj_dir),
            trusted=True,
        )
        assert reg["project_id"] == "proj-1"

        run = c1.open_run(
            run_id="run-1",
            project_id="proj-1",
            lead_profile_id="fake-lead",
            objective="Verify shared state",
        )
        assert run["run_id"] == "run-1"

        # Second client immediately observes both project and run
        projects = c2.list_projects()
        assert [p["project_id"] for p in projects] == ["proj-1"]
        status = c2.inspect_status(project_id="proj-1", run_id="run-1")
        assert status["run"]["objective"] == "Verify shared state"
    finally:
        for c in clients:
            c.close()
        for s in services:
            s.stop()


def test_auth_token_and_policy_enforced_over_named_pipe(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    proj_dir = tmp_path / "proj"
    outside_dir = tmp_path / "outside"
    proj_dir.mkdir()
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("secret", encoding="utf-8")

    client, service = connect_or_start_service(
        state_dir,
        adapter_factory=lambda: {"fake": FakeAdapter()},
        profiles=_fake_profiles(),
    )
    assert service is not None

    try:
        # Bad auth token over raw NamedPipeClient must fail
        with NamedPipeClient(client.pipe_name) as raw:
            resp = raw.call(
                {
                    "method": "list_projects",
                    "auth_token": "invalid-token",
                    "params": {},
                }
            )
            assert resp["ok"] is False
            assert resp["error"]["code"] == "unauthorized"

        # Unregistered project rejected
        with pytest.raises(RpcError, match="unregistered|not found"):
            client.open_run(
                run_id="run-ghost",
                project_id="no-such-proj",
                lead_profile_id="fake-lead",
                objective="fail",
            )

        # Register trusted project and untrusted project
        client.register_project(
            project_id="proj-ok",
            name="Trusted",
            root_path=str(proj_dir),
            trusted=True,
        )
        untrusted_dir = tmp_path / "untrusted"
        untrusted_dir.mkdir()
        client.register_project(
            project_id="proj-untrusted",
            name="Untrusted",
            root_path=str(untrusted_dir),
            trusted=False,
        )
        with pytest.raises(RpcError, match="untrusted"):
            client.open_run(
                run_id="run-u",
                project_id="proj-untrusted",
                lead_profile_id="fake-lead",
                objective="blocked",
            )

        client.open_run(
            run_id="run-1",
            project_id="proj-ok",
            lead_profile_id="fake-lead",
            objective="Test policy",
        )

        # Path traversal outside project rejected
        with pytest.raises(RpcError, match="outside project"):
            client.consult(
                project_id="proj-ok",
                run_id="run-1",
                profile_id="fake-reviewer",
                task_name="review-1",
                prompt="Inspect",
                workspace_path=str(proj_dir / ".." / "outside"),
                idempotency_key="idem-trav",
            )

        # Stale leadership generation rejected
        with pytest.raises(RpcError, match="stale leadership generation"):
            client.delegate(
                project_id="proj-ok",
                run_id="run-1",
                profile_id="fake-reviewer",
                task_name="task-stale",
                prompt="Do work",
                permission_scope=PermissionScope.READ_ONLY.value,
                idempotency_key="idem-stale",
                leadership_generation=99,
            )

        # Duplicate action_id rejected
        first = client.consult(
            project_id="proj-ok",
            run_id="run-1",
            profile_id="fake-reviewer",
            task_name="review-once",
            prompt="Check once",
            idempotency_key="idem-act-1",
            action_id="act-unique-1",
        )
        assert "attempt_id" in first
        with pytest.raises(RpcError, match="duplicate action_id"):
            client.consult(
                project_id="proj-ok",
                run_id="run-1",
                profile_id="fake-reviewer",
                task_name="review-twice",
                prompt="Check twice",
                idempotency_key="idem-act-2",
                action_id="act-unique-1",
            )

        # Worker token scoping: reject forged role and recursive delegation
        assignment_id = first["assignment_id"]
        minted = client.mint_worker_token(
            project_id="proj-ok",
            run_id="run-1",
            assignment_id=assignment_id,
        )
        with HubClient(pipe_name=client.pipe_name, auth_token=minted["worker_token"]) as wclient:
            with pytest.raises(RpcError, match="forged"):
                wclient.call(
                    "report_progress",
                    {
                        "project_id": "proj-ok",
                        "run_id": "run-1",
                        "assignment_id": assignment_id,
                        "message": "working",
                        "claimed_role": "lead",
                    },
                )
            with pytest.raises(RpcError, match="not permitted"):
                wclient.delegate(
                    project_id="proj-ok",
                    run_id="run-1",
                    profile_id="fake-reviewer",
                    task_name="recursive",
                    prompt="recurse",
                    permission_scope=PermissionScope.READ_ONLY.value,
                    idempotency_key="idem-rec",
                )
            own = wclient.inspect_own_assignment(
                project_id="proj-ok",
                run_id="run-1",
                assignment_id=assignment_id,
            )
            assert own["assignment"]["assignment_id"] == assignment_id
    finally:
        client.close()
        service.stop()


def test_mid_job_disconnect_allows_second_client_to_inspect_and_cancel(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()

    fake = FakeAdapter()
    fake.queue_outcome(
        "att-slow-1",
        FakeTurnSpec(mode="slow", delay_seconds=5.0, answer="too late"),
    )

    c1, service = connect_or_start_service(
        state_dir,
        adapter_factory=lambda: {"fake": fake},
        profiles=_fake_profiles(),
    )
    assert service is not None

    try:
        c1.register_project(project_id="p1", name="P1", root_path=str(proj_dir), trusted=True)
        c1.open_run(
            run_id="r1",
            project_id="p1",
            lead_profile_id="fake-lead",
            objective="Cancel test",
        )

        t0 = time.monotonic()
        dispatched = c1.consult(
            project_id="p1",
            run_id="r1",
            profile_id="fake-reviewer",
            task_name="slow-review",
            prompt="Analyze slowly",
            idempotency_key="k-slow",
            attempt_id="att-slow-1",
        )
        assert time.monotonic() - t0 < 1.0
        assert dispatched["status"] == "running"
        job_id = dispatched["job_id"]

        # Disconnect Client 1 mid-job
        c1.close()

        # Connect Client 2 to the running shared service
        c2, svc2 = connect_or_start_service(state_dir)
        assert svc2 is None
        try:
            st = c2.inspect_status(project_id="p1", run_id="r1")
            assert any(
                a["attempt_id"] == job_id and a["status"] == "running"
                for a in st["attempts"]
            )

            c2.cancel_job(project_id="p1", attempt_id=job_id)

            deadline = time.monotonic() + 5.0
            final = None
            while time.monotonic() < deadline:
                res = c2.fetch_results(project_id="p1", attempt_id=job_id)
                if res["attempt"]["status"] != "running":
                    final = res["attempt"]
                    break
                time.sleep(0.05)

            assert final is not None
            assert final["status"] == "cancelled"
        finally:
            c2.close()
    finally:
        service.stop()

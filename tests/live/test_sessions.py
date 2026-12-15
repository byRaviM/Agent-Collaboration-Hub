"""Opt-in live session isolation and model-selection tests for real Codex and Antigravity CLIs."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest

from hub.adapters.antigravity import AntigravityAdapter, discover_antigravity_executable
from hub.adapters.codex import CodexAdapter, discover_codex_executable
from hub.adapters.process import build_restricted_env, run_managed_process
from hub.contracts import (
    BillingMode,
    EventKind,
    ModelProfile,
    PermissionScope,
    TurnOutcomeStatus,
    TurnRequest,
)


def _rm_tree(path: Path) -> None:
    def _onexc(func, target, exc_info):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    shutil.rmtree(path, onexc=_onexc)


def _make_disposable_repo(prefix: str) -> Path:
    parent = Path(tempfile.mkdtemp(prefix=f"{prefix}-"))
    repo = parent / f"hub-live \u00f8\u4e2d {secrets.token_hex(3)}"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Live Test"], cwd=repo, check=True)
    (repo / "README.txt").write_text("disposable\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.txt"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return repo


async def _preflight_codex_auth() -> None:
    exe = discover_codex_executable()
    res = await run_managed_process(
        [str(exe), "login", "status"],
        cwd=Path(tempfile.gettempdir()),
        env=build_restricted_env(),
        timeout_seconds=15.0,
    )
    assert res.exit_code == 0
    assert "Logged in using ChatGPT" in (res.stdout + res.stderr)


async def _preflight_agy_quota() -> None:
    exe = discover_antigravity_executable()
    res = await run_managed_process(
        [str(exe), "usage", "--json"],
        cwd=Path(tempfile.gettempdir()),
        env=build_restricted_env(),
        timeout_seconds=20.0,
    )
    assert res.exit_code == 0
    payload = json.loads(res.stdout)
    assert payload["status"] == "SUCCESS"
    for group in payload["command"]["data"]["groups"]:
        for bucket in group["buckets"]:
            assert bucket["remaining_fraction"] > 0


@pytest.mark.live
async def test_codex_live_concurrent_session_isolation_and_resume() -> None:
    await _preflight_codex_auth()
    repo = _make_disposable_repo("codex-live")
    try:
        adapter = CodexAdapter()
        probe = await adapter.probe()
        assert probe.available is True

        profile = ModelProfile(
            profile_id="codex-live-low",
            adapter_id="codex",
            model="gpt-6.3-astra",
            reasoning_effort="low",
            billing_mode=BillingMode.SUBSCRIPTION,
        )
        adapter.validate_profile(profile)

        code_a = f"ALFA-{secrets.token_hex(3).upper()}"
        code_b = f"BRAVO-{secrets.token_hex(3).upper()}"

        req_a1 = TurnRequest(
            project_id="live-codex",
            run_id="run-live",
            task_id="task-a",
            attempt_id="att-a1",
            idempotency_key="idem-a1",
            profile=profile,
            workspace_root=str(repo),
            permission_scope=PermissionScope.READ_ONLY,
            prompt=(
                f"Remember this exact verification code: {code_a}. "
                f"Reply with ONLY {code_a} and nothing else."
            ),
            deadline_seconds=90,
        )
        req_b1 = TurnRequest(
            project_id="live-codex",
            run_id="run-live",
            task_id="task-b",
            attempt_id="att-b1",
            idempotency_key="idem-b1",
            profile=profile,
            workspace_root=str(repo),
            permission_scope=PermissionScope.READ_ONLY,
            prompt=(
                f"Remember this exact verification code: {code_b}. "
                f"Reply with ONLY {code_b} and nothing else."
            ),
            deadline_seconds=90,
        )

        res_a1, res_b1 = await asyncio.gather(
            adapter.start_turn(req_a1),
            adapter.start_turn(req_b1),
        )
        assert res_a1.status == TurnOutcomeStatus.COMPLETED
        assert res_b1.status == TurnOutcomeStatus.COMPLETED
        assert code_a in res_a1.answer
        assert code_b in res_b1.answer
        assert res_a1.session_ref is not None and res_b1.session_ref is not None
        assert res_a1.session_ref.native_session_id != res_b1.session_ref.native_session_id

        res_a2, res_b2 = await asyncio.gather(
            adapter.resume_session(
                TurnRequest(
                    project_id="live-codex",
                    run_id="run-live",
                    task_id="task-a",
                    attempt_id="att-a2",
                    idempotency_key="idem-a2",
                    profile=profile,
                    workspace_root=str(repo),
                    permission_scope=PermissionScope.READ_ONLY,
                    prompt="Repeat ONLY the verification code I gave you earlier.",
                    deadline_seconds=90,
                    session_ref=res_a1.session_ref,
                )
            ),
            adapter.resume_session(
                TurnRequest(
                    project_id="live-codex",
                    run_id="run-live",
                    task_id="task-b",
                    attempt_id="att-b2",
                    idempotency_key="idem-b2",
                    profile=profile,
                    workspace_root=str(repo),
                    permission_scope=PermissionScope.READ_ONLY,
                    prompt="Repeat ONLY the verification code I gave you earlier.",
                    deadline_seconds=90,
                    session_ref=res_b1.session_ref,
                )
            ),
        )
        assert res_a2.status == TurnOutcomeStatus.COMPLETED
        assert res_b2.status == TurnOutcomeStatus.COMPLETED
        assert res_a2.session_ref is not None
        assert res_b2.session_ref is not None
        assert res_a2.session_ref.native_session_id == res_a1.session_ref.native_session_id
        assert res_b2.session_ref.native_session_id == res_b1.session_ref.native_session_id
        assert code_a in res_a2.answer and code_b not in res_a2.answer
        assert code_b in res_b2.answer and code_a not in res_b2.answer
    finally:
        _rm_tree(repo.parent)


@pytest.mark.live
async def test_antigravity_live_concurrent_session_isolation_and_model_probe() -> None:
    await _preflight_agy_quota()
    repo = _make_disposable_repo("agy-live")
    try:
        adapter = AntigravityAdapter()
        probe = await adapter.probe()
        assert probe.available is True
        assert "gemini-4-neon-low" in probe.available_models

        profile = ModelProfile(
            profile_id="agy-live-low",
            adapter_id="antigravity",
            model="gemini-4-neon-low",
            billing_mode=BillingMode.SUBSCRIPTION,
        )
        adapter.validate_profile(profile)

        code_a = f"COBALT-{secrets.token_hex(3).upper()}"
        code_b = f"AMBER-{secrets.token_hex(3).upper()}"

        res_a1, res_b1 = await asyncio.gather(
            adapter.start_turn(
                TurnRequest(
                    project_id="live-agy",
                    run_id="run-live",
                    task_id="task-a",
                    attempt_id="att-a1",
                    idempotency_key="idem-a1",
                    profile=profile,
                    workspace_root=str(repo),
                    permission_scope=PermissionScope.READ_ONLY,
                    prompt=(
                        f"Remember this exact verification code: {code_a}. "
                        f"Reply with ONLY {code_a} and nothing else."
                    ),
                    deadline_seconds=90,
                )
            ),
            adapter.start_turn(
                TurnRequest(
                    project_id="live-agy",
                    run_id="run-live",
                    task_id="task-b",
                    attempt_id="att-b1",
                    idempotency_key="idem-b1",
                    profile=profile,
                    workspace_root=str(repo),
                    permission_scope=PermissionScope.READ_ONLY,
                    prompt=(
                        f"Remember this exact verification code: {code_b}. "
                        f"Reply with ONLY {code_b} and nothing else."
                    ),
                    deadline_seconds=90,
                )
            ),
        )
        assert res_a1.status == TurnOutcomeStatus.COMPLETED
        assert res_b1.status == TurnOutcomeStatus.COMPLETED
        assert code_a in res_a1.answer
        assert code_b in res_b1.answer
        assert res_a1.session_ref is not None and res_b1.session_ref is not None
        assert res_a1.session_ref.native_session_id != res_b1.session_ref.native_session_id
        started_a = [e for e in res_a1.events if e.kind == EventKind.TURN_STARTED]
        assert started_a and started_a[0].payload.get("model") == "gemini-4-neon-low"

        res_a2, res_b2 = await asyncio.gather(
            adapter.resume_session(
                TurnRequest(
                    project_id="live-agy",
                    run_id="run-live",
                    task_id="task-a",
                    attempt_id="att-a2",
                    idempotency_key="idem-a2",
                    profile=profile,
                    workspace_root=str(repo),
                    permission_scope=PermissionScope.READ_ONLY,
                    prompt="Repeat ONLY the verification code I gave you earlier.",
                    deadline_seconds=90,
                    session_ref=res_a1.session_ref,
                )
            ),
            adapter.resume_session(
                TurnRequest(
                    project_id="live-agy",
                    run_id="run-live",
                    task_id="task-b",
                    attempt_id="att-b2",
                    idempotency_key="idem-b2",
                    profile=profile,
                    workspace_root=str(repo),
                    permission_scope=PermissionScope.READ_ONLY,
                    prompt="Repeat ONLY the verification code I gave you earlier.",
                    deadline_seconds=90,
                    session_ref=res_b1.session_ref,
                )
            ),
        )
        assert res_a2.status == TurnOutcomeStatus.COMPLETED
        assert res_b2.status == TurnOutcomeStatus.COMPLETED
        assert res_a2.session_ref is not None
        assert res_b2.session_ref is not None
        assert res_a2.session_ref.native_session_id == res_a1.session_ref.native_session_id
        assert res_b2.session_ref.native_session_id == res_b1.session_ref.native_session_id
        assert code_a in res_a2.answer and code_b not in res_a2.answer
        assert code_b in res_b2.answer and code_a not in res_b2.answer
    finally:
        _rm_tree(repo.parent)
        await _preflight_agy_quota()

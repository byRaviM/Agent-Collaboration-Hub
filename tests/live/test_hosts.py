"""Opt-in live handover and cross-interface attach test between Codex and Antigravity."""

from __future__ import annotations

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
from hub.contracts import BillingMode, ModelProfile, PermissionScope, ProfileLimits
from hub.service import RpcError, connect_or_start_service


def _rm_tree(path: Path) -> None:
    def _onexc(func, target, exc_info):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    shutil.rmtree(path, onexc=_onexc)


def _make_disposable_repo(prefix: str) -> Path:
    parent = Path(tempfile.mkdtemp(prefix=f"{prefix}-"))
    repo = parent / f"hub-hosts \u00f8\u4e2d {secrets.token_hex(3)}"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Live Hosts"], cwd=repo, check=True)
    (repo / "notes.txt").write_text("live handover test\n", encoding="utf-8")
    subprocess.run(["git", "add", "notes.txt"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return repo


async def _preflight_spending_checks() -> None:
    codex_exe = discover_codex_executable()
    c_res = await run_managed_process(
        [str(codex_exe), "login", "status"],
        cwd=Path(tempfile.gettempdir()),
        env=build_restricted_env(),
        timeout_seconds=15.0,
    )
    assert c_res.exit_code == 0
    assert "Logged in using ChatGPT" in (c_res.stdout + c_res.stderr)

    agy_exe = discover_antigravity_executable()
    a_res = await run_managed_process(
        [str(agy_exe), "usage", "--json"],
        cwd=Path(tempfile.gettempdir()),
        env=build_restricted_env(),
        timeout_seconds=20.0,
    )
    assert a_res.exit_code == 0
    payload = json.loads(a_res.stdout)
    assert payload["status"] == "SUCCESS"
    for group in payload["command"]["data"]["groups"]:
        for bucket in group["buckets"]:
            assert bucket["remaining_fraction"] > 0


@pytest.mark.live
async def test_live_handover_to_antigravity_and_second_client_attach() -> None:
    await _preflight_spending_checks()
    repo = _make_disposable_repo("hosts-live")
    state_dir = repo.parent / "state"

    codex_profile = ModelProfile(
        profile_id="codex-astra-low",
        adapter_id="codex",
        model="gpt-6.3-astra",
        reasoning_effort="low",
        billing_mode=BillingMode.SUBSCRIPTION,
        limits=ProfileLimits(turn_timeout_seconds=120),
    )
    agy_profile = ModelProfile(
        profile_id="agy-neon-low",
        adapter_id="antigravity",
        model="gemini-4-neon-low",
        billing_mode=BillingMode.SUBSCRIPTION,
        limits=ProfileLimits(turn_timeout_seconds=120),
    )

    c1, service = connect_or_start_service(
        state_dir,
        adapter_factory=lambda: {
            "codex": CodexAdapter(),
            "antigravity": AntigravityAdapter(),
        },
        profiles=[codex_profile, agy_profile],
    )
    assert service is not None
    try:
        c1.register_project(
            project_id="live-ho",
            name="Live Handover Repo",
            root_path=str(repo),
            trusted=True,
        )
        c1.open_run(
            run_id="run-ho",
            project_id="live-ho",
            lead_profile_id="codex-astra-low",
            objective="Transfer lead to Neon and attach from a second client",
        )
        service.store.record_decision(
            decision_id="dec-init",
            project_id="live-ho",
            run_id="run-ho",
            title="Keep edits read-only during handover",
            rationale="Verify safe continuity before parallel writes",
            author_profile_id="codex-astra-low",
        )

        ho = c1.transfer_leadership(
            project_id="live-ho",
            run_id="run-ho",
            to_profile_id="agy-neon-low",
            idempotency_key="live-ho-1",
            constraints=["Read-only verification; no paid API fallback"],
            timeout_seconds=120,
        )
        assert ho["status"] == "committed"
        assert ho["lead_profile_id"] == "agy-neon-low"
        assert ho["leadership_generation"] == 2
        assert ho["ack_message"].strip()

        # Stale generation 1 assignment must be rejected
        with pytest.raises(RpcError, match="stale leadership generation"):
            c1.delegate(
                project_id="live-ho",
                run_id="run-ho",
                profile_id="codex-astra-low",
                task_name="stale-check",
                prompt="Should fail",
                permission_scope=PermissionScope.READ_ONLY.value,
                idempotency_key="stale-1",
                leadership_generation=1,
            )

        # Disconnect Client 1, connect Client 2 (simulating switching interface)
        c1.close()
        c2, svc2 = connect_or_start_service(state_dir)
        assert svc2 is None
        try:
            attached = c2.attach_run(project_id="live-ho", run_id="run-ho")
            assert attached["run"]["lead_profile_id"] == "agy-neon-low"
            assert attached["run"]["leadership_generation"] == 2
            assert any(
                d["title"] == "Keep edits read-only during handover"
                for d in attached["decisions"]
            )
            assert any(h["status"] == "committed" for h in attached["handovers"])
            assert service.store.list_attempts("live-ho") == []
        finally:
            c2.close()
    finally:
        service.stop()
        _rm_tree(repo.parent)
        await _preflight_spending_checks()

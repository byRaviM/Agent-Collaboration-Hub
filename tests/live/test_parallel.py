"""Opt-in live parallel worktree editing test in a disposable Git repository."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from hub.adapters.antigravity import AntigravityAdapter, discover_antigravity_executable
from hub.adapters.codex import CodexAdapter, discover_codex_executable
from hub.adapters.process import build_restricted_env, run_managed_process
from hub.contracts import BillingMode, ModelProfile, ProfileLimits
from hub.db import HubStore
from hub.scheduler import HubScheduler, ParallelWriteTask
from hub.workspaces import IntegrationStatus, WorkspaceManager


def _rm_tree(path: Path) -> None:
    def _onexc(func, target, exc_info):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if path.exists():
        shutil.rmtree(path, onexc=_onexc)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_disposable_repo(prefix: str) -> Path:
    parent = Path(tempfile.mkdtemp(prefix=f"{prefix}-"))
    repo = parent / f"hub-par \u00f8\u4e2d {secrets.token_hex(3)}"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Live Parallel"], cwd=repo, check=True)
    (repo / "part_a.py").write_text("VAL_A = 1\n", encoding="utf-8")
    (repo / "part_b.py").write_text("VAL_B = 2\n", encoding="utf-8")
    (repo / "verify.py").write_text(
        "import part_a, part_b\nassert part_a.VAL_A == 100 and part_b.VAL_B == 200\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "base"],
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
async def test_live_parallel_worktrees_preserve_dirty_checkout() -> None:
    await _preflight_spending_checks()
    repo = _make_disposable_repo("par-live")
    dirty_user_file = repo / "dirty_user.txt"
    dirty_user_file.write_text("user local edit\n", encoding="utf-8")
    dirty_hash = _sha(dirty_user_file)
    orig_a_hash = _sha(repo / "part_a.py")
    orig_b_hash = _sha(repo / "part_b.py")

    codex_profile = ModelProfile(
        profile_id="codex-writer",
        adapter_id="codex",
        model="gpt-6.3-astra",
        reasoning_effort="low",
        billing_mode=BillingMode.SUBSCRIPTION,
        limits=ProfileLimits(turn_timeout_seconds=120),
    )
    agy_profile = ModelProfile(
        profile_id="agy-writer",
        adapter_id="antigravity",
        model="gemini-4-neon-low",
        billing_mode=BillingMode.SUBSCRIPTION,
        limits=ProfileLimits(turn_timeout_seconds=120),
    )
    wt_mgr = WorkspaceManager(worktrees_root=repo.parent / "wts")

    try:
        with HubStore(repo.parent / "par.sqlite") as store:
            store.register_project(
                project_id="live-par",
                name="Live Parallel",
                canonical_root=str(repo),
                trusted=True,
            )
            store.upsert_profile(codex_profile)
            store.upsert_profile(agy_profile)
            store.create_run(
                run_id="run-par",
                project_id="live-par",
                config_revision=1,
                lead_profile_id="codex-writer",
                objective="Edit part_a.py and part_b.py in isolated worktrees",
            )
            scheduler = HubScheduler(
                store=store,
                adapters={
                    "codex": CodexAdapter(),
                    "antigravity": AntigravityAdapter(),
                },
            )
            outcome = await scheduler.run_parallel_edits(
                project_id="live-par",
                run_id="run-par",
                repo_root=repo,
                workspace_manager=wt_mgr,
                tasks=[
                    ParallelWriteTask(
                        task_name="edit-part-a",
                        profile=agy_profile,
                        prompt="Edit ONLY part_a.py so its entire contents are: VAL_A = 100\\n",
                        allowed_paths=("part_a.py",),
                    ),
                    ParallelWriteTask(
                        task_name="edit-part-b",
                        profile=agy_profile,
                        prompt="Edit ONLY part_b.py so its entire contents are: VAL_B = 200\\n",
                        allowed_paths=("part_b.py",),
                    ),
                ],
                verify_command=[sys.executable, "verify.py"],
            )
            assert outcome.integration is not None
            assert outcome.integration.status in (
                IntegrationStatus.VERIFIED,
                IntegrationStatus.MERGED,
            )
            # Original checkout & dirty file MUST remain completely untouched
            assert _sha(dirty_user_file) == dirty_hash
            assert _sha(repo / "part_a.py") == orig_a_hash
            assert _sha(repo / "part_b.py") == orig_b_hash
    finally:
        _rm_tree(repo.parent)
        await _preflight_spending_checks()

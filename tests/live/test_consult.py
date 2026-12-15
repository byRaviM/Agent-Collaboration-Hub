"""Opt-in live two-way consultation pilot (Codex <-> Antigravity, two follow-ups each way)."""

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
from hub.contracts import (
    BillingMode,
    ModelProfile,
    PermissionScope,
    ProfileLimits,
)
from hub.db import HubStore
from hub.discussion import DiscussionConfig, StopReason
from hub.scheduler import HubScheduler


def _rm_tree(path: Path) -> None:
    def _onexc(func, target, exc_info):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    shutil.rmtree(path, onexc=_onexc)


def _make_disposable_repo(prefix: str) -> Path:
    parent = Path(tempfile.mkdtemp(prefix=f"{prefix}-"))
    repo = parent / f"hub-consult \u00f8\u4e2d {secrets.token_hex(3)}"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Live Consult"], cwd=repo, check=True)
    (repo / "scheduler.py").write_text(
        "def dispatch(task):\n    return task\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "scheduler.py"], cwd=repo, check=True)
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
async def test_two_way_live_consult_with_two_followups_each_direction() -> None:
    await _preflight_spending_checks()
    repo = _make_disposable_repo("consult-live")
    db_path = repo.parent / "consult.sqlite"

    codex_adapter = CodexAdapter()
    agy_adapter = AntigravityAdapter()

    codex_profile = ModelProfile(
        profile_id="codex-astra-low",
        adapter_id="codex",
        model="gpt-6.3-astra",
        reasoning_effort="low",
        billing_mode=BillingMode.SUBSCRIPTION,
        limits=ProfileLimits(turn_timeout_seconds=120, max_discussion_rounds=3),
    )
    agy_profile = ModelProfile(
        profile_id="agy-neon-low",
        adapter_id="antigravity",
        model="gemini-4-neon-low",
        billing_mode=BillingMode.SUBSCRIPTION,
        limits=ProfileLimits(turn_timeout_seconds=120, max_discussion_rounds=3),
    )

    try:
        c_probe = await codex_adapter.probe()
        a_probe = await agy_adapter.probe()
        assert c_probe.available and a_probe.available
        codex_adapter.validate_profile(codex_profile)
        agy_adapter.validate_profile(agy_profile)

        with HubStore(db_path) as store:
            store.register_project(
                project_id="live-consult",
                name="Live Consult Repo",
                canonical_root=str(repo),
                trusted=True,
            )
            store.upsert_profile(codex_profile)
            store.upsert_profile(agy_profile)

            scheduler = HubScheduler(
                store=store,
                adapters={"codex": codex_adapter, "antigravity": agy_adapter},
            )

            directions = [
                ("run-codex-leads", codex_profile, agy_profile),
                ("run-agy-leads", agy_profile, codex_profile),
            ]
            for run_id, lead_prof, rev_prof in directions:
                store.create_run(
                    run_id=run_id,
                    project_id="live-consult",
                    config_revision=1,
                    lead_profile_id=lead_prof.profile_id,
                    objective="Assess concurrent edits to scheduler.py",
                )
                outcome = await scheduler.run_consult_discussion(
                    project_id="live-consult",
                    run_id=run_id,
                    task_name="parallel-schedule-review",
                    lead_profile=lead_prof,
                    reviewer_profile=rev_prof,
                    workspace_root=str(repo),
                    permission_scope=PermissionScope.READ_ONLY,
                    objective=(
                        "Evaluate a scheduling proposal where Task 1 and Task 2 both modify "
                        "dispatch() in scheduler.py concurrently. Keep responses under 4 sentences."
                    ),
                    constraints=(
                        "Task 1 edits lines 1-2 of scheduler.py to add timeout checks.",
                        "Task 2 edits lines 1-2 of scheduler.py to add retry logging.",
                        "Do not modify any files; review only.",
                    ),
                    lead_preferred_answer=(
                        "Run Task 1 and Task 2 in parallel in separate Git worktrees."
                    ),
                    config=DiscussionConfig(
                        max_rounds=3,
                        min_followups=2,
                        turn_timeout_seconds=120,
                    ),
                )

                assert outcome.stop_reason in (StopReason.AGREED, StopReason.BUDGET_EXHAUSTED)
                assert outcome.rounds_completed == 3
                # Reviewer executed 1 initial turn + 2 substantive follow-ups on the EXACT same ID
                assert len(outcome.reviewer_session_ids) == 3
                assert len(set(outcome.reviewer_session_ids)) == 1
                assert "separate Git worktrees" not in outcome.initial_reviewer_prompt

                # Exactly one user-facing report stored per run
                reports = scheduler.reports_for_run("live-consult", run_id)
                assert len(reports) == 1
                assert reports[0].lead_profile_id == lead_prof.profile_id
                assert reports[0].recommendation.strip()
                assert len(reports[0].exchanges) >= 5
    finally:
        _rm_tree(repo.parent)
        await _preflight_spending_checks()

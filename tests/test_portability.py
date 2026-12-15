"""Tests verifying a third unfamiliar, stateless, non-editing adapter works without core changes."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hub.adapters.base import CapabilityError
from hub.config import load_profile_registry
from hub.contracts import (
    AdapterCapabilities,
    BillingMode,
    PermissionScope,
)
from hub.db import HubStore
from hub.discussion import DiscussionConfig, StopReason
from hub.scheduler import HubScheduler, ParallelWriteTask
from hub.workspaces import WorkspaceManager
from tests.fakes.adapter import FakeAdapter, FakeTurnSpec


class _PromptCapturingFakeAdapter(FakeAdapter):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.received_prompts: list[str] = []

    async def start_turn(self, request, on_event=None):
        self.received_prompts.append(request.prompt)
        return await super().start_turn(request, on_event=on_event)


async def test_third_stateless_text_only_adapter_reviews_via_summary_and_rejects_edits(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Portability"], cwd=repo, check=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, capture_output=True, check=True)

    lead_adapter = FakeAdapter(
        adapter_id="codex-sim",
        available_models=("astra-sim",),
    )
    # Third unfamiliar provider: unfamiliar model name, API billing, NO native resume, NO editing
    third_adapter = _PromptCapturingFakeAdapter(
        adapter_id="deepseek-sim",
        available_models=("deepseek-r9-unfamiliar",),
        allowed_efforts=("default",),
        capabilities=AdapterCapabilities(
            native_resume=False,
            multi_turn_streaming=False,
            structured_output=True,
            enforced_read_only=False,
            workspace_editing=False,
            cancellation=True,
            model_selection=True,
            supported_auth=(BillingMode.API,),
        ),
    )

    registry = load_profile_registry(
        {
            "schema_version": 1,
            "profiles": [
                {
                    "profile_id": "lead-main",
                    "adapter_id": "codex-sim",
                    "model": "astra-sim",
                    "billing_mode": "subscription",
                },
                {
                    "profile_id": "third-reviewer",
                    "adapter_id": "deepseek-sim",
                    "model": "deepseek-r9-unfamiliar",
                    "billing_mode": "api",
                },
            ],
        },
        known_adapters={"codex-sim": lead_adapter, "deepseek-sim": third_adapter},
    )
    lead_prof = registry.get("lead-main")
    third_prof = registry.get("third-reviewer")

    third_adapter.queue_outcome(
        "port-rev-1",
        FakeTurnSpec(answer="FINDING: Excerpt omits input length validation."),
    )
    lead_adapter.queue_outcome(
        "port-lead-1",
        FakeTurnSpec(answer="CHALLENGE: Upstream caller caps payload at 4 MiB."),
    )
    third_adapter.queue_outcome(
        "port-rev-2",
        FakeTurnSpec(answer="AGREED: With the 4 MiB upstream cap, the excerpt is safe."),
    )
    lead_adapter.queue_outcome(
        "port-lead-final",
        FakeTurnSpec(answer="RECOMMENDATION: Document the 4 MiB cap and keep implementation."),
    )

    with HubStore(tmp_path / "hub.sqlite") as store:
        store.register_project(project_id="p1", name="P1", canonical_root=str(repo), trusted=True)
        store.upsert_profile(lead_prof)
        store.upsert_profile(third_prof)
        store.create_run(
            run_id="r-port",
            project_id="p1",
            config_revision=1,
            lead_profile_id=lead_prof.profile_id,
            objective="Verify third-adapter portability",
        )

        scheduler = HubScheduler(
            store=store,
            adapters={"codex-sim": lead_adapter, "deepseek-sim": third_adapter},
        )
        outcome = await scheduler.run_consult_discussion(
            project_id="p1",
            run_id="r-port",
            task_name="excerpt-review",
            lead_profile=lead_prof,
            reviewer_profile=third_prof,
            workspace_root=str(repo),
            permission_scope=PermissionScope.TEXT_ONLY,
            objective="Review supplied excerpt for memory safety.",
            context_excerpts=("def parse(line: bytes): return json.loads(line)",),
            config=DiscussionConfig(max_rounds=3, attempt_prefix="port"),
        )
        assert outcome.stop_reason == StopReason.AGREED
        # No native sessions were created for the stateless third adapter
        assert outcome.reviewer_session_ids == ()
        # Round 2 carried an explicit reconstructed summary instead of native resume
        assert len(third_adapter.received_prompts) == 2
        assert "Reconstructed summary from prior rounds" in third_adapter.received_prompts[1]
        assert "4 MiB" in outcome.report.recommendation

        # Parallel editing MUST fail closed for the non-editing third adapter
        wt_mgr = WorkspaceManager(worktrees_root=tmp_path / "wts")
        with pytest.raises(CapabilityError, match="workspace_editing"):
            await scheduler.run_parallel_edits(
                project_id="p1",
                run_id="r-port",
                repo_root=repo,
                workspace_manager=wt_mgr,
                tasks=[
                    ParallelWriteTask(
                        task_name="forbidden-edit",
                        profile=third_prof,
                        prompt="Edit app.py",
                        allowed_paths=("app.py",),
                    )
                ],
            )

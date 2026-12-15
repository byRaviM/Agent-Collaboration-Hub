"""Offline tests for independent review briefs, multi-turn discussion, and consolidated reports."""

from __future__ import annotations

from pathlib import Path

from hub.contracts import (
    BillingMode,
    ModelProfile,
    PermissionScope,
    ProfileLimits,
)
from hub.db import HubStore
from hub.discussion import (
    DiscussionConfig,
    DiscussionEngine,
    StopReason,
    build_independent_brief,
)
from hub.report import render_report_markdown
from tests.fakes.adapter import FakeAdapter, FakeTurnSpec


def _profiles() -> tuple[ModelProfile, ModelProfile]:
    lead = ModelProfile(
        profile_id="lead-prof",
        adapter_id="lead-adapter",
        model="lead-m1",
        reasoning_effort="low",
        billing_mode=BillingMode.SUBSCRIPTION,
        limits=ProfileLimits(max_discussion_rounds=3),
    )
    reviewer = ModelProfile(
        profile_id="rev-prof",
        adapter_id="rev-adapter",
        model="rev-m1",
        reasoning_effort="low",
        billing_mode=BillingMode.SUBSCRIPTION,
        limits=ProfileLimits(max_discussion_rounds=3),
    )
    return lead, reviewer


def _seed(store: HubStore, root: Path, lead: ModelProfile, reviewer: ModelProfile) -> None:
    store.register_project(project_id="p1", name="P1", canonical_root=str(root), trusted=True)
    store.upsert_profile(lead)
    store.upsert_profile(reviewer)
    store.create_run(
        run_id="r1",
        project_id="p1",
        config_revision=1,
        lead_profile_id=lead.profile_id,
        objective="Evaluate concurrent scheduling proposal",
    )


def test_independent_brief_withholds_lead_preferred_answer() -> None:
    brief = build_independent_brief(
        task_name="schedule-conflict-check",
        objective="Check whether Task A and Task B can run concurrently.",
        constraints=("Task A edits src/app.py", "Task B edits src/app.py"),
        context_excerpts=("Both tasks touch dispatch() in src/app.py",),
    )
    assert "Task A edits src/app.py" in brief
    assert "independent" in brief.lower()
    # Caller cannot accidentally smuggle lead_preferred_answer into initial brief
    assert "preferred" not in brief.lower()

    adv = build_independent_brief(
        task_name="race-hunt",
        objective="Check locking under crash.",
        review_style="adversarial",
    )
    assert "ADVERSARIAL" in adv
    assert "race conditions" in adv.lower()
    assert "rubber-stamp" in adv.lower()


async def test_discussion_delivers_challenge_and_routes_clarifying_question_on_same_session(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "hub.sqlite"
    root = tmp_path / "repo"
    root.mkdir()
    lead_prof, rev_prof = _profiles()

    lead_adapter = FakeAdapter(adapter_id="lead-adapter", available_models=("lead-m1",))
    rev_adapter = FakeAdapter(adapter_id="rev-adapter", available_models=("rev-m1",))

    # Script reviewer + lead multi-turn sequence:
    # 1. Reviewer independent response identifies conflict
    rev_adapter.queue_outcome(
        "disc-r1-rev-1",
        FakeTurnSpec(
            answer=(
                "FINDING: Conflict detected — both Task A and Task B edit src/app.py.\n"
                "RECOMMENDATION: Serialize them or split src/app.py first."
            )
        ),
    )
    # 2. Lead challenges the reviewer's recommendation
    lead_adapter.queue_outcome(
        "disc-r1-lead-1",
        FakeTurnSpec(
            answer="CHALLENGE: Can Task A and Task B run concurrently in separate Git worktrees?"
        ),
    )
    # 3. Reviewer asks a clarifying question in the SAME session
    rev_adapter.queue_outcome(
        "disc-r1-rev-2",
        FakeTurnSpec(
            answer=(
                "QUESTION: Do Task A and Task B modify overlapping lines in dispatch() "
                "or separate functions?"
            )
        ),
    )
    # 4. Lead answers the clarifying question
    lead_adapter.queue_outcome(
        "disc-r1-lead-2",
        FakeTurnSpec(
            answer=(
                "ANSWER: Both edit lines 40-65 of dispatch(). "
                "Please give your final assessment."
            )
        ),
    )
    # 5. Reviewer gives final agreement in the SAME session
    rev_adapter.queue_outcome(
        "disc-r1-rev-3",
        FakeTurnSpec(
            answer=(
                "AGREED: Since both modify lines 40-65 of dispatch(), worktrees will hit a "
                "merge conflict. Serialize Task A before Task B."
            )
        ),
    )
    # 6. Lead synthesizes final recommendation
    lead_adapter.queue_outcome(
        "disc-r1-lead-final",
        FakeTurnSpec(
            answer=(
                "RECOMMENDATION: Run Task A before Task B to avoid guaranteed merge conflicts "
                "in dispatch() lines 40-65."
            )
        ),
    )

    with HubStore(db_path) as store:
        _seed(store, root, lead_prof, rev_prof)
        engine = DiscussionEngine(
            store=store,
            adapters={"lead-adapter": lead_adapter, "rev-adapter": rev_adapter},
        )
        outcome = await engine.run_consult_discussion(
            project_id="p1",
            run_id="r1",
            task_name="schedule-conflict-check",
            lead_profile=lead_prof,
            reviewer_profile=rev_prof,
            workspace_root=str(root),
            permission_scope=PermissionScope.READ_ONLY,
            objective="Check whether Task A and Task B can run concurrently.",
            constraints=("Task A edits src/app.py", "Task B edits src/app.py"),
            lead_preferred_answer="Run them in parallel in worktrees.",
            config=DiscussionConfig(max_rounds=3, attempt_prefix="disc-r1"),
        )

        assert outcome.stop_reason == StopReason.AGREED
        # Reviewer reused the exact same native session across all 3 turns
        assert len(outcome.reviewer_session_ids) == 3
        assert len(set(outcome.reviewer_session_ids)) == 1
        # Initial reviewer prompt must NOT contain the lead's preferred answer
        assert "Run them in parallel in worktrees." not in outcome.initial_reviewer_prompt

        # Single consolidated report with visible exchanges, recommendation, evidence
        report = outcome.report
        assert report.lead_profile_id == "lead-prof"
        assert "rev-prof" in report.contributors
        assert (
            "Serialize" in report.recommendation
            or "Task A before Task B" in report.recommendation
        )
        assert len(report.exchanges) >= 5
        assert all(ex.author and ex.task_name and ex.timestamp for ex in report.exchanges)

        md = render_report_markdown(report)
        assert "Recommendation" in md
        assert "Evidence" in md

        # Messages persisted in HubStore
        stored_msgs = store.list_messages("p1", run_id="r1")
        assert len(stored_msgs) >= 5


async def test_escalates_missing_user_preference_to_active_interface(tmp_path: Path) -> None:
    db_path = tmp_path / "hub.sqlite"
    root = tmp_path / "repo"
    root.mkdir()
    lead_prof, rev_prof = _profiles()

    lead_adapter = FakeAdapter(adapter_id="lead-adapter", available_models=("lead-m1",))
    rev_adapter = FakeAdapter(adapter_id="rev-adapter", available_models=("rev-m1",))

    rev_adapter.queue_outcome(
        "esc-rev-1",
        FakeTurnSpec(
            answer=(
                "USER_DECISION_NEEDED: Should we prioritize lower latency or stricter "
                "file-level isolation?"
            )
        ),
    )

    with HubStore(db_path) as store:
        _seed(store, root, lead_prof, rev_prof)
        engine = DiscussionEngine(
            store=store,
            adapters={"lead-adapter": lead_adapter, "rev-adapter": rev_adapter},
        )
        outcome = await engine.run_consult_discussion(
            project_id="p1",
            run_id="r1",
            task_name="pref-check",
            lead_profile=lead_prof,
            reviewer_profile=rev_prof,
            workspace_root=str(root),
            permission_scope=PermissionScope.READ_ONLY,
            objective="Pick isolation vs latency trade-off.",
            constraints=(),
            config=DiscussionConfig(max_rounds=3, attempt_prefix="esc"),
        )

        assert outcome.stop_reason == StopReason.WAITING_USER_PREFERENCE
        assert any("lower latency" in d for d in outcome.report.remaining_decisions)


async def test_forced_disagreement_stops_at_budget_with_dissent_intact(tmp_path: Path) -> None:
    db_path = tmp_path / "hub.sqlite"
    root = tmp_path / "repo"
    root.mkdir()
    lead_prof, rev_prof = _profiles()

    lead_adapter = FakeAdapter(adapter_id="lead-adapter", available_models=("lead-m1",))
    rev_adapter = FakeAdapter(adapter_id="rev-adapter", available_models=("rev-m1",))

    rev_adapter.queue_outcome(
        "dis-rev-1",
        FakeTurnSpec(answer="DISSENT: Approach X risks race conditions on restart."),
    )
    lead_adapter.queue_outcome(
        "dis-lead-1",
        FakeTurnSpec(answer="CHALLENGE: Approach X is simpler and uses a file lock."),
    )
    rev_adapter.queue_outcome(
        "dis-rev-2",
        FakeTurnSpec(answer="DISSENT: File lock alone still fails across stale tokens."),
    )
    lead_adapter.queue_outcome(
        "dis-lead-final",
        FakeTurnSpec(answer="RECOMMENDATION: Adopt Approach X with token rotation."),
    )

    with HubStore(db_path) as store:
        _seed(store, root, lead_prof, rev_prof)
        engine = DiscussionEngine(
            store=store,
            adapters={"lead-adapter": lead_adapter, "rev-adapter": rev_adapter},
        )
        outcome = await engine.run_consult_discussion(
            project_id="p1",
            run_id="r1",
            task_name="disagree-check",
            lead_profile=lead_prof,
            reviewer_profile=rev_prof,
            workspace_root=str(root),
            permission_scope=PermissionScope.READ_ONLY,
            objective="Evaluate Approach X.",
            constraints=(),
            config=DiscussionConfig(max_rounds=2, attempt_prefix="dis"),
        )

        assert outcome.stop_reason == StopReason.BUDGET_EXHAUSTED
        assert len(outcome.report.dissent) >= 1
        assert any("stale tokens" in d or "race conditions" in d for d in outcome.report.dissent)
        assert outcome.report.remaining_decisions

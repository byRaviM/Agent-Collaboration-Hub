"""Scoped independent review briefs and multi-turn lead/reviewer discussion engine."""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from hub.adapters.base import AgentAdapter
from hub.config import ConfigError
from hub.contracts import (
    ErrorCategory,
    ModelProfile,
    PermissionScope,
    ProviderSessionRef,
    Role,
    TurnOutcomeStatus,
    TurnRequest,
    TurnResult,
    utc_now,
)
from hub.db import HubStore
from hub.report import ConsolidatedReport, ExchangeEntry


class StopReason(StrEnum):
    """Terminal reasons a consult/discussion run stops."""

    AGREED = "agreed"
    UNRESOLVED_DISAGREEMENT = "unresolved_disagreement"
    WAITING_USER_PREFERENCE = "waiting_user_preference"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    BUDGET_EXHAUSTED = "budget_exhausted"
    FAILED = "failed"


class ReviewStyle(StrEnum):
    """Prompt framing preset for independent review briefs."""

    STANDARD = "standard"
    ADVERSARIAL = "adversarial"


@dataclass(frozen=True, slots=True)
class DiscussionConfig:
    """Bounds and naming controls for a consultation discussion."""

    max_rounds: int = 3
    turn_timeout_seconds: int = 120
    attempt_prefix: str | None = None
    min_followups: int = 0
    review_style: ReviewStyle = ReviewStyle.STANDARD


@dataclass(frozen=True, slots=True)
class DiscussionOutcome:
    """Complete result of a consult/discussion flow."""

    stop_reason: StopReason
    report: ConsolidatedReport
    reviewer_session_ids: tuple[str, ...]
    lead_session_ids: tuple[str, ...]
    initial_reviewer_prompt: str
    rounds_completed: int


def build_independent_brief(
    *,
    task_name: str,
    objective: str,
    constraints: Sequence[str] = (),
    context_excerpts: Sequence[str] = (),
    review_style: ReviewStyle | str = ReviewStyle.STANDARD,
) -> str:
    """Construct an independent review brief deliberately omitting any lead preference."""
    style = ReviewStyle(review_style) if not isinstance(review_style, ReviewStyle) else review_style
    if style == ReviewStyle.ADVERSARIAL:
        intro = [
            f"You are performing an independent ADVERSARIAL review for task `{task_name}`.",
            "Be skeptical and assume flaws exist until proven otherwise. Actively hunt for "
            "race conditions, silent data loss, security or isolation bypasses, broken "
            "assumptions, and unhandled edge cases. Do not rubber-stamp agreement without "
            "concrete evidence.",
        ]
    else:
        intro = [
            f"You are performing an independent technical review for task `{task_name}`.",
            "Assess the proposal objectively based only on the stated objective and constraints.",
        ]

    parts = [
        *intro,
        "",
        f"Objective: {objective}",
    ]
    if constraints:
        parts.append("Constraints:")
        parts.extend(f"- {c}" for c in constraints)
    if context_excerpts:
        parts.append("Context excerpts:")
        parts.extend(f"- {ex}" for ex in context_excerpts)
    parts.extend([
        "",
        "Respond concisely using one of these prefixes when applicable:",
        "- `FINDING:` for concrete risks, conflicts, or evidence",
        "- `DISSENT:` for an unresolved objection",
        "- `QUESTION:` if you need a factual clarification from the lead",
        "- `USER_DECISION_NEEDED:` if a missing user preference must be escalated",
        "- `AGREED:` if the proposal is sound and no objections remain",
    ])
    return "\n".join(parts)


_MARKER_RE = re.compile(
    r"^\s*(AGREED|DISSENT|QUESTION|USER_DECISION_NEEDED|FINDING|RECOMMENDATION)\s*:\s*(.+)$",
    re.IGNORECASE | re.MULTILINE,
)


def _extract_markers(text: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for m in _MARKER_RE.finditer(text):
        key = m.group(1).upper()
        found.setdefault(key, []).append(m.group(2).strip())
    return found


def _stop_reason_for_turn_failure(result: TurnResult) -> StopReason:
    if result.status == TurnOutcomeStatus.CANCELLED:
        return StopReason.CANCELLED
    if result.error_category == ErrorCategory.TIMEOUT:
        return StopReason.TIMEOUT
    return StopReason.FAILED


TurnExecutor = Callable[[AgentAdapter, TurnRequest, bool], Awaitable[TurnResult]]


async def _default_executor(
    adapter: AgentAdapter,
    request: TurnRequest,
    resuming: bool,
) -> TurnResult:
    if resuming:
        return await adapter.resume_session(request)
    return await adapter.start_turn(request)


class DiscussionEngine:
    """Orchestrates independent review, lead challenges, question routing, and reporting."""

    def __init__(
        self,
        *,
        store: HubStore,
        adapters: Mapping[str, AgentAdapter],
        turn_executor: TurnExecutor | None = None,
    ) -> None:
        self._store = store
        self._adapters = adapters
        self._execute = turn_executor or _default_executor

    def _adapter_for(self, profile: ModelProfile) -> AgentAdapter:
        adapter = self._adapters.get(profile.adapter_id)
        if adapter is None:
            raise ConfigError(f"adapter {profile.adapter_id!r} is not registered")
        return adapter

    async def _run_and_persist(
        self,
        *,
        project_id: str,
        run_id: str,
        assignment_id: str,
        attempt_id: str,
        profile: ModelProfile,
        role: Role,
        workspace_root: str,
        permission_scope: PermissionScope,
        prompt: str,
        deadline_seconds: int,
        session_ref: ProviderSessionRef | None,
    ) -> TurnResult:
        adapter = self._adapter_for(profile)
        idem = f"idem-{attempt_id}"
        self._store.dispatch_attempt(
            attempt_id=attempt_id,
            project_id=project_id,
            run_id=run_id,
            assignment_id=assignment_id,
            profile_id=profile.profile_id,
            model=profile.model,
            workspace_root=workspace_root,
            permission_scope=permission_scope,
            idempotency_key=idem,
            native_session_id=session_ref.native_session_id if session_ref else None,
        )
        req = TurnRequest(
            project_id=project_id,
            run_id=run_id,
            task_id=assignment_id,
            attempt_id=attempt_id,
            idempotency_key=idem,
            profile=profile,
            workspace_root=workspace_root,
            permission_scope=permission_scope,
            prompt=prompt,
            deadline_seconds=deadline_seconds,
            session_ref=session_ref,
        )
        resuming = session_ref is not None
        result = await self._execute(adapter, req, resuming)
        self._store.record_turn_completion(
            project_id=project_id,
            attempt_id=attempt_id,
            result=result,
            author_role=role,
            author_profile_id=profile.profile_id,
        )
        return result

    async def run_consult_discussion(
        self,
        *,
        project_id: str,
        run_id: str,
        task_name: str,
        lead_profile: ModelProfile,
        reviewer_profile: ModelProfile,
        workspace_root: str,
        permission_scope: PermissionScope,
        objective: str,
        constraints: Sequence[str] = (),
        context_excerpts: Sequence[str] = (),
        lead_preferred_answer: str | None = None,
        config: DiscussionConfig | None = None,
    ) -> DiscussionOutcome:
        """Run an independent review + bounded follow-up discussion and build one report."""
        cfg = config or DiscussionConfig(
            max_rounds=min(
                lead_profile.limits.max_discussion_rounds,
                reviewer_profile.limits.max_discussion_rounds,
            ),
            turn_timeout_seconds=min(
                lead_profile.limits.turn_timeout_seconds,
                reviewer_profile.limits.turn_timeout_seconds,
            ),
        )
        prefix = cfg.attempt_prefix or f"disc-{uuid.uuid4().hex[:8]}"

        rev_asgn_id = f"{prefix}-asgn-rev"
        lead_asgn_id = f"{prefix}-asgn-lead"
        self._store.create_assignment(
            assignment_id=rev_asgn_id,
            project_id=project_id,
            run_id=run_id,
            task_name=task_name,
            role=Role.REVIEWER,
            assigned_profile_id=reviewer_profile.profile_id,
            workspace_root=workspace_root,
            permission_scope=permission_scope,
        )
        self._store.create_assignment(
            assignment_id=lead_asgn_id,
            project_id=project_id,
            run_id=run_id,
            task_name=task_name,
            role=Role.LEAD,
            assigned_profile_id=lead_profile.profile_id,
            workspace_root=workspace_root,
            permission_scope=permission_scope,
        )

        initial_brief = build_independent_brief(
            task_name=task_name,
            objective=objective,
            constraints=constraints,
            context_excerpts=context_excerpts,
            review_style=cfg.review_style,
        )

        exchanges: list[ExchangeEntry] = []
        evidence: list[str] = []
        dissent: list[str] = []
        remaining_decisions: list[str] = []
        reviewer_sessions: list[str] = []
        lead_sessions: list[str] = []

        rev_ref: ProviderSessionRef | None = None
        lead_ref: ProviderSessionRef | None = None
        next_rev_prompt = initial_brief
        stop_reason = StopReason.BUDGET_EXHAUSTED
        recommendation = ""
        rounds_completed = 0

        total_in: int | None = None
        total_out: int | None = None

        def _acc_usage(res: TurnResult) -> None:
            nonlocal total_in, total_out
            if res.usage.input_tokens is not None:
                total_in = (total_in or 0) + res.usage.input_tokens
            if res.usage.output_tokens is not None:
                total_out = (total_out or 0) + res.usage.output_tokens

        for round_idx in range(1, cfg.max_rounds + 1):
            rounds_completed = round_idx
            rev_res = await self._run_and_persist(
                project_id=project_id,
                run_id=run_id,
                assignment_id=rev_asgn_id,
                attempt_id=f"{prefix}-rev-{round_idx}",
                profile=reviewer_profile,
                role=Role.REVIEWER,
                workspace_root=workspace_root,
                permission_scope=permission_scope,
                prompt=next_rev_prompt,
                deadline_seconds=cfg.turn_timeout_seconds,
                session_ref=rev_ref,
            )
            _acc_usage(rev_res)
            if rev_res.status != TurnOutcomeStatus.COMPLETED:
                stop_reason = _stop_reason_for_turn_failure(rev_res)
                remaining_decisions.append(
                    f"Reviewer turn {round_idx} ended with {rev_res.status.value}: "
                    f"{rev_res.error_message or 'no details'}"
                )
                break

            if rev_res.session_ref is not None:
                rev_ref = rev_res.session_ref
                reviewer_sessions.append(rev_ref.native_session_id)

            exchanges.append(
                ExchangeEntry(
                    author=reviewer_profile.profile_id,
                    role=Role.REVIEWER.value,
                    task_name=task_name,
                    timestamp=utc_now().isoformat(),
                    body=rev_res.answer,
                )
            )
            markers = _extract_markers(rev_res.answer)
            evidence.extend(markers.get("FINDING", ()))

            # Escalate missing user preferences immediately
            if "USER_DECISION_NEEDED" in markers:
                remaining_decisions.extend(markers["USER_DECISION_NEEDED"])
                stop_reason = StopReason.WAITING_USER_PREFERENCE
                break

            # Stop on agreement once minimum follow-ups have been completed
            if "AGREED" in markers and (round_idx > cfg.min_followups):
                stop_reason = StopReason.AGREED
                evidence.extend(markers["AGREED"])
                break

            if "DISSENT" in markers:
                dissent.extend(markers["DISSENT"])

            if round_idx >= cfg.max_rounds:
                if not dissent:
                    dissent.append(rev_res.answer)
                remaining_decisions.append(
                    f"Discussion reached max_rounds={cfg.max_rounds} with unresolved objections."
                )
                stop_reason = StopReason.BUDGET_EXHAUSTED
                break

            # Route either a clarifying question or a lead challenge to the lead
            if "QUESTION" in markers:
                lead_prompt = (
                    f"The reviewer (`{reviewer_profile.profile_id}`) raised a clarifying question "
                    f"for task `{task_name}`:\n\n{rev_res.answer}\n\n"
                    "Answer concisely with prefix `ANSWER:` and request a final assessment."
                )
            else:
                pref_block = (
                    f"\nYour earlier preferred direction (withheld from the initial brief): "
                    f"{lead_preferred_answer}\n"
                    if round_idx == 1 and lead_preferred_answer
                    else ""
                )
                lead_prompt = (
                    f"The independent reviewer (`{reviewer_profile.profile_id}`) responded to "
                    f"task `{task_name}`:\n\n{rev_res.answer}\n"
                    f"{pref_block}\n"
                    "Challenge any weak assumption or ask a focused follow-up with prefix "
                    "`CHALLENGE:` (concise, 2-4 sentences)."
                )

            lead_res = await self._run_and_persist(
                project_id=project_id,
                run_id=run_id,
                assignment_id=lead_asgn_id,
                attempt_id=f"{prefix}-lead-{round_idx}",
                profile=lead_profile,
                role=Role.LEAD,
                workspace_root=workspace_root,
                permission_scope=permission_scope,
                prompt=lead_prompt,
                deadline_seconds=cfg.turn_timeout_seconds,
                session_ref=lead_ref,
            )
            _acc_usage(lead_res)
            if lead_res.status != TurnOutcomeStatus.COMPLETED:
                stop_reason = _stop_reason_for_turn_failure(lead_res)
                remaining_decisions.append(
                    f"Lead turn {round_idx} ended with {lead_res.status.value}: "
                    f"{lead_res.error_message or 'no details'}"
                )
                break

            if lead_res.session_ref is not None:
                lead_ref = lead_res.session_ref
                lead_sessions.append(lead_ref.native_session_id)

            exchanges.append(
                ExchangeEntry(
                    author=lead_profile.profile_id,
                    role=Role.LEAD.value,
                    task_name=task_name,
                    timestamp=utc_now().isoformat(),
                    body=lead_res.answer,
                )
            )
            if rev_ref is None:
                prior_summary = "\n".join(
                    f"- {ex.author} ({ex.role}): {ex.body}" for ex in exchanges
                )
                next_rev_prompt = (
                    f"[Reconstructed summary from prior rounds for `{task_name}` — "
                    "no native session carried over]\n"
                    f"Objective: {objective}\n"
                    f"Prior exchanges:\n{prior_summary}\n\n"
                    f"Latest follow-up from lead (`{lead_profile.profile_id}`):\n"
                    f"{lead_res.answer}\n\n"
                    "Respond concisely using `AGREED:`, `DISSENT:`, `QUESTION:`, or "
                    "`USER_DECISION_NEEDED:`."
                )
            else:
                next_rev_prompt = (
                    f"Follow-up from lead (`{lead_profile.profile_id}`) in the same review:\n\n"
                    f"{lead_res.answer}\n\n"
                    "Respond concisely using `AGREED:`, `DISSENT:`, `QUESTION:`, or "
                    "`USER_DECISION_NEEDED:`."
                )

        # Synthesize one final lead recommendation if discussion reached agreement or budget limit
        if stop_reason in (StopReason.AGREED, StopReason.BUDGET_EXHAUSTED):
            synth_prompt = (
                f"Synthesize one final recommendation for task `{task_name}` (stop reason: "
                f"{stop_reason.value}). Summarize the consensus or unresolved dissent concisely "
                "starting with `RECOMMENDATION:`."
            )
            final_res = await self._run_and_persist(
                project_id=project_id,
                run_id=run_id,
                assignment_id=lead_asgn_id,
                attempt_id=f"{prefix}-lead-final",
                profile=lead_profile,
                role=Role.LEAD,
                workspace_root=workspace_root,
                permission_scope=permission_scope,
                prompt=synth_prompt,
                deadline_seconds=cfg.turn_timeout_seconds,
                session_ref=lead_ref,
            )
            _acc_usage(final_res)
            if final_res.status == TurnOutcomeStatus.COMPLETED:
                if final_res.session_ref is not None:
                    lead_sessions.append(final_res.session_ref.native_session_id)
                exchanges.append(
                    ExchangeEntry(
                        author=lead_profile.profile_id,
                        role=Role.LEAD.value,
                        task_name=task_name,
                        timestamp=utc_now().isoformat(),
                        body=final_res.answer,
                    )
                )
                rec_markers = _extract_markers(final_res.answer)
                recommendation = (
                    rec_markers["RECOMMENDATION"][0]
                    if "RECOMMENDATION" in rec_markers
                    else final_res.answer
                )

        if not recommendation and exchanges:
            recommendation = exchanges[-1].body

        contributors = tuple(dict.fromkeys([lead_profile.profile_id, reviewer_profile.profile_id]))
        report = ConsolidatedReport(
            run_id=run_id,
            project_id=project_id,
            objective=objective,
            lead_profile_id=lead_profile.profile_id,
            contributors=contributors,
            stop_reason=stop_reason.value,
            recommendation=recommendation,
            evidence=tuple(evidence),
            dissent=tuple(dissent),
            remaining_decisions=tuple(remaining_decisions),
            exchanges=tuple(exchanges),
            usage_summary={
                "input_tokens": total_in,
                "output_tokens": total_out,
            },
        )
        return DiscussionOutcome(
            stop_reason=stop_reason,
            report=report,
            reviewer_session_ids=tuple(reviewer_sessions),
            lead_session_ids=tuple(lead_sessions),
            initial_reviewer_prompt=initial_brief,
            rounds_completed=rounds_completed,
        )

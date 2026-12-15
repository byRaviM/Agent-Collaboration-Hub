"""Adapter contract tests exercised against the deterministic fake provider."""

from __future__ import annotations

import asyncio

import pytest

from hub.adapters.base import CapabilityError
from hub.contracts import (
    ErrorCategory,
    EventKind,
    ModelProfile,
    NormalizedEvent,
    PermissionScope,
    TurnOutcomeStatus,
    TurnRequest,
    UsageMetrics,
)
from tests.fakes.adapter import FakeAdapter, FakeTurnSpec


def _make_profile(
    *,
    profile_id: str = "fake-default",
    adapter_id: str = "fake",
    model: str | None = "fake-model-a",
    reasoning_effort: str | None = "low",
) -> ModelProfile:
    return ModelProfile(
        profile_id=profile_id,
        adapter_id=adapter_id,
        model=model,
        reasoning_effort=reasoning_effort,
    )


def _make_request(
    *,
    attempt_id: str = "att-1",
    project_id: str = "proj-1",
    run_id: str = "run-1",
    task_id: str = "task-1",
    idempotency_key: str = "idem-1",
    profile: ModelProfile | None = None,
    workspace_root: str = "C:/work/proj-1",
    permission_scope: PermissionScope = PermissionScope.READ_ONLY,
    prompt: str = "hello",
    session_ref=None,
) -> TurnRequest:
    return TurnRequest(
        project_id=project_id,
        run_id=run_id,
        task_id=task_id,
        attempt_id=attempt_id,
        idempotency_key=idempotency_key,
        profile=profile or _make_profile(),
        workspace_root=workspace_root,
        permission_scope=permission_scope,
        prompt=prompt,
        session_ref=session_ref,
    )


async def test_probe_reports_capabilities_and_models() -> None:
    adapter = FakeAdapter()
    probe = await adapter.probe()
    assert probe.available is True
    assert probe.adapter_id == "fake"
    assert probe.capabilities.native_resume is True
    assert probe.capabilities.model_selection is True
    assert "fake-model-a" in probe.available_models


async def test_start_turn_success_emits_ordered_events_and_preserves_unknown_usage() -> None:
    adapter = FakeAdapter()
    streamed: list[NormalizedEvent] = []

    async def on_event(ev: NormalizedEvent) -> None:
        streamed.append(ev)

    result = await adapter.start_turn(
        _make_request(prompt="Remember code ALPHA-99"),
        on_event=on_event,
    )
    assert result.status == TurnOutcomeStatus.COMPLETED
    assert result.session_ref is not None
    assert [ev.kind for ev in streamed] == [
        EventKind.TURN_STARTED,
        EventKind.MESSAGE_DELTA,
        EventKind.TURN_COMPLETED,
    ]
    assert result.events == streamed
    # Unknown usage must remain None, never fabricated as 0
    assert result.usage == UsageMetrics()
    assert result.usage.input_tokens is None
    assert result.usage.total_tokens is None


async def test_concurrent_sessions_resume_independently_and_scope_checked() -> None:
    adapter = FakeAdapter()
    req_a = _make_request(attempt_id="att-a", idempotency_key="k-a", prompt="Secret word: cobalt")
    req_b = _make_request(attempt_id="att-b", idempotency_key="k-b", prompt="Secret word: amber")

    res_a1, res_b1 = await asyncio.gather(
        adapter.start_turn(req_a),
        adapter.start_turn(req_b),
    )
    assert res_a1.session_ref is not None and res_b1.session_ref is not None
    assert res_a1.session_ref.native_session_id != res_b1.session_ref.native_session_id

    res_a2 = await adapter.resume_session(
        _make_request(
            attempt_id="att-a2",
            idempotency_key="k-a2",
            prompt="What was my secret word?",
            session_ref=res_a1.session_ref,
        )
    )
    res_b2 = await adapter.resume_session(
        _make_request(
            attempt_id="att-b2",
            idempotency_key="k-b2",
            prompt="What was my secret word?",
            session_ref=res_b1.session_ref,
        )
    )
    assert "cobalt" in res_a2.answer
    assert "amber" not in res_a2.answer
    assert "amber" in res_b2.answer
    assert "cobalt" not in res_b2.answer

    # Cross-project or cross-profile resume must fail closed
    with pytest.raises(CapabilityError):
        await adapter.resume_session(
            _make_request(
                attempt_id="att-cross",
                project_id="proj-other",
                idempotency_key="k-cross",
                prompt="leak?",
                session_ref=res_a1.session_ref,
            )
        )


async def test_slow_turn_can_be_cancelled_mid_flight() -> None:
    adapter = FakeAdapter()
    adapter.queue_outcome(
        "att-slow",
        FakeTurnSpec(mode="slow", delay_seconds=5.0, answer="should not finish"),
    )

    task = asyncio.create_task(adapter.start_turn(_make_request(attempt_id="att-slow")))
    await asyncio.sleep(0.05)
    await adapter.cancel("att-slow")
    result = await task

    assert result.status == TurnOutcomeStatus.CANCELLED
    assert result.error_category == ErrorCategory.CANCELLED
    assert result.events[-1].kind == EventKind.TURN_CANCELLED


@pytest.mark.parametrize(
    ("mode", "category", "expected_status", "expected_event"),
    [
        ("failed", ErrorCategory.QUOTA, TurnOutcomeStatus.FAILED, EventKind.TURN_FAILED),
        ("failed", ErrorCategory.AUTH, TurnOutcomeStatus.FAILED, EventKind.TURN_FAILED),
        ("interrupted", None, TurnOutcomeStatus.INTERRUPTED, EventKind.TURN_INTERRUPTED),
        ("session_expired", None, TurnOutcomeStatus.SESSION_EXPIRED, EventKind.TURN_FAILED),
    ],
)
async def test_scripted_failure_interrupted_and_expired_outcomes(
    mode: str,
    category: ErrorCategory | None,
    expected_status: TurnOutcomeStatus,
    expected_event: EventKind,
) -> None:
    adapter = FakeAdapter()
    adapter.queue_outcome(
        "att-scripted",
        FakeTurnSpec(
            mode=mode,
            error_category=category,
            error_message=f"simulated {mode}",
        ),
    )
    result = await adapter.start_turn(_make_request(attempt_id="att-scripted"))
    assert result.status == expected_status
    assert result.events[-1].kind == expected_event
    if mode == "session_expired":
        assert result.error_category == ErrorCategory.SESSION_EXPIRED


async def test_expire_session_returns_session_expired_on_resume() -> None:
    adapter = FakeAdapter()
    first = await adapter.start_turn(_make_request(attempt_id="att-1"))
    assert first.session_ref is not None

    adapter.expire_session(first.session_ref.native_session_id)
    resumed = await adapter.resume_session(
        _make_request(
            attempt_id="att-2",
            idempotency_key="idem-2",
            session_ref=first.session_ref,
        )
    )
    assert resumed.status == TurnOutcomeStatus.SESSION_EXPIRED
    assert resumed.error_category == ErrorCategory.SESSION_EXPIRED


async def test_restricted_variant_enforces_no_resume_no_model_and_text_only() -> None:
    restricted = FakeAdapter.restricted()
    profile = _make_profile(
        profile_id="restricted-prof",
        adapter_id="fake-restricted",
        model=None,
        reasoning_effort=None,
    )

    # TEXT_ONLY fresh turn works
    res = await restricted.start_turn(
        _make_request(
            attempt_id="att-r1",
            profile=profile,
            permission_scope=PermissionScope.TEXT_ONLY,
            prompt="Review this excerpt",
        )
    )
    assert res.status == TurnOutcomeStatus.COMPLETED
    assert res.session_ref is None

    # Resume, READ_ONLY, WORKSPACE_WRITE, and explicit model must all fail closed
    with pytest.raises(CapabilityError):
        await restricted.resume_session(
            _make_request(
                attempt_id="att-r2",
                profile=profile,
                permission_scope=PermissionScope.TEXT_ONLY,
            )
        )

    for bad_scope in (PermissionScope.READ_ONLY, PermissionScope.WORKSPACE_WRITE):
        with pytest.raises(CapabilityError):
            await restricted.start_turn(
                _make_request(
                    attempt_id=f"att-{bad_scope}",
                    profile=profile,
                    permission_scope=bad_scope,
                )
            )

    with pytest.raises(CapabilityError):
        await restricted.start_turn(
            _make_request(
                attempt_id="att-bad-model",
                profile=_make_profile(
                    profile_id="bad",
                    adapter_id="fake-restricted",
                    model="fake-model-a",
                    reasoning_effort=None,
                ),
                permission_scope=PermissionScope.TEXT_ONLY,
            )
        )

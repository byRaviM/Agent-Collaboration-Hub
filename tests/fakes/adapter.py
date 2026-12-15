"""Deterministic fake adapter supporting scripted success, slow, failed, interrupted,
session-expired, and capability-restricted behaviors.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field

from hub.adapters.base import AgentAdapter, CapabilityError, EventCallback, require_capabilities
from hub.config import ConfigError
from hub.contracts import (
    AdapterCapabilities,
    BillingMode,
    ErrorCategory,
    EventKind,
    ModelProfile,
    NormalizedEvent,
    ProbeResult,
    ProviderSessionRef,
    TurnOutcomeStatus,
    TurnRequest,
    TurnResult,
    UsageMetrics,
)


@dataclass(slots=True)
class FakeTurnSpec:
    """Scripted outcome configuration for a single FakeAdapter attempt."""

    mode: str = "success"
    answer: str | None = None
    delay_seconds: float = 0.0
    error_category: ErrorCategory | None = None
    error_message: str | None = None
    usage: UsageMetrics | None = None


@dataclass(slots=True)
class _SessionState:
    scope: ProviderSessionRef
    prompts: list[str] = field(default_factory=list)


async def _emit(
    events: list[NormalizedEvent],
    on_event: EventCallback | None,
    event: NormalizedEvent,
) -> None:
    events.append(event)
    if on_event is not None:
        maybe_awaitable = on_event(event)
        if maybe_awaitable is not None:
            await maybe_awaitable


class FakeAdapter(AgentAdapter):
    """In-memory deterministic fake provider implementing AgentAdapter."""

    def __init__(
        self,
        *,
        adapter_id: str = "fake",
        available_models: tuple[str, ...] = ("fake-model-a", "fake-model-b"),
        allowed_efforts: tuple[str, ...] = ("low", "medium", "high"),
        capabilities: AdapterCapabilities | None = None,
    ) -> None:
        self._adapter_id = adapter_id
        self._available_models = available_models
        self._allowed_efforts = allowed_efforts
        self._capabilities = capabilities or AdapterCapabilities(
            native_resume=True,
            multi_turn_streaming=True,
            structured_output=True,
            enforced_read_only=True,
            workspace_editing=True,
            cancellation=True,
            model_selection=True,
            supported_auth=(BillingMode.SUBSCRIPTION,),
        )
        self._specs: dict[str, FakeTurnSpec] = {}
        self._sessions: dict[str, _SessionState] = {}
        self._expired_sessions: set[str] = set()
        self._cancel_events: dict[str, asyncio.Event] = {}

    @classmethod
    def restricted(cls, adapter_id: str = "fake-restricted") -> FakeAdapter:
        """Create a capability-restricted variant with no resume, model select, or editing."""
        return cls(
            adapter_id=adapter_id,
            available_models=(),
            allowed_efforts=(),
            capabilities=AdapterCapabilities(
                native_resume=False,
                multi_turn_streaming=False,
                structured_output=True,
                enforced_read_only=False,
                workspace_editing=False,
                cancellation=False,
                model_selection=False,
                supported_auth=(BillingMode.SUBSCRIPTION,),
            ),
        )

    @property
    def adapter_id(self) -> str:
        return self._adapter_id

    @property
    def capabilities(self) -> AdapterCapabilities:
        return self._capabilities

    def queue_outcome(self, attempt_id: str, spec: FakeTurnSpec) -> None:
        """Register a scripted outcome for a given attempt_id."""
        self._specs[attempt_id] = spec

    def expire_session(self, native_session_id: str) -> None:
        """Mark an existing native session as expired."""
        self._expired_sessions.add(native_session_id)

    async def probe(self) -> ProbeResult:
        return ProbeResult(
            adapter_id=self._adapter_id,
            available=True,
            version="fake-1.0.0",
            capabilities=self._capabilities,
            available_models=self._available_models,
        )

    def validate_profile(self, profile: ModelProfile) -> None:
        if profile.billing_mode not in self._capabilities.supported_auth:
            raise ConfigError(
                f"billing_mode {profile.billing_mode!r} not supported by {self._adapter_id}"
            )
        if self._capabilities.model_selection:
            if not profile.model:
                raise ConfigError("model is required when model_selection is enabled")
            if profile.model not in self._available_models:
                raise ConfigError(
                    f"unresolved model {profile.model!r} for adapter {self._adapter_id}"
                )
        elif profile.model is not None:
            raise ConfigError(
                f"adapter {self._adapter_id} does not support model selection"
            )
        if profile.reasoning_effort is not None and (
            profile.reasoning_effort not in self._allowed_efforts
        ):
            raise ConfigError(
                f"unsupported reasoning_effort {profile.reasoning_effort!r}"
            )

    async def start_turn(
        self,
        request: TurnRequest,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        require_capabilities(self._capabilities, request, resuming=False)
        return await self._execute_turn(request, session_state=None, on_event=on_event)

    async def resume_session(
        self,
        request: TurnRequest,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        require_capabilities(self._capabilities, request, resuming=True)
        if request.session_ref is None:
            raise CapabilityError("resume_session requires an explicit session_ref")

        ref = request.session_ref
        if (
            ref.adapter_id != self._adapter_id
            or ref.project_id != request.project_id
            or ref.profile_id != request.profile.profile_id
            or ref.workspace_root != request.workspace_root
            or ref.permission_scope != request.permission_scope
        ):
            raise CapabilityError("session_ref scope does not match turn request scope")

        if ref.native_session_id in self._expired_sessions:
            events: list[NormalizedEvent] = []
            await _emit(
                events,
                on_event,
                NormalizedEvent(kind=EventKind.TURN_STARTED, attempt_id=request.attempt_id),
            )
            await _emit(
                events,
                on_event,
                NormalizedEvent(
                    kind=EventKind.TURN_FAILED,
                    attempt_id=request.attempt_id,
                    message="session expired",
                ),
            )
            return TurnResult(
                status=TurnOutcomeStatus.SESSION_EXPIRED,
                session_ref=ref,
                error_category=ErrorCategory.SESSION_EXPIRED,
                error_message="provider session expired",
                events=events,
            )

        state = self._sessions.get(ref.native_session_id)
        if state is None:
            return TurnResult(
                status=TurnOutcomeStatus.SESSION_EXPIRED,
                session_ref=ref,
                error_category=ErrorCategory.SESSION_EXPIRED,
                error_message="unknown native session",
            )
        return await self._execute_turn(request, session_state=state, on_event=on_event)

    async def cancel(self, attempt_id: str) -> None:
        ev = self._cancel_events.get(attempt_id)
        if ev is not None:
            ev.set()

    async def close(self) -> None:
        for ev in self._cancel_events.values():
            ev.set()

    async def _execute_turn(
        self,
        request: TurnRequest,
        *,
        session_state: _SessionState | None,
        on_event: EventCallback | None,
    ) -> TurnResult:
        spec = self._specs.get(request.attempt_id, FakeTurnSpec())
        cancel_ev = asyncio.Event()
        self._cancel_events[request.attempt_id] = cancel_ev
        events: list[NormalizedEvent] = []

        try:
            await _emit(
                events,
                on_event,
                NormalizedEvent(kind=EventKind.TURN_STARTED, attempt_id=request.attempt_id),
            )

            if spec.delay_seconds > 0:
                try:
                    await asyncio.wait_for(cancel_ev.wait(), timeout=spec.delay_seconds)
                except TimeoutError:
                    pass

            if cancel_ev.is_set():
                await _emit(
                    events,
                    on_event,
                    NormalizedEvent(
                        kind=EventKind.TURN_CANCELLED,
                        attempt_id=request.attempt_id,
                        message="cancelled",
                    ),
                )
                return TurnResult(
                    status=TurnOutcomeStatus.CANCELLED,
                    session_ref=session_state.scope if session_state else None,
                    error_category=ErrorCategory.CANCELLED,
                    error_message="turn cancelled",
                    events=events,
                )

            if spec.mode == "failed":
                cat = spec.error_category or ErrorCategory.UNKNOWN
                msg = spec.error_message or "scripted failure"
                await _emit(
                    events,
                    on_event,
                    NormalizedEvent(
                        kind=EventKind.TURN_FAILED,
                        attempt_id=request.attempt_id,
                        message=msg,
                    ),
                )
                return TurnResult(
                    status=TurnOutcomeStatus.FAILED,
                    session_ref=session_state.scope if session_state else None,
                    error_category=cat,
                    error_message=msg,
                    events=events,
                )

            if spec.mode == "interrupted":
                msg = spec.error_message or "turn interrupted"
                await _emit(
                    events,
                    on_event,
                    NormalizedEvent(
                        kind=EventKind.TURN_INTERRUPTED,
                        attempt_id=request.attempt_id,
                        message=msg,
                    ),
                )
                return TurnResult(
                    status=TurnOutcomeStatus.INTERRUPTED,
                    session_ref=session_state.scope if session_state else None,
                    error_category=spec.error_category or ErrorCategory.TRANSPORT,
                    error_message=msg,
                    events=events,
                )

            if spec.mode == "session_expired":
                msg = spec.error_message or "session expired"
                await _emit(
                    events,
                    on_event,
                    NormalizedEvent(
                        kind=EventKind.TURN_FAILED,
                        attempt_id=request.attempt_id,
                        message=msg,
                    ),
                )
                return TurnResult(
                    status=TurnOutcomeStatus.SESSION_EXPIRED,
                    session_ref=session_state.scope if session_state else None,
                    error_category=ErrorCategory.SESSION_EXPIRED,
                    error_message=msg,
                    events=events,
                )

            # Successful execution
            out_ref: ProviderSessionRef | None = None
            if session_state is not None:
                session_state.prompts.append(request.prompt)
                out_ref = session_state.scope
                history = list(session_state.prompts)
            elif self._capabilities.native_resume:
                native_id = f"fake-sess-{uuid.uuid4().hex[:10]}"
                out_ref = ProviderSessionRef(
                    adapter_id=self._adapter_id,
                    profile_id=request.profile.profile_id,
                    project_id=request.project_id,
                    workspace_root=request.workspace_root,
                    permission_scope=request.permission_scope,
                    native_session_id=native_id,
                )
                self._sessions[native_id] = _SessionState(
                    scope=out_ref,
                    prompts=[request.prompt],
                )
                history = [request.prompt]
            else:
                history = [request.prompt]

            answer = spec.answer
            if answer is None:
                answer = f"fake-reply[{len(history)}]: " + " | ".join(history)

            await _emit(
                events,
                on_event,
                NormalizedEvent(
                    kind=EventKind.MESSAGE_DELTA,
                    attempt_id=request.attempt_id,
                    message=answer,
                ),
            )
            await _emit(
                events,
                on_event,
                NormalizedEvent(kind=EventKind.TURN_COMPLETED, attempt_id=request.attempt_id),
            )
            return TurnResult(
                status=TurnOutcomeStatus.COMPLETED,
                answer=answer,
                session_ref=out_ref,
                usage=spec.usage or UsageMetrics(),
                events=events,
            )
        finally:
            self._cancel_events.pop(request.attempt_id, None)

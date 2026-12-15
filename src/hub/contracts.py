"""Core domain contracts, enums, capability flags, and turn schemas."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class StrictModel(BaseModel):
    """Base Pydantic model rejecting unknown fields."""

    model_config = ConfigDict(extra="forbid")


class BillingMode(StrEnum):
    """Permitted billing routes for an adapter profile."""

    SUBSCRIPTION = "subscription"
    API = "api"


class PermissionScope(StrEnum):
    """Execution permissions granted to an adapter turn."""

    TEXT_ONLY = "text_only"
    READ_ONLY = "read_only"
    WORKSPACE_WRITE = "workspace_write"


class Role(StrEnum):
    """Bounded authority roles within a collaboration run."""

    LEAD = "lead"
    WORKER = "worker"
    REVIEWER = "reviewer"


class TaskStatus(StrEnum):
    """Durable lifecycle states for an assignment or attempt."""

    QUEUED = "queued"
    RUNNING = "running"
    WAITING_INPUT = "waiting_input"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class TurnOutcomeStatus(StrEnum):
    """Normalized adapter outcome status for a single turn."""

    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    SESSION_EXPIRED = "session_expired"
    WAITING_INPUT = "waiting_input"


class ErrorCategory(StrEnum):
    """Normalized provider/transport failure classifications."""

    AUTH = "auth"
    QUOTA = "quota"
    PERMISSION_DENIED = "permission_denied"
    INVALID_MODEL = "invalid_model"
    SESSION_EXPIRED = "session_expired"
    TIMEOUT = "timeout"
    TRANSPORT = "transport"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class EventKind(StrEnum):
    """Normalized events emitted during adapter turns and stored in the hub."""

    TURN_STARTED = "turn.started"
    MESSAGE_DELTA = "message.delta"
    TOOL_DENIED = "tool.denied"
    QUESTION_RAISED = "question.raised"
    TURN_COMPLETED = "turn.completed"
    TURN_FAILED = "turn.failed"
    TURN_CANCELLED = "turn.cancelled"
    TURN_INTERRUPTED = "turn.interrupted"


class AdapterCapabilities(BaseModel):
    """Truthful capability flags declared by an adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    native_resume: bool
    multi_turn_streaming: bool
    structured_output: bool
    enforced_read_only: bool
    workspace_editing: bool
    cancellation: bool
    model_selection: bool
    supported_auth: tuple[BillingMode, ...] = (BillingMode.SUBSCRIPTION,)


class ProbeResult(StrictModel):
    """Installation, version, capability, and model discovery output."""

    adapter_id: str
    available: bool
    version: str
    capabilities: AdapterCapabilities
    available_models: tuple[str, ...] = ()
    detail: str | None = None


class ProfileLimits(StrictModel):
    """Per-profile execution defaults and budget limits."""

    turn_timeout_seconds: int = Field(default=600, ge=1)
    run_limit_seconds: int = Field(default=1800, ge=1)
    max_discussion_rounds: int = Field(default=3, ge=1)


class ModelProfile(StrictModel):
    """Validated model profile binding an adapter, model, and billing mode."""

    profile_id: str = Field(min_length=1)
    adapter_id: str = Field(min_length=1)
    model: str | None = Field(default=None, min_length=1)
    reasoning_effort: str | None = Field(default=None, min_length=1)
    billing_mode: BillingMode = BillingMode.SUBSCRIPTION
    limits: ProfileLimits = Field(default_factory=ProfileLimits)


class ProfileRegistryConfig(StrictModel):
    """Versioned profile registry configuration document."""

    schema_version: Literal[1]
    profiles: list[ModelProfile] = Field(min_length=1)


class UsageMetrics(StrictModel):
    """Provider token usage; unknown fields MUST remain None rather than 0."""

    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    thinking_tokens: int | None = Field(default=None, ge=0)
    cache_read_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)


class ArtifactRef(StrictModel):
    """Project-scoped reference to an artifact produced during a turn."""

    path: str = Field(min_length=1)
    kind: str = Field(default="file", min_length=1)
    sha256: str | None = None


class TestOutcome(StrictModel):
    """Structured verification result reported for a turn."""

    command: str = Field(min_length=1)
    exit_code: int
    passed: bool
    summary: str = ""


class ProviderSessionRef(StrictModel):
    """Opaque provider session handle scoped strictly to project/profile/workspace."""

    adapter_id: str = Field(min_length=1)
    profile_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    workspace_root: str = Field(min_length=1)
    permission_scope: PermissionScope
    native_session_id: str = Field(min_length=1)


class TurnRequest(StrictModel):
    """Immutable turn execution request passed to an adapter."""

    project_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    profile: ModelProfile
    workspace_root: str = Field(min_length=1)
    permission_scope: PermissionScope
    prompt: str = Field(min_length=1)
    deadline_seconds: int = Field(default=600, ge=1)
    session_ref: ProviderSessionRef | None = None


class NormalizedEvent(StrictModel):
    """Normalized turn event emitted by an adapter."""

    kind: EventKind
    attempt_id: str = Field(min_length=1)
    timestamp: datetime = Field(default_factory=utc_now)
    message: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)


class TurnResult(StrictModel):
    """Normalized result returned by an adapter turn."""

    status: TurnOutcomeStatus
    answer: str = ""
    artifacts: list[ArtifactRef] = Field(default_factory=list)
    tests: list[TestOutcome] = Field(default_factory=list)
    session_ref: ProviderSessionRef | None = None
    usage: UsageMetrics = Field(default_factory=UsageMetrics)
    error_category: ErrorCategory | None = None
    error_message: str | None = None
    events: list[NormalizedEvent] = Field(default_factory=list)

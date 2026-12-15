"""Base adapter protocol, fail-closed capability checks, and adapter errors."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable

from hub.contracts import (
    AdapterCapabilities,
    ErrorCategory,
    ModelProfile,
    NormalizedEvent,
    PermissionScope,
    ProbeResult,
    TurnRequest,
    TurnResult,
)

EventCallback = Callable[[NormalizedEvent], Awaitable[None] | None]


class AdapterError(RuntimeError):
    """Base error raised by adapters with a normalized ErrorCategory."""

    def __init__(self, category: ErrorCategory, message: str) -> None:
        super().__init__(message)
        self.category = category


class CapabilityError(AdapterError):
    """Raised when a requested operation exceeds declared adapter capabilities."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCategory.PERMISSION_DENIED, message)


def require_capabilities(
    capabilities: AdapterCapabilities,
    request: TurnRequest,
    *,
    resuming: bool,
) -> None:
    """Fail closed if the adapter cannot safely satisfy the turn request."""
    if request.profile.billing_mode not in capabilities.supported_auth:
        raise CapabilityError(
            f"billing_mode {request.profile.billing_mode!r} is not supported"
        )
    if capabilities.model_selection and request.profile.model is None:
        raise CapabilityError("profile.model is required when model_selection is enabled")
    if not capabilities.model_selection and request.profile.model is not None:
        raise CapabilityError("adapter does not support explicit model selection")
    if resuming and not capabilities.native_resume:
        raise CapabilityError("adapter does not support native session resume")
    if (
        request.permission_scope == PermissionScope.READ_ONLY
        and not capabilities.enforced_read_only
    ):
        raise CapabilityError("adapter does not support enforced read-only access")
    if (
        request.permission_scope == PermissionScope.WORKSPACE_WRITE
        and not capabilities.workspace_editing
    ):
        raise CapabilityError("adapter does not support workspace editing")


class AgentAdapter(ABC):
    """Abstract adapter interface implemented by real and fake provider backends."""

    @property
    @abstractmethod
    def adapter_id(self) -> str:
        """Stable identifier for this adapter."""

    @property
    @abstractmethod
    def capabilities(self) -> AdapterCapabilities:
        """Truthful capability flags for this adapter."""

    @abstractmethod
    async def probe(self) -> ProbeResult:
        """Inspect installation, capabilities, and available models."""

    @abstractmethod
    def validate_profile(self, profile: ModelProfile) -> None:
        """Validate adapter-specific profile constraints or raise ConfigError."""

    @abstractmethod
    async def start_turn(
        self,
        request: TurnRequest,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        """Start a fresh provider session and execute one turn."""

    @abstractmethod
    async def resume_session(
        self,
        request: TurnRequest,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        """Resume an explicit provider session and execute one follow-up turn."""

    @abstractmethod
    async def cancel(self, attempt_id: str) -> None:
        """Cancel an active turn attempt if supported."""

    @abstractmethod
    async def close(self) -> None:
        """Release adapter resources."""

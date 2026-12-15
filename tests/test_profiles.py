"""Tests for versioned profile schema validation and adapter binding."""

from __future__ import annotations

import pytest

from hub.adapters.base import AgentAdapter
from hub.config import ConfigError, load_profile_registry
from hub.contracts import (
    AdapterCapabilities,
    BillingMode,
    ModelProfile,
    ProbeResult,
    TurnRequest,
    TurnResult,
)


class _StubAdapter(AgentAdapter):
    def __init__(
        self,
        adapter_id: str,
        *,
        available_models: tuple[str, ...] = ("model-a", "model-b"),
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
            workspace_editing=False,
            cancellation=True,
            model_selection=True,
            supported_auth=(BillingMode.SUBSCRIPTION,),
        )

    @property
    def adapter_id(self) -> str:
        return self._adapter_id

    @property
    def capabilities(self) -> AdapterCapabilities:
        return self._capabilities

    async def probe(self) -> ProbeResult:
        return ProbeResult(
            adapter_id=self._adapter_id,
            available=True,
            version="0.1.0",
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
                raise ConfigError("model is required when adapter supports model selection")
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

    async def start_turn(self, request: TurnRequest, on_event=None) -> TurnResult:
        raise NotImplementedError

    async def resume_session(self, request: TurnRequest, on_event=None) -> TurnResult:
        raise NotImplementedError

    async def cancel(self, attempt_id: str) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        return None


def _adapters() -> dict[str, AgentAdapter]:
    return {
        "stub": _StubAdapter("stub"),
        "no-model": _StubAdapter(
            "no-model",
            available_models=(),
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
        ),
    }


def test_accepts_two_profiles_backed_by_same_adapter() -> None:
    raw = {
        "schema_version": 1,
        "profiles": [
            {
                "profile_id": "stub-fast",
                "adapter_id": "stub",
                "model": "model-a",
                "reasoning_effort": "low",
                "billing_mode": "subscription",
            },
            {
                "profile_id": "stub-deep",
                "adapter_id": "stub",
                "model": "model-b",
                "reasoning_effort": "high",
                "billing_mode": "subscription",
                "limits": {"turn_timeout_seconds": 300, "max_discussion_rounds": 2},
            },
        ],
    }

    registry = load_profile_registry(raw, _adapters())
    assert len(registry.profiles) == 2
    assert registry.get("stub-fast").model == "model-a"
    assert registry.get("stub-deep").reasoning_effort == "high"
    assert registry.get("stub-deep").limits.turn_timeout_seconds == 300


@pytest.mark.parametrize(
    "raw_override",
    [
        {"schema_version": 2},
        {},
    ],
)
def test_rejects_missing_or_unsupported_schema_version(raw_override: dict) -> None:
    raw = {
        **raw_override,
        "profiles": [
            {
                "profile_id": "stub-fast",
                "adapter_id": "stub",
                "model": "model-a",
            }
        ],
    }
    with pytest.raises(ConfigError):
        load_profile_registry(raw, _adapters())


def test_rejects_unknown_adapter() -> None:
    raw = {
        "schema_version": 1,
        "profiles": [
            {
                "profile_id": "ghost",
                "adapter_id": "does-not-exist",
                "model": "model-a",
            }
        ],
    }
    with pytest.raises(ConfigError, match="unknown adapter"):
        load_profile_registry(raw, _adapters())


def test_rejects_duplicate_profile_ids() -> None:
    raw = {
        "schema_version": 1,
        "profiles": [
            {"profile_id": "dup", "adapter_id": "stub", "model": "model-a"},
            {"profile_id": "dup", "adapter_id": "stub", "model": "model-b"},
        ],
    }
    with pytest.raises(ConfigError, match="duplicate profile_id"):
        load_profile_registry(raw, _adapters())


@pytest.mark.parametrize(
    "bad_profile",
    [
        {"profile_id": "x", "adapter_id": "stub", "model": "model-a", "unknown_flag": True},
        {
            "profile_id": "x",
            "adapter_id": "stub",
            "model": "model-a",
            "limits": {"bogus_limit": 5},
        },
        {"profile_id": "x", "adapter_id": "stub", "model": "model-a", "reasoning_effort": "ultra"},
    ],
)
def test_rejects_unsupported_settings(bad_profile: dict) -> None:
    raw = {"schema_version": 1, "profiles": [bad_profile]}
    with pytest.raises(ConfigError):
        load_profile_registry(raw, _adapters())


def test_rejects_unresolved_or_disallowed_model_selection() -> None:
    with pytest.raises(ConfigError, match="unresolved model"):
        load_profile_registry(
            {
                "schema_version": 1,
                "profiles": [
                    {"profile_id": "bad-model", "adapter_id": "stub", "model": "nonexistent"}
                ],
            },
            _adapters(),
        )

    with pytest.raises(ConfigError, match="model is required"):
        load_profile_registry(
            {
                "schema_version": 1,
                "profiles": [{"profile_id": "missing-model", "adapter_id": "stub"}],
            },
            _adapters(),
        )

    with pytest.raises(ConfigError, match="does not support model selection"):
        load_profile_registry(
            {
                "schema_version": 1,
                "profiles": [
                    {"profile_id": "forced-model", "adapter_id": "no-model", "model": "model-a"}
                ],
            },
            _adapters(),
        )

    # Valid profile on no-model adapter omits model
    reg = load_profile_registry(
        {
            "schema_version": 1,
            "profiles": [{"profile_id": "plain", "adapter_id": "no-model"}],
        },
        _adapters(),
    )
    assert reg.get("plain").model is None


def test_rejects_unsupported_billing_mode() -> None:
    raw = {
        "schema_version": 1,
        "profiles": [
            {
                "profile_id": "api-attempt",
                "adapter_id": "stub",
                "model": "model-a",
                "billing_mode": "api",
            }
        ],
    }
    with pytest.raises(ConfigError, match="billing_mode"):
        load_profile_registry(raw, _adapters())

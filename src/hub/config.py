"""Versioned profile configuration loader and registry."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError

from hub.adapters.base import AgentAdapter
from hub.contracts import ModelProfile, ProfileRegistryConfig


class ConfigError(ValueError):
    """Raised when profile or hub configuration is invalid or unsupported."""


class ProfileRegistry:
    """In-memory index of validated ModelProfile objects."""

    def __init__(self, profiles: list[ModelProfile]) -> None:
        self._by_id: dict[str, ModelProfile] = {}
        for profile in profiles:
            if profile.profile_id in self._by_id:
                raise ConfigError(f"duplicate profile_id: {profile.profile_id!r}")
            self._by_id[profile.profile_id] = profile

    @property
    def profiles(self) -> tuple[ModelProfile, ...]:
        """Return all registered profiles in insertion order."""
        return tuple(self._by_id.values())

    def get(self, profile_id: str) -> ModelProfile:
        """Fetch a validated profile by ID or raise ConfigError."""
        try:
            return self._by_id[profile_id]
        except KeyError as exc:
            raise ConfigError(f"unknown profile_id: {profile_id!r}") from exc


def load_profile_registry(
    raw: Mapping[str, Any],
    known_adapters: Mapping[str, AgentAdapter],
) -> ProfileRegistry:
    """Parse and validate a versioned profile config against registered adapters."""
    try:
        parsed = ProfileRegistryConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid profile configuration: {exc}") from exc

    seen_ids: set[str] = set()
    for profile in parsed.profiles:
        if profile.profile_id in seen_ids:
            raise ConfigError(f"duplicate profile_id: {profile.profile_id!r}")
        seen_ids.add(profile.profile_id)

        adapter = known_adapters.get(profile.adapter_id)
        if adapter is None:
            raise ConfigError(
                f"profile {profile.profile_id!r} references unknown adapter {profile.adapter_id!r}"
            )
        adapter.validate_profile(profile)

    return ProfileRegistry(parsed.profiles)

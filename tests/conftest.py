"""Pytest configuration ensuring live provider tests stay strictly opt-in."""

from __future__ import annotations

import pytest


def pytest_collection_modifyitems(
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    """Skip @pytest.mark.live tests unless `-m live` is explicitly requested."""
    markexpr = (config.option.markexpr or "").strip()
    if "live" in markexpr and "not live" not in markexpr:
        return
    skip_live = pytest.mark.skip(reason="live tests are opt-in; pass -m live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)

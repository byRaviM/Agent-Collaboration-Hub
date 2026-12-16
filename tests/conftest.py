"""Keep pytest sessions isolated and live provider tests strictly opt-in."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Choose a private workspace before pytest's tmp_path factory reads --basetemp."""
    if config.option.basetemp is not None:
        return
    cache = config.rootpath / ".pytest_cache"
    cache.mkdir(exist_ok=True)
    # pytest clears --basetemp on first use; never give it another session's path.
    session = TemporaryDirectory(dir=cache, prefix="run-", ignore_cleanup_errors=True)
    config.add_cleanup(session.cleanup)
    config.option.basetemp = str(Path(session.name) / "tmp")


def pytest_collection_modifyitems(
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    """Skip @pytest.mark.live tests unless -m live is explicitly requested."""
    if (config.option.markexpr or "").strip() == "live":
        return
    skip_live = pytest.mark.skip(reason="live tests are opt-in; pass -m live")
    for item in items:
        if item.get_closest_marker("live") is not None:
            item.add_marker(skip_live)

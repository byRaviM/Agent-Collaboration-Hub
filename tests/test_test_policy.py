"""Exercise pytest policy in disposable suites with no real provider integrations."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def sample_suite(tmp_path: Path) -> Path:
    root = Path(__file__).resolve().parents[1]
    shutil.copyfile(root / "pyproject.toml", tmp_path / "pyproject.toml")
    tests = tmp_path / "tests"
    tests.mkdir()
    shutil.copyfile(root / "tests/conftest.py", tests / "conftest.py")
    (tests / "test_sample.py").write_text(
        """\
from pathlib import Path
import pytest


def test_offline(tmp_path):
    Path("base.txt").write_text(str(tmp_path.parent), encoding="utf-8")


@pytest.mark.live
def test_dummy_live():
    Path("ran.txt").touch()
""",
        encoding="utf-8",
    )
    return tmp_path


def _run(root: Path, *args: str) -> None:
    env = os.environ.copy()
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_PLUGINS", None)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--confcutdir=.", *args],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_first_run_and_repeated_runs_get_distinct_local_temp_dirs(sample_suite: Path) -> None:
    _run(sample_suite)
    first = Path((sample_suite / "base.txt").read_text(encoding="utf-8"))
    assert first.is_relative_to(sample_suite / ".pytest_cache")
    assert not (sample_suite / "ran.txt").exists()
    _run(sample_suite)
    second = Path((sample_suite / "base.txt").read_text(encoding="utf-8"))
    assert first != second
    assert not first.exists()


@pytest.mark.parametrize("expr", ["not delivery", "not slow_live", "live or not slow"])
def test_unrelated_expressions_do_not_enable_live_tests(sample_suite: Path, expr: str) -> None:
    _run(sample_suite, "-m", expr, "--basetemp=explicit")
    assert not (sample_suite / "ran.txt").exists()
    chosen = Path((sample_suite / "base.txt").read_text(encoding="utf-8"))
    assert chosen == sample_suite / "explicit"


def test_exact_live_marker_opts_in_to_dummy_test(sample_suite: Path) -> None:
    _run(sample_suite, "-m", "live")
    assert (sample_suite / "ran.txt").exists()
    assert not (sample_suite / "base.txt").exists()

"""Tests for restricted subprocess environment, Unicode streaming I/O, and Job cancellation."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

from hub.adapters.process import (
    build_restricted_env,
    is_pid_alive,
    run_managed_process,
)


def test_build_restricted_env_excludes_api_keys(monkeypatch) -> None:
    for key in (
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.setenv(key, "should-never-leak")

    env = build_restricted_env({"HUB_TEST_FLAG": "1"})
    for key in (
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        assert key not in env
    assert env["HUB_TEST_FLAG"] == "1"


async def test_managed_process_handles_unicode_large_lines_and_stderr_noise(tmp_path: Path) -> None:
    work_dir = tmp_path / "dir ø中 spaces"
    work_dir.mkdir()
    script = work_dir / "echo_worker.py"
    script.write_text(
        """
import json, sys, time
prompt = sys.stdin.read()
sys.stderr.write("diagnostic noise line 1\\n")
sys.stderr.flush()
# Emit >256 KiB single JSON line in split UTF-8 chunks
payload = {"prompt": prompt, "blob": "ø中" * 70000}
encoded = (json.dumps(payload, ensure_ascii=False) + "\\n").encode("utf-8")
for i in range(0, len(encoded), 17):
    sys.stdout.buffer.write(encoded[i:i+17])
    sys.stdout.buffer.flush()
sys.stderr.write("diagnostic noise line 2\\n")
sys.stderr.flush()
""",
        encoding="utf-8",
    )

    seen_lines: list[str] = []

    async def on_line(line: str) -> None:
        seen_lines.append(line)

    res = await run_managed_process(
        [sys.executable, str(script)],
        cwd=work_dir,
        stdin_text="check ø中🚀 unicode",
        timeout_seconds=15.0,
        on_stdout_line=on_line,
    )
    assert res.exit_code == 0
    assert not res.timed_out
    assert not res.cancelled
    assert len(res.stdout_lines) == 1
    assert len(seen_lines) == 1
    assert len(res.stdout_lines[0].encode("utf-8")) > 256 * 1024
    assert "check ø中🚀 unicode" in res.stdout_lines[0]
    assert "diagnostic noise line 1" in res.stderr
    assert "diagnostic noise line 2" in res.stderr


async def test_managed_process_timeout_kills_process_and_keeps_partial_stdout(
    tmp_path: Path,
) -> None:
    script = tmp_path / "slow.py"
    script.write_text(
        "import sys, time; print('PARTIAL_LINE', flush=True); time.sleep(30)",
        encoding="utf-8",
    )
    t0 = time.monotonic()
    res = await run_managed_process(
        [sys.executable, str(script)],
        cwd=tmp_path,
        timeout_seconds=0.4,
    )
    assert time.monotonic() - t0 < 5.0
    assert res.timed_out is True
    assert res.exit_code != 0
    assert "PARTIAL_LINE" in res.stdout_lines


async def test_cancellation_kills_owned_tree_while_sibling_survives(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    target_script = tmp_path / "target_tree.py"
    target_script.write_text(
        f"""
import pathlib, subprocess, sys, time
g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
pathlib.Path(r"{pid_file}").write_text(str(g.pid), encoding="utf-8")
print("TARGET_STARTED", flush=True)
time.sleep(30)
""",
        encoding="utf-8",
    )
    sibling_script = tmp_path / "sibling.py"
    sibling_script.write_text(
        "import time; time.sleep(0.8); print('SIBLING_DONE', flush=True)",
        encoding="utf-8",
    )

    cancel_target = asyncio.Event()
    target_task = asyncio.create_task(
        run_managed_process(
            [sys.executable, str(target_script)],
            cwd=tmp_path,
            timeout_seconds=15.0,
            cancel_event=cancel_target,
        )
    )
    sibling_task = asyncio.create_task(
        run_managed_process(
            [sys.executable, str(sibling_script)],
            cwd=tmp_path,
            timeout_seconds=15.0,
        )
    )

    grandchild_pid: int | None = None
    for _ in range(50):
        if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip():
            grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
            break
        await asyncio.sleep(0.05)
    assert grandchild_pid is not None
    assert is_pid_alive(grandchild_pid)

    cancel_target.set()
    target_res, sibling_res = await asyncio.gather(target_task, sibling_task)

    assert target_res.cancelled is True
    assert target_res.exit_code != 0
    await asyncio.sleep(0.1)
    assert not is_pid_alive(grandchild_pid)

    assert sibling_res.exit_code == 0
    assert not sibling_res.cancelled
    assert "SIBLING_DONE" in sibling_res.stdout_lines
    assert os.getpid() != grandchild_pid

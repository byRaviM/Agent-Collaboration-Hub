"""Local CLI diagnostics, service daemon host, and MCP server launcher."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from hub.adapters.antigravity import AntigravityAdapter
from hub.adapters.codex import CodexAdapter
from hub.service import (
    HubClient,
    HubService,
    connect_existing_client,
    default_live_profiles,
)
from hub.transport import InstanceLock


def default_state_dir() -> Path:
    """Return the user-local application data directory outside repositories."""
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "AgentCollaborationHub"
    return Path.home() / "AppData" / "Local" / "AgentCollaborationHub"


def _build_fake_adapters(slow_specs: list[str]) -> dict:
    from tests.fakes.adapter import FakeAdapter, FakeTurnSpec

    adapter = FakeAdapter()
    for spec_str in slow_specs:
        attempt_id, sep, delay_str = spec_str.partition("=")
        if sep and attempt_id:
            adapter.queue_outcome(
                attempt_id,
                FakeTurnSpec(mode="slow", delay_seconds=float(delay_str)),
            )
    return {"fake": adapter}


def ensure_background_service(
    state_dir: Path,
    *,
    fake: bool = False,
    slow_attempts: list[str] | None = None,
) -> HubClient:
    """Connect to the running HubService or launch a detached background service."""
    base = Path(state_dir).resolve()
    base.mkdir(parents=True, exist_ok=True)
    lock = InstanceLock(base / "service.lock")
    if lock.try_acquire():
        # Clear any stale metadata from a previously terminated service before spawning.
        for stale in ("service.meta.json", "service.token"):
            stale_path = base / stale
            if stale_path.exists():
                stale_path.unlink()
        # Release immediately so the detached `hub serve` process can acquire it.
        lock.release()
        cmd = [
            sys.executable,
            "-m",
            "hub.cli",
            "serve",
            "--state-dir",
            str(base),
        ]
        if fake:
            cmd.append("--fake")
        for spec in slow_attempts or ():
            cmd.extend(["--fake-slow-attempt", spec])

        log_path = base / "service.stderr.log"
        log_file = log_path.open("a", encoding="utf-8")
        try:
            base_flags = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
            )
            breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
            try:
                subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=log_file,
                    creationflags=base_flags | breakaway_flag,
                    close_fds=True,
                )
            except PermissionError:
                subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=log_file,
                    creationflags=base_flags,
                    close_fds=True,
                )
        finally:
            log_file.close()

    return connect_existing_client(base, timeout=10.0)


def _build_real_adapters_and_profiles():
    return (
        {
            "codex": CodexAdapter(),
            "antigravity": AntigravityAdapter(),
        },
        default_live_profiles(),
    )


def _cmd_serve(args: argparse.Namespace) -> int:
    base = Path(args.state_dir).resolve()
    base.mkdir(parents=True, exist_ok=True)
    lock = InstanceLock(base / "service.lock")
    if not lock.try_acquire():
        print(f"Service already running for {base}", file=sys.stderr)
        return 0

    if args.fake:
        adapters = _build_fake_adapters(args.fake_slow_attempt or [])
        profiles = None
    else:
        adapters, profiles = _build_real_adapters_and_profiles()
    service = HubService(base, adapters=adapters, profiles=profiles, instance_lock=lock)
    service.start()
    try:
        while not service.wait_until_stopped(timeout=0.5):
            time.sleep(0.05)
    except KeyboardInterrupt:
        pass
    finally:
        service.stop()
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    with connect_existing_client(Path(args.state_dir)) as client:
        info = client.ping()
    print(json.dumps(info, indent=2))
    return 0


def _cmd_projects(args: argparse.Namespace) -> int:
    with connect_existing_client(Path(args.state_dir)) as client:
        projects = client.list_projects()
    print(json.dumps(projects, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for managing or inspecting the local Hub service."""
    parser = argparse.ArgumentParser(prog="hub")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run the shared Hub service")
    p_serve.add_argument("--state-dir", default=str(default_state_dir()))
    p_serve.add_argument("--fake", action="store_true")
    p_serve.add_argument("--fake-slow-attempt", action="append", default=[])
    p_serve.set_defaults(func=_cmd_serve)

    p_status = sub.add_parser("status", help="Ping the running Hub service")
    p_status.add_argument("--state-dir", default=str(default_state_dir()))
    p_status.set_defaults(func=_cmd_status)

    p_projects = sub.add_parser("projects", help="List registered projects")
    p_projects.add_argument("--state-dir", default=str(default_state_dir()))
    p_projects.set_defaults(func=_cmd_projects)

    p_mcp = sub.add_parser("mcp", help="Run the thin MCP stdio server")
    p_mcp.add_argument("--state-dir", default=str(default_state_dir()))
    p_mcp.add_argument("--mode", choices=("user", "worker"), default="user")
    p_mcp.add_argument("--fake", action="store_true")
    p_mcp.add_argument("--fake-slow-attempt", action="append", default=[])

    parsed, extra = parser.parse_known_args(argv)
    if parsed.command == "mcp":
        from hub.mcp_server import main as mcp_main

        mcp_args = ["--state-dir", parsed.state_dir, "--mode", parsed.mode]
        if parsed.fake:
            mcp_args.append("--fake")
        for spec in parsed.fake_slow_attempt:
            mcp_args.extend(["--fake-slow-attempt", spec])
        mcp_args.extend(extra)
        return mcp_main(mcp_args)

    return int(parsed.func(parsed))


if __name__ == "__main__":
    raise SystemExit(main())

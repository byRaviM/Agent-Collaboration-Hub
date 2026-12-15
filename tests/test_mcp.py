"""Tests for thin MCP stdio servers (user and worker modes) over the shared service."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from hub.cli import ensure_background_service
from hub.service import connect_existing_client, connect_or_start_service
from tests.fakes.adapter import FakeAdapter


def _extract_json(call_result) -> dict:
    assert not call_result.is_error, f"MCP tool returned error: {call_result.content}"
    text = "".join(
        getattr(block, "text", "") for block in call_result.content
    ).strip()
    return json.loads(text)


async def test_user_mcp_stdio_tools_nonblocking_and_cross_client_cancel(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    errlog_path = tmp_path / "mcp-stderr.log"

    params1 = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "hub.mcp_server",
            "--state-dir",
            str(state_dir),
            "--mode",
            "user",
            "--fake",
            "--fake-slow-attempt",
            "att-mcp-slow=5.0",
        ],
    )
    params2 = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "hub.mcp_server",
            "--state-dir",
            str(state_dir),
            "--mode",
            "user",
            "--fake",
        ],
    )

    try:
        # Start the shared detached hub service outside stdio_client's Job Object
        # so disconnecting Client 1 does not kill the shared daemon.
        with ensure_background_service(
            state_dir,
            fake=True,
            slow_attempts=["att-mcp-slow=5.0"],
        ) as boot_client:
            assert boot_client.ping()["service_id"]

        # Session 1 starts, verifies tool list (no shell), registers project, opens run,
        # dispatches a slow consult (must return quickly), then closes Client 1 completely.
        with errlog_path.open("w", encoding="utf-8") as err1:
            async with stdio_client(params1, errlog=err1) as (read1, write1):
                async with ClientSession(read1, write1) as session1:
                    await session1.initialize()
                    tools_res = await session1.list_tools()
                    tool_names = {t.name for t in tools_res.tools}
                    expected_user_tools = {
                        "hub_service_status",
                        "hub_list_profiles",
                        "hub_list_projects",
                        "hub_register_project",
                        "hub_open_run",
                        "hub_inspect_status",
                        "hub_consult",
                        "hub_discuss",
                        "hub_adversarial_review",
                        "hub_reply",
                        "hub_delegate",
                        "hub_fetch_results",
                        "hub_read_messages",
                        "hub_transfer_leadership",
                        "hub_attach_run",
                        "hub_cancel_job",
                        "hub_export_report",
                    }
                    assert expected_user_tools.issubset(tool_names)
                    profiles_out = _extract_json(
                        await session1.call_tool("hub_list_profiles", {})
                    )
                    assert len(profiles_out["profiles"]) >= 2
                    assert "shell" not in tool_names
                    assert "run_command" not in tool_names

                    _extract_json(
                        await session1.call_tool(
                            "hub_register_project",
                            {
                                "project_id": "proj-mcp",
                                "name": "MCP Repo",
                                "root_path": str(proj_dir),
                                "trusted": True,
                            },
                        )
                    )
                    _extract_json(
                        await session1.call_tool(
                            "hub_open_run",
                            {
                                "project_id": "proj-mcp",
                                "run_id": "run-mcp",
                                "lead_profile_id": "fake-lead",
                                "objective": "Test MCP shared service",
                            },
                        )
                    )
                    t0 = time.monotonic()
                    consult_out = _extract_json(
                        await session1.call_tool(
                            "hub_consult",
                            {
                                "project_id": "proj-mcp",
                                "run_id": "run-mcp",
                                "profile_id": "fake-reviewer",
                                "task_name": "slow-check",
                                "prompt": "Wait patiently",
                                "attempt_id": "att-mcp-slow",
                                "idempotency_key": "idem-mcp-slow",
                            },
                        )
                    )
                    assert time.monotonic() - t0 < 2.0
                    job_id = consult_out["job_id"]
                    assert consult_out["status"] == "running"

        # Client 1 is now closed! Client 2 connects to the surviving shared service.
        async with stdio_client(params2) as (read2, write2):
            async with ClientSession(read2, write2) as session2:
                await session2.initialize()
                status = _extract_json(
                    await session2.call_tool(
                        "hub_inspect_status",
                        {"project_id": "proj-mcp", "run_id": "run-mcp"},
                    )
                )
                assert any(
                    a["attempt_id"] == job_id and a["status"] == "running"
                    for a in status["attempts"]
                )

                _extract_json(
                    await session2.call_tool(
                        "hub_cancel_job",
                        {"project_id": "proj-mcp", "attempt_id": job_id},
                    )
                )

                final = None
                for _ in range(40):
                    res = _extract_json(
                        await session2.call_tool(
                            "hub_fetch_results",
                            {"project_id": "proj-mcp", "attempt_id": job_id},
                        )
                    )
                    if res["attempt"]["status"] != "running":
                        final = res["attempt"]
                        break
                    await asyncio.sleep(0.05)
                assert final is not None
                assert final["status"] == "cancelled"

        # Verify CLI diagnostics commands read the same shared service
        st_proc = subprocess.run(
            [sys.executable, "-m", "hub.cli", "status", "--state-dir", str(state_dir)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "service_id" in json.loads(st_proc.stdout)

        pr_proc = subprocess.run(
            [sys.executable, "-m", "hub.cli", "projects", "--state-dir", str(state_dir)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert [p["project_id"] for p in json.loads(pr_proc.stdout)] == ["proj-mcp"]
    finally:
        # Cleanly shut down the detached shared service so Windows unlocks state_dir
        try:
            with connect_existing_client(state_dir, timeout=2.0) as cleanup:
                cleanup.call("shutdown")
        except Exception:
            pass
        await asyncio.sleep(0.2)


async def test_worker_mcp_server_exposes_only_scoped_worker_tools(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()

    client, service = connect_or_start_service(
        state_dir,
        adapter_factory=lambda: {"fake": FakeAdapter()},
    )
    assert service is not None
    try:
        client.register_project(
            project_id="proj-w",
            name="Worker Proj",
            root_path=str(proj_dir),
            trusted=True,
        )
        client.open_run(
            run_id="run-w",
            project_id="proj-w",
            lead_profile_id="fake-lead",
            objective="Worker MCP scope",
        )
        res = client.consult(
            project_id="proj-w",
            run_id="run-w",
            profile_id="fake-reviewer",
            task_name="scoped-task",
            prompt="Inspect",
            idempotency_key="idem-w",
        )
        assignment_id = res["assignment_id"]
        minted = client.mint_worker_token(
            project_id="proj-w",
            run_id="run-w",
            assignment_id=assignment_id,
        )

        worker_params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "hub.mcp_server",
                "--mode",
                "worker",
                "--pipe",
                minted["pipe_name"],
                "--project-id",
                "proj-w",
                "--run-id",
                "run-w",
                "--assignment-id",
                assignment_id,
            ],
            env={"HUB_AUTH_TOKEN": minted["worker_token"]},
        )

        async with stdio_client(worker_params) as (r_w, w_w):
            async with ClientSession(r_w, w_w) as w_session:
                await w_session.initialize()
                w_tools = {t.name for t in (await w_session.list_tools()).tools}
                assert w_tools == {
                    "hub_inspect_own_assignment",
                    "hub_report_progress",
                    "hub_submit_findings",
                    "hub_ask_question",
                }
                assert "hub_delegate" not in w_tools
                assert "hub_consult" not in w_tools
                assert "hub_register_project" not in w_tools

                own = _extract_json(
                    await w_session.call_tool("hub_inspect_own_assignment", {})
                )
                assert own["assignment"]["assignment_id"] == assignment_id

                _extract_json(
                    await w_session.call_tool(
                        "hub_ask_question",
                        {"message": "Should error handling be strict?"},
                    )
                )

        msgs = client.read_messages(project_id="proj-w", run_id="run-w")["messages"]
        assert any("Should error handling be strict?" in m["body"] for m in msgs)
    finally:
        client.close()
        service.stop()

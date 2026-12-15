"""Thin MCP stdio server exposing user or scoped worker operations over HubService."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer

from hub.cli import default_state_dir, ensure_background_service
from hub.contracts import PermissionScope
from hub.service import HubClient


def _configure_stderr_logging() -> None:
    """Keep all diagnostic logs off MCP stdout."""
    logging.basicConfig(
        level=logging.WARNING,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )


def _json_text(data: dict) -> str:
    return json.dumps(data, indent=2)


def build_mcp_server(
    client: HubClient,
    *,
    mode: Literal["user", "worker"] = "user",
    worker_scope: tuple[str, str, str] | None = None,
) -> MCPServer:
    """Create an MCPServer exposing either user-facing or worker-scoped hub tools."""
    server = MCPServer(
        name="agent-collaboration-hub",
        instructions=(
            "Thin MCP client for the local Agent Collaboration Hub service."
            if mode == "user"
            else "Scoped worker MCP client restricted to a single assignment."
        ),
        log_level="WARNING",
    )

    if mode == "worker":
        if worker_scope is None:
            raise ValueError("worker mode requires (project_id, run_id, assignment_id)")
        w_project_id, w_run_id, w_assignment_id = worker_scope

        @server.tool(description="Inspect the worker's own assignment details.")
        def hub_inspect_own_assignment() -> str:
            return _json_text(
                client.inspect_own_assignment(
                    project_id=w_project_id,
                    run_id=w_run_id,
                    assignment_id=w_assignment_id,
                )
            )

        @server.tool(description="Report progress on the worker's own assignment.")
        def hub_report_progress(message: str) -> str:
            return _json_text(
                client.report_progress(
                    project_id=w_project_id,
                    run_id=w_run_id,
                    assignment_id=w_assignment_id,
                    message=message,
                )
            )

        @server.tool(description="Submit final findings for the worker's own assignment.")
        def hub_submit_findings(message: str) -> str:
            return _json_text(
                client.submit_findings(
                    project_id=w_project_id,
                    run_id=w_run_id,
                    assignment_id=w_assignment_id,
                    message=message,
                )
            )

        @server.tool(description="Ask a clarifying question through the hub.")
        def hub_ask_question(message: str) -> str:
            return _json_text(
                client.ask_question(
                    project_id=w_project_id,
                    run_id=w_run_id,
                    assignment_id=w_assignment_id,
                    message=message,
                )
            )

        return server

    @server.tool(description="Ping the shared local Hub service and list loaded adapters.")
    def hub_service_status() -> str:
        return _json_text(client.ping())

    @server.tool(description="List validated model profiles available for runs and reviews.")
    def hub_list_profiles() -> str:
        return _json_text({"profiles": client.list_profiles()})

    @server.tool(description="List registered projects.")
    def hub_list_projects() -> str:
        return _json_text({"projects": client.list_projects()})

    @server.tool(description="Register a project root with explicit trust.")
    def hub_register_project(
        project_id: str,
        name: str,
        root_path: str,
        trusted: bool = True,
    ) -> str:
        return _json_text(
            client.register_project(
                project_id=project_id,
                name=name,
                root_path=root_path,
                trusted=trusted,
            )
        )

    @server.tool(description="Open a new collaboration run for a trusted project.")
    def hub_open_run(
        project_id: str,
        lead_profile_id: str,
        objective: str,
        run_id: str | None = None,
    ) -> str:
        return _json_text(
            client.open_run(
                project_id=project_id,
                lead_profile_id=lead_profile_id,
                objective=objective,
                run_id=run_id,
            )
        )

    @server.tool(description="Inspect run status, assignments, and attempts.")
    def hub_inspect_status(project_id: str, run_id: str) -> str:
        return _json_text(client.inspect_status(project_id=project_id, run_id=run_id))

    @server.tool(
        description="Dispatch an independent review turn and return its job_id immediately."
    )
    def hub_consult(
        project_id: str,
        run_id: str,
        profile_id: str,
        task_name: str,
        prompt: str,
        workspace_path: str | None = None,
        idempotency_key: str | None = None,
        attempt_id: str | None = None,
    ) -> str:
        return _json_text(
            client.consult(
                project_id=project_id,
                run_id=run_id,
                profile_id=profile_id,
                task_name=task_name,
                prompt=prompt,
                workspace_path=workspace_path,
                idempotency_key=idempotency_key,
                attempt_id=attempt_id,
            )
        )

    @server.tool(description="Record a reply message in a run.")
    def hub_reply(project_id: str, run_id: str, body: str) -> str:
        return _json_text(client.reply(project_id=project_id, run_id=run_id, body=body))

    @server.tool(description="Delegate a scoped task and return its job_id immediately.")
    def hub_delegate(
        project_id: str,
        run_id: str,
        profile_id: str,
        task_name: str,
        prompt: str,
        permission_scope: str = PermissionScope.READ_ONLY.value,
        workspace_path: str | None = None,
        idempotency_key: str | None = None,
        attempt_id: str | None = None,
    ) -> str:
        return _json_text(
            client.delegate(
                project_id=project_id,
                run_id=run_id,
                profile_id=profile_id,
                task_name=task_name,
                prompt=prompt,
                permission_scope=permission_scope,
                workspace_path=workspace_path,
                idempotency_key=idempotency_key,
                attempt_id=attempt_id,
            )
        )

    @server.tool(description="Fetch the latest status and answer for an attempt/job.")
    def hub_fetch_results(project_id: str, attempt_id: str) -> str:
        return _json_text(client.fetch_results(project_id=project_id, attempt_id=attempt_id))

    @server.tool(description="Read run-scoped messages.")
    def hub_read_messages(project_id: str, run_id: str) -> str:
        return _json_text(client.read_messages(project_id=project_id, run_id=run_id))

    @server.tool(description="Cancel an active background job/attempt.")
    def hub_cancel_job(project_id: str, attempt_id: str) -> str:
        return _json_text(client.cancel_job(project_id=project_id, attempt_id=attempt_id))

    @server.tool(
        description=(
            "Run a bounded independent review and multi-turn discussion between the run lead "
            "and a reviewer, returning one consolidated report. Set review_style='adversarial' "
            "for a skeptical challenge hunting race conditions, data loss, and edge cases."
        )
    )
    def hub_discuss(
        project_id: str,
        run_id: str,
        reviewer_profile_id: str,
        task_name: str,
        objective: str,
        constraints: list[str] | None = None,
        lead_preferred_answer: str | None = None,
        max_rounds: int = 3,
        review_style: str = "standard",
    ) -> str:
        return _json_text(
            client.run_discussion(
                project_id=project_id,
                run_id=run_id,
                reviewer_profile_id=reviewer_profile_id,
                task_name=task_name,
                objective=objective,
                constraints=constraints,
                lead_preferred_answer=lead_preferred_answer,
                max_rounds=max_rounds,
                review_style=review_style,
            )
        )

    @server.tool(
        description=(
            "Run a skeptical adversarial review and multi-turn challenge hunting bugs, "
            "race conditions, security/isolation bypasses, and flawed assumptions."
        )
    )
    def hub_adversarial_review(
        project_id: str,
        run_id: str,
        reviewer_profile_id: str,
        task_name: str,
        objective: str,
        constraints: list[str] | None = None,
        lead_preferred_answer: str | None = None,
        max_rounds: int = 3,
    ) -> str:
        return _json_text(
            client.run_discussion(
                project_id=project_id,
                run_id=run_id,
                reviewer_profile_id=reviewer_profile_id,
                task_name=task_name,
                objective=objective,
                constraints=constraints,
                lead_preferred_answer=lead_preferred_answer,
                max_rounds=max_rounds,
                review_style="adversarial",
            )
        )

    @server.tool(
        description=(
            "Transfer run leadership to another validated profile after capturing and "
            "acknowledging a handover snapshot."
        )
    )
    def hub_transfer_leadership(
        project_id: str,
        run_id: str,
        to_profile_id: str,
        idempotency_key: str | None = None,
        constraints: list[str] | None = None,
    ) -> str:
        return _json_text(
            client.transfer_leadership(
                project_id=project_id,
                run_id=run_id,
                to_profile_id=to_profile_id,
                idempotency_key=idempotency_key,
                constraints=constraints,
            )
        )

    @server.tool(
        description=(
            "Attach to an existing project run from another interface and inspect accepted "
            "decisions, active work, pending questions, and next step without re-running work."
        )
    )
    def hub_attach_run(project_id: str, run_id: str) -> str:
        return _json_text(client.attach_run(project_id=project_id, run_id=run_id))

    @server.tool(description="Export a summary report for a run.")
    def hub_export_report(project_id: str, run_id: str) -> str:
        return _json_text(client.export_report(project_id=project_id, run_id=run_id))

    return server


def main(argv: list[str] | None = None) -> int:
    """Entry point for running the thin MCP stdio server."""
    _configure_stderr_logging()
    parser = argparse.ArgumentParser(prog="hub-mcp")
    parser.add_argument("--state-dir", default=str(default_state_dir()))
    parser.add_argument("--mode", choices=("user", "worker"), default="user")
    parser.add_argument("--pipe", default=None)
    parser.add_argument("--token", default=None)
    parser.add_argument("--project-id", default=None)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--assignment-id", default=None)
    parser.add_argument("--fake", action="store_true")
    parser.add_argument("--fake-slow-attempt", action="append", default=[])
    args = parser.parse_args(argv)

    token = args.token or os.environ.get("HUB_AUTH_TOKEN")
    if args.mode == "worker":
        if not (args.pipe and token and args.project_id and args.run_id and args.assignment_id):
            parser.error(
                "worker mode requires --pipe, token (or HUB_AUTH_TOKEN), "
                "--project-id, --run-id, and --assignment-id"
            )
        client = HubClient(pipe_name=args.pipe, auth_token=token)
        server = build_mcp_server(
            client,
            mode="worker",
            worker_scope=(args.project_id, args.run_id, args.assignment_id),
        )
    else:
        if args.pipe and token:
            client = HubClient(pipe_name=args.pipe, auth_token=token)
        else:
            client = ensure_background_service(
                Path(args.state_dir),
                fake=args.fake,
                slow_attempts=args.fake_slow_attempt,
            )
        server = build_mcp_server(client, mode="user")

    try:
        server.run(transport="stdio")
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

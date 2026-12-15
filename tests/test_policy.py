"""Tests for canonical path confinement, NTFS junction blocking, and authority checks."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from hub.contracts import Role
from hub.policy import (
    USER_OPERATIONS,
    WORKER_OPERATIONS,
    ClientPrincipal,
    PolicyError,
    authorize_operation,
    build_worker_mcp_config,
    canonicalize_root,
    ensure_path_within_project,
)


def test_canonicalize_and_path_confinement_rejects_traversal_and_cross_project(
    tmp_path: Path,
) -> None:
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    outside = tmp_path / "outside"
    proj_a.mkdir()
    proj_b.mkdir()
    outside.mkdir()
    (proj_a / "sub").mkdir()
    (proj_a / "sub" / "ok.txt").write_text("ok", encoding="utf-8")
    (outside / "secret.txt").write_text("secret", encoding="utf-8")

    canon_a = canonicalize_root(proj_a)
    canon_b = canonicalize_root(proj_b)

    inside = ensure_path_within_project(proj_a / "sub" / "ok.txt", canon_a, trusted=True)
    assert inside == Path(os.path.realpath(proj_a / "sub" / "ok.txt"))

    # Untrusted project must fail closed
    with pytest.raises(PolicyError, match="untrusted"):
        ensure_path_within_project(proj_a / "sub" / "ok.txt", canon_a, trusted=False)

    # Relative traversal outside project root
    with pytest.raises(PolicyError, match="outside project"):
        ensure_path_within_project(proj_a / ".." / "outside" / "secret.txt", canon_a, trusted=True)

    # Cross-project path reference
    with pytest.raises(PolicyError, match="outside project"):
        ensure_path_within_project(proj_b / "other.txt", canon_a, trusted=True)
    assert canon_b != canon_a


def test_rejects_windows_ntfs_junction_escape(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    outside = tmp_path / "outside"
    proj.mkdir()
    outside.mkdir()
    (outside / "leak.txt").write_text("leak", encoding="utf-8")

    junction = proj / "escape_link"
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        pytest.fail(f"mklink /J failed: {res.stderr} {res.stdout}")

    try:
        canon = canonicalize_root(proj)
        with pytest.raises(PolicyError, match="outside project|reparse|junction"):
            ensure_path_within_project(junction / "leak.txt", canon, trusted=True)
        with pytest.raises(PolicyError, match="outside project|reparse|junction"):
            ensure_path_within_project(junction, canon, trusted=True)
    finally:
        if junction.exists():
            os.rmdir(junction)


def test_lead_vs_worker_authority_forged_role_and_stale_generation() -> None:
    lead = ClientPrincipal(
        client_id="lead-1",
        role=Role.LEAD,
        allowed_project_ids=frozenset({"proj-a"}),
    )
    worker = ClientPrincipal(
        client_id="worker-1",
        role=Role.WORKER,
        allowed_project_ids=frozenset({"proj-a"}),
        scoped_run_id="run-1",
        scoped_assignment_id="asgn-1",
    )

    # Lead can perform user/lead operations on its allowed project
    for op in ("register_project", "open_run", "consult", "delegate", "cancel_job"):
        assert op in USER_OPERATIONS
        authorize_operation(
            lead,
            op,
            project_id="proj-a",
            run_id="run-1",
            expected_generation=2,
            provided_generation=2,
        )

    # No shell operation exists anywhere
    assert "shell" not in USER_OPERATIONS and "run_command" not in USER_OPERATIONS
    assert "shell" not in WORKER_OPERATIONS and "run_command" not in WORKER_OPERATIONS

    # Worker can perform only scoped worker operations on its own assignment
    for op in ("inspect_own_assignment", "report_progress", "submit_findings", "ask_question"):
        assert op in WORKER_OPERATIONS
        authorize_operation(
            worker,
            op,
            project_id="proj-a",
            run_id="run-1",
            assignment_id="asgn-1",
        )

    # Reject forged role claim
    with pytest.raises(PolicyError, match="forged"):
        authorize_operation(
            worker,
            "report_progress",
            project_id="proj-a",
            run_id="run-1",
            assignment_id="asgn-1",
            claimed_role=Role.LEAD,
        )

    # Reject recursive delegation or consult from worker
    for forbidden in ("delegate", "consult", "open_run", "cancel_job"):
        with pytest.raises(PolicyError, match="not permitted"):
            authorize_operation(
                worker,
                forbidden,
                project_id="proj-a",
                run_id="run-1",
                assignment_id="asgn-1",
            )

    # Reject cross-assignment or cross-project worker access
    with pytest.raises(PolicyError, match="assignment"):
        authorize_operation(
            worker,
            "report_progress",
            project_id="proj-a",
            run_id="run-1",
            assignment_id="asgn-other",
        )
    with pytest.raises(PolicyError, match="project"):
        authorize_operation(
            worker,
            "report_progress",
            project_id="proj-b",
            run_id="run-1",
            assignment_id="asgn-1",
        )

    # Reject stale leadership generation
    with pytest.raises(PolicyError, match="stale leadership generation"):
        authorize_operation(
            lead,
            "delegate",
            project_id="proj-a",
            run_id="run-1",
            expected_generation=2,
            provided_generation=1,
        )


def test_worker_mcp_config_excludes_parent_servers() -> None:
    cfg = build_worker_mcp_config(
        pipe_name=r"\\.\pipe\agent-hub-test",
        worker_token="tok-secret-123",
        project_id="proj-a",
        run_id="run-1",
        assignment_id="asgn-1",
    )
    assert list(cfg["mcpServers"].keys()) == ["agent-collaboration-hub-worker"]
    server = cfg["mcpServers"]["agent-collaboration-hub-worker"]
    assert "--mode" in server["args"]
    assert "worker" in server["args"]
    assert server["env"]["HUB_AUTH_TOKEN"] == "tok-secret-123"

"""Authority enforcement, canonical project confinement, and worker MCP scoping."""

from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hub.contracts import Role

FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

USER_OPERATIONS: frozenset[str] = frozenset({
    "ping",
    "list_profiles",
    "register_project",
    "list_projects",
    "open_run",
    "inspect_status",
    "consult",
    "run_discussion",
    "reply",
    "delegate",
    "fetch_results",
    "read_messages",
    "propose_handover",
    "confirm_handover",
    "transfer_leadership",
    "attach_run",
    "preview_provider_disclosure",
    "enable_project_provider",
    "export_project_data",
    "preview_project_deletion",
    "delete_project_data",
    "cancel_job",
    "export_report",
    "mint_worker_token",
    "shutdown",
})

WORKER_OPERATIONS: frozenset[str] = frozenset({
    "ping",
    "inspect_own_assignment",
    "report_progress",
    "submit_findings",
    "ask_question",
})


class PolicyError(PermissionError):
    """Raised when an operation violates trust, path, role, or generation policy."""


@dataclass(frozen=True, slots=True)
class ClientPrincipal:
    """Authenticated caller identity and authority scope."""

    client_id: str
    role: Role
    allowed_project_ids: frozenset[str] | None = None
    scoped_run_id: str | None = None
    scoped_assignment_id: str | None = None


def _is_reparse_point(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def canonicalize_root(path: str | Path) -> Path:
    """Resolve a project root directory canonically, rejecting reparse points."""
    raw = Path(path)
    if not raw.exists() or not raw.is_dir():
        raise PolicyError(f"project root does not exist or is not a directory: {raw}")
    if _is_reparse_point(raw):
        raise PolicyError(f"project root cannot be a symlink or junction: {raw}")
    resolved = Path(os.path.realpath(raw))
    if not resolved.is_dir():
        raise PolicyError(f"canonical project root is not a directory: {resolved}")
    return resolved


def ensure_path_within_project(
    candidate: str | Path,
    trusted_root: Path,
    *,
    trusted: bool,
) -> Path:
    """Verify candidate stays inside trusted_root with no traversal or junction escapes."""
    if not trusted:
        raise PolicyError("project is untrusted; execution and file operations are blocked")

    root_real = Path(os.path.realpath(trusted_root))
    cand_raw = Path(candidate)
    if not cand_raw.is_absolute():
        cand_raw = root_real / cand_raw

    # Reject any junction or symlink along the candidate path inside or at the target
    norm_cand = Path(os.path.abspath(cand_raw))
    try:
        rel_parts = norm_cand.relative_to(root_real).parts
    except ValueError as exc:
        raise PolicyError(f"path {candidate!r} resolves outside project root") from exc

    cur = root_real
    for part in rel_parts:
        cur = cur / part
        if _is_reparse_point(cur):
            raise PolicyError(f"reparse point / junction rejected inside project: {cur}")

    cand_real = Path(os.path.realpath(norm_cand))
    try:
        cand_real.relative_to(root_real)
    except ValueError as exc:
        raise PolicyError(f"path {candidate!r} resolves outside project root") from exc

    return cand_real


def authorize_operation(
    principal: ClientPrincipal,
    operation: str,
    *,
    project_id: str | None = None,
    run_id: str | None = None,
    assignment_id: str | None = None,
    claimed_role: Role | str | None = None,
    expected_generation: int | None = None,
    provided_generation: int | None = None,
) -> None:
    """Enforce caller role, project/assignment scope, and leadership generation."""
    if claimed_role is not None:
        claimed = Role(claimed_role) if not isinstance(claimed_role, Role) else claimed_role
        if claimed != principal.role:
            raise PolicyError(
                f"forged role claim {claimed.value!r} rejected for {principal.role.value!r}"
            )

    if principal.role == Role.LEAD:
        if operation not in USER_OPERATIONS:
            raise PolicyError(f"operation {operation!r} is not permitted for lead")
    elif principal.role == Role.WORKER:
        if operation not in WORKER_OPERATIONS:
            raise PolicyError(f"operation {operation!r} is not permitted for worker")
    else:
        raise PolicyError(f"operation {operation!r} is not permitted for role {principal.role!r}")

    if (
        project_id is not None
        and principal.allowed_project_ids is not None
        and project_id not in principal.allowed_project_ids
    ):
        raise PolicyError(f"caller {principal.client_id!r} cannot access project {project_id!r}")

    if principal.role == Role.WORKER and operation != "ping":
        if principal.scoped_run_id is not None and run_id != principal.scoped_run_id:
            raise PolicyError("worker access restricted to its own run")
        if (
            principal.scoped_assignment_id is not None
            and assignment_id != principal.scoped_assignment_id
        ):
            raise PolicyError("worker access restricted to its own assignment")

    if (
        expected_generation is not None
        and provided_generation is not None
        and provided_generation != expected_generation
    ):
        raise PolicyError(
            f"stale leadership generation {provided_generation} != {expected_generation}"
        )


def build_worker_mcp_config(
    *,
    pipe_name: str,
    worker_token: str,
    project_id: str,
    run_id: str,
    assignment_id: str,
) -> dict[str, Any]:
    """Generate a minimal worker-only MCP configuration with zero inherited servers."""
    return {
        "mcpServers": {
            "agent-collaboration-hub-worker": {
                "command": sys.executable,
                "args": [
                    "-m",
                    "hub.mcp_server",
                    "--mode",
                    "worker",
                    "--pipe",
                    pipe_name,
                    "--project-id",
                    project_id,
                    "--run-id",
                    run_id,
                    "--assignment-id",
                    assignment_id,
                ],
                "env": {
                    "HUB_AUTH_TOKEN": worker_token,
                },
            }
        }
    }

"""SQLite durable store with transactional migrations and strict project scoping."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep
from typing import Any

from hub.contracts import (
    ErrorCategory,
    ModelProfile,
    PermissionScope,
    Role,
    TaskStatus,
    TurnOutcomeStatus,
    TurnResult,
    UsageMetrics,
    utc_now,
)
from hub.policy import PolicyError
from hub.privacy import redact_structure

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_BUSY_TIMEOUT_MS = 5000


class StoreError(ValueError):
    """Raised on project boundary violations, missing entities, or DB conflicts."""


@dataclass(frozen=True, slots=True)
class ProjectRecord:
    project_id: str
    name: str
    canonical_root: str
    trusted: bool
    created_at: str


@dataclass(frozen=True, slots=True)
class RunRecord:
    run_id: str
    project_id: str
    config_revision: int
    lead_profile_id: str
    leadership_generation: int
    objective: str
    status: str
    created_at: str
    paused_for_handover: bool = False


@dataclass(frozen=True, slots=True)
class LeadAssignment:
    """A consult/delegate assignment bound to the run seen at authorization."""

    expected_run: RunRecord
    task_name: str
    role: Role
    action_id: str | None


@dataclass(frozen=True, slots=True)
class HandoverRecord:
    handover_id: str
    project_id: str
    run_id: str
    from_profile_id: str
    to_profile_id: str
    from_generation: int
    to_generation: int
    idempotency_key: str
    status: str
    snapshot: dict[str, Any]
    ack_message: str
    reason: str
    created_at: str
    completed_at: str | None


@dataclass(frozen=True, slots=True)
class AssignmentRecord:
    assignment_id: str
    project_id: str
    run_id: str
    task_name: str
    role: Role
    assigned_profile_id: str
    workspace_root: str
    permission_scope: PermissionScope
    status: TaskStatus
    created_at: str


@dataclass(frozen=True, slots=True)
class SessionRecord:
    native_session_id: str
    project_id: str
    adapter_id: str
    profile_id: str
    workspace_root: str
    permission_scope: PermissionScope
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    attempt_id: str
    project_id: str
    run_id: str
    assignment_id: str
    profile_id: str
    model: str | None
    native_session_id: str | None
    workspace_root: str
    permission_scope: PermissionScope
    base_commit: str | None
    idempotency_key: str
    status: TaskStatus
    answer: str
    usage: UsageMetrics
    error_category: ErrorCategory | None
    error_message: str | None
    created_at: str
    finished_at: str | None
    delivered_to_profile_id: str | None = None
    delivered_generation: int | None = None


@dataclass(frozen=True, slots=True)
class MessageRecord:
    message_id: int
    project_id: str
    run_id: str
    assignment_id: str | None
    attempt_id: str | None
    author_role: str
    author_profile_id: str | None
    body: str
    created_at: str


@dataclass(frozen=True, slots=True)
class DecisionRecord:
    decision_id: str
    project_id: str
    run_id: str
    title: str
    rationale: str
    author_profile_id: str
    created_at: str


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    artifact_id: int
    project_id: str
    run_id: str
    attempt_id: str
    path: str
    kind: str
    sha256: str | None
    created_at: str


@dataclass(frozen=True, slots=True)
class EventRecord:
    event_id: int
    project_id: str
    run_id: str
    attempt_id: str
    kind: str
    message: str
    payload: dict[str, Any]
    created_at: str


_OUTCOME_TO_TASK_STATUS: dict[TurnOutcomeStatus, TaskStatus] = {
    TurnOutcomeStatus.COMPLETED: TaskStatus.COMPLETED,
    TurnOutcomeStatus.FAILED: TaskStatus.FAILED,
    TurnOutcomeStatus.CANCELLED: TaskStatus.CANCELLED,
    TurnOutcomeStatus.INTERRUPTED: TaskStatus.INTERRUPTED,
    TurnOutcomeStatus.SESSION_EXPIRED: TaskStatus.FAILED,
    TurnOutcomeStatus.WAITING_INPUT: TaskStatus.WAITING_INPUT,
}


def _iso_now() -> str:
    return utc_now().isoformat()


def _row_to_attempt(row: sqlite3.Row) -> AttemptRecord:
    usage = (
        UsageMetrics.model_validate_json(row["usage_json"])
        if row["usage_json"]
        else UsageMetrics()
    )
    err_cat = ErrorCategory(row["error_category"]) if row["error_category"] else None
    return AttemptRecord(
        attempt_id=row["attempt_id"],
        project_id=row["project_id"],
        run_id=row["run_id"],
        assignment_id=row["assignment_id"],
        profile_id=row["profile_id"],
        model=row["model"],
        native_session_id=row["native_session_id"],
        workspace_root=row["workspace_root"],
        permission_scope=PermissionScope(row["permission_scope"]),
        base_commit=row["base_commit"],
        idempotency_key=row["idempotency_key"],
        status=TaskStatus(row["status"]),
        answer=row["answer"],
        usage=usage,
        error_category=err_cat,
        error_message=row["error_message"],
        created_at=row["created_at"],
        finished_at=row["finished_at"],
        delivered_to_profile_id=row["delivered_to_profile_id"],
        delivered_generation=row["delivered_generation"],
    )


class HubStore:
    """Thread-safe SQLite store owning hub state and project boundaries."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self._db_path,
            timeout=0,  # WAL initialization owns the retry budget.
            # _write_tx owns BEGIN/COMMIT explicitly. In legacy mode, even with
            # isolation_level=None, executescript commits before running the SQL.
            autocommit=True,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        try:
            self._enable_wal()
            self._conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._migrate()
        except BaseException:
            self._conn.close()
            raise

    def _enable_wal(self) -> None:
        # Concurrent first opens can race on the journal-mode lock upgrade,
        # which may bypass SQLite's busy handler. Retry only that pragma.
        deadline = monotonic() + _BUSY_TIMEOUT_MS / 1000
        while True:
            try:
                self._conn.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                # The low byte identifies the primary SQLite result code.
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                remaining = deadline - monotonic()
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or remaining <= 0:
                    raise
                sleep(min(0.05, remaining))

    def __enter__(self) -> HubStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                if self._conn.in_transaction:
                    self._conn.execute("COMMIT")
            except BaseException:
                # Deferred constraints can fail at COMMIT with the transaction still open.
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def _migrate(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )
        marker = "SELECT 1 FROM schema_migrations WHERE version = ?"
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            with self._write_tx() as conn:
                # Check under the write lock: another opener may have just applied it.
                if conn.execute(marker, (path.name,)).fetchone():
                    continue
                conn.executescript(path.read_text(encoding="utf-8"))
                conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (path.name, _iso_now()),
                )
                # A trigger can silently suppress an INSERT without raising.
                if not conn.execute(marker, (path.name,)).fetchone():
                    raise sqlite3.IntegrityError(f"missing migration marker for {path.name}")

    def foreign_keys_enabled(self) -> bool:
        """Return True if SQLite foreign key enforcement is active."""
        with self._lock:
            row = self._conn.execute("PRAGMA foreign_keys").fetchone()
            return bool(row and row[0] == 1)

    def schema_snapshot(self) -> dict[str, str]:
        """Return deterministic DDL definitions for all tables and indexes."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT type, name, sql
                FROM sqlite_master
                WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'
                ORDER BY type, name
                """
            ).fetchall()
            return {f"{r['type']}:{r['name']}": r["sql"] for r in rows}

    def register_project(
        self,
        *,
        project_id: str,
        name: str,
        canonical_root: str,
        trusted: bool = True,
    ) -> ProjectRecord:
        """Register a project root with explicit trust status."""
        now = _iso_now()
        with self._write_tx() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO projects(project_id, name, canonical_root, trusted, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (project_id, name, canonical_root, 1 if trusted else 0, now),
                )
            except sqlite3.IntegrityError as exc:
                raise StoreError(f"failed to register project {project_id!r}: {exc}") from exc
        return ProjectRecord(
            project_id=project_id,
            name=name,
            canonical_root=canonical_root,
            trusted=trusted,
            created_at=now,
        )

    def get_project(self, project_id: str) -> ProjectRecord | None:
        """Fetch a registered project by project_id."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if row is None:
                return None
            return ProjectRecord(
                project_id=row["project_id"],
                name=row["name"],
                canonical_root=row["canonical_root"],
                trusted=bool(row["trusted"]),
                created_at=row["created_at"],
            )

    def list_projects(self) -> list[ProjectRecord]:
        """List all registered projects ordered by creation time."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM projects ORDER BY created_at, project_id"
            ).fetchall()
            return [
                ProjectRecord(
                    project_id=r["project_id"],
                    name=r["name"],
                    canonical_root=r["canonical_root"],
                    trusted=bool(r["trusted"]),
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def upsert_profile(self, profile: ModelProfile, *, config_revision: int = 1) -> None:
        """Insert or update a validated profile definition."""
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO profiles(
                    profile_id, adapter_id, model, reasoning_effort,
                    billing_mode, config_revision, limits_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id) DO UPDATE SET
                    adapter_id = excluded.adapter_id,
                    model = excluded.model,
                    reasoning_effort = excluded.reasoning_effort,
                    billing_mode = excluded.billing_mode,
                    config_revision = excluded.config_revision,
                    limits_json = excluded.limits_json
                """,
                (
                    profile.profile_id,
                    profile.adapter_id,
                    profile.model,
                    profile.reasoning_effort,
                    profile.billing_mode.value,
                    config_revision,
                    profile.limits.model_dump_json(),
                    _iso_now(),
                ),
            )

    def create_run(
        self,
        *,
        run_id: str,
        project_id: str,
        config_revision: int,
        lead_profile_id: str,
        objective: str,
    ) -> RunRecord:
        """Create a run scoped to a registered project."""
        now = _iso_now()
        with self._write_tx() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO runs(
                        run_id, project_id, config_revision, lead_profile_id,
                        leadership_generation, objective, status, created_at
                    )
                    VALUES (?, ?, ?, ?, 1, ?, 'active', ?)
                    """,
                    (run_id, project_id, config_revision, lead_profile_id, objective, now),
                )
            except sqlite3.IntegrityError as exc:
                raise StoreError(f"failed to create run {run_id!r}: {exc}") from exc
        return RunRecord(
            run_id=run_id,
            project_id=project_id,
            config_revision=config_revision,
            lead_profile_id=lead_profile_id,
            leadership_generation=1,
            objective=objective,
            status="active",
            created_at=now,
        )

    def create_assignment(
        self,
        *,
        assignment_id: str,
        project_id: str,
        run_id: str,
        task_name: str,
        role: Role,
        assigned_profile_id: str,
        workspace_root: str,
        permission_scope: PermissionScope,
    ) -> AssignmentRecord:
        """Create a task assignment inside an existing run of the same project."""
        with self._write_tx() as conn:
            run_row = conn.execute(
                "SELECT project_id FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if run_row is None or run_row["project_id"] != project_id:
                raise StoreError(
                    f"run {run_id!r} does not belong to project {project_id!r}"
                )
            return self._insert_assignment(
                conn,
                assignment_id=assignment_id,
                project_id=project_id,
                run_id=run_id,
                task_name=task_name,
                role=role,
                assigned_profile_id=assigned_profile_id,
                workspace_root=workspace_root,
                permission_scope=permission_scope,
            )

    @staticmethod
    def _insert_assignment(
        conn: sqlite3.Connection,
        *,
        assignment_id: str,
        project_id: str,
        run_id: str,
        task_name: str,
        role: Role,
        assigned_profile_id: str,
        workspace_root: str,
        permission_scope: PermissionScope,
    ) -> AssignmentRecord:
        now = _iso_now()
        try:
            conn.execute(
                """
                INSERT INTO assignments(
                    assignment_id, project_id, run_id, task_name, role,
                    assigned_profile_id, workspace_root, permission_scope,
                    status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    assignment_id,
                    project_id,
                    run_id,
                    task_name,
                    role.value,
                    assigned_profile_id,
                    workspace_root,
                    permission_scope.value,
                    TaskStatus.QUEUED.value,
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise StoreError(f"failed to create assignment {assignment_id!r}: {exc}") from exc
        return AssignmentRecord(
            assignment_id=assignment_id,
            project_id=project_id,
            run_id=run_id,
            task_name=task_name,
            role=role,
            assigned_profile_id=assigned_profile_id,
            workspace_root=workspace_root,
            permission_scope=permission_scope,
            status=TaskStatus.QUEUED,
            created_at=now,
        )

    def dispatch_attempt(
        self,
        *,
        attempt_id: str,
        project_id: str,
        run_id: str,
        assignment_id: str,
        profile_id: str,
        model: str | None,
        workspace_root: str,
        permission_scope: PermissionScope,
        idempotency_key: str,
        base_commit: str | None = None,
        native_session_id: str | None = None,
        lead_assignment: LeadAssignment | None = None,
    ) -> tuple[AttemptRecord, bool]:
        """Admit a new lead assignment and attempt together, or use an existing assignment."""
        with self._write_tx() as conn:
            run_row = conn.execute(
                "SELECT lead_profile_id, leadership_generation, paused_for_handover "
                "FROM runs WHERE project_id = ? AND run_id = ?",
                (project_id, run_id),
            ).fetchone()
            if run_row is None:
                raise StoreError(f"run {run_id!r} does not belong to project {project_id!r}")

            if lead_assignment is not None:
                # The service validated this run before checking the workspace. A
                # handover may since have paused it or installed another lead.
                expected = lead_assignment.expected_run
                if expected.project_id != project_id or expected.run_id != run_id:
                    raise StoreError("dispatch does not match the authorized run")
                if (
                    run_row["leadership_generation"] != expected.leadership_generation
                    or run_row["lead_profile_id"] != expected.lead_profile_id
                ):
                    raise PolicyError("stale leadership generation; retry with the current lead")
                if run_row["paused_for_handover"]:
                    raise PolicyError("run is paused for leadership handover; retry after transfer")
                if lead_assignment.action_id is not None:
                    self._insert_action(
                        conn,
                        project_id,
                        run_id,
                        lead_assignment.action_id,
                        "consult" if lead_assignment.role == Role.REVIEWER else "delegate",
                    )
            else:
                asgn_row = conn.execute(
                    "SELECT project_id, run_id FROM assignments WHERE assignment_id = ?",
                    (assignment_id,),
                ).fetchone()
                if (
                    asgn_row is None
                    or asgn_row["project_id"] != project_id
                    or asgn_row["run_id"] != run_id
                ):
                    raise StoreError(
                        f"assignment {assignment_id!r} does not belong to run {run_id!r}"
                    )

            existing = conn.execute(
                """
                SELECT * FROM attempts
                WHERE project_id = ? AND idempotency_key = ?
                """,
                (project_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                if lead_assignment is not None and existing["run_id"] != run_id:
                    raise StoreError("idempotency key already belongs to a different run")
                return _row_to_attempt(existing), False

            if lead_assignment is not None:
                self._insert_assignment(
                    conn,
                    assignment_id=assignment_id,
                    project_id=project_id,
                    run_id=run_id,
                    task_name=lead_assignment.task_name,
                    role=lead_assignment.role,
                    assigned_profile_id=profile_id,
                    workspace_root=workspace_root,
                    permission_scope=permission_scope,
                )

            try:
                conn.execute(
                    """
                    INSERT INTO attempts(
                        attempt_id, project_id, run_id, assignment_id, profile_id,
                        model, native_session_id, workspace_root, permission_scope,
                        base_commit, idempotency_key, status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        attempt_id,
                        project_id,
                        run_id,
                        assignment_id,
                        profile_id,
                        model,
                        native_session_id,
                        workspace_root,
                        permission_scope.value,
                        base_commit,
                        idempotency_key,
                        TaskStatus.RUNNING.value,
                        _iso_now(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                existing = conn.execute(
                    """
                    SELECT * FROM attempts
                    WHERE project_id = ? AND idempotency_key = ?
                    """,
                    (project_id, idempotency_key),
                ).fetchone()
                if existing is not None:
                    return _row_to_attempt(existing), False
                if "idx_attempts_one_active_writer_per_workspace" in str(exc) or (
                    permission_scope == PermissionScope.WORKSPACE_WRITE
                ):
                    raise StoreError(
                        f"an active writer is already running in workspace {workspace_root!r}"
                    ) from exc
                raise StoreError(f"failed to dispatch attempt {attempt_id!r}: {exc}") from exc

            conn.execute(
                "UPDATE assignments SET status = ? WHERE assignment_id = ?",
                (TaskStatus.RUNNING.value, assignment_id),
            )
            inserted = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            assert inserted is not None
            return _row_to_attempt(inserted), True

    def record_turn_completion(
        self,
        *,
        project_id: str,
        attempt_id: str,
        result: TurnResult,
        author_role: Role,
        author_profile_id: str | None = None,
        deliver_to_active_lead: bool = False,
    ) -> None:
        """Persist turn outcome, session, message, artifacts, and ordered events atomically."""
        now = _iso_now()
        task_status = _OUTCOME_TO_TASK_STATUS[result.status]
        with self._write_tx() as conn:
            att = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ? AND project_id = ?",
                (attempt_id, project_id),
            ).fetchone()
            if att is None:
                raise StoreError(
                    f"attempt {attempt_id!r} does not belong to project {project_id!r}"
                )

            delivered_profile: str | None = att["delivered_to_profile_id"]
            delivered_gen: int | None = att["delivered_generation"]
            if deliver_to_active_lead and delivered_profile is None:
                run_row = conn.execute(
                    "SELECT lead_profile_id, leadership_generation FROM runs "
                    "WHERE project_id = ? AND run_id = ?",
                    (project_id, att["run_id"]),
                ).fetchone()
                if run_row is not None:
                    delivered_profile = str(run_row["lead_profile_id"])
                    delivered_gen = int(run_row["leadership_generation"])

            native_session_id: str | None = att["native_session_id"]
            if result.session_ref is not None:
                if result.session_ref.project_id != project_id:
                    raise StoreError("session_ref project_id does not match attempt project_id")
                native_session_id = result.session_ref.native_session_id
                conn.execute(
                    """
                    INSERT INTO sessions(
                        native_session_id, project_id, adapter_id, profile_id,
                        workspace_root, permission_scope, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(native_session_id) DO UPDATE SET
                        updated_at = excluded.updated_at
                    """,
                    (
                        native_session_id,
                        project_id,
                        result.session_ref.adapter_id,
                        result.session_ref.profile_id,
                        result.session_ref.workspace_root,
                        result.session_ref.permission_scope.value,
                        now,
                        now,
                    ),
                )

            conn.execute(
                """
                UPDATE attempts
                SET status = ?,
                    native_session_id = ?,
                    answer = ?,
                    usage_json = ?,
                    error_category = ?,
                    error_message = ?,
                    finished_at = ?,
                    delivered_to_profile_id = ?,
                    delivered_generation = ?
                WHERE attempt_id = ? AND project_id = ?
                """,
                (
                    task_status.value,
                    native_session_id,
                    result.answer,
                    result.usage.model_dump_json(),
                    result.error_category.value if result.error_category else None,
                    result.error_message,
                    now,
                    delivered_profile,
                    delivered_gen,
                    attempt_id,
                    project_id,
                ),
            )

            conn.execute(
                "UPDATE assignments SET status = ? WHERE assignment_id = ? AND project_id = ?",
                (task_status.value, att["assignment_id"], project_id),
            )

            if result.answer:
                conn.execute(
                    """
                    INSERT INTO messages(
                        project_id, run_id, assignment_id, attempt_id,
                        author_role, author_profile_id, body, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        att["run_id"],
                        att["assignment_id"],
                        attempt_id,
                        author_role.value,
                        author_profile_id or att["profile_id"],
                        result.answer,
                        now,
                    ),
                )

            for artifact in result.artifacts:
                conn.execute(
                    """
                    INSERT INTO artifacts(
                        project_id, run_id, attempt_id, path, kind, sha256, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        att["run_id"],
                        attempt_id,
                        artifact.path,
                        artifact.kind,
                        artifact.sha256,
                        now,
                    ),
                )

            for event in result.events:
                conn.execute(
                    """
                    INSERT INTO events(
                        project_id, run_id, attempt_id, kind, message, payload_json, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        att["run_id"],
                        attempt_id,
                        event.kind.value,
                        event.message,
                        json.dumps(event.payload),
                        event.timestamp.isoformat(),
                    ),
                )

    def record_decision(
        self,
        *,
        decision_id: str,
        project_id: str,
        run_id: str,
        title: str,
        rationale: str,
        author_profile_id: str,
    ) -> DecisionRecord:
        """Persist an accepted run decision scoped to a project."""
        now = _iso_now()
        with self._write_tx() as conn:
            run_row = conn.execute(
                "SELECT project_id FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if run_row is None or run_row["project_id"] != project_id:
                raise StoreError(f"run {run_id!r} does not belong to project {project_id!r}")
            conn.execute(
                """
                INSERT INTO decisions(
                    decision_id, project_id, run_id, title, rationale,
                    author_profile_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (decision_id, project_id, run_id, title, rationale, author_profile_id, now),
            )
        return DecisionRecord(
            decision_id=decision_id,
            project_id=project_id,
            run_id=run_id,
            title=title,
            rationale=rationale,
            author_profile_id=author_profile_id,
            created_at=now,
        )

    def record_action_once(
        self,
        *,
        project_id: str,
        run_id: str,
        action_id: str,
        kind: str,
    ) -> None:
        """Record an action_id once per run, rejecting duplicates."""
        with self._write_tx() as conn:
            run_row = conn.execute(
                "SELECT project_id FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if run_row is None or run_row["project_id"] != project_id:
                raise StoreError(f"run {run_id!r} does not belong to project {project_id!r}")
            self._insert_action(conn, project_id, run_id, action_id, kind)

    @staticmethod
    def _insert_action(
        conn: sqlite3.Connection, project_id: str, run_id: str, action_id: str, kind: str
    ) -> None:
        try:
            conn.execute(
                """
                INSERT INTO actions(project_id, run_id, action_id, kind, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (project_id, run_id, action_id, kind, _iso_now()),
            )
        except sqlite3.IntegrityError as exc:
            raise StoreError(f"duplicate action_id {action_id!r} for run {run_id!r}") from exc

    def append_message(
        self,
        *,
        project_id: str,
        run_id: str,
        assignment_id: str | None,
        attempt_id: str | None,
        author_role: Role,
        author_profile_id: str | None,
        body: str,
    ) -> MessageRecord:
        """Append a run-scoped message (progress, findings, or question)."""
        now = _iso_now()
        with self._write_tx() as conn:
            run_row = conn.execute(
                "SELECT project_id FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if run_row is None or run_row["project_id"] != project_id:
                raise StoreError(f"run {run_id!r} does not belong to project {project_id!r}")
            cur = conn.execute(
                """
                INSERT INTO messages(
                    project_id, run_id, assignment_id, attempt_id,
                    author_role, author_profile_id, body, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    run_id,
                    assignment_id,
                    attempt_id,
                    author_role.value,
                    author_profile_id,
                    body,
                    now,
                ),
            )
            msg_id = int(cur.lastrowid)
        return MessageRecord(
            message_id=msg_id,
            project_id=project_id,
            run_id=run_id,
            assignment_id=assignment_id,
            attempt_id=attempt_id,
            author_role=author_role.value,
            author_profile_id=author_profile_id,
            body=body,
            created_at=now,
        )

    def set_run_handover_pause(self, project_id: str, run_id: str, *, paused: bool) -> None:
        """Pause or resume new assignments on a run during a leadership handover."""
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE runs SET paused_for_handover = ?
                WHERE project_id = ? AND run_id = ?
                """,
                (1 if paused else 0, project_id, run_id),
            )
            if cur.rowcount == 0:
                raise StoreError(f"run {run_id!r} not found in project {project_id!r}")

    @staticmethod
    def _pause_owner(
        conn: sqlite3.Connection, project_id: str, run_id: str, handover_id: str,
    ) -> sqlite3.Row | None:
        """Only the sole live proposal for the current lead and generation owns the pause."""
        return conn.execute(
            """
            SELECT h.from_generation, h.to_profile_id FROM handovers h JOIN runs r
              ON r.project_id = h.project_id AND r.run_id = h.run_id
            WHERE h.project_id = ? AND h.run_id = ? AND h.handover_id = ?
              AND h.status = 'proposed' AND r.paused_for_handover = 1
              AND h.from_profile_id = r.lead_profile_id
              AND h.from_generation = r.leadership_generation
              AND NOT EXISTS (
                  SELECT 1 FROM handovers other
                  WHERE other.project_id = h.project_id AND other.run_id = h.run_id
                    AND other.status = 'proposed' AND other.handover_id != h.handover_id
              )
            """,
            (project_id, run_id, handover_id),
        ).fetchone()

    def create_handover_proposal(
        self,
        *,
        handover_id: str,
        project_id: str,
        run_id: str,
        from_profile_id: str,
        to_profile_id: str,
        from_generation: int,
        idempotency_key: str,
        snapshot: dict[str, Any] | Callable[[], dict[str, Any]],
        interrupted_owner: tuple[str, int] | None = None,
    ) -> tuple[HandoverRecord, bool]:
        """Reconcile a known failed write, then replay or admit a proposal atomically."""
        now = _iso_now()
        with self._write_tx() as conn:
            if interrupted_owner is not None:
                old_id, generation = interrupted_owner
                owner = self._pause_owner(conn, project_id, run_id, old_id)
                if owner is not None and owner["from_generation"] == generation:
                    conn.execute(
                        "UPDATE handovers SET status = 'interrupted', completed_at = ?, "
                        "reason = 'interrupted by failed handover finalization' "
                        "WHERE handover_id = ?",
                        (now, old_id),
                    )
                    conn.execute(
                        "UPDATE runs SET paused_for_handover = 0 "
                        "WHERE project_id = ? AND run_id = ?",
                        (project_id, run_id),
                    )

            existing = conn.execute(
                """
                SELECT * FROM handovers
                WHERE project_id = ? AND run_id = ? AND idempotency_key = ?
                """,
                (project_id, run_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                return self._row_to_handover(existing), False

            # There is only one pause flag per run. Check the ledger after replay
            # lookup and under the same BEGIN IMMEDIATE lock as the insert.
            pending = conn.execute(
                "SELECT 1 FROM handovers "
                "WHERE project_id = ? AND run_id = ? AND status = 'proposed' LIMIT 1",
                (project_id, run_id),
            ).fetchone()
            if pending is not None:
                raise StoreError(f"handover already pending for run {run_id!r}; retry later")

            run_row = conn.execute(
                "SELECT lead_profile_id, leadership_generation FROM runs WHERE project_id = ? "
                "AND run_id = ?",
                (project_id, run_id),
            ).fetchone()
            if run_row is None:
                raise StoreError(f"run {run_id!r} not found in project {project_id!r}")
            if int(run_row["leadership_generation"]) != from_generation:
                raise StoreError(
                    f"stale leadership generation {from_generation} != "
                    f"{run_row['leadership_generation']}"
                )

            if run_row["lead_profile_id"] != from_profile_id:
                raise StoreError(f"stale handover lead for run {run_id!r}")

            # An assignment admitted before the pause must be in the accepted snapshot.
            # Build under the same writer lock as proposal admission, never on a replay.
            if callable(snapshot):
                snapshot = snapshot()
            conn.execute(
                "UPDATE runs SET paused_for_handover = 1 WHERE project_id = ? AND run_id = ?",
                (project_id, run_id),
            )
            conn.execute(
                """
                INSERT INTO handovers(
                    handover_id, project_id, run_id, from_profile_id, to_profile_id,
                    from_generation, to_generation, idempotency_key, status,
                    snapshot_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'proposed', ?, ?)
                """,
                (
                    handover_id,
                    project_id,
                    run_id,
                    from_profile_id,
                    to_profile_id,
                    from_generation,
                    from_generation + 1,
                    idempotency_key,
                    json.dumps(snapshot),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM handovers WHERE handover_id = ?",
                (handover_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_handover(row), True

    def commit_handover_atomic(
        self,
        *,
        project_id: str,
        run_id: str,
        handover_id: str,
        expected_from_generation: int,
        to_profile_id: str,
        ack_message: str,
    ) -> RunRecord:
        """Commit the decision and new lead together, only for the current pause owner."""
        now = _iso_now()
        with self._write_tx() as conn:
            owner = self._pause_owner(conn, project_id, run_id, handover_id)
            if (
                owner is None
                or owner["from_generation"] != expected_from_generation
                or owner["to_profile_id"] != to_profile_id
            ):
                raise StoreError(f"handover {handover_id!r} no longer owns this pause")
            cur = conn.execute(
                """
                UPDATE runs
                SET lead_profile_id = ?,
                    leadership_generation = leadership_generation + 1,
                    paused_for_handover = 0
                WHERE project_id = ? AND run_id = ? AND leadership_generation = ?
                """,
                (to_profile_id, project_id, run_id, expected_from_generation),
            )
            if cur.rowcount == 0:
                raise StoreError(
                    f"handover commit failed: generation mismatch for run {run_id!r}"
                )
            conn.execute(
                """
                UPDATE handovers
                SET status = 'committed', ack_message = ?, completed_at = ?
                WHERE handover_id = ? AND project_id = ?
                """,
                (ack_message, now, handover_id, project_id),
            )
            decision = conn.execute(
                """
                INSERT INTO decisions(
                    decision_id, project_id, run_id, title, rationale, author_profile_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"dec-{handover_id}",
                    project_id,
                    run_id,
                    f"Leadership transferred to {to_profile_id} "
                    f"(gen {expected_from_generation + 1})",
                    ack_message[:300],
                    to_profile_id,
                    now,
                ),
            )
            if decision.rowcount != 1:
                raise sqlite3.IntegrityError("handover decision was not recorded")
            row = conn.execute(
                "SELECT * FROM runs WHERE project_id = ? AND run_id = ?",
                (project_id, run_id),
            ).fetchone()
            assert row is not None
            return self._row_to_run(row)

    def abort_handover(
        self,
        *,
        project_id: str,
        run_id: str,
        handover_id: str,
        reason: str,
    ) -> RunRecord:
        """Abort a failed handover, keep the original lead and generation, and unpause."""
        now = _iso_now()
        with self._write_tx() as conn:
            if self._pause_owner(conn, project_id, run_id, handover_id) is None:
                raise StoreError(f"handover {handover_id!r} no longer owns this pause")
            conn.execute(
                "UPDATE runs SET paused_for_handover = 0 WHERE project_id = ? AND run_id = ?",
                (project_id, run_id),
            )
            conn.execute(
                """
                UPDATE handovers
                SET status = 'failed', reason = ?, completed_at = ?
                WHERE handover_id = ? AND project_id = ?
                """,
                (reason, now, handover_id, project_id),
            )
            row = conn.execute(
                "SELECT * FROM runs WHERE project_id = ? AND run_id = ?",
                (project_id, run_id),
            ).fetchone()
            if row is None:
                raise StoreError(f"run {run_id!r} not found in project {project_id!r}")
            return self._row_to_run(row)

    def mark_attempt_delivered_once(
        self,
        *,
        project_id: str,
        attempt_id: str,
        lead_profile_id: str,
        leadership_generation: int,
    ) -> bool:
        """Mark an attempt result as delivered to the active lead exactly once."""
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE attempts
                SET delivered_to_profile_id = ?, delivered_generation = ?
                WHERE project_id = ? AND attempt_id = ? AND delivered_to_profile_id IS NULL
                """,
                (lead_profile_id, leadership_generation, project_id, attempt_id),
            )
            return cur.rowcount == 1

    def list_handovers(self, project_id: str, run_id: str) -> list[HandoverRecord]:
        """List handover records for a project run in chronological order."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM handovers
                WHERE project_id = ? AND run_id = ?
                ORDER BY created_at, handover_id
                """,
                (project_id, run_id),
            ).fetchall()
            return [self._row_to_handover(r) for r in rows]

    def reconcile_after_restart(self) -> dict[str, int]:
        """Recover authoritative leads and mark orphaned in-flight writes INTERRUPTED."""
        now = _iso_now()
        with self._write_tx() as conn:
            ho_cur = conn.execute(
                """
                UPDATE handovers
                SET status = 'interrupted',
                    reason = 'interrupted by service restart before commit',
                    completed_at = ?
                WHERE status = 'proposed'
                """,
                (now,),
            )
            unpaused_cur = conn.execute(
                "UPDATE runs SET paused_for_handover = 0 WHERE paused_for_handover != 0"
            )
            att_cur = conn.execute(
                """
                UPDATE attempts
                SET status = ?,
                    error_category = ?,
                    error_message = 'interrupted by service restart; not replayed automatically',
                    finished_at = ?
                WHERE status = ?
                """,
                (
                    TaskStatus.INTERRUPTED.value,
                    ErrorCategory.TRANSPORT.value,
                    now,
                    TaskStatus.RUNNING.value,
                ),
            )
            asgn_cur = conn.execute(
                "UPDATE assignments SET status = ? WHERE status = ?",
                (TaskStatus.INTERRUPTED.value, TaskStatus.RUNNING.value),
            )
            return {
                "interrupted_handovers": ho_cur.rowcount,
                "unpaused_runs": unpaused_cur.rowcount,
                "interrupted_attempts": att_cur.rowcount,
                "interrupted_assignments": asgn_cur.rowcount,
            }

    def enable_project_provider(
        self,
        *,
        project_id: str,
        adapter_id: str,
        recipient_label: str,
        allowed_context: str,
        enabled: bool = True,
    ) -> dict[str, Any]:
        """Explicitly enable or disable a provider for a registered project."""
        now = _iso_now()
        with self._write_tx() as conn:
            proj = conn.execute(
                "SELECT project_id FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if proj is None:
                raise StoreError(f"unregistered project: {project_id!r}")
            conn.execute(
                """
                INSERT INTO project_providers(
                    project_id, adapter_id, enabled, recipient_label, allowed_context, enabled_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, adapter_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    recipient_label = excluded.recipient_label,
                    allowed_context = excluded.allowed_context,
                    enabled_at = excluded.enabled_at
                """,
                (
                    project_id,
                    adapter_id,
                    1 if enabled else 0,
                    recipient_label,
                    allowed_context,
                    now if enabled else None,
                ),
            )
        return {
            "project_id": project_id,
            "adapter_id": adapter_id,
            "enabled": enabled,
            "recipient_label": recipient_label,
            "allowed_context": allowed_context,
        }

    def is_project_provider_enabled(self, project_id: str, adapter_id: str) -> bool:
        """Return True if adapter_id has been explicitly enabled for project_id."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT enabled FROM project_providers
                WHERE project_id = ? AND adapter_id = ?
                """,
                (project_id, adapter_id),
            ).fetchone()
            return bool(row and row["enabled"] == 1)

    def set_project_retention(self, project_id: str, *, retention_days: int) -> None:
        """Persist a positive retention period (in days) for a project."""
        if retention_days < 1:
            raise StoreError("retention_days must be >= 1")
        with self._write_tx() as conn:
            proj = conn.execute(
                "SELECT project_id FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if proj is None:
                raise StoreError(f"unregistered project: {project_id!r}")
            conn.execute(
                """
                INSERT INTO project_retention(project_id, retention_days, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    retention_days = excluded.retention_days,
                    updated_at = excluded.updated_at
                """,
                (project_id, retention_days, _iso_now()),
            )

    def get_project_retention(self, project_id: str) -> int:
        """Return configured retention days for a project (default 30)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT retention_days FROM project_retention WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            return int(row["retention_days"]) if row is not None else 30

    def export_project_data(self, project_id: str) -> dict[str, Any]:
        """Export redacted project-scoped records for backup or inspection."""
        proj = self.get_project(project_id)
        if proj is None:
            raise StoreError(f"unregistered project: {project_id!r}")
        with self._lock:
            runs = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM runs WHERE project_id = ? ORDER BY created_at, run_id",
                    (project_id,),
                ).fetchall()
            ]
            decisions = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM decisions WHERE project_id = ? ORDER BY created_at",
                    (project_id,),
                ).fetchall()
            ]
            messages = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM messages WHERE project_id = ? ORDER BY message_id",
                    (project_id,),
                ).fetchall()
            ]
            artifacts = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM artifacts WHERE project_id = ? ORDER BY artifact_id",
                    (project_id,),
                ).fetchall()
            ]
            handovers = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM handovers WHERE project_id = ? ORDER BY created_at",
                    (project_id,),
                ).fetchall()
            ]
        bundle = {
            "project": {
                "project_id": proj.project_id,
                "name": proj.name,
                "canonical_root": proj.canonical_root,
                "trusted": proj.trusted,
            },
            "retention_days": self.get_project_retention(project_id),
            "runs": runs,
            "decisions": decisions,
            "messages": messages,
            "artifacts": artifacts,
            "handovers": handovers,
        }
        return dict(redact_structure(bundle))

    def preview_project_deletion(self, project_id: str) -> dict[str, Any]:
        """Preview exact local rows to be deleted with explicit provider-history disclaimer."""
        if self.get_project(project_id) is None:
            raise StoreError(f"unregistered project: {project_id!r}")
        tables = (
            "runs",
            "assignments",
            "attempts",
            "sessions",
            "messages",
            "decisions",
            "artifacts",
            "events",
            "handovers",
        )
        counts: dict[str, int] = {}
        with self._lock:
            for tbl in tables:
                row = self._conn.execute(
                    f"SELECT COUNT(*) AS n FROM {tbl} WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                counts[tbl] = int(row["n"]) if row else 0
        return {
            "project_id": project_id,
            "counts": counts,
            "disclaimer": (
                "Local deletion removes hub database records only and cannot promise "
                "deletion of provider history retained by external services."
            ),
        }

    def delete_project_data(self, project_id: str, *, confirm_project_id: str) -> dict[str, Any]:
        """Delete all local database records for one project after explicit confirmation."""
        if confirm_project_id != project_id:
            raise StoreError("deletion confirmation mismatch; pass exact project_id to confirm")
        preview = self.preview_project_deletion(project_id)
        with self._write_tx() as conn:
            conn.execute("DELETE FROM projects WHERE project_id = ?", (project_id,))
        return {"deleted": True, **preview}

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> RunRecord:
        return RunRecord(
            run_id=row["run_id"],
            project_id=row["project_id"],
            config_revision=int(row["config_revision"]),
            lead_profile_id=row["lead_profile_id"],
            leadership_generation=int(row["leadership_generation"]),
            objective=row["objective"],
            status=row["status"],
            created_at=row["created_at"],
            paused_for_handover=bool(row["paused_for_handover"]),
        )

    @staticmethod
    def _row_to_handover(row: sqlite3.Row) -> HandoverRecord:
        return HandoverRecord(
            handover_id=row["handover_id"],
            project_id=row["project_id"],
            run_id=row["run_id"],
            from_profile_id=row["from_profile_id"],
            to_profile_id=row["to_profile_id"],
            from_generation=int(row["from_generation"]),
            to_generation=int(row["to_generation"]),
            idempotency_key=row["idempotency_key"],
            status=row["status"],
            snapshot=json.loads(row["snapshot_json"]),
            ack_message=row["ack_message"],
            reason=row["reason"],
            created_at=row["created_at"],
            completed_at=row["completed_at"],
        )

    def get_run(self, project_id: str, run_id: str) -> RunRecord | None:
        """Fetch a run strictly within project_id."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE project_id = ? AND run_id = ?",
                (project_id, run_id),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_run(row)

    def get_assignment(self, project_id: str, assignment_id: str) -> AssignmentRecord | None:
        """Fetch an assignment strictly within project_id."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE project_id = ? AND assignment_id = ?",
                (project_id, assignment_id),
            ).fetchone()
            if row is None:
                return None
            return AssignmentRecord(
                assignment_id=row["assignment_id"],
                project_id=row["project_id"],
                run_id=row["run_id"],
                task_name=row["task_name"],
                role=Role(row["role"]),
                assigned_profile_id=row["assigned_profile_id"],
                workspace_root=row["workspace_root"],
                permission_scope=PermissionScope(row["permission_scope"]),
                status=TaskStatus(row["status"]),
                created_at=row["created_at"],
            )

    def get_attempt(self, project_id: str, attempt_id: str) -> AttemptRecord | None:
        """Fetch an attempt strictly within project_id."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM attempts WHERE project_id = ? AND attempt_id = ?",
                (project_id, attempt_id),
            ).fetchone()
            return _row_to_attempt(row) if row is not None else None

    def list_assignments(
        self,
        project_id: str,
        run_id: str | None = None,
    ) -> list[AssignmentRecord]:
        """List assignments strictly scoped to project_id."""
        with self._lock:
            if run_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM assignments
                    WHERE project_id = ? AND run_id = ?
                    ORDER BY created_at, assignment_id
                    """,
                    (project_id, run_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM assignments
                    WHERE project_id = ?
                    ORDER BY created_at, assignment_id
                    """,
                    (project_id,),
                ).fetchall()
            return [
                AssignmentRecord(
                    assignment_id=r["assignment_id"],
                    project_id=r["project_id"],
                    run_id=r["run_id"],
                    task_name=r["task_name"],
                    role=Role(r["role"]),
                    assigned_profile_id=r["assigned_profile_id"],
                    workspace_root=r["workspace_root"],
                    permission_scope=PermissionScope(r["permission_scope"]),
                    status=TaskStatus(r["status"]),
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def list_attempts(
        self,
        project_id: str,
        assignment_id: str | None = None,
    ) -> list[AttemptRecord]:
        """List attempts strictly scoped to project_id."""
        with self._lock:
            if assignment_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM attempts
                    WHERE project_id = ? AND assignment_id = ?
                    ORDER BY created_at, attempt_id
                    """,
                    (project_id, assignment_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM attempts
                    WHERE project_id = ?
                    ORDER BY created_at, attempt_id
                    """,
                    (project_id,),
                ).fetchall()
            return [_row_to_attempt(r) for r in rows]

    def list_sessions(self, project_id: str) -> list[SessionRecord]:
        """List native provider sessions strictly scoped to project_id."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM sessions
                WHERE project_id = ?
                ORDER BY created_at, native_session_id
                """,
                (project_id,),
            ).fetchall()
            return [
                SessionRecord(
                    native_session_id=r["native_session_id"],
                    project_id=r["project_id"],
                    adapter_id=r["adapter_id"],
                    profile_id=r["profile_id"],
                    workspace_root=r["workspace_root"],
                    permission_scope=PermissionScope(r["permission_scope"]),
                    created_at=r["created_at"],
                    updated_at=r["updated_at"],
                )
                for r in rows
            ]

    def list_messages(self, project_id: str, run_id: str | None = None) -> list[MessageRecord]:
        """List ordered messages strictly scoped to project_id."""
        with self._lock:
            if run_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE project_id = ? AND run_id = ?
                    ORDER BY message_id
                    """,
                    (project_id, run_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM messages WHERE project_id = ? ORDER BY message_id",
                    (project_id,),
                ).fetchall()
            return [MessageRecord(**dict(r)) for r in rows]

    def list_artifacts(self, project_id: str, run_id: str | None = None) -> list[ArtifactRecord]:
        """List ordered artifacts strictly scoped to project_id."""
        with self._lock:
            if run_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM artifacts
                    WHERE project_id = ? AND run_id = ?
                    ORDER BY artifact_id
                    """,
                    (project_id, run_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM artifacts WHERE project_id = ? ORDER BY artifact_id",
                    (project_id,),
                ).fetchall()
            return [ArtifactRecord(**dict(r)) for r in rows]

    def list_decisions(self, project_id: str, run_id: str | None = None) -> list[DecisionRecord]:
        """List decisions strictly scoped to project_id."""
        with self._lock:
            if run_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM decisions
                    WHERE project_id = ? AND run_id = ?
                    ORDER BY created_at, decision_id
                    """,
                    (project_id, run_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM decisions WHERE project_id = ? ORDER BY created_at, decision_id",
                    (project_id,),
                ).fetchall()
            return [DecisionRecord(**dict(r)) for r in rows]

    def list_events(self, project_id: str, attempt_id: str | None = None) -> list[EventRecord]:
        """List ordered events strictly scoped to project_id."""
        with self._lock:
            if attempt_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM events
                    WHERE project_id = ? AND attempt_id = ?
                    ORDER BY event_id
                    """,
                    (project_id, attempt_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM events WHERE project_id = ? ORDER BY event_id",
                    (project_id,),
                ).fetchall()
            return [
                EventRecord(
                    event_id=r["event_id"],
                    project_id=r["project_id"],
                    run_id=r["run_id"],
                    attempt_id=r["attempt_id"],
                    kind=r["kind"],
                    message=r["message"],
                    payload=json.loads(r["payload_json"]),
                    created_at=r["created_at"],
                )
                for r in rows
            ]

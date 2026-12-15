-- Initial durable state schema for Agent Collaboration Hub.

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    canonical_root TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS profiles (
    profile_id TEXT PRIMARY KEY,
    adapter_id TEXT NOT NULL,
    model TEXT,
    reasoning_effort TEXT,
    billing_mode TEXT NOT NULL,
    config_revision INTEGER NOT NULL,
    limits_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    config_revision INTEGER NOT NULL,
    lead_profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
    leadership_generation INTEGER NOT NULL DEFAULT 1,
    objective TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assignments (
    assignment_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    task_name TEXT NOT NULL,
    role TEXT NOT NULL,
    assigned_profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
    workspace_root TEXT NOT NULL,
    permission_scope TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    native_session_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    adapter_id TEXT NOT NULL,
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
    workspace_root TEXT NOT NULL,
    permission_scope TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    assignment_id TEXT NOT NULL REFERENCES assignments(assignment_id) ON DELETE CASCADE,
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
    model TEXT,
    native_session_id TEXT REFERENCES sessions(native_session_id),
    workspace_root TEXT NOT NULL,
    permission_scope TEXT NOT NULL,
    base_commit TEXT,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL,
    answer TEXT NOT NULL DEFAULT '',
    usage_json TEXT,
    error_category TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE(project_id, idempotency_key)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_attempts_one_active_writer_per_workspace
    ON attempts(workspace_root)
    WHERE permission_scope = 'workspace_write' AND status = 'running';

CREATE INDEX IF NOT EXISTS idx_runs_project ON runs(project_id);
CREATE INDEX IF NOT EXISTS idx_assignments_project_run ON assignments(project_id, run_id);
CREATE INDEX IF NOT EXISTS idx_attempts_project_assignment ON attempts(project_id, assignment_id);

CREATE TABLE IF NOT EXISTS messages (
    message_id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    assignment_id TEXT REFERENCES assignments(assignment_id) ON DELETE SET NULL,
    attempt_id TEXT REFERENCES attempts(attempt_id) ON DELETE SET NULL,
    author_role TEXT NOT NULL,
    author_profile_id TEXT,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_project_run ON messages(project_id, run_id, message_id);

CREATE TABLE IF NOT EXISTS decisions (
    decision_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    rationale TEXT NOT NULL,
    author_profile_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    kind TEXT NOT NULL,
    sha256 TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_artifacts_project_run ON artifacts(project_id, run_id, artifact_id);

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_project_attempt ON events(project_id, attempt_id, event_id);

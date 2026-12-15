-- Phase 2 schema additions: explicit project trust and duplicate-action guard.

ALTER TABLE projects ADD COLUMN trusted INTEGER NOT NULL DEFAULT 1;

CREATE TABLE IF NOT EXISTS actions (
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    action_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, run_id, action_id)
);

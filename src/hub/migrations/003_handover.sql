-- Phase 5 schema additions: handover ledger, assignment pause flag, and single-delivery tracking.

ALTER TABLE runs ADD COLUMN paused_for_handover INTEGER NOT NULL DEFAULT 0;
ALTER TABLE attempts ADD COLUMN delivered_to_profile_id TEXT;
ALTER TABLE attempts ADD COLUMN delivered_generation INTEGER;

CREATE TABLE IF NOT EXISTS handovers (
    handover_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    from_profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
    to_profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
    from_generation INTEGER NOT NULL,
    to_generation INTEGER NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    ack_message TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE(project_id, run_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_handovers_project_run ON handovers(project_id, run_id, created_at);

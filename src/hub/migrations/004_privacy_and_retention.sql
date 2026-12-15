-- Phase 7 schema additions: explicit per-project provider enablement and retention settings.

CREATE TABLE IF NOT EXISTS project_providers (
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    adapter_id TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    recipient_label TEXT NOT NULL,
    allowed_context TEXT NOT NULL,
    enabled_at TEXT,
    PRIMARY KEY (project_id, adapter_id)
);

CREATE TABLE IF NOT EXISTS project_retention (
    project_id TEXT PRIMARY KEY REFERENCES projects(project_id) ON DELETE CASCADE,
    retention_days INTEGER NOT NULL DEFAULT 30,
    updated_at TEXT NOT NULL
);

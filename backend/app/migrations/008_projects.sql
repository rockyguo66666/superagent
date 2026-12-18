-- Concrete projects and dynamically created executor agents (schema v8).
-- A project is one project lead with its consultant, verifier, and executors.
-- Dynamic agents are not part of the config, so seed_org must keep them.

ALTER TABLE agents ADD COLUMN dynamic INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY,
  lead_id TEXT NOT NULL,
  name TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_projects_lead ON projects(lead_id);

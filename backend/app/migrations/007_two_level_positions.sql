-- Two-level position chat and the position permission channel (schema v7).

ALTER TABLE agents ADD COLUMN dispatchable INTEGER NOT NULL DEFAULT 1;

CREATE TABLE IF NOT EXISTS position_permissions (
  id TEXT PRIMARY KEY,
  position_id TEXT NOT NULL,
  lead_id TEXT,
  agent_id TEXT NOT NULL,
  request_json TEXT NOT NULL,
  risk_json TEXT,
  risk_level TEXT,
  status TEXT NOT NULL,
  continuation_state TEXT,
  continuation_error TEXT,
  decision_text TEXT,
  decided_by TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_position_permissions_status
  ON position_permissions(status, created_at);

DELETE FROM position_messages WHERE position_id IN ('reviewer','architect','researcher','coordinator');
DELETE FROM position_turns    WHERE position_id IN ('reviewer','architect','researcher','coordinator');
DELETE FROM position_threads  WHERE position_id IN ('reviewer','architect','researcher','coordinator');
DELETE FROM position_bindings WHERE position_id IN ('reviewer','architect','researcher','coordinator');

DELETE FROM position_threads  WHERE position_id IN ('strategy','risk','qa');
UPDATE position_messages SET lead_id = NULL WHERE position_id IN ('strategy','risk','qa');
UPDATE position_turns    SET lead_id = NULL WHERE position_id IN ('strategy','risk','qa');

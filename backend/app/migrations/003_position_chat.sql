-- Position conversations (schema v3).

CREATE TABLE IF NOT EXISTS position_bindings (
  position_id TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL,
  fixed INTEGER NOT NULL DEFAULT 0,
  context_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS position_messages (
  id TEXT PRIMARY KEY,
  position_id TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('user','agent')),
  agent_id TEXT,
  parts_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_position_messages_position
  ON position_messages(position_id, created_at);

CREATE TABLE IF NOT EXISTS position_turns (
  id TEXT PRIMARY KEY,
  position_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  state TEXT NOT NULL,
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_position_turns_position
  ON position_turns(position_id, created_at);

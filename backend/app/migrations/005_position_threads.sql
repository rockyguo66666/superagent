-- Department positions: one conversation per project lead (schema v5).

CREATE TABLE IF NOT EXISTS position_threads (
  position_id TEXT NOT NULL,
  lead_id TEXT NOT NULL,
  context_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (position_id, lead_id)
);

ALTER TABLE position_messages ADD COLUMN lead_id TEXT;
ALTER TABLE position_turns ADD COLUMN lead_id TEXT;

CREATE INDEX IF NOT EXISTS idx_position_messages_thread
  ON position_messages(position_id, lead_id, created_at);
CREATE INDEX IF NOT EXISTS idx_position_turns_thread
  ON position_turns(position_id, lead_id, created_at);

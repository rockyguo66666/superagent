-- Durability, deduplication, and circuit-breaker columns (schema v2).

ALTER TABLE tasks ADD COLUMN created_by TEXT NOT NULL DEFAULT 'boss';
ALTER TABLE tasks ADD COLUMN parent_task_id TEXT REFERENCES tasks(id);
ALTER TABLE tasks ADD COLUMN network TEXT NOT NULL DEFAULT 'loopback';
ALTER TABLE tasks ADD COLUMN budget_credits REAL;
ALTER TABLE tasks ADD COLUMN verify_command TEXT;

ALTER TABLE task_turns ADD COLUMN message_id TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_task_turns_message_id
  ON task_turns(message_id) WHERE message_id IS NOT NULL;

ALTER TABLE agents ADD COLUMN failure_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE agents ADD COLUMN cooldown_until TEXT;
ALTER TABLE agents ADD COLUMN last_error TEXT;

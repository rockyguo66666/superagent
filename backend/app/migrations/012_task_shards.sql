-- v12: the shard index (v9 per-project physical isolation).
--
-- When ``task_shards`` is on, task rows live in one SQLite file per project
-- under the shard directory.  This table is the index the router consults:
-- task id -> project id.  Tasks created before the split have no row here
-- and therefore keep living in this main database.
CREATE TABLE IF NOT EXISTS task_shards (
  task_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT ''
);

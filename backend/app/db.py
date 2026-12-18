"""SQLite helpers for the superagent app."""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

# Ordered migrations. Each entry is applied exactly once, keyed by the
# version stored in ``schema_version``.
MIGRATIONS: tuple[tuple[int, str], ...] = (
    (1, "001_init.sql"),
    (2, "002_durability.sql"),
    (3, "003_position_chat.sql"),
    (4, "004_agent_registry.sql"),
    (5, "005_position_threads.sql"),
    (6, "006_agent_models.sql"),
    (7, "007_two_level_positions.sql"),
    (8, "008_projects.sql"),
    (9, "009_binding_default.sql"),
    (10, "010_project_mandate.sql"),
    (11, "011_permission_deadline.sql"),
    (12, "012_task_shards.sql"),
)

logger = logging.getLogger("superagent")


def now_iso() -> str:
    """Return the current UTC time as a second-resolution ISO8601 string."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(
    db_path: Path, *, factory: type[sqlite3.Connection] = sqlite3.Connection
) -> sqlite3.Connection:
    """Open a WAL-mode SQLite connection with foreign keys enabled."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False, factory=factory)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


# The tables that belong to a task shard (v9 per-project physical isolation).
# Everything else — the org, position chats, permissions, projects, the task
# index — stays in the main database.
SHARD_TABLES: tuple[str, ...] = (
    "tasks",
    "task_turns",
    "task_events",
    "messages",
    "artifacts",
)

_SHARD_DDL = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  assignee_id TEXT NOT NULL,
  state TEXT NOT NULL,
  priority INTEGER NOT NULL DEFAULT 0,
  context_id TEXT NOT NULL,
  a2a_task_id TEXT,
  cancel_requested_at TEXT,
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  started_at TEXT,
  completed_at TEXT,
  created_by TEXT NOT NULL DEFAULT 'boss',
  parent_task_id TEXT REFERENCES tasks(id),
  network TEXT NOT NULL DEFAULT 'loopback',
  budget_credits REAL,
  verify_command TEXT,
  model TEXT
);

CREATE TABLE IF NOT EXISTS task_turns (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  turn_no INTEGER NOT NULL,
  context_id TEXT NOT NULL,
  a2a_task_id TEXT,
  input_text TEXT NOT NULL,
  state TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  message_id TEXT,
  UNIQUE(task_id, turn_no)
);

CREATE TABLE IF NOT EXISTS task_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  type TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  role TEXT NOT NULL,
  parts_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS artifacts (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  name TEXT,
  media_type TEXT,
  path TEXT,
  url TEXT,
  size INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
"""


def init_shard(conn: sqlite3.Connection) -> None:
    """Create the task-shard tables in *conn* when they are missing."""
    conn.executescript(_SHARD_DDL)
    conn.commit()



def current_schema_version(conn: sqlite3.Connection) -> int:
    """Return the highest applied migration version (0 when unknown)."""
    try:
        row = conn.execute(
            "SELECT MAX(version) AS version FROM schema_version"
        ).fetchone()
    except sqlite3.OperationalError:
        # ``schema_version`` does not exist yet (fresh database).
        return 0
    if row is None or row["version"] is None:
        return 0
    return int(row["version"])


def _statements(sql: str) -> list[str]:
    """Split a SQL script into complete statements.

    ``sqlite3.complete_statement`` understands quoted semicolons, so string
    literals in a migration cannot truncate a statement.
    """
    statements: list[str] = []
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            if statement:
                statements.append(statement)
            buffer = ""
    tail = buffer.strip()
    if tail:
        statements.append(tail)
    return statements


def _apply_migration(
    conn: sqlite3.Connection, path: Path
) -> None:
    """Run one migration script, tolerating already-applied columns.

    A migration may be retried after a crash between the DDL and the
    ``schema_version`` update; ``ALTER TABLE ... ADD COLUMN`` then fails with
    ``duplicate column name``. That specific error is expected and skipped.
    Everything else propagates.
    """
    for statement in _statements(path.read_text(encoding="utf-8")):
        try:
            conn.execute(statement)
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "duplicate column name" in message or (
                "already exists" in message and "index" in message
            ):
                logger.info(
                    "migration %s: skipping already-applied statement (%s)",
                    path.name,
                    exc,
                )
                continue
            raise
    conn.commit()


def _record_version(conn: sqlite3.Connection, version: int) -> None:
    """Persist *version*, normalizing the table to a single row."""
    rows = conn.execute(
        "SELECT rowid FROM schema_version ORDER BY rowid"
    ).fetchall()
    with conn:
        if not rows:
            conn.execute(
                "INSERT INTO schema_version(version) VALUES (?)", (version,)
            )
            return
        conn.execute(
            "UPDATE schema_version SET version = ? WHERE rowid = ?",
            (version, rows[0]["rowid"]),
        )
        if len(rows) > 1:
            placeholders = ",".join("?" for _ in rows[1:])
            conn.execute(
                f"DELETE FROM schema_version WHERE rowid IN ({placeholders})",
                [row["rowid"] for row in rows[1:]],
            )


def init_db(conn: sqlite3.Connection) -> None:
    """Apply every pending migration exactly once.

    An existing v1 database only runs ``002_durability.sql``; a fresh database
    runs both migrations. The final ``schema_version`` row is the highest
    applied version.
    """
    version = current_schema_version(conn)
    for required, filename in MIGRATIONS:
        if required <= version:
            continue
        _apply_migration(conn, MIGRATIONS_DIR / filename)
        version = required
        _record_version(conn, version)

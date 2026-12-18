"""Per-project task shards (v9: 每项目一个独立库，A/B/C 物理隔离，互不可见).

Task rows live in a database file per project; the registry (agents, edges,
positions, projects, permissions) stays in the main ``app.db``.  The console
is read-only over every shard for the dashboard.

How the routing stays invisible to callers: the main connection carries the
pool (``conn.shard_pool``), and every task-domain function resolves the
connection of the task it touches through :meth:`ShardPool.shard_for_task`.
With shards off — every configuration and test that predates v9 — the pool
is absent and every helper returns the main connection unchanged.

Writes route by owner: a task whose assignee sits under a project's lead
belongs to that project and is written into its shard.  A task with no
project owner (the CEO's own work) stays in the main database, which is
also where pre-shard task rows live.  ``task_shards`` in the main database
indexes which file holds a task, so a task id resolves without opening
every file.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable

from .config import Settings
from .db import connect, init_shard
from .events import EventBus  # noqa: F401  (re-exported for callers)


class BoundConnection(sqlite3.Connection):
    """A connection that accepts attributes (``shard_pool``, ``db_kind``).

    Plain :class:`sqlite3.Connection` rejects attribute assignment, so the
    pool cannot be attached to one.  Subclassing is otherwise transparent:
    ``row_factory``, transactions and ``execute`` all behave identically.
    """


def open_bound(path: Path) -> BoundConnection:
    """Open a WAL-mode connection that can carry the pool."""
    return connect(path, factory=BoundConnection)


def owner_project_of(conn: sqlite3.Connection, agent_id: str) -> str | None:
    """Return the lead id of the project *agent_id* works under, if any.

    A project is anchored at its lead (``projects.lead_id``).  Walking the
    org upward from the agent finds the first ancestor that is a project
    lead; the CEO and the boss sit above every lead, so their work belongs
    to no project.  The walk is depth-limited like the other org helpers so
    a malformed parent chain cannot loop.
    """
    cursor: str | None = agent_id
    for _ in range(32):
        if cursor is None:
            return None
        row = conn.execute(
            "SELECT 1 FROM projects WHERE lead_id = ?", (cursor,)
        ).fetchone()
        if row is not None:
            return cursor
        parent = conn.execute(
            "SELECT parent_id FROM agents WHERE id = ?", (cursor,)
        ).fetchone()
        if parent is None:
            return None
        cursor = parent["parent_id"]
    return None


class ShardPool:
    """Owns the main registry connection and one connection per project shard."""

    def __init__(self, main: BoundConnection, settings: Settings) -> None:
        self.main = main
        self.settings = settings
        self.shard_dir = Path(settings.shard_dir)
        self._shards: dict[str, BoundConnection] = {}

    def bind(self) -> "ShardPool":
        """Attach this pool to the main connection so helpers can find it."""
        self.main.shard_pool = self
        self.main.db_kind = "main"
        return self

    def shard(self, project_id: str) -> BoundConnection:
        """Open (once) the shard file of *project_id* and return its connection."""
        conn = self._shards.get(project_id)
        if conn is not None:
            return conn
        self.shard_dir.mkdir(parents=True, exist_ok=True)
        conn = open_bound(self.shard_dir / f"{project_id}.db")
        init_shard(conn)
        conn.shard_pool = self
        conn.db_kind = "shard"
        self._shards[project_id] = conn
        return conn

    def record(self, task_id: str, project_id: str) -> None:
        """Record which file holds *task_id* (a plain index row in main)."""
        with self.main:
            self.main.execute(
                "INSERT OR REPLACE INTO task_shards(task_id, project_id)"
                " VALUES (?, ?)",
                (task_id, project_id),
            )

    def project_of(self, task_id: str) -> str | None:
        """Return the project whose shard holds *task_id*, or None."""
        row = self.main.execute(
            "SELECT project_id FROM task_shards WHERE task_id = ?", (task_id,)
        ).fetchone()
        return None if row is None else str(row["project_id"])

    def shard_for_task(self, task_id: str) -> BoundConnection:
        """The connection that holds *task_id*: its project's shard or main."""
        project_id = self.project_of(task_id)
        if project_id is None:
            return self.main
        return self.shard(project_id)

    def task_dbs(self) -> list[BoundConnection]:
        """Every database holding task rows, main first for a stable order."""
        return [self.main, *(self._shards[key] for key in sorted(self._shards))]

    def discover(self) -> None:
        """Open every shard file already present on disk."""
        if not self.shard_dir.is_dir():
            return
        for path in sorted(self.shard_dir.glob("*.db")):
            self.shard(path.stem)

    def migrate_existing(self) -> list[str]:
        """Move task rows already in main into their project's shard.

        Called once when shards are switched on for a database that predates
        them.  Each task is copied with its turns, events, messages and
        artifacts into the owning project's file, indexed, and only then
        deleted from main — main keeps its rows if any step fails, so a crash
        midway leaves every task readable in exactly one place.

        Tasks with no project owner stay in main.  The move is idempotent:
        a second call finds nothing left to move.
        """
        from .db import SHARD_TABLES

        moved: list[str] = []
        rows = self.main.execute("SELECT id, assignee_id, created_by FROM tasks")
        pending = [
            (str(row["id"]), owner_project_of(self.main, str(row["assignee_id"]))
            or owner_project_of(self.main, str(row["created_by"])))
            for row in rows
        ]
        for task_id, project_id in pending:
            if project_id is None:
                continue
            shard = self.shard(project_id)
            for table in SHARD_TABLES:
                shard.execute(
                    f"DELETE FROM {table} WHERE "
                    + ("id = ?" if table == "tasks" else "task_id = ?"),
                    (task_id,),
                )
                cols = [
                    row["name"]
                    for row in self.main.execute(
                        f"PRAGMA table_info({table})"
                    )
                ]
                placeholders = ",".join("?" for _ in cols)
                for row in self.main.execute(
                    f"SELECT {','.join(cols)} FROM {table} WHERE "
                    + ("id = ?" if table == "tasks" else "task_id = ?"),
                    (task_id,),
                ):
                    shard.execute(
                        f"INSERT INTO {table}({','.join(cols)}) "
                        f"VALUES ({placeholders})",
                        tuple(row[col] for col in cols),
                    )
            shard.commit()
            self.record(task_id, project_id)
            # Only after the copy is durable: remove the main rows.
            with self.main:
                for table in SHARD_TABLES:
                    self.main.execute(
                        f"DELETE FROM {table} WHERE "
                        + ("id = ?" if table == "tasks" else "task_id = ?"),
                        (task_id,),
                    )
            moved.append(task_id)
        return moved

    def close(self) -> None:
        for conn in self._shards.values():
            conn.close()
        self._shards.clear()
        try:
            self.main.close()
        except sqlite3.ProgrammingError:
            pass


def pool_of(conn: sqlite3.Connection) -> ShardPool | None:
    """Return the pool attached to *conn*, if any.

    A plain :class:`sqlite3.Connection` (tests and the unsharded default)
    cannot carry attributes, so this answers ``None`` for it.
    """
    return getattr(conn, "shard_pool", None)


def registry_of(conn: sqlite3.Connection) -> sqlite3.Connection:
    """The connection that holds the registry tables (main when sharded)."""
    pool = pool_of(conn)
    return conn if pool is None else pool.main


def task_conn(conn: sqlite3.Connection, task_id: str) -> sqlite3.Connection:
    """The connection that holds *task_id* (main when unsharded or unowned)."""
    pool = pool_of(conn)
    if pool is None:
        return conn
    return pool.shard_for_task(task_id)


def owner_for_new_task(conn: sqlite3.Connection, assignee_id: str,
                       created_by: str) -> str | None:
    """Project that owns a task before it exists: the assignee's, else the creator's."""
    return owner_project_of(conn, assignee_id) or owner_project_of(conn, created_by)

"""Versioned schema migrations (v1 -> v2)."""

from __future__ import annotations

import sqlite3

import pytest

from app.db import MIGRATIONS_DIR, connect, current_schema_version, init_db


def _create_v1(path):
    conn = connect(path)
    conn.executescript(
        (MIGRATIONS_DIR / "001_init.sql").read_text(encoding="utf-8")
    )
    conn.commit()
    return conn


def _columns(conn, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def test_existing_v1_database_upgrades_to_v2(tmp_path):
    conn = _create_v1(tmp_path / "app.db")
    assert current_schema_version(conn) == 1
    with conn:
        conn.execute(
            """
            INSERT INTO tasks(id, title, assignee_id, state, context_id,
                              created_at, updated_at)
            VALUES ('legacy', 'old task', 'hermes', 'queued', 'ctx', 'now', 'now')
            """
        )
        conn.execute(
            """
            INSERT INTO agents(id, name, kind, protocol, created_at, updated_at)
            VALUES ('hermes', 'Hermes', 'agent', 'a2a', 'now', 'now')
            """
        )

    init_db(conn)

    assert current_schema_version(conn) == 12
    assert {
        "created_by",
        "parent_task_id",
        "network",
        "budget_credits",
        "verify_command",
        "model",
    } <= _columns(conn, "tasks")
    assert {"is_position", "bindable", "models_json"} <= _columns(
        conn, "agents"
    )
    assert {
        "position_bindings",
        "position_messages",
        "position_turns",
        "position_threads",
    } <= {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert "lead_id" in _columns(conn, "position_messages")
    assert "lead_id" in _columns(conn, "position_turns")
    assert "model" in _columns(conn, "position_turns")
    assert "message_id" in _columns(conn, "task_turns")
    assert {"failure_count", "cooldown_until", "last_error"} <= _columns(
        conn, "agents"
    )

    # Legacy rows get the NOT NULL defaults.
    row = conn.execute(
        """
        SELECT created_by, network, parent_task_id, budget_credits,
               verify_command, model
        FROM tasks WHERE id = 'legacy'
        """
    ).fetchone()
    assert row["created_by"] == "boss"
    assert row["network"] == "loopback"
    assert row["parent_task_id"] is None
    assert row["budget_credits"] is None
    assert row["verify_command"] is None
    assert row["model"] is None
    assert conn.execute(
        "SELECT models_json FROM agents WHERE id = 'hermes'"
    ).fetchone()["models_json"] == "[]"


def test_fresh_database_runs_all_migrations(tmp_path):
    conn = connect(tmp_path / "fresh.db")
    init_db(conn)
    assert current_schema_version(conn) == 12
    assert "created_by" in _columns(conn, "tasks")
    assert "message_id" in _columns(conn, "task_turns")
    assert "failure_count" in _columns(conn, "agents")
    # The project 立项书 columns arrive empty: fresh projects are unmendated.
    assert {
        "goal",
        "reason",
        "kpi",
        "acceptance_criteria",
    } <= _columns(conn, "projects")
    # A permission card carries its deadline (v11).
    assert "expires_at" in _columns(conn, "position_permissions")
    assert "position_threads" in {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }


def test_init_db_is_idempotent(tmp_path):
    conn = connect(tmp_path / "app.db")
    init_db(conn)
    init_db(conn)
    init_db(conn)
    assert current_schema_version(conn) == 12
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM schema_version"
    ).fetchone()["n"] == 1


def test_partially_applied_v2_is_tolerated(tmp_path):
    """A crash after the DDL but before schema_version=2 must not wedge startup."""
    conn = _create_v1(tmp_path / "app.db")
    conn.executescript(
        (MIGRATIONS_DIR / "002_durability.sql").read_text(encoding="utf-8")
    )
    conn.commit()
    assert current_schema_version(conn) == 1

    init_db(conn)

    assert current_schema_version(conn) == 12
    assert "created_by" in _columns(conn, "tasks")
    assert "context_id" in _columns(conn, "position_bindings")


def test_v4_database_upgrades_to_v5_without_losing_history(tmp_path):
    """A v4 database keeps its position messages and turns."""
    conn = connect(tmp_path / "v4.db")
    for filename in (
        "001_init.sql",
        "002_durability.sql",
        "003_position_chat.sql",
        "004_agent_registry.sql",
    ):
        conn.executescript(
            (MIGRATIONS_DIR / filename).read_text(encoding="utf-8")
        )
    conn.commit()
    conn.execute("UPDATE schema_version SET version = 4")
    with conn:
        conn.execute(
            """
            INSERT INTO position_bindings(
                position_id, agent_id, fixed, context_id, created_at, updated_at
            ) VALUES ('strategy', 'claude', 0, 'ctx-1', 'now', 'now')
            """
        )
        conn.execute(
            """
            INSERT INTO position_messages(
                id, position_id, role, agent_id, parts_json, created_at
            ) VALUES ('m1', 'strategy', 'user', NULL, '[{"text":"旧消息"}]', 'now')
            """
        )
        conn.execute(
            """
            INSERT INTO position_turns(
                id, position_id, agent_id, state, error, created_at, updated_at
            ) VALUES ('t1', 'strategy', 'claude', 'completed', NULL, 'now', 'now')
            """
        )

    init_db(conn)

    assert current_schema_version(conn) == 12
    assert conn.execute(
        "SELECT lead_id FROM position_messages WHERE id = 'm1'"
    ).fetchone()["lead_id"] is None
    assert conn.execute(
        "SELECT lead_id FROM position_turns WHERE id = 't1'"
    ).fetchone()["lead_id"] is None
    assert conn.execute(
        "SELECT context_id FROM position_bindings "
        "WHERE position_id = 'strategy'"
    ).fetchone()["context_id"] == "ctx-1"


def test_v5_database_upgrades_to_v6_without_losing_history(tmp_path):
    """A v5 database keeps its tasks, whitelists, and turn models."""
    conn = connect(tmp_path / "v5.db")
    for filename in (
        "001_init.sql",
        "002_durability.sql",
        "003_position_chat.sql",
        "004_agent_registry.sql",
        "005_position_threads.sql",
    ):
        conn.executescript(
            (MIGRATIONS_DIR / filename).read_text(encoding="utf-8")
        )
    conn.commit()
    conn.execute("UPDATE schema_version SET version = 5")
    with conn:
        conn.execute(
            """
            INSERT INTO tasks(id, title, assignee_id, state, context_id,
                              created_at, updated_at)
            VALUES ('t1', '旧任务', 'claude', 'queued', 'ctx-1', 'now', 'now')
            """
        )
        conn.execute(
            """
            INSERT INTO position_turns(
                id, position_id, agent_id, state, error, created_at, updated_at
            ) VALUES ('turn-1', 'strategy', 'claude', 'completed', NULL,
                      'now', 'now')
            """
        )

    init_db(conn)

    assert current_schema_version(conn) == 12
    task = conn.execute(
        "SELECT title, model FROM tasks WHERE id = 't1'"
    ).fetchone()
    assert task["title"] == "旧任务"
    assert task["model"] is None
    turn = conn.execute(
        "SELECT agent_id, model FROM position_turns WHERE id = 'turn-1'"
    ).fetchone()
    assert turn["agent_id"] == "claude"
    assert turn["model"] is None


def test_message_id_unique_index_allows_multiple_nulls(tmp_path):
    conn = connect(tmp_path / "app.db")
    init_db(conn)
    with conn:
        conn.execute(
            """
            INSERT INTO tasks(id, title, assignee_id, state, context_id,
                              created_at, updated_at)
            VALUES ('t', 'x', 'hermes', 'queued', 'ctx', 'now', 'now')
            """
        )
        conn.execute(
            """
            INSERT INTO task_turns(id, task_id, turn_no, context_id,
                                   input_text, state, created_at, updated_at)
            VALUES ('a', 't', 1, 'ctx', 'x', 'working', 'now', 'now')
            """
        )
        conn.execute(
            """
            INSERT INTO task_turns(id, task_id, turn_no, context_id,
                                   input_text, state, created_at, updated_at)
            VALUES ('b', 't', 2, 'ctx', 'x', 'working', 'now', 'now')
            """
        )
    with conn:
        conn.execute(
            "UPDATE task_turns SET message_id = 'm1' WHERE id = 'a'"
        )
    with pytest.raises(sqlite3.IntegrityError), conn:
        conn.execute(
            "UPDATE task_turns SET message_id = 'm1' WHERE id = 'b'"
        )


def test_migration_seven_adds_dispatchable_and_permission_table(tmp_path):
    conn = connect(tmp_path / "app.db")
    init_db(conn)
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(agents)")
    }
    assert "dispatchable" in columns
    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert "position_permissions" in tables
    # 默认值让所有既有 agent 保持可派发。
    conn.execute(
        "INSERT INTO agents(id, name, kind, protocol, status, created_at,"
        " updated_at) VALUES ('x','X','agent','a2a','unknown','t','t')"
    )
    row = conn.execute(
        "SELECT dispatchable FROM agents WHERE id = 'x'"
    ).fetchone()
    assert row["dispatchable"] == 1

from app.db import connect, init_db


def test_init_db_creates_all_tables(tmp_path):
    conn = connect(tmp_path / "app.db")
    init_db(conn)
    tables = {r["name"] for r in conn.execute(
        "select name from sqlite_master where type='table'"
    )}
    assert {"agents", "agent_edges", "tasks", "task_turns",
            "task_events", "messages", "artifacts",
            "settings", "schema_version",
            "position_bindings", "position_messages",
            "position_turns"} <= tables

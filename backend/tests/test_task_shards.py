"""Per-project task shards: A/B/C live in separate files, unseen by each other.

The v9 design requires 「每项目一个独立库（A/B/C 物理隔离，互不可见）」 with a
read-only console that aggregates every project for the dashboard.  These
tests prove the split at the file level: a project task's rows appear in the
project's own database file and nowhere else, while the console still lists
tasks from every shard.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx

from app.config import load_settings
from app.db import connect, init_db
from app.org import seed_org
from app.events import EventBus
from app.main import create_app
from app.pool import ShardPool, open_bound, owner_project_of
from app.projects import seed_projects
from app.tasks import (
    create_task,
    dispatch_once,
    get_task_detail,
    list_tasks,
    pause_task,
)

ORIGIN = {"Origin": "http://127.0.0.1:7801"}


def _config(tmp_path: Path) -> Path:
    """Two projects (A, B), each with a lead and one executor."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
task_shards = true
[[agents]]
id = "boss"
name = "老板"
kind = "human"
protocol = "none"
auth_type = "none"
[[agents]]
id = "hermes"
name = "CEO · Hermes"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9901/hermes/"
tools_profile = "coding"
[[agents]]
id = "lead-a"
name = "项目负责人 A"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9901/lead-a/"
tools_profile = "readonly"
is_position = true
[[agents]]
id = "lead-b"
name = "项目负责人 B"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9901/lead-b/"
tools_profile = "readonly"
is_position = true
[[agents]]
id = "exec-a"
name = "执行 Agent A"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9902/dsh/"
tools_profile = "coding"
parent_id = "lead-a"
dispatchable = true
[[agents]]
id = "exec-b"
name = "执行 Agent B"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9902/codex/"
tools_profile = "coding"
parent_id = "lead-b"
dispatchable = true
[[edges]]
from = "boss"
to = "hermes"
label = "派发"
variant = "solid"
[[edges]]
from = "hermes"
to = "lead-a"
label = "派发"
variant = "solid"
[[edges]]
from = "hermes"
to = "lead-b"
label = "派发"
variant = "solid"
[[edges]]
from = "lead-a"
to = "exec-a"
label = "派发"
variant = "solid"
[[edges]]
from = "lead-b"
to = "exec-b"
label = "派发"
variant = "solid"
""")
    return cfg



async def test_the_dispatcher_claims_a_task_from_its_shard(tmp_path, fake_peer):
    """A queued task in a project shard is found and completed by the dispatcher."""
    fake_peer.mode = "completed"
    settings = _shard_config_with_peer(tmp_path, fake_peer.url)
    pool = _stored_pool(settings)
    # The 立项书 gates dispatch: without it an executor's task cannot start.
    from app.projects import set_project_mandate

    set_project_mandate(
        pool.main, EventBus(), "project-a",
        {
            "goal": "完成答辩材料",
            "reason": "本周五答辩",
            "kpi": "一页大纲",
            "acceptance_criteria": "老板看过并同意",
        },
    )
    try:
        manager = create_task(
            pool.main, EventBus(), title="答辩材料", description="写一页",
            assignee_id="exec-a", created_by="lead-a",
        )
        from app.a2a_client import A2AClient

        assert await dispatch_once(
            pool.main, settings, A2AClient(), EventBus()
        ) is True
        detail = get_task_detail(pool.main, manager["id"])
        assert detail["task"]["state"] == "completed"
    finally:
        pool.close()


def _shard_config_with_peer(tmp_path: Path, endpoint: str) -> Path:
    """Project A with its lead and an executor pointed at *endpoint*."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
task_shards = true
[[agents]]
id = "boss"
name = "老板"
kind = "human"
protocol = "none"
auth_type = "none"
[[agents]]
id = "lead-a"
name = "项目负责人 A"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:1"
[[agents]]
id = "exec-a"
name = "执行 Agent A"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "lead-a"
dispatchable = true
[[edges]]
from = "boss"
to = "lead-a"
label = "派发"
variant = "solid"
[[edges]]
from = "lead-a"
to = "exec-a"
label = "派发"
variant = "solid"
""")
    return load_settings(cfg)


def _settings(tmp_path: Path):
    return load_settings(_config(tmp_path))


def _stored_pool(settings) -> ShardPool:
    conn = open_bound(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    seed_projects(conn, settings)
    pool = ShardPool(conn, settings)
    pool.bind()
    return pool


def _rows(path: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    """Read rows from a database file without going through the app."""
    conn = connect(path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_a_project_task_lives_only_in_its_own_shard_file(tmp_path):
    settings = _settings(tmp_path)
    pool = _stored_pool(settings)
    try:
        task_a = create_task(
            pool.main, EventBus(), title="A 的活", description="",
            assignee_id="exec-a", created_by="lead-a",
        )
        task_b = create_task(
            pool.main, EventBus(), title="B 的活", description="",
            assignee_id="exec-b", created_by="lead-b",
        )
    finally:
        pool.close()

    shard_a = settings.shard_dir / "lead-a.db"
    shard_b = settings.shard_dir / "lead-b.db"
    assert shard_a.is_file() and shard_b.is_file()
    assert shard_a != shard_b
    # Each task's row exists in exactly one file: its own project's.
    assert [r["title"] for r in _rows(shard_a, "SELECT title FROM tasks")] == ["A 的活"]
    assert [r["title"] for r in _rows(shard_b, "SELECT title FROM tasks")] == ["B 的活"]
    assert _rows(settings.db_path, "SELECT 1 FROM tasks WHERE id = ?", (task_a["id"],)) == []
    assert _rows(settings.db_path, "SELECT 1 FROM tasks WHERE id = ?", (task_b["id"],)) == []


def test_reads_aggregate_every_shard_but_writes_go_to_the_owner(tmp_path):
    settings = _settings(tmp_path)
    pool = _stored_pool(settings)
    try:
        task_a = create_task(
            pool.main, EventBus(), title="A 的活", description="",
            assignee_id="exec-a", created_by="lead-a",
        )
        task_b = create_task(
            pool.main, EventBus(), title="B 的活", description="",
            assignee_id="exec-b", created_by="lead-b",
        )
        # The console lists both, from two physical files.
        listed = {task["id"] for task in list_tasks(pool.main)}
        assert listed == {task_a["id"], task_b["id"]}
        detail = get_task_detail(pool.main, task_a["id"])
        assert detail["task"]["title"] == "A 的活"
    finally:
        pool.close()


def test_owner_is_the_lead_of_the_assignees_project(tmp_path):
    settings = _settings(tmp_path)
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    seed_projects(conn, settings)
    try:
        assert owner_project_of(conn, "exec-a") == "lead-a"
        assert owner_project_of(conn, "exec-b") == "lead-b"
        assert owner_project_of(conn, "hermes") is None
    finally:
        conn.close()


def test_work_outside_a_project_stays_in_the_main_database(tmp_path):
    settings = _settings(tmp_path)
    pool = _stored_pool(settings)
    try:
        ceo_task = create_task(
            pool.main, EventBus(), title="CEO 的活", description="",
            assignee_id="hermes", created_by="boss",
        )
    finally:
        pool.close()
    assert [
        r["title"]
        for r in _rows(settings.db_path, "SELECT title FROM tasks")
    ] == ["CEO 的活"]
    # No shard file exists: nothing was routed away from main.
    assert list(settings.shard_dir.glob("*.db")) == []


def test_a_state_change_routes_to_the_owning_shard(tmp_path):
    settings = _settings(tmp_path)
    pool = _stored_pool(settings)
    try:
        task_a = create_task(
            pool.main, EventBus(), title="A 的活", description="",
            assignee_id="exec-a", created_by="lead-a",
        )
        # The card decides through the main connection; the write must land
        # in A's file, not in main.
        paused = pause_task(pool.main, EventBus(), task_a["id"])
        assert paused["state"] == "paused"
    finally:
        pool.close()
    assert _rows(
        settings.shard_dir / "lead-a.db",
        "SELECT state FROM tasks WHERE id = ?",
        (task_a["id"],),
    )[0]["state"] == "paused"
    assert _rows(
        settings.db_path,
        "SELECT state FROM tasks WHERE id = ?",
        (task_a["id"],),
    ) == []


def test_existing_main_tasks_move_to_their_project_when_shards_turn_on(
    tmp_path,
):
    """Switching ``task_shards`` on moves pre-existing rows to their shard."""
    settings = _settings(tmp_path)
    # Build the pre-shard state: org seeded, a task row already in main and
    # no shard index entry (exactly what a v11 database looks like).
    legacy = open_bound(settings.db_path)
    init_db(legacy)
    seed_org(legacy, settings)
    seed_projects(legacy, settings)
    with legacy:
        legacy.execute(
            """
            INSERT INTO tasks(id, title, description, assignee_id, state,
                              context_id, created_at, updated_at, created_by,
                              network)
            VALUES ('legacy-a', '旧活 A', '', 'exec-a', 'completed',
                    'ctx', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z',
                    'lead-a', 'loopback')
            """
        )
    pool = ShardPool(legacy, settings).bind()
    moved = pool.migrate_existing()
    shard_a = settings.shard_dir / "lead-a.db"
    assert moved == ["legacy-a"]
    assert [
        r["title"]
        for r in _rows(shard_a, "SELECT title FROM tasks")
    ] == ["旧活 A"]
    assert _rows(
        settings.db_path,
        "SELECT 1 FROM tasks WHERE id = 'legacy-a'",
    ) == []
    # The index knows where it went, so reads still resolve.
    assert pool.project_of("legacy-a") == "lead-a"
    pool.close()


async def test_the_system_board_counts_tasks_from_every_shard(tmp_path):
    """GET /api/system reads task states across all project files."""
    settings = _settings(tmp_path)
    app = create_app(settings)
    # State is built without the lifespan so the live dispatcher cannot
    # claim the queued rows mid-test; the board is what is under test.
    from app.main import _ensure_state

    _ensure_state(app)
    conn = app.state.conn
    from app.projects import set_project_mandate

    for project_id in ("project-a", "project-b"):
        set_project_mandate(
            conn, EventBus(), project_id,
            {"goal": "g", "reason": "r", "kpi": "k", "acceptance_criteria": "a"},
        )
    create_task(conn, EventBus(), title="A1", description="",
                assignee_id="exec-a", created_by="lead-a")
    create_task(conn, EventBus(), title="B1", description="",
                assignee_id="exec-b", created_by="lead-b")
    # Both queued tasks are in different shard files; the board sees 2.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:7801",
    ) as client:
        body = (
            await client.get(
                "/api/system",
                headers={"Authorization": f"Bearer {settings.api_token}"},
            )
        ).json()
    assert body["task_states"]["queued"] == 2
    assert body["queue_depth"] == 2
    by_id = {row["id"]: row for row in body["agents"]}
    assert by_id["exec-a"]["active_tasks"] == 1
    assert by_id["exec-b"]["active_tasks"] == 1


async def test_the_api_reads_and_writes_through_the_router(tmp_path):
    import pytest

    settings = _settings(tmp_path)
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:7801",
        ) as client,
    ):
        created = (
            await client.post(
                "/api/tasks",
                json={"title": "A 的活", "assignee_id": "exec-a",
                      "created_by": "lead-a"},
                headers={**ORIGIN,
                         "Authorization": f"Bearer {settings.api_token}"},
            )
        ).json()
        detail = (
            await client.get(
                f"/api/tasks/{created['id']}",
                headers={"Authorization": f"Bearer {settings.api_token}"},
            )
        ).json()
        assert detail["task"]["title"] == "A 的活"

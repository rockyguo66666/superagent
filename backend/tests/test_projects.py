"""Concrete projects: grouping, status actions, and dynamic executors."""

from __future__ import annotations

import asyncio
import json

import httpx

from app.config import load_settings
from app.main import create_app

ORIGIN = {"Origin": "http://127.0.0.1:7801"}


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    )


def _config(tmp_path, endpoint: str, *, timeout_seconds: int = 30):
    """项目 A with its lead, consultant, verifier, and one executor."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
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
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "boss"
timeout_seconds = {timeout_seconds}
bindable = true
[[agents]]
id = "admin"
name = "项目"
kind = "agent"
protocol = "none"
auth_type = "none"
parent_id = "hermes"
chattable = false
[[agents]]
id = "lead-a"
name = "项目负责人 A"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "admin"
timeout_seconds = {timeout_seconds}
default_agent = "claude"
[[agents]]
id = "lead-b"
name = "项目负责人 B"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "admin"
timeout_seconds = {timeout_seconds}
default_agent = "claude"
[[agents]]
id = "strategy"
name = "战略咨询部"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "hermes"
timeout_seconds = {timeout_seconds}
chattable = false
[[agents]]
id = "consultant-a"
name = "咨询官 · 项目 A"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "strategy"
timeout_seconds = {timeout_seconds}
default_agent = "claude"
dispatchable = false
[[agents]]
id = "qa"
name = "质量保障部"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "hermes"
timeout_seconds = {timeout_seconds}
chattable = false
[[agents]]
id = "verifier-a"
name = "核验员 · 项目 A"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "qa"
timeout_seconds = {timeout_seconds}
default_agent = "claude"
dispatchable = false
[[agents]]
id = "dsh"
name = "DeepSeek Harness"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "lead-a"
timeout_seconds = {timeout_seconds}
position = false
bindable = true
[[agents]]
id = "claude"
name = "Claude Code"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
timeout_seconds = {timeout_seconds}
position = false
bindable = true
[[edges]]
from = "boss"
to = "hermes"
label = "派发"
variant = "solid"
[[edges]]
from = "hermes"
to = "admin"
label = "管理"
variant = "solid"
[[edges]]
from = "admin"
to = "lead-a"
label = "管理"
variant = "solid"
[[edges]]
from = "admin"
to = "lead-b"
label = "管理"
variant = "solid"
[[edges]]
from = "hermes"
to = "strategy"
label = "管理"
variant = "solid"
[[edges]]
from = "hermes"
to = "qa"
label = "管理"
variant = "solid"
[[edges]]
from = "lead-a"
to = "dsh"
label = "派单"
variant = "solid"
""")
    return load_settings(cfg)


def _insert_task(conn, task_id: str, state: str, assignee: str, creator="boss"):
    with conn:
        conn.execute(
            """
            INSERT INTO tasks(id, title, assignee_id, state, context_id,
                              created_at, updated_at, created_by)
            VALUES (?, ?, ?, ?, 'ctx', '2026-12-16T00:00:00Z',
                    '2026-12-16T00:00:00Z', ?)
            """,
            (task_id, f"任务 {task_id}", assignee, state, creator),
        )


async def _wait_turn(client, position_id: str, attempts: int = 200):
    chat = None
    for _ in range(attempts):
        response = await client.get(f"/api/positions/{position_id}")
        assert response.status_code == 200
        chat = response.json()
        if chat["turn"] is None or chat["turn"]["state"] != "working":
            return chat
        await asyncio.sleep(0.05)
    raise AssertionError("position turn did not finish")


async def test_seed_projects_groups_members_by_letter(tmp_path, fake_peer):
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        response = await client.get("/api/projects")
        assert response.status_code == 200
        projects = {row["id"]: row for row in response.json()}
        assert set(projects) == {"project-a", "project-b"}
        project = projects["project-a"]
        assert project["name"] == "项目 A"
        assert project["lead_id"] == "lead-a"
        assert project["status"] == "active"
        # The application pool (dsh, …) hangs under a lead for convenience
        # but is not a project member: only the lead, the letter-matched
        # consultant and verifier, and the lead's own executor agents are.
        assert project["members"] == [
            {"id": "lead-a", "name": "项目负责人 A", "role": "lead",
             "dynamic": False, "agent_id": "claude",
             "agent_name": "Claude Code"},
            {"id": "consultant-a", "name": "咨询官 · 项目 A",
             "role": "consultant", "dynamic": False, "agent_id": "claude",
             "agent_name": "Claude Code"},
            {"id": "verifier-a", "name": "核验员 · 项目 A", "role": "verifier",
             "dynamic": False, "agent_id": "claude",
             "agent_name": "Claude Code"},
        ]
        assert project["executors"] == []
        assert projects["project-b"]["members"] == [
            {
                "id": "lead-b",
                "name": "项目负责人 B",
                "role": "lead",
                "dynamic": False,
                "agent_id": "claude",
                "agent_name": "Claude Code",
            }
        ]


async def test_pause_then_resume_project_syncs_its_tasks(tmp_path, fake_peer):
    app = create_app(_config(tmp_path, fake_peer.url))
    conn = app.state.conn
    _insert_task(conn, "t-queued", "queued", "lead-a")
    _insert_task(conn, "t-input", "input_required", "lead-a")
    _insert_task(conn, "t-done", "completed", "lead-a")
    _insert_task(conn, "t-other", "queued", "lead-b")
    async with _client(app) as client:
        await client.get("/")
        paused = await client.post(
            "/api/projects/project-a/pause", headers=ORIGIN
        )
        assert paused.status_code == 200
        assert paused.json()["status"] == "paused"
        states = {
            row["id"]: row["state"]
            for row in conn.execute("SELECT id, state FROM tasks")
        }
        assert states["t-queued"] == "paused"
        assert states["t-input"] == "paused"
        assert states["t-done"] == "completed"
        assert states["t-other"] == "queued"

        resumed = await client.post(
            "/api/projects/project-a/resume", headers=ORIGIN
        )
        assert resumed.status_code == 200
        assert resumed.json()["status"] == "active"
        states = {
            row["id"]: row["state"]
            for row in conn.execute("SELECT id, state FROM tasks")
        }
        assert states["t-queued"] == "queued"
        assert states["t-input"] == "queued"


async def test_cancel_project_abandons_tasks_and_restart_reopens(
    tmp_path, fake_peer
):
    app = create_app(_config(tmp_path, fake_peer.url))
    conn = app.state.conn
    _insert_task(conn, "t-queued", "queued", "lead-a")
    _insert_task(conn, "t-paused", "paused", "lead-a")
    async with _client(app) as client:
        await client.get("/")
        canceled = await client.post(
            "/api/projects/project-a/cancel", headers=ORIGIN
        )
        assert canceled.status_code == 202
        assert canceled.json()["status"] == "canceled"
        states = {
            row["id"]: row["state"]
            for row in conn.execute("SELECT id, state FROM tasks")
        }
        assert states["t-queued"] == "canceled"
        assert states["t-paused"] == "canceled"

        restarted = await client.post(
            "/api/projects/project-a/restart", headers=ORIGIN
        )
        assert restarted.status_code == 200
        assert restarted.json()["status"] == "active"
        # Restarting reopens the project; abandoned tasks stay canceled.
        states = {
            row["id"]: row["state"]
            for row in conn.execute("SELECT id, state FROM tasks")
        }
        assert states["t-queued"] == "canceled"


async def test_invalid_project_transitions(tmp_path, fake_peer):
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        await client.post("/api/projects/project-a/cancel", headers=ORIGIN)
        paused = await client.post(
            "/api/projects/project-a/pause", headers=ORIGIN
        )
        assert paused.status_code == 409
        assert paused.json()["error"]["code"] == "invalid_state"
        resumed = await client.post(
            "/api/projects/project-a/resume", headers=ORIGIN
        )
        assert resumed.status_code == 409
        restart_when_active = await client.post(
            "/api/projects/project-b/restart", headers=ORIGIN
        )
        assert restart_when_active.status_code == 409
        unknown = await client.post(
            "/api/projects/project-z/pause", headers=ORIGIN
        )
        assert unknown.status_code == 404


async def test_paused_project_holds_its_queued_tasks(tmp_path, fake_peer):
    from app.db import now_iso
    from app.events import EventBus
    from app.tasks import dispatch_once

    app = create_app(_config(tmp_path, fake_peer.url))
    conn = app.state.conn
    _insert_task(conn, "t-held", "queued", "lead-a")
    _insert_task(conn, "t-exec", "queued", "dsh")
    async with _client(app) as client:
        await client.get("/")
        await client.post("/api/projects/project-a/pause", headers=ORIGIN)
    # Both tasks are paused by the action; a fresh queued task must still be
    # skipped while the project stays paused.
    _insert_task(conn, "t-new", "queued", "lead-a")
    dispatched = await dispatch_once(
        conn, app.state.settings, app.state.a2a_client, EventBus()
    )
    assert dispatched is False
    assert conn.execute(
        "SELECT state FROM tasks WHERE id = 't-new'"
    ).fetchone()["state"] == "queued"
    del now_iso


async def test_create_executor_adds_a_chat_position_under_the_lead(
    tmp_path, fake_peer
):
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        created = await client.post(
            "/api/projects/project-a/executors",
            headers=ORIGIN,
            json={"name": "调研执行者", "purpose": "收集资料"},
        )
        assert created.status_code == 201
        executor = created.json()
        assert executor["name"] == "调研执行者"
        assert executor["parent_id"] == "lead-a"
        # The executor runs on the application pool under its lead.
        assert executor["agent_id"] == "dsh"

        project = (
            await client.get("/api/projects")
        ).json()[0]
        assert project["id"] == "project-a"
        # The application pool is not a project member; the executor agent
        # the lead created is.
        assert [row["id"] for row in project["executors"]] == [
            executor["id"],
        ]

        chat = await client.get(f"/api/positions/{executor['id']}")
        assert chat.status_code == 200
        chat_body = chat.json()
        assert chat_body["position"]["name"] == "调研执行者"
        assert chat_body["position"]["parent_id"] == "lead-a"

        org = await client.get("/api/org")
        node_ids = {node["id"] for node in org.json()["nodes"]}
        assert executor["id"] in node_ids

        # An executor is dispatchable, but always through the application
        # pool agent it is bound to, never as its own endpoint.
        assignable = (await client.get("/api/assignable-agents")).json()
        assignable_ids = {row["id"] for row in assignable}
        assert executor["id"] not in assignable_ids
        assert "dsh" in assignable_ids
        created_task = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"title": "调研", "assignee_id": executor["id"]},
        )
        assert created_task.status_code == 201
        assert created_task.json()["assignee_id"] == executor["id"]


async def test_executor_request_from_lead_chat_creates_one(
    tmp_path, fake_peer
):
    fake_peer.reply_text = json.dumps(
        {
            "summary": "已经为你建好执行 Agent。",
            "executor_request": {
                "name": "资料员",
                "purpose": "搜集并整理资料",
            },
        },
        ensure_ascii=False,
    )
    fake_peer.status_text = "已经为你建好执行 Agent。"
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        first = await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "给我派一个资料员"},
        )
        assert first.status_code == 202
        chat = await _wait_turn(client, "lead-a")
        assert chat["turn"]["state"] == "completed"
        # The bubble shows the summary, never the raw marker JSON.
        reply = json.loads(chat["messages"][1]["parts_json"])
        assert reply == [{"text": "已经为你建好执行 Agent。"}]
        # The backend notes what it created in the same conversation.
        assert len(chat["messages"]) == 3
        note = json.loads(chat["messages"][2]["parts_json"])
        assert "资料员" in note[0]["text"]

        projects = (await client.get("/api/projects")).json()
        executors = [
            row for row in projects[0]["executors"] if row["dynamic"]
        ]
        assert [row["name"] for row in executors] == ["资料员"]


async def test_executor_request_from_a_non_lead_is_ignored(
    tmp_path, fake_peer
):
    fake_peer.reply_text = json.dumps(
        {
            "summary": "普通回复。",
            "executor_request": {"name": "不该建的人", "purpose": "越权"},
        },
        ensure_ascii=False,
    )
    fake_peer.status_text = "普通回复。"
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        await client.post(
            "/api/positions/hermes/messages",
            headers=ORIGIN,
            json={"text": "帮我建个执行者"},
        )
        await _wait_turn(client, "hermes")
        projects = (await client.get("/api/projects")).json()
        # No executor agent was created: the pool is not a member either.
        assert all(project["executors"] == [] for project in projects)


async def test_dynamic_executors_and_project_status_survive_reseeding(
    tmp_path, fake_peer
):
    from app.org import seed_org
    from app.positions import seed_positions
    from app.projects import seed_projects

    settings = _config(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        created = (
            await client.post(
                "/api/projects/project-a/executors",
                headers=ORIGIN,
                json={"name": "常驻执行者"},
            )
        ).json()
        await client.post("/api/projects/project-a/pause", headers=ORIGIN)

    conn = app.state.conn
    seed_org(conn, settings)
    seed_positions(conn, settings)
    seed_projects(conn, settings)
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM agents WHERE id = ?", (created["id"],)
    ).fetchone()["n"] == 1
    assert conn.execute(
        "SELECT status FROM projects WHERE id = 'project-a'"
    ).fetchone()["status"] == "paused"


async def test_executor_binding_can_change_and_return_to_its_default(
    tmp_path, fake_peer
):
    """An executor agent's conversation application is configurable.

    It starts on the application pool agent it was created on (its default),
    may be rebound to any bindable application, and returns to that default
    through ``use_default`` — the same contract as a configured position.
    """
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        executor = (
            await client.post(
                "/api/projects/project-a/executors",
                headers=ORIGIN,
                json={"name": "资料员", "purpose": "找资料"},
            )
        ).json()
        position_id = executor["id"]
        current = (
            await client.get(f"/api/positions/{position_id}")
        ).json()["position"]
        assert current["agent_id"] == "dsh"
        assert current["default_agent_id"] == "dsh"
        assert current["use_default"] is True

        rebound = await client.patch(
            f"/api/positions/{position_id}/agent",
            headers=ORIGIN,
            json={"agent_id": "claude"},
        )
        assert rebound.status_code == 200
        assert rebound.json()["agent_id"] == "claude"
        assert rebound.json()["use_default"] is False
        project = (await client.get("/api/projects")).json()[0]
        member = next(
            row for row in project["members"] if row["id"] == position_id
        )
        assert member["agent_name"] == "Claude Code"

        back = await client.patch(
            f"/api/positions/{position_id}/agent",
            headers=ORIGIN,
            json={"use_default": True},
        )
        assert back.status_code == 200
        assert back.json()["agent_id"] == "dsh"
        assert back.json()["use_default"] is True


async def test_executor_task_is_dispatched_through_its_bound_application(
    tmp_path, fake_peer, monkeypatch
):
    """A task assigned to an executor agent runs on its bound application.

    The executor is a position, not an endpoint: the dispatcher takes the
    position's binding and sends the work to that application's own agent,
    while the task keeps the executor as its assignee.  The project is
    mandated first: no work starts before its 立项书 exists."""
    from app import tasks as tasks_module
    from app.projects import set_project_mandate
    from app.tasks import dispatch_once

    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        set_project_mandate(
            app.state.conn, app.state.bus, "project-a",
            {"goal": "调研", "reason": "需要资料", "kpi": "三份",
             "acceptance_criteria": "齐全"},
        )
        executor = (
            await client.post(
                "/api/projects/project-a/executors",
                headers=ORIGIN,
                json={"name": "执行者甲", "purpose": "干活"},
            )
        ).json()
        # The executor's own row is a placeholder endpoint; the binding is
        # what actually receives the task.
        conn = app.state.conn
        seen: list[str] = []

        original = tasks_module._agent_row

        def recording_agent_row(connection, agent_id):
            seen.append(agent_id)
            return original(connection, agent_id)

        monkeypatch.setattr(tasks_module, "_agent_row", recording_agent_row)

        created = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"title": "调研", "assignee_id": executor["id"]},
        )
        assert created.status_code == 201
        dispatched = await dispatch_once(
            conn, app.state.settings, app.state.a2a_client, app.state.bus
        )
        assert dispatched is True
        # The dispatcher resolved the executor's binding to the pool agent.
        assert "dsh" in seen
        task = conn.execute(
            "SELECT state, assignee_id FROM tasks WHERE id = ?",
            (created.json()["id"],),
        ).fetchone()
        assert task["assignee_id"] == executor["id"]
        assert task["state"] in ("completed", "failed", "working")


async def test_plan_subtasks_accept_an_executor_agent_name(
    tmp_path, fake_peer
):
    """A lead plans work by the executor's name, as its prompt tells it to.

    ``assignee_hint`` may name either an agent id or a unique agent name
    (the prompt shows the name), and the resulting task is assigned to the
    executor agent, not the application it runs on.
    """
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        executor = (
            await client.post(
                "/api/projects/project-a/executors",
                headers=ORIGIN,
                json={"name": "资料员", "purpose": "找资料"},
            )
        ).json()
        parent = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={
                "title": "资料整理",
                "assignee_id": "lead-a",
            },
        )
        assert parent.status_code == 201
        task_id = parent.json()["id"]
        directory = app.state.settings.artifacts_dir / task_id
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "plan.json"
        path.write_text(
            json.dumps(
                {
                    "goal": "整理资料",
                    "tasks": [
                        {
                            "title": "找三份资料",
                            "description": "检索并汇总",
                            "assignee_hint": "资料员",
                        },
                        {
                            "title": "重复名字",
                            "description": "用 id 也可以",
                            "assignee_hint": executor["id"],
                        },
                    ],
                    "risks": [],
                    "open_questions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        with app.state.conn:
            app.state.conn.execute(
                """
                INSERT INTO artifacts(
                    id, task_id, name, media_type, path, url, size, created_at
                ) VALUES ('art-plan', ?, 'plan.json', 'application/json',
                          ?, NULL, 0, '2026-12-16T00:00:00Z')
                """,
                (task_id, str(path)),
            )
        response = await client.post(
            f"/api/tasks/{task_id}/plan-subtasks", headers=ORIGIN
        )
        assert response.status_code == 201
        body = response.json()
        assert body["skipped"] == []
        created = body["created"]
        assert [task["assignee_id"] for task in created] == [
            executor["id"],
            executor["id"],
        ]

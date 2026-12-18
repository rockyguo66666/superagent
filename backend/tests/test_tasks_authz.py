"""Organization-edge authorization, subtasks, and plan-driven delegation."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from conftest import settings_with_fake_peer

from app.config import load_settings
from app.db import connect, init_db, now_iso
from app.events import EventBus
from app.main import create_app
from app.org import seed_org
from app.tasks import (
    InvalidAssignee,
    InvalidParent,
    UnauthorizedDispatch,
    create_subtask,
    create_task,
)

ORIGIN = {"Origin": "http://127.0.0.1:7801"}


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    )


def _settings(tmp_path, endpoint, *, include_boss: bool = False):
    """A local org: hermes, reviewer, optional boss human, and edges."""
    boss_agent = (
        """
[[agents]]
id = "boss"
name = "老板"
kind = "human"
protocol = "none"
auth_type = "none"
"""
        if include_boss
        else ""
    )
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
[[agents]]
id = "hermes"
name = "Hermes"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
[[agents]]
id = "reviewer"
name = "Reviewer"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:1"
auth_type = "none"
{boss_agent}[[edges]]
from = "boss"
to = "hermes"
label = "派发"
variant = "solid"
[[edges]]
from = "hermes"
to = "reviewer"
label = "派发"
variant = "solid"
""")
    return load_settings(cfg)


def _setup(tmp_path, endpoint, *, include_boss: bool = False):
    settings = _settings(tmp_path, endpoint, include_boss=include_boss)
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    return settings, conn, EventBus()


async def test_self_dispatch_requires_edge(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    with pytest.raises(UnauthorizedDispatch):
        create_task(
            conn,
            bus,
            title="self",
            description="",
            assignee_id="hermes",
            created_by="hermes",
        )

    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        response = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={
                "title": "self",
                "description": "",
                "assignee_id": "hermes",
                "created_by": "hermes",
            },
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unauthorized_dispatch"


async def test_unknown_creator_is_rejected(tmp_path, fake_peer):
    app = create_app(settings_with_fake_peer(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        response = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={
                "title": "ghost",
                "description": "",
                "assignee_id": "hermes",
                "created_by": "ghost",
            },
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_creator"


async def test_boss_to_hermes_dispatch_is_authorized(tmp_path, fake_peer):
    app = create_app(settings_with_fake_peer(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        response = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"title": "ok", "description": "", "assignee_id": "hermes"},
        )
    assert response.status_code == 201
    assert response.json()["created_by"] == "boss"


async def test_dispatch_field_validation_codes(tmp_path, fake_peer):
    app = create_app(settings_with_fake_peer(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        cases = [
            ({"network": "public"}, "invalid_network"),
            ({"budget_credits": 0}, "invalid_budget"),
            ({"budget_credits": True}, "invalid_budget"),
            ({"verify_command": "   "}, "invalid_verify_command"),
        ]
        for extra, code in cases:
            response = await client.post(
                "/api/tasks",
                headers=ORIGIN,
                json={
                    "title": "bad",
                    "description": "",
                    "assignee_id": "hermes",
                    **extra,
                },
            )
            assert response.status_code == 400, extra
            assert response.json()["error"]["code"] == code, extra


async def test_unknown_parent_is_rejected(tmp_path, fake_peer):
    app = create_app(settings_with_fake_peer(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        response = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={
                "title": "orphan",
                "description": "",
                "assignee_id": "hermes",
                "parent_task_id": "does-not-exist",
            },
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_parent"


def test_unknown_parent_raises_invalid_parent(tmp_path, fake_peer):
    _settings_obj, conn, bus = _setup(tmp_path, fake_peer.url)
    with pytest.raises(InvalidParent):
        create_task(
            conn,
            bus,
            title="orphan",
            description="",
            assignee_id="hermes",
            parent_task_id="does-not-exist",
        )


def test_create_subtask_uses_parent_assignee_and_inherits(
    tmp_path, fake_peer
):
    _settings_obj, conn, bus = _setup(tmp_path, fake_peer.url)
    parent = create_task(
        conn,
        bus,
        title="parent",
        description="",
        assignee_id="hermes",
        network="open",
        budget_credits=5.5,
        verify_command="pytest -q",
    )
    child = create_subtask(
        conn,
        bus,
        parent["id"],
        title="child",
        description="delegated",
        assignee_id="reviewer",
    )
    assert child["created_by"] == "hermes"
    assert child["parent_task_id"] == parent["id"]
    assert child["network"] == "open"
    assert child["budget_credits"] == 5.5
    assert child["verify_command"] == "pytest -q"

    with pytest.raises(UnauthorizedDispatch):
        create_subtask(
            conn,
            bus,
            parent["id"],
            title="self",
            assignee_id="hermes",
        )


async def test_subtask_api_and_task_detail_children(tmp_path, fake_peer):
    app = create_app(_settings(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        parent_response = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={
                "title": "parent",
                "description": "",
                "assignee_id": "hermes",
                "network": "open",
                "budget_credits": 2.0,
                "verify_command": "make check",
            },
        )
        assert parent_response.status_code == 201
        parent = parent_response.json()

        child_response = await client.post(
            f"/api/tasks/{parent['id']}/subtasks",
            headers=ORIGIN,
            json={
                "title": "child",
                "description": "from hermes",
                "assignee_id": "reviewer",
            },
        )
        assert child_response.status_code == 201
        child = child_response.json()
        assert child["created_by"] == "hermes"
        assert child["parent_task_id"] == parent["id"]
        assert child["network"] == "open"
        assert child["budget_credits"] == 2.0
        assert child["verify_command"] == "make check"

        rejected = await client.post(
            f"/api/tasks/{parent['id']}/subtasks",
            headers=ORIGIN,
            json={"title": "self", "assignee_id": "hermes"},
        )
        assert rejected.status_code == 400
        assert rejected.json()["error"]["code"] == "unauthorized_dispatch"

        detail_response = await client.get(f"/api/tasks/{parent['id']}")
        assert detail_response.status_code == 200
        detail = detail_response.json()
        assert [item["id"] for item in detail["children"]] == [child["id"]]
        assert detail["children"][0]["parent_task_id"] == parent["id"]


def _store_plan(conn, settings, task_id: str, plan) -> None:
    directory = settings.artifacts_dir / task_id
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{uuid.uuid4()}-plan.json"
    data = json.dumps(plan).encode("utf-8")
    path.write_bytes(data)
    with conn:
        conn.execute(
            """
            INSERT INTO artifacts(
                id, task_id, name, media_type, path, url, size, created_at
            ) VALUES (?, ?, 'plan.json', 'application/json', ?, NULL, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                task_id,
                str(path),
                len(data),
                now_iso(),
            ),
        )


async def test_plan_subtasks_creates_and_skips_entries(tmp_path, fake_peer):
    settings = _settings(tmp_path, fake_peer.url, include_boss=True)
    app = create_app(settings)
    plan = {
        "goal": "ship",
        "tasks": [
            {
                "title": "valid",
                "description": "delegated",
                "assignee_hint": "reviewer",
            },
            {"title": "unknown", "assignee_hint": "ghost"},
            {"title": "empty", "assignee_hint": "   "},
            {"title": "human", "assignee_hint": "boss"},
            {"title": "no edge", "assignee_hint": "hermes"},
            "not a dict",
        ],
        "risks": [],
        "open_questions": [],
    }
    async with _client(app) as client:
        await client.get("/")
        parent_response = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={
                "title": "parent",
                "description": "",
                "assignee_id": "hermes",
                "network": "open",
                "budget_credits": 3.0,
                "verify_command": "make test",
            },
        )
        assert parent_response.status_code == 201
        parent = parent_response.json()
        _store_plan(app.state.conn, settings, parent["id"], plan)

        response = await client.post(
            f"/api/tasks/{parent['id']}/plan-subtasks", headers=ORIGIN
        )
        assert response.status_code == 201
        body = response.json()
        assert body["parent_task_id"] == parent["id"]
        assert [task["assignee_id"] for task in body["created"]] == [
            "reviewer"
        ]
        created = body["created"][0]
        assert created["created_by"] == "hermes"
        assert created["parent_task_id"] == parent["id"]
        assert created["network"] == "open"
        assert created["budget_credits"] == 3.0
        assert created["verify_command"] == "make test"

        assert [
            (item["index"], item["reason"]) for item in body["skipped"]
        ] == [
            (1, "unknown_assignee"),
            (2, "unassigned"),
            (3, "not_assignable"),
            (4, "unauthorized_edge"),
            (5, "invalid_entry"),
        ]

        detail = (await client.get(f"/api/tasks/{parent['id']}")).json()
        assert [item["id"] for item in detail["children"]] == [created["id"]]
        event = next(
            item
            for item in detail["events"]
            if item["type"] == "plan_subtasks"
        )
        payload = json.loads(event["payload_json"])
        assert payload["created"] == [created["id"]]
        assert [item["reason"] for item in payload["skipped"]] == [
            "unknown_assignee",
            "unassigned",
            "not_assignable",
            "unauthorized_edge",
            "invalid_entry",
        ]


async def test_plan_subtasks_accepts_bare_list(tmp_path, fake_peer):
    settings = _settings(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        parent = (
            await client.post(
                "/api/tasks",
                headers=ORIGIN,
                json={
                    "title": "parent",
                    "description": "",
                    "assignee_id": "hermes",
                },
            )
        ).json()
        _store_plan(
            app.state.conn,
            settings,
            parent["id"],
            [{"title": "bare", "assignee_hint": "reviewer"}],
        )
        response = await client.post(
            f"/api/tasks/{parent['id']}/plan-subtasks", headers=ORIGIN
        )
    assert response.status_code == 201
    assert [task["assignee_id"] for task in response.json()["created"]] == [
        "reviewer"
    ]


async def test_plan_subtasks_without_plan_returns_404(tmp_path, fake_peer):
    app = create_app(_settings(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        parent = (
            await client.post(
                "/api/tasks",
                headers=ORIGIN,
                json={
                    "title": "parent",
                    "description": "",
                    "assignee_id": "hermes",
                },
            )
        ).json()
        response = await client.post(
            f"/api/tasks/{parent['id']}/plan-subtasks", headers=ORIGIN
        )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "plan_not_found"


def _graph_settings(tmp_path, endpoint):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
[[agents]]
id = "ceo"
name = "CEO"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
[[agents]]
id = "leads"
name = "项目负责人 ×N"
kind = "group"
protocol = "none"
parent_id = "ceo"
auth_type = "none"
[[agents]]
id = "lead-a"
name = "项目负责人 A"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
parent_id = "leads"
auth_type = "none"
[[agents]]
id = "exec"
name = "执行 Agent ×N"
kind = "group"
protocol = "none"
parent_id = "leads"
auth_type = "none"
[[agents]]
id = "dsh"
name = "DSH"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
parent_id = "exec"
auth_type = "none"
[[edges]]
from = "boss"
to = "ceo"
label = "派发"
variant = "solid"
[[edges]]
from = "ceo"
to = "leads"
label = "下发"
variant = "solid"
[[edges]]
from = "leads"
to = "exec"
label = "派子任务"
variant = "solid"
""")
    settings = load_settings(cfg)
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    return settings, conn, EventBus()


def test_transitive_dispatch_reaches_downstream(tmp_path, fake_peer):
    _settings_obj, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn,
        bus,
        title="downstream",
        description="",
        assignee_id="reviewer",
        created_by="boss",
    )
    assert task["assignee_id"] == "reviewer"
    assert task["created_by"] == "boss"


def test_reverse_direction_is_not_reachable(tmp_path, fake_peer):
    _settings_obj, conn, bus = _setup(tmp_path, fake_peer.url)
    with pytest.raises(UnauthorizedDispatch):
        create_task(
            conn,
            bus,
            title="reverse",
            description="",
            assignee_id="hermes",
            created_by="reviewer",
        )


def test_group_membership_is_traversable(tmp_path, fake_peer):
    _settings_obj, conn, bus = _graph_settings(tmp_path, fake_peer.url)
    lead_task = create_task(
        conn,
        bus,
        title="lead",
        description="",
        assignee_id="lead-a",
        created_by="boss",
    )
    assert lead_task["assignee_id"] == "lead-a"

    exec_task = create_task(
        conn,
        bus,
        title="exec",
        description="",
        assignee_id="dsh",
        created_by="boss",
    )
    assert exec_task["assignee_id"] == "dsh"

    # A member can move up to its container and back down to a sibling.
    sibling = create_task(
        conn,
        bus,
        title="sibling",
        description="",
        assignee_id="dsh",
        created_by="lead-a",
    )
    assert sibling["assignee_id"] == "dsh"


async def test_chat_only_position_cannot_be_an_assignee(tmp_path, fake_peer):
    settings = _settings(tmp_path, fake_peer.url, include_boss=True)
    app = create_app(settings)
    conn = app.state.conn
    with conn:
        conn.execute(
            "UPDATE agents SET dispatchable = 0 WHERE id = 'hermes'"
        )
    with pytest.raises(InvalidAssignee, match="只用于对话"):
        create_task(
            conn,
            app.state.bus,
            title="t",
            description="",
            assignee_id="hermes",
            created_by="boss",
        )

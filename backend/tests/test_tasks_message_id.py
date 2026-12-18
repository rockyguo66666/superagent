"""Per-turn A2A message ids and dispatch metadata."""

from __future__ import annotations

import json
import uuid

import pytest

from app.a2a_client import A2AClient
from app.config import load_settings
from app.db import connect, init_db, now_iso
from app.events import EventBus
from app.org import seed_org
from app.tasks import (
    TaskValidationError,
    create_plan_subtasks,
    create_subtask,
    create_task,
    dispatch_once,
    get_task_detail,
)


def _setup(tmp_path, endpoint):
    """Config with hermes plus the non-boss creators used by these tests."""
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
models = ["workbuddy/minimax-m4", "workbuddy/deepseek-v4.1-flash"]
[[agents]]
id = "demo"
name = "演示智能体"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:1"
auth_type = "none"
[[agents]]
id = "codex"
name = "Codex"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:1"
auth_type = "none"
models = ["workbuddy/minimax-m4", "workbuddy/deepseek-v4.1-flash"]
[[agents]]
id = "edge"
name = "Edge"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:1"
auth_type = "none"
[[agents]]
id = "fixed"
name = "Fixed"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:1"
auth_type = "none"
[[agents]]
id = "other"
name = "Other"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:1"
auth_type = "none"
models = ["other/model-x"]
[[edges]]
from = "boss"
to = "hermes"
label = "派发"
variant = "solid"
[[edges]]
from = "demo"
to = "hermes"
label = "派发"
variant = "solid"
[[edges]]
from = "hermes"
to = "codex"
label = "派发"
variant = "solid"
[[edges]]
from = "edge"
to = "hermes"
label = "派发"
variant = "solid"
[[edges]]
from = "hermes"
to = "fixed"
label = "派发"
variant = "solid"
[[edges]]
from = "hermes"
to = "other"
label = "派发"
variant = "solid"
""")
    settings = load_settings(cfg)
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    return settings, conn, EventBus()


async def test_dispatch_persists_and_sends_message_id_and_metadata(
    tmp_path, fake_peer
):
    fake_peer.mode = "completed"
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn,
        bus,
        title="meta",
        description="",
        assignee_id="hermes",
        created_by="demo",
        network="open",
        budget_credits=12.5,
        verify_command="make test",
    )
    assert task["created_by"] == "demo"
    assert task["network"] == "open"
    assert task["budget_credits"] == 12.5
    assert task["verify_command"] == "make test"

    assert await dispatch_once(conn, settings, A2AClient(), bus) is True

    detail = get_task_detail(conn, task["id"])
    turn = detail["turns"][0]
    assert turn["message_id"]
    sent = fake_peer.requests[0]["params"]["message"]
    assert sent["messageId"] == turn["message_id"]
    assert sent["metadata"] == {
        "network": "open",
        "budgetCredits": 12.5,
        "verifyCommand": "make test",
    }


async def test_default_metadata_omits_null_options(tmp_path, fake_peer):
    fake_peer.mode = "completed"
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="plain", description="", assignee_id="hermes"
    )
    assert task["created_by"] == "boss"
    assert task["network"] == "loopback"
    assert task["budget_credits"] is None
    assert task["verify_command"] is None

    assert await dispatch_once(conn, settings, A2AClient(), bus) is True

    sent = fake_peer.requests[0]["params"]["message"]
    assert sent["metadata"] == {"network": "loopback"}
    assert sent["messageId"] == get_task_detail(conn, task["id"])["turns"][0][
        "message_id"
    ]


async def test_retried_turn_reuses_persisted_message_id(tmp_path, fake_peer):
    """A queued task whose latest turn is unfinished retries the same id."""
    fake_peer.mode = "completed"
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="retry", description="", assignee_id="hermes"
    )
    message_id = str(uuid.uuid4())
    now = now_iso()
    with conn:
        conn.execute(
            """
            INSERT INTO task_turns(
                id, task_id, turn_no, context_id, a2a_task_id, message_id,
                input_text, state, created_at, updated_at
            ) VALUES (?, ?, 1, ?, NULL, ?, ?, 'working', ?, ?)
            """,
            (
                str(uuid.uuid4()),
                task["id"],
                task["context_id"],
                message_id,
                "original input",
                now,
                now,
            ),
        )

    assert await dispatch_once(conn, settings, A2AClient(), bus) is True

    sent = fake_peer.requests[0]["params"]["message"]
    assert sent["messageId"] == message_id
    assert sent["parts"][0]["text"] == "original input"
    detail = get_task_detail(conn, task["id"])
    assert len(detail["turns"]) == 1
    assert detail["turns"][0]["message_id"] == message_id


async def test_api_accepts_task_creation_fields(tmp_path, fake_peer):
    import httpx

    from app.main import create_app

    settings, _conn, _bus = _setup(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:7801",
    ) as client:
        await client.get("/")
        response = await client.post(
            "/api/tasks",
            headers={"Origin": "http://127.0.0.1:7801"},
            json={
                "title": "edge",
                "description": "",
                "assignee_id": "hermes",
                "created_by": "edge",
                "network": "open",
                "budget_credits": 3,
                "verify_command": "pytest",
            },
        )
    assert response.status_code == 201
    body = response.json()
    assert body["created_by"] == "edge"
    assert body["network"] == "open"
    assert body["budget_credits"] == 3
    assert body["verify_command"] == "pytest"


async def test_chosen_model_is_stored_and_sent(tmp_path, fake_peer):
    fake_peer.mode = "completed"
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn,
        bus,
        title="model",
        description="",
        assignee_id="hermes",
        model="workbuddy/deepseek-v4.1-flash",
    )
    assert task["model"] == "workbuddy/deepseek-v4.1-flash"

    assert await dispatch_once(conn, settings, A2AClient(), bus) is True

    sent = fake_peer.requests[0]["params"]["message"]
    assert sent["metadata"] == {
        "network": "loopback",
        "model": "workbuddy/deepseek-v4.1-flash",
    }
    assert get_task_detail(conn, task["id"])["task"]["model"] == (
        "workbuddy/deepseek-v4.1-flash"
    )


async def test_unset_model_is_not_sent(tmp_path, fake_peer):
    fake_peer.mode = "completed"
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="plain", description="", assignee_id="hermes"
    )
    assert task["model"] is None

    assert await dispatch_once(conn, settings, A2AClient(), bus) is True

    sent = fake_peer.requests[0]["params"]["message"]
    assert "model" not in sent["metadata"]


async def test_model_outside_the_whitelist_is_rejected(tmp_path, fake_peer):
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    with pytest.raises(TaskValidationError) as excinfo:
        create_task(
            conn,
            bus,
            title="bad",
            description="",
            assignee_id="hermes",
            model="workbuddy/glm-5.3-flash",
        )
    assert excinfo.value.code == "invalid_model"
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


async def test_model_for_an_agent_without_a_whitelist_is_rejected(
    tmp_path, fake_peer
):
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    with pytest.raises(TaskValidationError) as excinfo:
        create_task(
            conn,
            bus,
            title="bad",
            description="",
            assignee_id="demo",
            created_by="boss",
            model="workbuddy/minimax-m4",
        )
    assert excinfo.value.code == "invalid_model"


async def test_blank_model_is_rejected(tmp_path, fake_peer):
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    with pytest.raises(TaskValidationError) as excinfo:
        create_task(
            conn,
            bus,
            title="bad",
            description="",
            assignee_id="hermes",
            model="   ",
        )
    assert excinfo.value.code == "invalid_model"


async def test_model_rejection_messages_are_in_chinese(tmp_path, fake_peer):
    """These messages are shown to the user in the task forms."""
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    cases = [
        (
            {"assignee_id": "hermes", "model": "   "},
            "model 必须是非空字符串。",
        ),
        (
            {
                "assignee_id": "demo",
                "created_by": "boss",
                "model": "workbuddy/minimax-m4",
            },
            "执行 Agent 'demo' 的模型固定，不能指定模型。",
        ),
        (
            {
                "assignee_id": "hermes",
                "model": "workbuddy/glm-5.3-flash",
            },
            (
                "模型 workbuddy/glm-5.3-flash 不在执行 Agent 'hermes' 的可选范围内，"
                "可选：['workbuddy/minimax-m4', 'workbuddy/deepseek-v4.1-flash']。"
            ),
        ),
    ]
    for kwargs, expected in cases:
        with pytest.raises(TaskValidationError) as excinfo:
            create_task(conn, bus, title="bad", description="", **kwargs)
        assert excinfo.value.code == "invalid_model"
        assert str(excinfo.value) == expected
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


async def test_subtask_inherits_the_parent_model(tmp_path, fake_peer):
    fake_peer.mode = "completed"
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    parent = create_task(
        conn,
        bus,
        title="parent",
        description="",
        assignee_id="hermes",
        created_by="demo",
        model="workbuddy/minimax-m4",
    )
    child = create_subtask(
        conn,
        bus,
        parent["id"],
        title="child",
        description="",
        assignee_id="codex",
    )
    assert child["model"] == "workbuddy/minimax-m4"


async def test_subtask_model_can_be_overridden(tmp_path, fake_peer):
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    parent = create_task(
        conn,
        bus,
        title="parent",
        description="",
        assignee_id="hermes",
        created_by="demo",
        model="workbuddy/minimax-m4",
    )
    child = create_subtask(
        conn,
        bus,
        parent["id"],
        title="child",
        description="",
        assignee_id="codex",
        model="workbuddy/deepseek-v4.1-flash",
    )
    assert child["model"] == "workbuddy/deepseek-v4.1-flash"


async def test_plan_subtasks_inherit_the_parent_model(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    parent = create_task(
        conn,
        bus,
        title="parent",
        description="",
        assignee_id="hermes",
        created_by="demo",
        model="workbuddy/minimax-m4",
    )
    artifact_dir = settings.artifacts_dir / parent["id"]
    artifact_dir.mkdir(parents=True, exist_ok=True)
    (artifact_dir / "plan.json").write_text(
        json.dumps(
            {"tasks": [{"title": "子任务", "assignee_hint": "codex"}]}
        ),
        encoding="utf-8",
    )
    with conn:
        conn.execute(
            """
            INSERT INTO artifacts(id, task_id, name, path, size, created_at)
            VALUES ('a1', ?, 'plan.json', ?, 1, 'now')
            """,
            (parent["id"], str(artifact_dir / "plan.json")),
        )

    result = create_plan_subtasks(conn, bus, parent["id"])

    assert result["skipped"] == []
    assert [task["model"] for task in result["created"]] == [
        "workbuddy/minimax-m4"
    ]


async def test_subtask_drops_the_parent_model_the_assignee_lacks(
    tmp_path, fake_peer
):
    """Inheritance is a default, never a reason to refuse the subtask."""
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    parent = create_task(
        conn,
        bus,
        title="parent",
        description="",
        assignee_id="hermes",
        created_by="demo",
        model="workbuddy/minimax-m4",
    )
    child = create_subtask(
        conn,
        bus,
        parent["id"],
        title="child",
        description="",
        assignee_id="other",
    )
    assert child["model"] is None


async def test_subtask_drops_the_parent_model_for_a_fixed_assignee(
    tmp_path, fake_peer
):
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    parent = create_task(
        conn,
        bus,
        title="parent",
        description="",
        assignee_id="hermes",
        created_by="demo",
        model="workbuddy/minimax-m4",
    )
    child = create_subtask(
        conn,
        bus,
        parent["id"],
        title="child",
        description="",
        assignee_id="fixed",
    )
    assert child["model"] is None


async def test_subtask_explicit_model_the_assignee_lacks_is_still_rejected(
    tmp_path, fake_peer
):
    """Only inheritance falls back; a model the caller named is an error."""
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    parent = create_task(
        conn,
        bus,
        title="parent",
        description="",
        assignee_id="hermes",
        created_by="demo",
        model="workbuddy/minimax-m4",
    )
    with pytest.raises(TaskValidationError) as excinfo:
        create_subtask(
            conn,
            bus,
            parent["id"],
            title="child",
            description="",
            assignee_id="other",
            model="workbuddy/minimax-m4",
        )
    assert excinfo.value.code == "invalid_model"

    with pytest.raises(TaskValidationError) as excinfo:
        create_subtask(
            conn,
            bus,
            parent["id"],
            title="child",
            description="",
            assignee_id="fixed",
            model="workbuddy/minimax-m4",
        )
    assert excinfo.value.code == "invalid_model"


async def test_subtask_blank_model_is_still_rejected(tmp_path, fake_peer):
    """A blank model is a caller's mistake, not something to fall back from."""
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    parent = create_task(
        conn,
        bus,
        title="parent",
        description="",
        assignee_id="hermes",
        created_by="demo",
    )
    with pytest.raises(TaskValidationError) as excinfo:
        create_subtask(
            conn,
            bus,
            parent["id"],
            title="child",
            description="",
            assignee_id="codex",
            model="   ",
        )
    assert excinfo.value.code == "invalid_model"


def _write_plan(settings, conn, parent_id, hints):
    """Store a plan.json artifact whose entries carry the given hints."""
    artifact_dir = settings.artifacts_dir / parent_id
    artifact_dir.mkdir(parents=True, exist_ok=True)
    plan = artifact_dir / "plan.json"
    plan.write_text(
        json.dumps(
            {"tasks": [{"title": hint, "assignee_hint": hint} for hint in hints]}
        ),
        encoding="utf-8",
    )
    with conn:
        conn.execute(
            """
            INSERT INTO artifacts(id, task_id, name, path, size, created_at)
            VALUES ('a1', ?, 'plan.json', ?, 1, 'now')
            """,
            (parent_id, str(plan)),
        )


async def test_plan_subtasks_drop_the_parent_model_assignees_lack(
    tmp_path, fake_peer
):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    parent = create_task(
        conn,
        bus,
        title="parent",
        description="",
        assignee_id="hermes",
        created_by="demo",
        model="workbuddy/minimax-m4",
    )
    _write_plan(settings, conn, parent["id"], ["codex", "other", "fixed"])

    result = create_plan_subtasks(conn, bus, parent["id"])

    assert result["skipped"] == []
    assert [task["assignee_id"] for task in result["created"]] == [
        "codex",
        "other",
        "fixed",
    ]
    assert [task["model"] for task in result["created"]] == [
        "workbuddy/minimax-m4",
        None,
        None,
    ]


async def test_api_accepts_and_validates_the_model(tmp_path, fake_peer):
    import httpx

    from app.main import create_app

    settings, _conn, _bus = _setup(tmp_path, fake_peer.url)
    app = create_app(settings)
    headers = {"Origin": "http://127.0.0.1:7801"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:7801",
    ) as client:
        await client.get("/")
        created = await client.post(
            "/api/tasks",
            headers=headers,
            json={
                "title": "with model",
                "description": "",
                "assignee_id": "hermes",
                "model": "workbuddy/minimax-m4",
            },
        )
        rejected = await client.post(
            "/api/tasks",
            headers=headers,
            json={
                "title": "bad model",
                "description": "",
                "assignee_id": "hermes",
                "model": "nope/nope",
            },
        )
        parent = await client.post(
            "/api/tasks",
            headers=headers,
            json={
                "title": "parent",
                "description": "",
                "assignee_id": "hermes",
                "created_by": "demo",
                "model": "workbuddy/minimax-m4",
            },
        )
        child = await client.post(
            f"/api/tasks/{parent.json()['id']}/subtasks",
            headers=headers,
            json={
                "title": "child",
                "description": "",
                "assignee_id": "codex",
                "model": "workbuddy/deepseek-v4.1-flash",
            },
        )
    assert created.status_code == 201
    assert created.json()["model"] == "workbuddy/minimax-m4"
    assert rejected.status_code == 400
    assert rejected.json()["error"]["code"] == "invalid_model"
    assert child.status_code == 201
    assert child.json()["model"] == "workbuddy/deepseek-v4.1-flash"

"""Follow-up turns: ``input_required`` → user message → queued → completed."""

from __future__ import annotations

import httpx
from conftest import settings_with_fake_peer

from app.a2a_client import A2AClient
from app.db import connect, init_db, now_iso
from app.events import EventBus
from app.main import create_app
from app.org import seed_org
from app.tasks import add_followup, create_task, dispatch_once, get_task_detail

ORIGIN = {"Origin": "http://127.0.0.1:7801"}


async def test_input_required_then_followup_completes(tmp_path, fake_peer):
    fake_peer.queue = ["input_required", "completed"]
    settings = settings_with_fake_peer(tmp_path, fake_peer.url)
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    bus = EventBus()
    task_id = create_task(
        conn,
        bus,
        title="翻译",
        description="把这段话翻译成英文",
        assignee_id="hermes",
    )["id"]

    # First dispatch asks for input.
    assert await dispatch_once(conn, settings, A2AClient(), bus) is True
    task = get_task_detail(conn, task_id)
    assert task["task"]["state"] == "input_required"

    add_followup(conn, bus, task_id, "补充：用中文")
    assert get_task_detail(conn, task_id)["task"]["state"] == "queued"

    # Second dispatch sends the follow-up text on the same context.
    assert await dispatch_once(conn, settings, A2AClient(), bus) is True
    detail = get_task_detail(conn, task_id)
    assert detail["task"]["state"] == "completed"
    assert len(detail["turns"]) == 2
    assert detail["turns"][0]["context_id"] == detail["turns"][1]["context_id"]
    assert detail["turns"][1]["input_text"] == "补充：用中文"
    assert fake_peer.requests[-1]["contextId"] == fake_peer.requests[0]["contextId"]
    second_message = fake_peer.requests[-1]["params"]["message"]
    assert second_message["parts"][0]["text"] == "补充：用中文"
    # The follow-up must continue the same peer task, not start a new one.
    assert second_message["taskId"] == detail["turns"][0]["a2a_task_id"]


async def test_followup_route_202_409_404(tmp_path, fake_peer):
    fake_peer.queue = ["input_required"]
    settings = settings_with_fake_peer(tmp_path, fake_peer.url)
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1:7801"
    ) as client:
        await client.get("/")
        created = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"title": "ping", "description": "pong", "assignee_id": "hermes"},
        )
        assert created.status_code == 201
        task_id = created.json()["id"]

        early = await client.post(
            f"/api/tasks/{task_id}/messages",
            headers=ORIGIN,
            json={"text": "too soon"},
        )
        assert early.status_code == 409
        assert early.json()["error"]["code"] == "invalid_state"

        missing = await client.post(
            "/api/tasks/nope/messages",
            headers=ORIGIN,
            json={"text": "hello"},
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "not_found"

        assert (
            await dispatch_once(
                app.state.conn,
                settings,
                app.state.a2a_client,
                app.state.bus,
            )
            is True
        )
        accepted = await client.post(
            f"/api/tasks/{task_id}/messages",
            headers=ORIGIN,
            json={"text": "补充：用中文"},
        )
        assert accepted.status_code == 202
        assert accepted.json() == {"ok": True}


async def test_followup_clears_stale_cancel_request(tmp_path, fake_peer):
    fake_peer.queue = ["input_required", "completed"]
    settings = settings_with_fake_peer(tmp_path, fake_peer.url)
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    bus = EventBus()
    task_id = create_task(
        conn,
        bus,
        title="翻译",
        description="把这段话翻译成英文",
        assignee_id="hermes",
    )["id"]

    assert await dispatch_once(conn, settings, A2AClient(), bus) is True
    assert get_task_detail(conn, task_id)["task"]["state"] == "input_required"

    # Simulate a flag left behind by a settle that predates the fix.
    with conn:
        conn.execute(
            "UPDATE tasks SET cancel_requested_at = ? WHERE id = ?",
            (now_iso(), task_id),
        )

    add_followup(conn, bus, task_id, "继续")

    row = conn.execute(
        "SELECT state, cancel_requested_at FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    assert row["state"] == "queued"
    assert row["cancel_requested_at"] is None

    assert await dispatch_once(conn, settings, A2AClient(), bus) is True

    detail = get_task_detail(conn, task_id)
    assert detail["task"]["state"] == "completed"
    # The stale flag must not make the new turn cancel itself.
    assert not any(
        request["method"] == "CancelTask"
        for request in fake_peer.requests
    )

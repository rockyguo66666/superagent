"""Cancellation, cancel/completion races, and restart recovery."""

from __future__ import annotations

import asyncio
import json
import uuid

import httpx
import pytest
from conftest import settings_with_fake_peer

from app.a2a_client import A2AClient
from app.db import connect, init_db, now_iso
from app.events import EventBus
from app.main import create_app
from app.org import seed_org
from app.tasks import (
    InvalidTransition,
    TaskNotFound,
    _fail_task,
    cancel_remote,
    create_task,
    dispatch_once,
    get_task_detail,
    recover_on_startup,
    request_cancel,
)

ORIGIN = {"Origin": "http://127.0.0.1:7801"}


def _setup(tmp_path, endpoint, timeout_seconds: int = 300):
    settings = settings_with_fake_peer(tmp_path, endpoint, timeout_seconds)
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    return settings, conn, EventBus()


def _insert_turn(
    conn,
    task,
    *,
    turn_no: int = 1,
    state: str = "working",
    a2a_task_id: str | None = None,
) -> None:
    now = now_iso()
    with conn:
        conn.execute(
            """
            INSERT INTO task_turns(
                id, task_id, turn_no, context_id, a2a_task_id,
                input_text, state, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                task["id"],
                turn_no,
                task["context_id"],
                a2a_task_id,
                "input text",
                state,
                now,
                now,
            ),
        )


def _store_peer_card(conn, endpoint: str) -> None:
    """Persist an agent card so dispatch does not need to discover."""
    card = {
        "supportedInterfaces": [
            {
                "url": f"{endpoint}/rpc",
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ]
    }
    with conn:
        conn.execute(
            "UPDATE agents SET card_json = ? WHERE id = 'hermes'",
            (json.dumps(card),),
        )


async def test_cancel_queued_appends_events_without_peer_call(
    tmp_path, fake_peer
):
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="queued", description="", assignee_id="hermes"
    )

    result = request_cancel(conn, bus, task["id"])

    assert result["state"] == "canceled"
    assert result["completed_at"] is not None
    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "canceled"
    types = [event["type"] for event in detail["events"]]
    assert types.index("cancel_requested") < types.index("canceled")
    assert fake_peer.requests == []


async def test_cancel_terminal_and_missing(tmp_path, fake_peer):
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="done", description="", assignee_id="hermes"
    )
    request_cancel(conn, bus, task["id"])

    with pytest.raises(InvalidTransition):
        request_cancel(conn, bus, task["id"])

    detail = get_task_detail(conn, task["id"])
    invalid = [
        event
        for event in detail["events"]
        if event["type"] == "invalid_transition"
    ]
    assert len(invalid) == 1
    assert json.loads(invalid[0]["payload_json"]) == {
        "from": "canceled",
        "action": "cancel",
    }

    with pytest.raises(TaskNotFound):
        request_cancel(conn, bus, str(uuid.uuid4()))


async def test_cancel_working_reaches_peer_and_finishes_canceled(
    tmp_path, fake_peer
):
    fake_peer.mode = "slow"
    fake_peer.delay = 2
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="slow", description="", assignee_id="hermes"
    )

    dispatch = asyncio.create_task(
        dispatch_once(
            conn, settings, A2AClient(), bus, poll_interval=0.01
        )
    )
    assert await asyncio.to_thread(fake_peer.wait_until_requested)

    request_cancel(conn, bus, task["id"])
    assert get_task_detail(conn, task["id"])["task"]["state"] == "canceling"

    await cancel_remote(conn, settings, A2AClient(), bus, task["id"])
    await dispatch

    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "canceled"
    assert detail["task"]["completed_at"] is not None
    assert detail["turns"][-1]["state"] == "canceled"
    assert any(
        request["method"] == "CancelTask"
        for request in fake_peer.requests
    )


async def test_cancel_raced_by_completion(tmp_path, fake_peer):
    fake_peer.mode = "slow_completed"
    fake_peer.delay = 0.5
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="race", description="", assignee_id="hermes"
    )

    dispatch = asyncio.create_task(
        dispatch_once(
            conn, settings, A2AClient(), bus, poll_interval=0.01
        )
    )
    assert await asyncio.to_thread(fake_peer.wait_until_requested)

    request_cancel(conn, bus, task["id"])
    await dispatch

    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "completed"
    assert detail["task"]["error"] is None
    assert any(
        event["type"] == "cancel_raced_completion"
        for event in detail["events"]
    )
    assert not any(
        request["method"] == "CancelTask"
        for request in fake_peer.requests
    )


async def test_task_not_cancelable_falls_back_to_get_task(
    tmp_path, fake_peer
):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="stubborn", description="", assignee_id="hermes"
    )
    peer_task_id = str(uuid.uuid4())
    now = now_iso()
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET state = 'canceling', cancel_requested_at = ?,
                a2a_task_id = ?
            WHERE id = ?
            """,
            (now, peer_task_id, task["id"]),
        )
    _insert_turn(
        conn, task, state="canceling", a2a_task_id=peer_task_id
    )

    fake_peer.cancel_response = {
        "error": {"code": -32002, "message": "TaskNotCancelable"}
    }
    fake_peer.get_response = {
        "task": {
            "id": peer_task_id,
            "contextId": task["context_id"],
            "status": {"state": "TASK_STATE_COMPLETED"},
            "artifacts": [
                {"artifactId": str(uuid.uuid4()), "parts": [{"text": "done"}]}
            ],
        }
    }

    await cancel_remote(conn, settings, A2AClient(), bus, task["id"])

    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "completed"
    assert detail["turns"][-1]["state"] == "completed"
    types = [event["type"] for event in detail["events"]]
    assert "completed" in types
    assert "cancel_raced_completion" in types
    assert [request["method"] for request in fake_peer.requests] == [
        "CancelTask",
        "GetTask",
    ]


async def test_cancel_success_not_overwritten_by_dispatch_failure(
    tmp_path, fake_peer
):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="canceled", description="", assignee_id="hermes"
    )
    peer_task_id = str(uuid.uuid4())
    now = now_iso()
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET state = 'canceling', cancel_requested_at = ?,
                a2a_task_id = ?
            WHERE id = ?
            """,
            (now, peer_task_id, task["id"]),
        )
    _insert_turn(conn, task, state="canceling", a2a_task_id=peer_task_id)
    fake_peer.cancel_response = {
        "task": {
            "id": peer_task_id,
            "contextId": task["context_id"],
            "status": {"state": "TASK_STATE_CANCELED"},
        }
    }

    await cancel_remote(conn, settings, A2AClient(), bus, task["id"])
    confirmed = get_task_detail(conn, task["id"])
    assert confirmed["task"]["state"] == "canceled"
    assert confirmed["turns"][-1]["state"] == "canceled"

    # A dispatcher transport failure racing the confirmed cancel must not
    # rewrite the terminal state or the turn.
    _fail_task(conn, bus, task["id"], error="peer_timeout", turn_no=1)

    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "canceled"
    assert detail["task"]["error"] is None
    assert detail["turns"][-1]["state"] == "canceled"
    assert not any(
        event["type"] == "failed" for event in detail["events"]
    )


async def test_recover_marks_working_and_canceling_failed(tmp_path):
    settings, conn, bus = _setup(tmp_path, "http://127.0.0.1:1")
    working = create_task(
        conn, bus, title="working", description="", assignee_id="hermes"
    )
    canceling = create_task(
        conn, bus, title="canceling", description="", assignee_id="hermes"
    )
    queued = create_task(
        conn, bus, title="queued", description="", assignee_id="hermes"
    )
    now = now_iso()
    with conn:
        conn.execute(
            "UPDATE tasks SET state = 'working' WHERE id = ?",
            (working["id"],),
        )
        conn.execute(
            """
            UPDATE tasks
            SET state = 'canceling', cancel_requested_at = ?, a2a_task_id = ?
            WHERE id = ?
            """,
            (now, "peer-canceling", canceling["id"]),
        )
    _insert_turn(conn, working, state="working")
    _insert_turn(
        conn,
        canceling,
        state="canceling",
        a2a_task_id="peer-canceling",
    )

    report = await recover_on_startup(conn, settings, A2AClient(), bus)
    assert report.count == 2
    assert report.adopted == []

    working_detail = get_task_detail(conn, working["id"])
    assert working_detail["task"]["state"] == "failed"
    assert working_detail["task"]["error"] == "interrupted_by_restart"
    assert working_detail["turns"][0]["state"] == "failed"

    # A pending cancel is replayed on restart; the unreachable peer makes it
    # unconfirmed instead of silently resuming the paid work.
    canceling_detail = get_task_detail(conn, canceling["id"])
    assert canceling_detail["task"]["state"] == "failed"
    assert canceling_detail["task"]["error"] == "cancel_unconfirmed"
    assert canceling_detail["turns"][0]["state"] == "failed"

    queued_detail = get_task_detail(conn, queued["id"])
    assert queued_detail["task"]["state"] == "queued"
    assert queued_detail["turns"] == []


class _CancelingExplodingClient:
    """Request a cancel, then blow up so dispatch must release the slot."""

    def __init__(self, conn, bus, task_id):
        self._conn = conn
        self._bus = bus
        self._task_id = task_id

    async def send_message(self, **_kwargs):
        request_cancel(self._conn, self._bus, self._task_id)
        raise RuntimeError("boom")


async def test_internal_error_releases_canceling_slot(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    _store_peer_card(conn, fake_peer.url)
    task = create_task(
        conn, bus, title="boom", description="", assignee_id="hermes"
    )

    assert (
        await dispatch_once(
            conn,
            settings,
            _CancelingExplodingClient(conn, bus, task["id"]),
            bus,
        )
        is True
    )

    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "internal_error"
    assert detail["turns"][-1]["state"] == "failed"


async def test_cancel_route_202_409_404(tmp_path, fake_peer):
    app = create_app(settings_with_fake_peer(tmp_path, fake_peer.url))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1:7801"
    ) as client:
        await client.get("/")
        created = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={
                "title": "cancel me",
                "description": "",
                "assignee_id": "hermes",
            },
        )
        task_id = created.json()["id"]

        missing = await client.post("/api/tasks/nope/cancel", headers=ORIGIN)
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "not_found"

        accepted = await client.post(
            f"/api/tasks/{task_id}/cancel", headers=ORIGIN
        )
        assert accepted.status_code == 202
        assert accepted.json() == {"ok": True}

        # The route schedules cancel_remote without awaiting it.
        await asyncio.sleep(0.05)

        detail = await client.get(f"/api/tasks/{task_id}")
        assert detail.json()["task"]["state"] == "canceled"

        conflict = await client.post(
            f"/api/tasks/{task_id}/cancel", headers=ORIGIN
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "invalid_state"

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
        ) as anonymous:
            denied = await anonymous.post(
                f"/api/tasks/{task_id}/cancel"
            )
        assert denied.status_code == 401


async def test_cancel_route_does_not_await_remote_cancel(
    tmp_path, fake_peer
):
    fake_peer.mode = "slow"
    app = create_app(settings_with_fake_peer(tmp_path, fake_peer.url))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1:7801"
    ) as client:
        await client.get("/")
        created = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"title": "x", "description": "", "assignee_id": "hermes"},
        )
        task_id = created.json()["id"]
        dispatch = asyncio.create_task(
            dispatch_once(
                app.state.conn,
                app.state.settings,
                app.state.a2a_client,
                app.state.bus,
                poll_interval=0.01,
            )
        )
        assert await asyncio.to_thread(fake_peer.wait_until_requested)

        accepted = await client.post(
            f"/api/tasks/{task_id}/cancel", headers=ORIGIN
        )
        assert accepted.status_code == 202
        assert accepted.json() == {"ok": True}

        # The local acknowledgement is visible before the remote cancel
        # task (scheduled, never awaited by the route) finishes.
        early = await client.get(f"/api/tasks/{task_id}")
        assert early.json()["task"]["state"] in {"canceling", "canceled"}

        await dispatch
        detail = await client.get(f"/api/tasks/{task_id}")
        assert detail.json()["task"]["state"] == "canceled"
        assert any(
            request["method"] == "CancelTask"
            for request in fake_peer.requests
        )

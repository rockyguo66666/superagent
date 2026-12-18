"""Pause, resume, and abandon transitions plus their HTTP routes."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from conftest import settings_with_fake_peer

from app.a2a_client import A2AClient
from app.db import connect, init_db
from app.events import EventBus
from app.main import create_app
from app.org import seed_org
from app.tasks import (
    InvalidTransition,
    TaskNotFound,
    abandon_task,
    create_task,
    dispatch_once,
    get_task_detail,
    pause_task,
    resume_task,
)

ORIGIN = {"Origin": "http://127.0.0.1:7801"}


def _setup(tmp_path, endpoint, timeout_seconds: int = 300):
    settings = settings_with_fake_peer(tmp_path, endpoint, timeout_seconds)
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    return settings, conn, EventBus()


def _task_state(conn, task_id):
    return get_task_detail(conn, task_id)["task"]["state"]


def _event_payload(detail, event_type):
    event = next(
        event for event in detail["events"] if event["type"] == event_type
    )
    return json.loads(event["payload_json"])


def _set_state(conn, task_id, state):
    with conn:
        conn.execute(
            "UPDATE tasks SET state = ? WHERE id = ?", (state, task_id)
        )


async def _wait_for_state(conn, task_id, expected, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if _task_state(conn, task_id) == expected:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(
        f"task {task_id} stayed {_task_state(conn, task_id)!r}, "
        f"expected {expected!r}"
    )


async def _wait_for_event(conn, task_id, event_type, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        detail = get_task_detail(conn, task_id)
        if any(
            event["type"] == event_type for event in detail["events"]
        ):
            return detail
        await asyncio.sleep(0.02)
    raise AssertionError(
        f"task {task_id} never recorded a {event_type!r} event"
    )


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:7801",
    )


async def test_pause_queued_blocks_dispatch_then_resume(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="pause me", description="", assignee_id="hermes"
    )

    paused = pause_task(conn, bus, task["id"])

    assert paused["state"] == "paused"
    assert paused["completed_at"] is None
    detail = get_task_detail(conn, task["id"])
    assert _event_payload(detail, "paused") == {
        "from": "queued",
        "state": "paused",
    }

    # The dispatcher only claims ``queued`` rows, so a paused task is idle.
    assert (
        await dispatch_once(
            conn, settings, A2AClient(), bus, poll_interval=0.01
        )
        is False
    )
    assert fake_peer.requests == []
    assert _task_state(conn, task["id"]) == "paused"

    resumed = resume_task(conn, bus, task["id"])

    assert resumed["state"] == "queued"
    assert resumed["completed_at"] is None
    detail = get_task_detail(conn, task["id"])
    assert _event_payload(detail, "resumed") == {"state": "queued"}


async def test_pause_input_required_then_resume(tmp_path, fake_peer):
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="waiting", description="", assignee_id="hermes"
    )
    _set_state(conn, task["id"], "input_required")

    paused = pause_task(conn, bus, task["id"])

    assert paused["state"] == "paused"
    detail = get_task_detail(conn, task["id"])
    assert _event_payload(detail, "paused") == {
        "from": "input_required",
        "state": "paused",
    }

    resumed = resume_task(conn, bus, task["id"])

    assert resumed["state"] == "queued"
    row = conn.execute(
        "SELECT cancel_requested_at, completed_at FROM tasks WHERE id = ?",
        (task["id"],),
    ).fetchone()
    assert row["cancel_requested_at"] is None
    assert row["completed_at"] is None


async def test_pause_working_is_rejected(tmp_path, fake_peer):
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="busy", description="", assignee_id="hermes"
    )
    _set_state(conn, task["id"], "working")

    with pytest.raises(InvalidTransition):
        pause_task(conn, bus, task["id"])

    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "working"
    assert _event_payload(detail, "invalid_transition") == {
        "from": "working",
        "action": "pause",
    }


async def test_pause_and_resume_missing_task(tmp_path, fake_peer):
    _settings, conn, bus = _setup(tmp_path, fake_peer.url)

    with pytest.raises(TaskNotFound):
        pause_task(conn, bus, "missing")
    with pytest.raises(TaskNotFound):
        resume_task(conn, bus, "missing")


async def test_abandon_queued_cancels_locally(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="drop me", description="", assignee_id="hermes"
    )

    abandoned = await abandon_task(
        conn, settings, A2AClient(), bus, task["id"]
    )

    assert abandoned["state"] == "canceled"
    assert abandoned["completed_at"] is not None
    detail = get_task_detail(conn, task["id"])
    assert _event_payload(detail, "abandoned") == {
        "from": "queued",
        "state": "canceled",
        "reason": "abandoned_by_user",
    }
    assert fake_peer.requests == []


async def test_abandon_paused_queued_cancels_locally(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="paused", description="", assignee_id="hermes"
    )
    pause_task(conn, bus, task["id"])

    abandoned = await abandon_task(
        conn, settings, A2AClient(), bus, task["id"]
    )

    assert abandoned["state"] == "canceled"
    assert abandoned["completed_at"] is not None
    detail = get_task_detail(conn, task["id"])
    assert _event_payload(detail, "abandoned") == {
        "from": "paused",
        "state": "canceled",
        "reason": "abandoned_by_user",
    }
    assert fake_peer.requests == []


async def test_abandon_working_cancels_peer(tmp_path, fake_peer):
    fake_peer.mode = "slow"
    fake_peer.delay = 2
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="working", description="", assignee_id="hermes"
    )

    dispatch = asyncio.create_task(
        dispatch_once(conn, settings, A2AClient(), bus, poll_interval=0.01)
    )
    assert await asyncio.to_thread(fake_peer.wait_until_requested)

    accepted = await abandon_task(
        conn, settings, A2AClient(), bus, task["id"]
    )
    assert accepted["state"] == "canceling"

    detail = await _wait_for_event(conn, task["id"], "abandoned")
    await dispatch

    assert detail["task"]["state"] == "canceled"
    assert detail["turns"][-1]["state"] == "canceled"
    assert any(
        request["method"] == "CancelTask"
        for request in fake_peer.requests
    )
    assert _event_payload(detail, "abandoned") == {
        "from": "working",
        "state": "canceled",
        "reason": "abandoned_by_user",
    }


async def test_abandon_input_required_cancels_peer(tmp_path, fake_peer):
    fake_peer.mode = "input_required"
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="needs input", description="", assignee_id="hermes"
    )
    assert (
        await dispatch_once(
            conn, settings, A2AClient(), bus, poll_interval=0.01
        )
        is True
    )
    assert _task_state(conn, task["id"]) == "input_required"
    assert get_task_detail(conn, task["id"])["task"]["a2a_task_id"]

    accepted = await abandon_task(
        conn, settings, A2AClient(), bus, task["id"]
    )
    assert accepted["state"] == "canceling"

    detail = await _wait_for_event(conn, task["id"], "abandoned")

    assert detail["task"]["state"] == "canceled"
    assert detail["turns"][-1]["state"] == "canceled"
    assert any(
        request["method"] == "CancelTask"
        for request in fake_peer.requests
    )
    assert _event_payload(detail, "abandoned") == {
        "from": "input_required",
        "state": "canceled",
        "reason": "abandoned_by_user",
    }


async def test_abandon_paused_input_required_cancels_peer(
    tmp_path, fake_peer
):
    fake_peer.mode = "input_required"
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="paused waiting", description="", assignee_id="hermes"
    )
    assert (
        await dispatch_once(
            conn, settings, A2AClient(), bus, poll_interval=0.01
        )
        is True
    )
    pause_task(conn, bus, task["id"])
    assert _task_state(conn, task["id"]) == "paused"

    accepted = await abandon_task(
        conn, settings, A2AClient(), bus, task["id"]
    )
    assert accepted["state"] == "canceling"

    detail = await _wait_for_event(conn, task["id"], "abandoned")

    assert detail["task"]["state"] == "canceled"
    assert any(
        request["method"] == "CancelTask"
        for request in fake_peer.requests
    )
    assert _event_payload(detail, "abandoned")["from"] == "paused"


async def test_abandon_terminal_is_rejected(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="done", description="", assignee_id="hermes"
    )
    _set_state(conn, task["id"], "completed")

    with pytest.raises(InvalidTransition):
        await abandon_task(conn, settings, A2AClient(), bus, task["id"])

    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "completed"
    assert _event_payload(detail, "invalid_transition") == {
        "from": "completed",
        "action": "abandon",
    }


async def test_pause_resume_abandon_routes(tmp_path, fake_peer):
    settings = settings_with_fake_peer(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        created = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"title": "route", "description": "", "assignee_id": "hermes"},
        )
        task_id = created.json()["id"]

        paused = await client.post(
            f"/api/tasks/{task_id}/pause", headers=ORIGIN
        )
        assert paused.status_code == 200
        assert paused.json()["state"] == "paused"

        resumed = await client.post(
            f"/api/tasks/{task_id}/resume", headers=ORIGIN
        )
        assert resumed.status_code == 200
        assert resumed.json()["state"] == "queued"

        abandoned = await client.post(
            f"/api/tasks/{task_id}/abandon", headers=ORIGIN
        )
        assert abandoned.status_code == 200
        assert abandoned.json()["state"] == "canceled"

        for action in ("pause", "resume", "abandon"):
            missing = await client.post(
                f"/api/tasks/does-not-exist/{action}", headers=ORIGIN
            )
            assert missing.status_code == 404
            assert missing.json()["error"]["code"] == "not_found"

        invalid_pause = await client.post(
            f"/api/tasks/{task_id}/pause", headers=ORIGIN
        )
        assert invalid_pause.status_code == 409
        assert invalid_pause.json()["error"]["code"] == "invalid_state"

        invalid_resume = await client.post(
            f"/api/tasks/{task_id}/resume", headers=ORIGIN
        )
        assert invalid_resume.status_code == 409
        assert invalid_resume.json()["error"]["code"] == "invalid_state"

        invalid_abandon = await client.post(
            f"/api/tasks/{task_id}/abandon", headers=ORIGIN
        )
        assert invalid_abandon.status_code == 409
        assert invalid_abandon.json()["error"]["code"] == "invalid_state"


async def test_abandon_route_working_is_non_blocking(tmp_path, fake_peer):
    fake_peer.mode = "slow"
    fake_peer.delay = 2
    settings = settings_with_fake_peer(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        created = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"title": "slow", "description": "", "assignee_id": "hermes"},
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

        abandoned = await client.post(
            f"/api/tasks/{task_id}/abandon", headers=ORIGIN
        )
        assert abandoned.status_code == 200
        assert abandoned.json()["state"] == "canceling"

        await _wait_for_state(app.state.conn, task_id, "canceled")
        await dispatch

        detail = await client.get(f"/api/tasks/{task_id}")
        assert detail.json()["task"]["state"] == "canceled"
        assert any(
            request["method"] == "CancelTask"
            for request in fake_peer.requests
        )


async def test_system_reports_paused_count(tmp_path, fake_peer):
    settings = settings_with_fake_peer(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        created = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"title": "paused", "description": "", "assignee_id": "hermes"},
        )
        task_id = created.json()["id"]
        paused = await client.post(
            f"/api/tasks/{task_id}/pause", headers=ORIGIN
        )
        assert paused.status_code == 200

        system = await client.get(
            "/api/system",
            headers={"Authorization": f"Bearer {settings.api_token}"},
        )

    assert system.status_code == 200
    body = system.json()
    assert body["task_states"]["paused"] == 1
    assert body["queue_depth"] == 0
    assert body["in_flight"] == 0
    # The zero-count shape stays stable for the UI.
    assert body["task_states"]["canceling"] == 0

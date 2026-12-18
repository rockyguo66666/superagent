"""Restart reconciliation, adoption, and graceful-shutdown behaviour."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from conftest import settings_with_fake_peer

from app import main as main_module
from app.a2a_client import A2AClient
from app.db import connect, init_db, now_iso
from app.events import EventBus
from app.main import create_app
from app.org import seed_org
from app.tasks import (
    adopt_task,
    create_task,
    get_task_detail,
    recover_on_startup,
    request_cancel,
    shutdown_in_flight,
)


def _setup(tmp_path, endpoint):
    settings = settings_with_fake_peer(tmp_path, endpoint)
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    return settings, conn, EventBus()


def _store_peer_card(conn, endpoint):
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


def _insert_turn(
    conn,
    task,
    *,
    turn_no: int = 1,
    state: str = "working",
    a2a_task_id: str | None = None,
    message_id: str | None = None,
) -> None:
    now = now_iso()
    with conn:
        conn.execute(
            """
            INSERT INTO task_turns(
                id, task_id, turn_no, context_id, a2a_task_id, message_id,
                input_text, state, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                task["id"],
                turn_no,
                task["context_id"],
                a2a_task_id,
                message_id or str(uuid.uuid4()),
                "input text",
                state,
                now,
                now,
            ),
        )


def _mark_in_flight(conn, task, a2a_task_id=None):
    now = now_iso()
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET state = 'working', a2a_task_id = ?, started_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (a2a_task_id, now, now, task["id"]),
        )


def _peer_task(peer_id, context_id, state, artifacts=None):
    task = {
        "id": peer_id,
        "contextId": context_id,
        "status": {"state": state},
    }
    if artifacts is not None:
        task["artifacts"] = artifacts
    return {"task": task}


async def _wait_for(predicate, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, "condition not met in time"
        await asyncio.sleep(0.01)


async def test_recover_adopts_active_peer_then_settles(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    _store_peer_card(conn, fake_peer.url)
    task = create_task(
        conn, bus, title="adopt", description="", assignee_id="hermes"
    )
    peer_id = "peer-active"
    _mark_in_flight(conn, task, peer_id)
    _insert_turn(conn, task, a2a_task_id=peer_id)
    fake_peer.get_response = _peer_task(
        peer_id, task["context_id"], "TASK_STATE_WORKING"
    )

    report = await recover_on_startup(
        conn, settings, A2AClient(), bus
    )

    assert report.count == 1
    assert report.adopted == [task["id"]]
    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "working"
    assert detail["turns"][0]["state"] == "working"

    # The adopter polls the peer until the terminal state arrives.
    fake_peer.requests.clear()
    adopt = asyncio.create_task(
        adopt_task(
            conn,
            settings,
            A2AClient(),
            bus,
            task["id"],
            poll_interval=0.01,
        )
    )
    await _wait_for(
        lambda: any(
            request["method"] == "GetTask"
            for request in fake_peer.requests
        )
    )
    assert get_task_detail(conn, task["id"])["task"]["state"] == "working"

    fake_peer.get_response = _peer_task(
        peer_id,
        task["context_id"],
        "TASK_STATE_COMPLETED",
        [{"artifactId": "adopted-art", "parts": [{"text": "adopted done"}]}],
    )
    await asyncio.wait_for(adopt, timeout=3.0)

    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "completed"
    assert detail["task"]["error"] is None
    assert detail["task"]["completed_at"] is not None
    assert detail["turns"][0]["state"] == "completed"
    assert [artifact["name"] for artifact in detail["artifacts"]] == [
        "adopted-art.txt"
    ]
    assert [message["role"] for message in detail["messages"]] == [
        "user",
        "agent",
    ]
    assert "adopted done" in detail["messages"][-1]["parts_json"]


async def test_recover_settles_terminal_peer_immediately(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    _store_peer_card(conn, fake_peer.url)
    task = create_task(
        conn, bus, title="done", description="", assignee_id="hermes"
    )
    peer_id = "peer-done"
    _mark_in_flight(conn, task, peer_id)
    _insert_turn(conn, task, a2a_task_id=peer_id)
    fake_peer.get_response = _peer_task(
        peer_id,
        task["context_id"],
        "TASK_STATE_COMPLETED",
        [{"artifactId": "a1", "parts": [{"text": "peer result"}]}],
    )

    report = await recover_on_startup(
        conn, settings, A2AClient(), bus
    )

    assert report.count == 1
    assert report.adopted == []
    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "completed"
    assert detail["task"]["completed_at"] is not None
    assert detail["turns"][0]["state"] == "completed"
    assert len(detail["artifacts"]) == 1
    assert any(event["type"] == "completed" for event in detail["events"])


async def test_recover_fails_task_when_peer_forgets_it(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    _store_peer_card(conn, fake_peer.url)
    task = create_task(
        conn, bus, title="lost", description="", assignee_id="hermes"
    )
    _mark_in_flight(conn, task, "peer-missing")
    _insert_turn(conn, task, a2a_task_id="peer-missing")
    fake_peer.get_response = {
        "error": {"code": -32001, "message": "task not found"}
    }

    report = await recover_on_startup(
        conn, settings, A2AClient(), bus
    )

    assert report.count == 1
    assert report.adopted == []
    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "interrupted_by_restart"
    assert detail["turns"][0]["state"] == "failed"


async def test_recover_fails_in_flight_task_without_peer_id(tmp_path):
    settings, conn, bus = _setup(tmp_path, "http://127.0.0.1:1")
    task = create_task(
        conn, bus, title="no peer", description="", assignee_id="hermes"
    )
    _mark_in_flight(conn, task)
    _insert_turn(conn, task)

    report = await recover_on_startup(
        conn, settings, A2AClient(), bus
    )

    assert report.count == 1
    assert report.adopted == []
    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "interrupted_by_restart"
    # Restart failures are not counted against the agent.
    agent = conn.execute(
        "SELECT failure_count FROM agents WHERE id = 'hermes'"
    ).fetchone()
    assert agent["failure_count"] == 0


async def test_shutdown_cancels_peer_and_marks_interrupted(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    _store_peer_card(conn, fake_peer.url)
    task = create_task(
        conn, bus, title="shutdown", description="", assignee_id="hermes"
    )
    _mark_in_flight(conn, task, "peer-shutdown")
    _insert_turn(conn, task, a2a_task_id="peer-shutdown")
    fake_peer.cancel_response = _peer_task(
        "peer-shutdown",
        task["context_id"],
        "TASK_STATE_CANCELED",
    )

    cancelled = await shutdown_in_flight(
        conn, settings, A2AClient(), bus
    )

    assert cancelled == 1
    assert any(
        request["method"] == "CancelTask" for request in fake_peer.requests
    )
    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "interrupted_by_shutdown"
    assert detail["task"]["completed_at"] is not None
    assert detail["turns"][0]["state"] == "failed"

    agent = conn.execute(
        "SELECT failure_count FROM agents WHERE id = 'hermes'"
    ).fetchone()
    assert agent["failure_count"] == 0


async def test_shutdown_marks_in_flight_task_without_peer_id(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    task = create_task(
        conn, bus, title="local", description="", assignee_id="hermes"
    )
    _mark_in_flight(conn, task)

    assert await shutdown_in_flight(conn, settings, A2AClient(), bus) == 1

    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "interrupted_by_shutdown"
    assert fake_peer.requests == []


async def test_adopt_deadline_cancels_peer_and_fails_local(
    tmp_path, fake_peer
):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    _store_peer_card(conn, fake_peer.url)
    task = create_task(
        conn, bus, title="stuck", description="", assignee_id="hermes"
    )
    peer_id = "peer-stuck"
    _mark_in_flight(conn, task, peer_id)
    _insert_turn(conn, task, a2a_task_id=peer_id)
    # GetTask always reports WORKING, like a wedged executor.
    fake_peer.mode = "working"
    fake_peer.get_response = _peer_task(
        peer_id, task["context_id"], "TASK_STATE_WORKING"
    )
    fake_peer.cancel_response = _peer_task(
        peer_id, task["context_id"], "TASK_STATE_CANCELED"
    )

    # The deadline must release the dispatch slot instead of polling forever.
    await asyncio.wait_for(
        adopt_task(
            conn,
            settings,
            A2AClient(),
            bus,
            task["id"],
            poll_interval=0.01,
            max_seconds=0.05,
        ),
        timeout=3.0,
    )

    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "adopt_timeout"
    assert detail["turns"][0]["state"] == "failed"
    assert any(
        request["method"] == "CancelTask"
        for request in fake_peer.requests
    )


async def test_adopt_honors_pending_cancel_request(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    _store_peer_card(conn, fake_peer.url)
    task = create_task(
        conn, bus, title="adopt cancel", description="", assignee_id="hermes"
    )
    peer_id = "peer-adopt-cancel"
    _mark_in_flight(conn, task, peer_id)
    _insert_turn(conn, task, a2a_task_id=peer_id)
    fake_peer.mode = "working"
    fake_peer.get_response = _peer_task(
        peer_id, task["context_id"], "TASK_STATE_WORKING"
    )
    fake_peer.cancel_response = _peer_task(
        peer_id, task["context_id"], "TASK_STATE_CANCELED"
    )

    adopt = asyncio.create_task(
        adopt_task(
            conn,
            settings,
            A2AClient(),
            bus,
            task["id"],
            poll_interval=0.01,
            max_seconds=30.0,
        )
    )
    await _wait_for(
        lambda: any(
            request["method"] == "GetTask"
            for request in fake_peer.requests
        )
    )
    request_cancel(conn, bus, task["id"])

    await asyncio.wait_for(adopt, timeout=3.0)

    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "canceled"
    assert detail["turns"][0]["state"] == "canceled"
    assert any(
        request["method"] == "CancelTask"
        for request in fake_peer.requests
    )


@pytest.mark.parametrize("state", ["working", "canceling"])
async def test_recover_replays_pending_cancel_instead_of_adopting(
    tmp_path, fake_peer, state
):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    _store_peer_card(conn, fake_peer.url)
    task = create_task(
        conn, bus, title="cancel replay", description="", assignee_id="hermes"
    )
    peer_id = "peer-cancel-replay"
    now = now_iso()
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET state = ?, a2a_task_id = ?, cancel_requested_at = ?,
                started_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (state, peer_id, now, now, now, task["id"]),
        )
    _insert_turn(conn, task, state=state, a2a_task_id=peer_id)
    fake_peer.mode = "working"
    fake_peer.get_response = _peer_task(
        peer_id, task["context_id"], "TASK_STATE_WORKING"
    )
    fake_peer.cancel_response = _peer_task(
        peer_id, task["context_id"], "TASK_STATE_CANCELED"
    )

    report = await recover_on_startup(conn, settings, A2AClient(), bus)

    assert report.count == 1
    assert report.adopted == []
    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "canceled"
    assert detail["turns"][0]["state"] == "canceled"
    # The recovery path must not poll the peer first: only the cancel is sent.
    assert [request["method"] for request in fake_peer.requests] == [
        "CancelTask"
    ]


async def test_lifespan_stops_loops_before_shutdown_reconciliation(
    tmp_path, fake_peer, monkeypatch
):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    # Re-creating state here resets the org, so the card is stored afterwards.
    app = create_app(settings)
    _store_peer_card(conn, fake_peer.url)
    task = create_task(
        conn, bus, title="shutdown order", description="", assignee_id="hermes"
    )
    peer_id = "peer-shutdown-order"
    _mark_in_flight(conn, task, peer_id)
    _insert_turn(conn, task, a2a_task_id=peer_id)
    fake_peer.mode = "working"
    fake_peer.get_response = _peer_task(
        peer_id, task["context_id"], "TASK_STATE_WORKING"
    )
    fake_peer.cancel_response = _peer_task(
        peer_id, task["context_id"], "TASK_STATE_CANCELED"
    )

    observed: dict[str, bool] = {}
    original = main_module.shutdown_in_flight

    async def recording_shutdown(*args, **kwargs):
        observed["stop_event"] = app.state.stop_event.is_set()
        observed["dispatcher_done"] = app.state.dispatcher_task.done()
        observed["health_done"] = app.state.health_task.done()
        observed["adopts_done"] = all(
            adopt.done() for adopt in app.state.adopt_tasks
        )
        return await original(*args, **kwargs)

    monkeypatch.setattr(
        main_module, "shutdown_in_flight", recording_shutdown
    )

    async with app.router.lifespan_context(app):
        # recover_on_startup adopted the in-flight task.
        assert len(app.state.adopt_tasks) == 1

    # Every loop must be stopped before in-flight peer work is reconciled,
    # otherwise the dispatcher could start a new paid dispatch mid-shutdown.
    assert observed == {
        "stop_event": True,
        "dispatcher_done": True,
        "health_done": True,
        "adopts_done": True,
    }
    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "interrupted_by_shutdown"

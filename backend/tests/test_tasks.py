import asyncio
import json

import pytest
from conftest import settings_with_fake_peer

from app.a2a_client import A2AClient
from app.config import load_settings
from app.db import connect, init_db
from app.events import EventBus
from app.org import seed_org
from app.tasks import InvalidAssignee, create_task, dispatch_once, get_task_detail


def _settings_with_human(tmp_path):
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
name = "Hermes"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:1"
auth_type = "none"
""")
    return load_settings(cfg)


async def test_create_task_rejects_human_assignee(tmp_path):
    s = _settings_with_human(tmp_path)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    with pytest.raises(InvalidAssignee):
        create_task(
            conn,
            EventBus(),
            title="x",
            description="y",
            assignee_id="boss",
        )


async def test_dispatch_completed(tmp_path, fake_peer):
    fake_peer.mode = "completed"
    s = settings_with_fake_peer(tmp_path, fake_peer.url)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    bus = EventBus()
    task = create_task(
        conn,
        bus,
        title="ping",
        description="say pong",
        assignee_id="hermes",
    )
    assert task["state"] == "queued"
    assert await dispatch_once(conn, s, A2AClient(), bus) is True
    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "completed"
    assert [m["role"] for m in detail["messages"]] == ["user", "agent"]
    assert any(e["type"] == "completed" for e in detail["events"])


async def test_send_timeout_fails_and_releases(tmp_path, fake_peer):
    fake_peer.mode = "slow_completed"
    fake_peer.delay = 2
    s = settings_with_fake_peer(tmp_path, fake_peer.url, timeout_seconds=1)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    bus = EventBus()
    task = create_task(
        conn,
        bus,
        title="slow",
        description="",
        assignee_id="hermes",
    )
    assert await dispatch_once(conn, s, A2AClient(), bus) is True
    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "peer_timeout"


def _drain(queue: asyncio.Queue) -> list[dict]:
    events: list[dict] = []
    while True:
        try:
            events.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            return events


def _assert_slot_free(conn) -> None:
    row = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE state IN ('working', 'canceling')"
    ).fetchone()
    assert row[0] == 0


async def test_dispatch_peer_down_fails_and_releases_slot(
    tmp_path, fake_peer
):
    """A refused connection fails the task and frees the serial slot."""
    s = settings_with_fake_peer(
        tmp_path, "http://127.0.0.1:1", timeout_seconds=2
    )
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    bus = EventBus()
    events = bus.subscribe()
    first = create_task(
        conn, bus, title="down", description="", assignee_id="hermes"
    )
    second = create_task(
        conn, bus, title="next", description="", assignee_id="hermes"
    )

    assert await dispatch_once(conn, s, A2AClient(), bus) is True

    detail = get_task_detail(conn, first["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "offline"
    assert detail["turns"][-1]["state"] == "failed"
    _assert_slot_free(conn)
    assert any(
        event["type"] == "agent.updated"
        and event["data"]["id"] == "hermes"
        for event in _drain(events)
    )
    # M-1: a task failure always maps to ``degraded`` (never ``offline``),
    # and records last_seen_at.
    agent = conn.execute(
        "SELECT status, last_seen_at FROM agents WHERE id = 'hermes'"
    ).fetchone()
    assert agent["status"] == "degraded"
    assert agent["last_seen_at"] is not None

    # The slot is free: point the agent at a reachable peer and the queued
    # task dispatches to completion.
    with conn:
        conn.execute(
            "UPDATE agents SET endpoint = ? WHERE id = 'hermes'",
            (fake_peer.url,),
        )
    fake_peer.mode = "completed"
    assert await dispatch_once(conn, s, A2AClient(), bus) is True
    assert get_task_detail(conn, second["id"])["task"]["state"] == "completed"


async def test_dispatch_long_working_hits_peer_timeout(
    tmp_path, fake_peer
):
    """A peer stuck in WORKING fails as peer_timeout at timeout_seconds."""
    fake_peer.mode = "slow"
    s = settings_with_fake_peer(tmp_path, fake_peer.url, timeout_seconds=1)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    bus = EventBus()
    events = bus.subscribe()
    first = create_task(
        conn, bus, title="stuck", description="", assignee_id="hermes"
    )
    second = create_task(
        conn, bus, title="after", description="", assignee_id="hermes"
    )

    assert (
        await dispatch_once(
            conn, s, A2AClient(), bus, poll_interval=0.05
        )
        is True
    )

    detail = get_task_detail(conn, first["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "peer_timeout"
    assert detail["turns"][-1]["state"] == "failed"
    _assert_slot_free(conn)
    assert any(
        event["type"] == "agent.updated"
        and event["data"]["id"] == "hermes"
        for event in _drain(events)
    )
    agent = conn.execute(
        "SELECT status, last_seen_at FROM agents WHERE id = 'hermes'"
    ).fetchone()
    assert agent["status"] == "degraded"
    assert agent["last_seen_at"] is not None

    fake_peer.mode = "completed"
    assert (
        await dispatch_once(
            conn, s, A2AClient(), bus, poll_interval=0.05
        )
        is True
    )
    assert get_task_detail(conn, second["id"])["task"]["state"] == "completed"


class _ExplodingClient:
    async def send_message(self, **kwargs):
        raise RuntimeError("boom")


async def test_unexpected_dispatch_error_releases_slot(tmp_path, fake_peer):
    s = settings_with_fake_peer(tmp_path, fake_peer.url)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    card = {
        "supportedInterfaces": [
            {
                "url": f"{fake_peer.url}/rpc",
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
    bus = EventBus()
    first = create_task(
        conn, bus, title="boom", description="", assignee_id="hermes"
    )
    assert await dispatch_once(conn, s, _ExplodingClient(), bus) is True
    detail = get_task_detail(conn, first["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "internal_error"
    assert any(e["type"] == "failed" for e in detail["events"])

    second = create_task(
        conn, bus, title="ok", description="", assignee_id="hermes"
    )
    assert await dispatch_once(conn, s, A2AClient(), bus) is True
    assert get_task_detail(conn, second["id"])["task"]["state"] == "completed"


async def test_dispatch_once_skips_while_task_in_flight(tmp_path, fake_peer):
    s = settings_with_fake_peer(tmp_path, fake_peer.url)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    bus = EventBus()
    first = create_task(
        conn, bus, title="one", description="", assignee_id="hermes"
    )
    create_task(conn, bus, title="two", description="", assignee_id="hermes")
    with conn:
        conn.execute(
            "UPDATE tasks SET state = 'working' WHERE id = ?", (first["id"],)
        )
    assert await dispatch_once(conn, s, A2AClient(), bus) is False
    assert fake_peer.requests == []


async def test_peer_error_code_surfaces_on_failed_task(tmp_path, fake_peer):
    fake_peer.mode = "failed"
    fake_peer.task_metadata = {"errorCode": "verification_failed"}
    s = settings_with_fake_peer(tmp_path, fake_peer.url)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    bus = EventBus()
    task = create_task(
        conn,
        bus,
        title="verify",
        description="",
        assignee_id="hermes",
    )
    assert await dispatch_once(conn, s, A2AClient(), bus) is True
    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "verification_failed"


async def test_failed_peer_without_metadata_keeps_error_none(
    tmp_path, fake_peer
):
    fake_peer.mode = "failed"
    s = settings_with_fake_peer(tmp_path, fake_peer.url)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    bus = EventBus()
    task = create_task(
        conn,
        bus,
        title="plain failure",
        description="",
        assignee_id="hermes",
    )
    assert await dispatch_once(conn, s, A2AClient(), bus) is True
    detail = get_task_detail(conn, task["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] is None

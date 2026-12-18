"""Agent circuit breaker: cooldown fast-fail and reset on success."""

from __future__ import annotations

from conftest import settings_with_fake_peer

from app.a2a_client import A2AClient
from app.db import connect, init_db
from app.events import EventBus
from app.org import seed_org
from app.tasks import create_task, dispatch_once, get_task_detail


def _setup(tmp_path, endpoint):
    settings = settings_with_fake_peer(tmp_path, endpoint)
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    return settings, conn, EventBus()


def _agent(conn):
    return conn.execute(
        """
        SELECT status, failure_count, cooldown_until, last_error
        FROM agents WHERE id = 'hermes'
        """
    ).fetchone()


async def test_three_failures_open_circuit_and_success_resets(
    tmp_path, fake_peer
):
    settings, conn, bus = _setup(tmp_path, "http://127.0.0.1:1")
    agent = _agent(conn)
    assert agent["failure_count"] == 0

    for attempt in range(3):
        task = create_task(
            conn,
            bus,
            title=f"fail-{attempt}",
            description="",
            assignee_id="hermes",
        )
        assert await dispatch_once(conn, settings, A2AClient(), bus) is True
        detail = get_task_detail(conn, task["id"])
        assert detail["task"]["state"] == "failed"
        assert detail["task"]["error"] == "offline"

    agent = _agent(conn)
    assert agent["failure_count"] == 3
    assert agent["cooldown_until"] is not None
    assert agent["last_error"] == "offline"

    # Point at a reachable peer: the open circuit must fail fast without
    # sending anything to it.
    with conn:
        conn.execute(
            "UPDATE agents SET endpoint = ? WHERE id = 'hermes'",
            (fake_peer.url,),
        )
    blocked = create_task(
        conn, bus, title="blocked", description="", assignee_id="hermes"
    )
    assert await dispatch_once(conn, settings, A2AClient(), bus) is True
    detail = get_task_detail(conn, blocked["id"])
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "agent_cooling_down"
    assert any(
        event["type"] == "agent_cooling_down"
        for event in detail["events"]
    )
    assert fake_peer.requests == []
    # A fast-failed task does not deepen the failure count.
    assert _agent(conn)["failure_count"] == 3

    # An explicit success (cooldown cleared) closes the circuit.
    with conn:
        conn.execute(
            "UPDATE agents SET cooldown_until = NULL WHERE id = 'hermes'"
        )
    recovered = create_task(
        conn, bus, title="ok", description="", assignee_id="hermes"
    )
    fake_peer.mode = "completed"
    assert await dispatch_once(conn, settings, A2AClient(), bus) is True
    assert get_task_detail(conn, recovered["id"])["task"]["state"] == "completed"

    agent = _agent(conn)
    assert agent["failure_count"] == 0
    assert agent["cooldown_until"] is None
    assert agent["last_error"] is None


async def test_success_resets_earlier_failures(tmp_path, fake_peer):
    settings, conn, bus = _setup(tmp_path, fake_peer.url)
    with conn:
        conn.execute(
            """
            UPDATE agents
            SET failure_count = 2, cooldown_until = NULL,
                last_error = 'peer_timeout'
            WHERE id = 'hermes'
            """
        )
    task = create_task(
        conn, bus, title="ok", description="", assignee_id="hermes"
    )
    fake_peer.mode = "completed"
    assert await dispatch_once(conn, settings, A2AClient(), bus) is True
    assert get_task_detail(conn, task["id"])["task"]["state"] == "completed"
    agent = _agent(conn)
    assert agent["failure_count"] == 0
    assert agent["cooldown_until"] is None
    assert agent["last_error"] is None

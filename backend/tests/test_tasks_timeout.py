"""Timeout handling must cancel the peer task before failing locally."""

from __future__ import annotations

from conftest import settings_with_fake_peer

from app.a2a_client import A2AClient
from app.db import connect, init_db
from app.events import EventBus
from app.org import seed_org
from app.tasks import create_task, dispatch_once, get_task_detail


async def test_timeout_cancels_peer_task(tmp_path, fake_peer):
    fake_peer.mode = "slow"
    settings = settings_with_fake_peer(
        tmp_path, fake_peer.url, timeout_seconds=1
    )
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    bus = EventBus()
    task_id = create_task(
        conn, bus, title="慢任务", description="等等", assignee_id="hermes"
    )["id"]

    assert (
        await dispatch_once(
            conn, settings, A2AClient(), bus, poll_interval=0.1
        )
        is True
    )

    detail = get_task_detail(conn, task_id)
    assert detail["task"]["state"] == "failed"
    assert detail["task"]["error"] == "peer_timeout"
    assert any(
        request["method"] == "CancelTask" for request in fake_peer.requests
    )

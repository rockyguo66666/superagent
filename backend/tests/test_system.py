"""``GET /api/system`` operational snapshot."""

from __future__ import annotations

import httpx
from conftest import settings_with_fake_peer

from app.db import now_iso
from app.main import create_app

ORIGIN = {"Origin": "http://127.0.0.1:7801"}


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:7801",
    )


async def test_system_requires_auth(tmp_path, fake_peer):
    settings = settings_with_fake_peer(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with _client(app) as client:
        unauth = await client.get("/api/system")
    assert unauth.status_code == 401


async def test_system_shape_and_counts(tmp_path, fake_peer):
    settings = settings_with_fake_peer(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        created = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"title": "one", "description": "", "assignee_id": "hermes"},
        )
        assert created.status_code == 201
        task_id = created.json()["id"]
        second = await client.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"title": "two", "description": "", "assignee_id": "hermes"},
        )
        assert second.status_code == 201

        conn = app.state.conn
        now = now_iso()
        with conn:
            conn.execute(
                "UPDATE tasks SET state = 'working', started_at = ? "
                "WHERE id = ?",
                (now, task_id),
            )
            conn.execute(
                """
                UPDATE agents
                SET failure_count = 2, cooldown_until = '2999-01-01T00:00:00Z',
                    last_error = 'peer_timeout'
                WHERE id = 'hermes'
                """
            )

        response = await client.get(
            "/api/system",
            headers={"Authorization": f"Bearer {settings.api_token}"},
        )

    assert response.status_code == 200
    assert settings.api_token not in response.text
    body = response.json()
    assert body["version"] == "0.1.0"
    assert isinstance(body["uptime_seconds"], int)
    assert body["uptime_seconds"] >= 0
    assert body["db"] is True
    assert body["queue_depth"] == 1
    assert body["in_flight"] == 1
    assert body["task_states"]["queued"] == 1
    assert body["task_states"]["working"] == 1

    assert len(body["agents"]) == 1
    agent = body["agents"][0]
    assert agent["id"] == "hermes"
    assert agent["name"] == "Hermes"
    assert agent["failure_count"] == 2
    assert agent["cooldown_until"] == "2999-01-01T00:00:00Z"
    assert agent["last_error"] == "peer_timeout"
    assert agent["active_tasks"] == 2
    assert agent["completed_tasks"] == 0
    assert agent["failed_tasks"] == 0
    assert "endpoint" not in agent
    assert "auth_ref" not in agent

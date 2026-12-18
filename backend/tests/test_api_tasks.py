import httpx
from conftest import settings_with_fake_peer

from app.config import load_settings
from app.main import create_app

ORIGIN = {"Origin": "http://127.0.0.1:7801"}


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    )


async def test_create_and_get_task(tmp_path, fake_peer):
    app = create_app(settings_with_fake_peer(tmp_path, fake_peer.url))
    async with _client(app) as c:
        await c.get("/")
        r = await c.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"title": "ping", "description": "pong", "assignee_id": "hermes"},
        )
        assert r.status_code == 201
        task_id = r.json()["id"]
        assert r.json()["state"] == "queued"

        second = await c.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"title": "ping2", "description": "", "assignee_id": "hermes"},
        )
        assert second.status_code == 201

        listed = await c.get("/api/tasks")
        assert listed.status_code == 200
        assert [t["id"] for t in listed.json()] == [
            second.json()["id"],
            task_id,
        ]

        d = await c.get(f"/api/tasks/{task_id}")
        assert d.status_code == 200
        body = d.json()
        assert body["task"]["state"] in {"queued", "working", "completed"}
        assert body["events"][0]["type"] == "created"
        assert body["messages"] == []
        assert body["artifacts"] == []
        assert body["turns"] == []


async def test_task_error_shapes(tmp_path, fake_peer):
    app = create_app(settings_with_fake_peer(tmp_path, fake_peer.url))
    async with _client(app) as c:
        await c.get("/")
        bad = await c.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"title": "x", "description": "", "assignee_id": "ghost"},
        )
        assert bad.status_code == 400
        assert bad.json()["error"]["code"] == "invalid_assignee"

        missing = await c.get("/api/tasks/does-not-exist")
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "not_found"

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
        ) as anonymous:
            assert (await anonymous.get("/api/tasks")).status_code == 401


async def test_task_list_filters_by_assignee_and_alias(tmp_path, fake_peer):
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
endpoint = "{fake_peer.url}"
auth_type = "none"
[[agents]]
id = "other"
name = "Other"
kind = "agent"
protocol = "a2a"
endpoint = "{fake_peer.url}"
auth_type = "none"
[[edges]]
from = "boss"
to = "hermes"
label = "派发"
variant = "solid"
[[edges]]
from = "boss"
to = "other"
label = "派发"
variant = "solid"
""")
    app = create_app(load_settings(cfg))
    async with _client(app) as c:
        await c.get("/")
        for assignee in ("hermes", "other"):
            created = await c.post(
                "/api/tasks",
                headers=ORIGIN,
                json={
                    "title": assignee,
                    "description": "",
                    "assignee_id": assignee,
                },
            )
            assert created.status_code == 201

        spec_filtered = await c.get("/api/tasks?assignee=hermes")
        assert spec_filtered.status_code == 200
        assert [t["assignee_id"] for t in spec_filtered.json()] == ["hermes"]

        # ``assignee_id`` remains a working alias for the frontend.
        alias_filtered = await c.get("/api/tasks?assignee_id=hermes")
        assert [t["assignee_id"] for t in alias_filtered.json()] == [
            "hermes"
        ]

        # When both are supplied, the spec'd ``assignee`` wins.
        both = await c.get("/api/tasks?assignee=other&assignee_id=hermes")
        assert [t["assignee_id"] for t in both.json()] == ["other"]


async def test_validation_error_shape(tmp_path, fake_peer):
    app = create_app(settings_with_fake_peer(tmp_path, fake_peer.url))
    async with _client(app) as c:
        await c.get("/")
        invalid = await c.post(
            "/api/tasks",
            headers=ORIGIN,
            json={"description": "missing title and assignee"},
        )
        assert invalid.status_code == 422
        body = invalid.json()
        assert body["error"]["code"] == "validation_error"
        assert body["error"]["message"] == "request validation failed"
        assert isinstance(body["error"]["details"], list)
        assert body["error"]["details"]

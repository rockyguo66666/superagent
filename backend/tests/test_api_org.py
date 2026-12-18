import httpx
from conftest import settings_with_fake_peer

from app.config import load_settings
from app.main import create_app


async def test_org_endpoints_and_discovery(tmp_path, fake_peer):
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
""")
    app = create_app(load_settings(cfg))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    ) as c:
        await c.get("/")
        r = await c.get("/api/org")
        assert r.status_code == 200
        assert r.json()["nodes"][0]["id"] == "hermes"
        d = await c.post("/api/agents/hermes/discover", headers={
            "Origin": "http://127.0.0.1:7801"
        })
        assert d.status_code == 200
        assert d.json()["status"] == "online"

async def test_discovery_marks_unready_peer_degraded(tmp_path, fake_peer):
    fake_peer.ready = False
    settings = settings_with_fake_peer(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    ) as c:
        await c.get("/")
        d = await c.post(
            "/api/agents/hermes/discover",
            headers={"Origin": "http://127.0.0.1:7801"},
        )
        assert d.status_code == 200
        assert d.json()["status"] == "degraded"
        assert d.json()["readiness"]["ready"] is False


async def test_discovery_marks_peer_offline(tmp_path):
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
endpoint = "http://127.0.0.1:1"
auth_type = "none"
""")
    app = create_app(load_settings(cfg))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    ) as c:
        await c.get("/")
        d = await c.post("/api/agents/hermes/discover", headers={
            "Origin": "http://127.0.0.1:7801"
        })
        assert d.status_code == 200
        assert d.json()["status"] == "offline"

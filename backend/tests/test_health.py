import httpx

from app.config import load_settings
from app.main import create_app


async def test_health_requires_auth(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
""")
    settings = load_settings(cfg)
    app = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    ) as client:
        unauth = await client.get("/api/healthz")
        assert unauth.status_code == 401

        r = await client.get(
            "/api/healthz",
            headers={"Authorization": f"Bearer {settings.api_token}"},
        )
    assert r.status_code == 200
    assert settings.api_token not in r.text
    assert r.json()["status"] == "ok"
    assert r.json()["db"] is True
    assert isinstance(r.json()["peers"], list)

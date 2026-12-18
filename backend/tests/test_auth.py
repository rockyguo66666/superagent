import httpx

from app.config import load_settings
from app.main import create_app


async def _client(tmp_path):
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

    @app.get("/api/_probe")
    def probe():
        return {"ok": True}

    @app.post("/api/_probe")
    def probe_post():
        return {"ok": True}

    return app, settings


async def test_bearer_and_cookie_auth(tmp_path):
    app, settings = await _client(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    ) as c:
        assert (await c.get("/api/_probe")).status_code == 401
        assert (await c.get("/api/healthz")).status_code == 401
        health = await c.get("/api/healthz", headers={
            "Authorization": f"Bearer {settings.api_token}"
        })
        assert health.status_code == 200
        assert settings.api_token not in health.text
        assert (await c.get("/api/_probe", headers={
            "Authorization": f"Bearer {settings.api_token}"
        })).status_code == 200

        session = await c.get("/session")
        assert session.json() == {"ok": True}
        assert "sa_session" in c.cookies
        root = await c.get("/")
        assert root.status_code == 200
        assert "sa_session" in c.cookies
        assert (await c.get("/api/_probe")).status_code == 200


async def test_cookie_mutation_requires_origin(tmp_path):
    app, _ = await _client(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    ) as c:
        await c.get("/")
        assert (await c.post("/api/_probe")).status_code == 403
        ok = await c.post("/api/_probe", headers={
            "Origin": "http://127.0.0.1:7801"
        })
        assert ok.status_code == 200


async def test_bearer_mutation_needs_no_origin(tmp_path):
    app, settings = await _client(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    ) as c:
        r = await c.post("/api/_probe", headers={
            "Authorization": f"Bearer {settings.api_token}"
        })
        assert r.status_code == 200


async def test_rejects_forged_host_before_cookie_issuance(tmp_path):
    app, _ = await _client(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    ) as c:
        for path in ("/", "/session", "/api/healthz"):
            forged = await c.get(path, headers={"Host": "evil.example"})
            assert forged.status_code == 400
            assert forged.json()["error"]["code"] == "invalid_host"
            assert "sa_session" not in forged.cookies

        missing = await c.get("/api/healthz", headers={"Host": ""})
        assert missing.status_code == 400
        assert missing.json()["error"]["code"] == "invalid_host"

        # The allowed authority issues the session cookie...
        root = await c.get("/")
        assert root.status_code == 200
        assert "sa_session" in c.cookies

        # ...and every allowed loopback authority works with it.
        for host in ("127.0.0.1:7801", "localhost:7801", "[::1]:7801"):
            ok = await c.get("/api/healthz", headers={"Host": host})
            assert ok.status_code == 200

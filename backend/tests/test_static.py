from dataclasses import replace

import httpx
from conftest import settings_with_fake_peer

from app.main import create_app


async def test_serves_built_frontend(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>superagent</html>")
    (dist / "assets" / "app.js").write_text("console.log(1)")
    settings = settings_with_fake_peer(tmp_path, "http://127.0.0.1:1")
    settings = replace(settings, frontend_dist=dist)
    app = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    ) as c:
        r = await c.get("/")
        assert "superagent" in r.text
        assert "sa_session" in c.cookies
        assert (await c.get("/assets/app.js")).status_code == 200


async def test_keeps_placeholder_without_a_build(tmp_path):
    dist = tmp_path / "missing-dist"
    settings = settings_with_fake_peer(tmp_path, "http://127.0.0.1:1")
    settings = replace(settings, frontend_dist=dist)
    app = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    ) as c:
        r = await c.get("/")
        assert "<h1>SuperAgent</h1>" in r.text
        assert "sa_session" in c.cookies

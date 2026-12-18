import asyncio
import json

import httpx

from conftest import settings_with_fake_peer

from app.a2a_client import A2AClient
from app.config import load_settings
from app.db import connect, init_db
from app.main import create_app
from app.org import (
    health_loop,
    list_assignable_agents,
    list_org,
    list_position_agents,
    seed_org,
)


def _settings(tmp_path):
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
endpoint = "http://127.0.0.1:9900"
auth_type = "none"
[[edges]]
from = "boss"
to = "hermes"
label = "派发"
variant = "solid"
""")
    return load_settings(cfg)

def test_seed_and_list_org(tmp_path):
    s = _settings(tmp_path)
    conn = connect(s.db_path); init_db(conn)
    seed_org(conn, s)
    org = list_org(conn)
    assert [n["id"] for n in org["nodes"]] == ["boss", "hermes"]
    assert org["nodes"][1]["status"] == "unknown"
    assert org["edges"] == [{
        "from_id": "boss", "to_id": "hermes",
        "label": "派发", "variant": "solid"
    }]


async def test_health_loop_first_pass_and_stops(tmp_path, fake_peer):
    s = settings_with_fake_peer(tmp_path, fake_peer.url)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    stop_event = asyncio.Event()
    loop_task = asyncio.create_task(
        health_loop(conn, s, A2AClient(), stop_event, interval=0.01)
    )
    try:
        deadline = asyncio.get_running_loop().time() + 5.0
        while True:
            row = conn.execute(
                "SELECT status FROM agents WHERE id = 'hermes'"
            ).fetchone()
            if row["status"] == "online":
                break
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
        stop_event.set()
        await asyncio.wait_for(loop_task, timeout=2.0)
    finally:
        stop_event.set()
        if not loop_task.done():
            loop_task.cancel()
            try:
                await loop_task
            except asyncio.CancelledError:
                pass


def _settings_with_models(tmp_path):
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
id = "claude"
name = "Claude Code"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9901/claude"
auth_type = "none"
position = false
bindable = true
models = ["workbuddy/minimax-m4", "workbuddy/deepseek-v4.1-flash"]
[[agents]]
id = "dsh"
name = "DSH"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9902/dsh"
auth_type = "none"
bindable = true
[[edges]]
from = "boss"
to = "dsh"
label = "派发"
variant = "solid"
""")
    return load_settings(cfg)


def test_seed_org_persists_model_whitelists(tmp_path):
    s = _settings_with_models(tmp_path)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    rows = {
        row["id"]: row["models_json"]
        for row in conn.execute("SELECT id, models_json FROM agents")
    }
    assert rows["claude"] == json.dumps(
        ["workbuddy/minimax-m4", "workbuddy/deepseek-v4.1-flash"]
    )
    assert rows["dsh"] == "[]"
    assert rows["boss"] == "[]"


def test_org_nodes_and_position_agents_expose_models(tmp_path):
    s = _settings_with_models(tmp_path)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)

    nodes = {node["id"]: node for node in list_org(conn)["nodes"]}
    assert nodes["dsh"]["models"] == []
    assert nodes["boss"]["models"] == []

    pool = {agent["id"]: agent for agent in list_position_agents(conn)}
    assert pool["claude"]["models"] == [
        "workbuddy/minimax-m4",
        "workbuddy/deepseek-v4.1-flash",
    ]
    assert pool["dsh"]["models"] == []


def test_reseeding_replaces_a_changed_whitelist(tmp_path):
    s = _settings_with_models(tmp_path)
    conn = connect(s.db_path)
    init_db(conn)
    seed_org(conn, s)
    seed_org(conn, s)
    assert len(list_position_agents(conn)) == 2
    assert {
        agent["id"]: agent["models"] for agent in list_position_agents(conn)
    }["claude"] == ["workbuddy/minimax-m4", "workbuddy/deepseek-v4.1-flash"]


def test_seed_org_persists_dispatchable(tmp_path, fake_peer):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
[[agents]]
id = "claude"
name = "Claude Code"
kind = "agent"
protocol = "a2a"
endpoint = "{fake_peer.url}"
auth_type = "none"
position = false
dispatchable = false
""")
    settings = load_settings(cfg)
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    row = conn.execute(
        "SELECT dispatchable FROM agents WHERE id = 'claude'"
    ).fetchone()
    assert row["dispatchable"] == 0


def test_assignable_agents_include_non_position_executors(tmp_path, fake_peer):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
[[agents]]
id = "claude"
name = "Claude Code"
kind = "agent"
protocol = "a2a"
endpoint = "{fake_peer.url}"
auth_type = "none"
position = false
bindable = true
""")
    app = create_app(load_settings(cfg))
    conn = app.state.conn
    seed_org(conn, app.state.settings)
    ids = {row["id"] for row in list_assignable_agents(conn)}
    assert "claude" in ids


def test_assignable_agents_exclude_chat_only_positions(tmp_path, fake_peer):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
[[agents]]
id = "consultant-a"
name = "咨询官 · 项目 A"
kind = "agent"
protocol = "a2a"
endpoint = "{fake_peer.url}"
auth_type = "none"
dispatchable = false
""")
    app = create_app(load_settings(cfg))
    conn = app.state.conn
    seed_org(conn, app.state.settings)
    assert list_assignable_agents(conn) == []


async def test_assignable_agents_route_returns_the_dispatch_pool(
    tmp_path, fake_peer
):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
[[agents]]
id = "claude"
name = "Claude Code"
kind = "agent"
protocol = "a2a"
endpoint = "{fake_peer.url}"
auth_type = "none"
position = false
bindable = true
[[agents]]
id = "consultant-a"
name = "咨询官 · 项目 A"
kind = "agent"
protocol = "a2a"
endpoint = "{fake_peer.url}"
auth_type = "none"
dispatchable = false
""")
    app = create_app(load_settings(cfg))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    ) as client:
        await client.get("/")
        response = await client.get("/api/assignable-agents")
        assert response.status_code == 200
        assert [row["id"] for row in response.json()] == ["claude"]

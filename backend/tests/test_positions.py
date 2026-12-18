"""Position conversations: seeding, fixed CEO, binding, and chat turns."""

from __future__ import annotations

import asyncio
import json

import httpx

from app.config import load_settings
from app.main import create_app

ORIGIN = {"Origin": "http://127.0.0.1:7801"}


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    )


def _config(
    tmp_path,
    endpoint: str,
    *,
    timeout_seconds: int = 30,
    with_departments: bool = False,
):
    cfg = tmp_path / "config.toml"
    # In the two-level org, 项目负责人 hang off 项目 and the executors stop
    # being org positions (they are the application pool).
    lead_parent = "admin" if with_departments else "hermes"
    dsh_position = "position = false" if with_departments else ""
    departments = (
        f"""
[[agents]]
id = "admin"
name = "项目"
kind = "agent"
protocol = "none"
auth_type = "none"
parent_id = "hermes"
chattable = false
[[agents]]
id = "strategy"
name = "战略咨询部"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "hermes"
chattable = false
[[agents]]
id = "consultant-a"
name = "咨询官 · 项目 A"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "strategy"
dispatchable = false
[[agents]]
id = "qa"
name = "质量保障部"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "hermes"
chattable = false
[[agents]]
id = "risk"
name = "危险评定部"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "hermes"
chattable = false
entry = "approvals"
[[edges]]
from = "admin"
to = "lead-a"
label = "派发"
variant = "solid"
[[edges]]
from = "hermes"
to = "risk"
label = "派发"
variant = "solid"
"""
        if with_departments
        else ""
    )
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
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "boss"
timeout_seconds = {timeout_seconds}
bindable = true
[[agents]]
id = "lead-a"
name = "项目负责人 A"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "{lead_parent}"
timeout_seconds = {timeout_seconds}
default_agent = "claude"
[[agents]]
id = "dsh"
name = "DSH"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "lead-a"
timeout_seconds = {timeout_seconds}
bindable = true
{dsh_position}
[[agents]]
id = "claude"
name = "Claude Code"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
timeout_seconds = {timeout_seconds}
position = false
bindable = true
models = ["workbuddy/minimax-m4", "workbuddy/deepseek-v4.1-flash"]
[[edges]]
from = "boss"
to = "hermes"
label = "派发"
variant = "solid"
[[edges]]
from = "hermes"
to = "lead-a"
label = "派发"
variant = "solid"
[[edges]]
from = "lead-a"
to = "dsh"
label = "派发"
variant = "solid"
{departments}""")
    return load_settings(cfg)


async def _wait_turn(client, position_id: str, attempts: int = 200):
    chat = None
    for _ in range(attempts):
        response = await client.get(f"/api/positions/{position_id}")
        assert response.status_code == 200
        chat = response.json()
        if chat["turn"] is None or chat["turn"]["state"] != "working":
            return chat
        await asyncio.sleep(0.05)
    raise AssertionError("position turn did not finish")


async def test_positions_seeded_with_ceo_fixed(tmp_path, fake_peer):
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        response = await client.get("/api/positions")
        assert response.status_code == 200
        positions = {row["id"]: row for row in response.json()}
        assert set(positions) == {"hermes", "lead-a", "dsh"}
        assert positions["hermes"]["fixed"] is True
        assert positions["hermes"]["agent_id"] == "hermes"
        assert positions["lead-a"]["fixed"] is False
        assert positions["lead-a"]["agent_id"] == "claude"
        assert positions["lead-a"]["agent_name"] == "Claude Code"
        assert positions["lead-a"]["parent_id"] == "hermes"
        assert positions["dsh"]["agent_id"] == "dsh"

        # The registry exposes real agents only; org positions such as
        # lead-a are not candidates for rebinding.
        pool = await client.get("/api/position-agents")
        assert pool.status_code == 200
        pool_ids = {row["id"] for row in pool.json()}
        assert pool_ids == {"hermes", "claude", "dsh"}
        assert "lead-a" not in pool_ids

        # Humans are not positions.
        missing = await client.get("/api/positions/boss")
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "not_found"


async def test_position_chat_round_trip_keeps_context(tmp_path, fake_peer):
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        first = await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "第一条"},
        )
        assert first.status_code == 202
        assert first.json()["turn"]["state"] == "working"
        chat = await _wait_turn(client, "lead-a")
        assert chat["turn"]["state"] == "completed"
        assert chat["turn"]["error"] is None
        assert [message["role"] for message in chat["messages"]] == [
            "user",
            "agent",
        ]
        reply = json.loads(chat["messages"][1]["parts_json"])
        assert reply == [{"text": "completed"}]

        second = await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "第二条"},
        )
        assert second.status_code == 202
        chat = await _wait_turn(client, "lead-a")
        assert chat["turn"]["state"] == "completed"
        assert [message["role"] for message in chat["messages"]] == [
            "user",
            "agent",
            "user",
            "agent",
        ]

        sends = [
            request
            for request in fake_peer.requests
            if request["method"] == "SendMessage"
        ]
        assert len(sends) == 2
        assert sends[0]["contextId"] == sends[1]["contextId"]
        assert sends[0]["params"]["message"]["metadata"]["positionId"] == "lead-a"


async def test_position_agent_can_change_but_ceo_cannot(tmp_path, fake_peer):
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        changed = await client.patch(
            "/api/positions/lead-a/agent",
            headers=ORIGIN,
            json={"agent_id": "dsh"},
        )
        assert changed.status_code == 200
        assert changed.json()["agent_id"] == "dsh"
        assert changed.json()["fixed"] is False

        fixed = await client.patch(
            "/api/positions/hermes/agent",
            headers=ORIGIN,
            json={"agent_id": "dsh"},
        )
        assert fixed.status_code == 400
        assert fixed.json()["error"]["code"] == "fixed_position"

        invalid = await client.patch(
            "/api/positions/lead-a/agent",
            headers=ORIGIN,
            json={"agent_id": "boss"},
        )
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "invalid_agent"

        # Another position is not a bindable real agent.
        non_bindable = await client.patch(
            "/api/positions/lead-a/agent",
            headers=ORIGIN,
            json={"agent_id": "lead-a"},
        )
        assert non_bindable.status_code == 400
        assert non_bindable.json()["error"]["code"] == "invalid_agent"

        unknown = await client.patch(
            "/api/positions/nobody/agent",
            headers=ORIGIN,
            json={"agent_id": "dsh"},
        )
        assert unknown.status_code == 404


async def test_position_binding_survives_reseeding(tmp_path, fake_peer):
    settings = _config(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        await client.patch(
            "/api/positions/lead-a/agent",
            headers=ORIGIN,
            json={"agent_id": "dsh"},
        )

    from app.positions import list_positions, seed_positions

    conn = app.state.conn
    seed_positions(conn, settings)
    positions = {row["id"]: row for row in list_positions(conn)}
    assert positions["lead-a"]["agent_id"] == "dsh"
    assert positions["hermes"]["agent_id"] == "hermes"


async def test_legacy_self_binding_moves_to_default_agent(tmp_path, fake_peer):
    settings = _config(tmp_path, fake_peer.url)
    app = create_app(settings)
    conn = app.state.conn
    with conn:
        conn.execute(
            "UPDATE position_bindings SET agent_id = 'lead-a' "
            "WHERE position_id = 'lead-a'"
        )

    from app.positions import list_positions, seed_positions

    seed_positions(conn, settings)
    positions = {row["id"]: row for row in list_positions(conn)}
    assert positions["lead-a"]["agent_id"] == "claude"
    assert positions["lead-a"]["agent_name"] == "Claude Code"


async def test_busy_position_rejects_second_message(tmp_path, fake_peer):
    fake_peer.mode = "slow"
    app = create_app(
        _config(tmp_path, fake_peer.url, timeout_seconds=1)
    )
    async with _client(app) as client:
        await client.get("/")
        first = await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "慢慢来"},
        )
        assert first.status_code == 202
        second = await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "再来一条"},
        )
        assert second.status_code == 409
        assert second.json()["error"]["code"] == "busy"

        chat = await _wait_turn(client, "lead-a")
        assert chat["turn"]["state"] == "failed"
        assert "timeout" in (chat["turn"]["error"] or "")


# -- department positions: one conversation per project lead --------------


def _department_config(
    tmp_path,
    endpoint: str,
    *,
    timeout_seconds: int = 30,
    chat_leads: str = '["lead-a", "lead-b"]',
):
    """An org with a ``strategy`` department scoped to project leads."""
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
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "boss"
timeout_seconds = {timeout_seconds}
bindable = true
[[agents]]
id = "lead-a"
name = "项目负责人 A"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "hermes"
timeout_seconds = {timeout_seconds}
default_agent = "claude"
[[agents]]
id = "lead-b"
name = "项目负责人 B"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "hermes"
timeout_seconds = {timeout_seconds}
default_agent = "claude"
[[agents]]
id = "strategy"
name = "战略咨询部"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "hermes"
timeout_seconds = {timeout_seconds}
default_agent = "claude"
chat_leads = {chat_leads}
[[agents]]
id = "claude"
name = "Claude Code"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
timeout_seconds = {timeout_seconds}
position = false
bindable = true
models = ["workbuddy/minimax-m4", "workbuddy/deepseek-v4.1-flash"]
[[edges]]
from = "boss"
to = "hermes"
label = "派发"
variant = "solid"
[[edges]]
from = "hermes"
to = "lead-a"
label = "派发"
variant = "solid"
[[edges]]
from = "hermes"
to = "lead-b"
label = "派发"
variant = "solid"
[[edges]]
from = "hermes"
to = "strategy"
label = "管理"
variant = "solid"
""")
    return load_settings(cfg)


async def _wait_lead_turn(client, position_id: str, lead_id: str, attempts=200):
    chat = None
    for _ in range(attempts):
        response = await client.get(
            f"/api/positions/{position_id}", params={"lead_id": lead_id}
        )
        assert response.status_code == 200
        chat = response.json()
        if chat["turn"] is None or chat["turn"]["state"] != "working":
            return chat
        await asyncio.sleep(0.05)
    raise AssertionError("position turn did not finish")


async def test_department_lists_one_thread_per_project_lead(tmp_path, fake_peer):
    app = create_app(_department_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        response = await client.get("/api/positions")
        assert response.status_code == 200
        positions = {row["id"]: row for row in response.json()}
        assert positions["strategy"]["threads"] == [
            {"lead_id": "lead-a", "lead_name": "项目负责人 A"},
            {"lead_id": "lead-b", "lead_name": "项目负责人 B"},
        ]
        # Positions without ``chat_leads`` keep one shared conversation.
        assert positions["lead-a"]["threads"] == []
        assert positions["hermes"]["threads"] == []


async def test_department_threads_keep_separate_history_and_context(
    tmp_path, fake_peer
):
    app = create_app(_department_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        first = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={"text": "A 项目的问题", "lead_id": "lead-a"},
        )
        assert first.status_code == 202
        assert first.json()["turn"]["lead_id"] == "lead-a"
        chat_a = await _wait_lead_turn(client, "strategy", "lead-a")
        assert chat_a["lead_id"] == "lead-a"
        assert [json.loads(m["parts_json"])[0]["text"] for m in chat_a["messages"]] == [
            "A 项目的问题",
            "completed",
        ]

        second = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={"text": "B 项目的问题", "lead_id": "lead-b"},
        )
        assert second.status_code == 202
        chat_b = await _wait_lead_turn(client, "strategy", "lead-b")
        assert chat_b["lead_id"] == "lead-b"
        assert [json.loads(m["parts_json"])[0]["text"] for m in chat_b["messages"]] == [
            "B 项目的问题",
            "completed",
        ]

        # Lead A's thread is untouched by lead B's turn.
        again = await client.get(
            "/api/positions/strategy", params={"lead_id": "lead-a"}
        )
        assert [json.loads(m["parts_json"])[0]["text"] for m in again.json()["messages"]] == [
            "A 项目的问题",
            "completed",
        ]
        assert {m["lead_id"] for m in again.json()["messages"]} == {"lead-a"}

        # A third turn in lead A's thread resumes the same peer session.
        third = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={"text": "A 项目追问", "lead_id": "lead-a"},
        )
        assert third.status_code == 202
        chat_a2 = await _wait_lead_turn(client, "strategy", "lead-a")
        assert len(chat_a2["messages"]) == 4

        sends = [
            request
            for request in fake_peer.requests
            if request["method"] == "SendMessage"
        ]
        assert len(sends) == 3
        context_a = sends[0]["contextId"]
        context_b = sends[1]["contextId"]
        assert context_a != context_b
        assert sends[2]["contextId"] == context_a
        assert sends[0]["params"]["message"]["metadata"]["leadId"] == "lead-a"
        assert sends[1]["params"]["message"]["metadata"]["leadId"] == "lead-b"


async def test_department_thread_must_be_named(tmp_path, fake_peer):
    app = create_app(_department_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        # A read without a lead falls back to the first configured lead.
        default = await client.get("/api/positions/strategy")
        assert default.status_code == 200
        assert default.json()["lead_id"] == "lead-a"

        missing = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={"text": "发给谁"},
        )
        assert missing.status_code == 400
        assert missing.json()["error"]["code"] == "lead_required"

        unknown = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={"text": "发给不存在的负责人", "lead_id": "lead-z"},
        )
        assert unknown.status_code == 404
        assert unknown.json()["error"]["code"] == "unknown_lead"

        unknown_read = await client.get(
            "/api/positions/strategy", params={"lead_id": "lead-z"}
        )
        assert unknown_read.status_code == 404
        assert unknown_read.json()["error"]["code"] == "unknown_lead"

        # An unscoped position has no lead threads at all.
        stray = await client.get(
            "/api/positions/lead-a", params={"lead_id": "lead-b"}
        )
        assert stray.status_code == 404
        assert stray.json()["error"]["code"] == "unknown_lead"


async def test_department_leads_can_talk_at_the_same_time(tmp_path, fake_peer):
    fake_peer.mode = "slow"
    app = create_app(
        _department_config(tmp_path, fake_peer.url, timeout_seconds=1)
    )
    async with _client(app) as client:
        await client.get("/")
        first = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={"text": "A 在问", "lead_id": "lead-a"},
        )
        assert first.status_code == 202
        other = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={"text": "B 也在问", "lead_id": "lead-b"},
        )
        assert other.status_code == 202

        # The same lead cannot stack a second turn on a working thread.
        stacked = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={"text": "A 再问一句", "lead_id": "lead-a"},
        )
        assert stacked.status_code == 409
        assert stacked.json()["error"]["code"] == "busy"

        chat_a = await _wait_lead_turn(client, "strategy", "lead-a")
        chat_b = await _wait_lead_turn(client, "strategy", "lead-b")
        assert chat_a["turn"]["state"] == "failed"
        assert chat_b["turn"]["state"] == "failed"
        assert len(chat_a["messages"]) == 1
        assert len(chat_b["messages"]) == 1


async def test_legacy_department_history_moves_to_first_lead(tmp_path, fake_peer):
    settings = _department_config(tmp_path, fake_peer.url)
    app = create_app(settings)
    conn = app.state.conn
    with conn:
        conn.execute(
            """
            INSERT INTO position_messages(
                id, position_id, role, agent_id, parts_json, created_at
            ) VALUES ('legacy', 'strategy', 'user', NULL, ?, '2026-12-14T00:00:00Z')
            """,
            (json.dumps([{"text": "拆分之前的问题"}], ensure_ascii=False),),
        )

    from app.positions import seed_positions

    seed_positions(conn, settings)
    async with _client(app) as client:
        await client.get("/")
        first = await client.get(
            "/api/positions/strategy", params={"lead_id": "lead-a"}
        )
        assert first.status_code == 200
        assert [m["id"] for m in first.json()["messages"]] == ["legacy"]
        assert first.json()["messages"][0]["lead_id"] == "lead-a"

        second = await client.get(
            "/api/positions/strategy", params={"lead_id": "lead-b"}
        )
        assert second.json()["messages"] == []


async def test_adding_a_lead_keeps_existing_thread_contexts(tmp_path, fake_peer):
    settings = _department_config(
        tmp_path, fake_peer.url, chat_leads='["lead-a"]'
    )
    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        posted = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={"text": "A 的第一问", "lead_id": "lead-a"},
        )
        assert posted.status_code == 202
        await _wait_lead_turn(client, "strategy", "lead-a")

    widened = _department_config(
        tmp_path, fake_peer.url, chat_leads='["lead-a", "lead-b"]'
    )
    app = create_app(widened)
    async with _client(app) as client:
        await client.get("/")
        listing = await client.get("/api/positions")
        strategy = next(
            row for row in listing.json() if row["id"] == "strategy"
        )
        assert [thread["lead_id"] for thread in strategy["threads"]] == [
            "lead-a",
            "lead-b",
        ]

        kept = await client.get(
            "/api/positions/strategy", params={"lead_id": "lead-a"}
        )
        assert len(kept.json()["messages"]) == 2
        fresh = await client.get(
            "/api/positions/strategy", params={"lead_id": "lead-b"}
        )
        assert fresh.json()["messages"] == []

        posted = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={"text": "A 的第二问", "lead_id": "lead-a"},
        )
        assert posted.status_code == 202
        await _wait_lead_turn(client, "strategy", "lead-a")

        sends = [
            request
            for request in fake_peer.requests
            if request["method"] == "SendMessage"
        ]
        assert len(sends) == 2
        assert sends[0]["contextId"] == sends[1]["contextId"]


async def test_removing_a_lead_hides_its_thread(tmp_path, fake_peer):
    settings = _department_config(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        posted = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={"text": "B 的问题", "lead_id": "lead-b"},
        )
        assert posted.status_code == 202
        await _wait_lead_turn(client, "strategy", "lead-b")
        posted_a = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={"text": "A 的问题", "lead_id": "lead-a"},
        )
        assert posted_a.status_code == 202
        await _wait_lead_turn(client, "strategy", "lead-a")

    narrowed = _department_config(
        tmp_path, fake_peer.url, chat_leads='["lead-a"]'
    )
    app = create_app(narrowed)
    async with _client(app) as client:
        await client.get("/")
        listing = await client.get("/api/positions")
        strategy = next(
            row for row in listing.json() if row["id"] == "strategy"
        )
        assert [thread["lead_id"] for thread in strategy["threads"]] == ["lead-a"]

        hidden = await client.get(
            "/api/positions/strategy", params={"lead_id": "lead-b"}
        )
        assert hidden.status_code == 404
        assert hidden.json()["error"]["code"] == "unknown_lead"

        kept = await client.get(
            "/api/positions/strategy", params={"lead_id": "lead-a"}
        )
        assert len(kept.json()["messages"]) == 2


async def test_dropping_chat_leads_merges_threads_back(tmp_path, fake_peer):
    """A department that goes back to one conversation keeps its history."""
    settings = _department_config(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        for lead_id, text in (("lead-a", "A 的问题"), ("lead-b", "B 的问题")):
            posted = await client.post(
                "/api/positions/strategy/messages",
                headers=ORIGIN,
                json={"text": text, "lead_id": lead_id},
            )
            assert posted.status_code == 202
            await _wait_lead_turn(client, "strategy", lead_id)

    unscoped = _department_config(tmp_path, fake_peer.url, chat_leads="[]")
    app = create_app(unscoped)
    async with _client(app) as client:
        await client.get("/")
        listing = await client.get("/api/positions")
        strategy = next(
            row for row in listing.json() if row["id"] == "strategy"
        )
        assert strategy["threads"] == []

        merged = await client.get("/api/positions/strategy")
        assert merged.status_code == 200
        assert merged.json()["lead_id"] is None
        texts = [
            json.loads(m["parts_json"])[0]["text"]
            for m in merged.json()["messages"]
        ]
        assert sorted(texts) == sorted(
            ["A 的问题", "completed", "B 的问题", "completed"]
        )
        assert {m["lead_id"] for m in merged.json()["messages"]} == {None}

        # New turns land in the same merged conversation.
        posted = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={"text": "合并之后"},
        )
        assert posted.status_code == 202
        chat = await _wait_turn(client, "strategy")
        assert len(chat["messages"]) == 6


async def test_unscoped_position_reports_no_lead(tmp_path, fake_peer):
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        posted = await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "普通职位"},
        )
        assert posted.status_code == 202
        assert posted.json()["turn"]["lead_id"] is None
        chat = await _wait_turn(client, "lead-a")
        assert chat["lead_id"] is None
        assert [m["lead_id"] for m in chat["messages"]] == [None, None]


def _sends(fake_peer):
    return [
        request
        for request in fake_peer.requests
        if request["method"] == "SendMessage"
    ]


async def test_position_chat_sends_the_chosen_model(tmp_path, fake_peer):
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        posted = await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "用便宜的模型", "model": "workbuddy/deepseek-v4.1-flash"},
        )
        assert posted.status_code == 202
        chat = await _wait_turn(client, "lead-a")
        assert chat["turn"]["state"] == "completed"
        assert chat["turn"]["model"] == "workbuddy/deepseek-v4.1-flash"
        assert _sends(fake_peer)[0]["params"]["message"]["metadata"] == {
            "positionId": "lead-a",
            "leadId": None,
            "source": "position-chat",
            "model": "workbuddy/deepseek-v4.1-flash",
        }


async def test_position_chat_without_a_model_omits_it(tmp_path, fake_peer):
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        posted = await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "默认模型"},
        )
        assert posted.status_code == 202
        chat = await _wait_turn(client, "lead-a")
        assert chat["turn"]["state"] == "completed"
        assert chat["turn"]["model"] is None
        metadata = _sends(fake_peer)[0]["params"]["message"]["metadata"]
        assert "model" not in metadata


async def test_position_chat_rejects_a_model_outside_the_whitelist(
    tmp_path, fake_peer
):
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        rejected = await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "越权模型", "model": "nope/nope"},
        )
        assert rejected.status_code == 400
        assert rejected.json()["error"]["code"] == "invalid_model"
        blank = await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "空模型", "model": "  "},
        )
        assert blank.status_code == 400
        assert blank.json()["error"]["code"] == "invalid_model"
        # A rejected message leaves no trace in the conversation.
        chat = await client.get("/api/positions/lead-a")
        assert chat.json()["messages"] == []
        assert chat.json()["turn"] is None
        assert _sends(fake_peer) == []


async def test_position_chat_rejects_a_model_for_a_fixed_agent(
    tmp_path, fake_peer
):
    """DSH has no whitelist, so its position cannot be given a model."""
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        rejected = await client.post(
            "/api/positions/dsh/messages",
            headers=ORIGIN,
            json={"text": "指定模型", "model": "workbuddy/minimax-m4"},
        )
        assert rejected.status_code == 400
        assert rejected.json()["error"]["code"] == "invalid_model"
        assert _sends(fake_peer) == []


async def test_position_agents_expose_their_model_whitelists(
    tmp_path, fake_peer
):
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        pool = {
            row["id"]: row["models"]
            for row in (await client.get("/api/position-agents")).json()
        }
        assert pool == {
            "hermes": [],
            "dsh": [],
            "claude": [
                "workbuddy/minimax-m4",
                "workbuddy/deepseek-v4.1-flash",
            ],
        }


async def test_department_turn_keeps_its_own_model(tmp_path, fake_peer):
    app = create_app(_department_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        posted = await client.post(
            "/api/positions/strategy/messages",
            headers=ORIGIN,
            json={
                "text": "A 用便宜模型",
                "lead_id": "lead-a",
                "model": "workbuddy/deepseek-v4.1-flash",
            },
        )
        assert posted.status_code == 202
        chat = await _wait_lead_turn(client, "strategy", "lead-a")
        assert chat["turn"]["model"] == "workbuddy/deepseek-v4.1-flash"
        assert _sends(fake_peer)[0]["params"]["message"]["metadata"]["model"] == (
            "workbuddy/deepseek-v4.1-flash"
        )


async def test_position_tree_groups_departments_and_keeps_departmentless_entries(
    tmp_path, fake_peer
):
    app = create_app(_config(tmp_path, fake_peer.url, with_departments=True))
    async with _client(app) as client:
        await client.get("/")
        tree = (await client.get("/api/position-tree")).json()
        assert [row["id"] for row in tree["standalone"]] == ["hermes"]
        departments = {row["id"]: row for row in tree["departments"]}
        assert set(departments) == {"admin", "strategy", "qa", "risk"}
        assert departments["risk"]["entry"] == "approvals"
        assert departments["admin"]["entry"] is None
        assert [row["id"] for row in departments["admin"]["positions"]] == [
            "lead-a"
        ]
        assert departments["risk"]["positions"] == []


async def test_department_is_not_a_chat_position(tmp_path, fake_peer):
    app = create_app(_config(tmp_path, fake_peer.url, with_departments=True))
    async with _client(app) as client:
        await client.get("/")
        positions = {
            row["id"] for row in (await client.get("/api/positions")).json()
        }
        assert "risk" not in positions
        assert "lead-a" in positions
        for method, path in (
            ("get", "/api/positions/risk"),
            ("post", "/api/positions/risk/messages"),
        ):
            if method == "post":
                response = await client.post(
                    path, headers=ORIGIN, json={"text": "hi"}
                )
            else:
                response = await client.get(path)
            assert response.status_code == 400
            assert response.json()["error"]["code"] == "not_chattable"


async def test_chat_shows_the_summary_not_the_raw_json(tmp_path, fake_peer):
    fake_peer.reply_text = '{"summary": "这是给人看的回复", "references": []}'
    fake_peer.status_text = "这是给人看的回复"
    app = create_app(_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "你好"},
        )
        chat = await _wait_turn(client, "lead-a")
        reply = json.loads(chat["messages"][-1]["parts_json"])
        assert reply == [{"text": "这是给人看的回复"}]


async def test_only_the_ceo_binding_is_fixed(tmp_path, fake_peer):
    """The boss-facing CEO is pinned; every other position can be rebound.

    Project leads, consultants and verifiers belong to a project and must
    follow their card's application choice, so they are not fixed.
    """
    app = create_app(_config(tmp_path, fake_peer.url, with_departments=True))
    async with _client(app) as client:
        await client.get("/")
        positions = {
            row["id"]: row for row in (await client.get("/api/positions")).json()
        }
        assert positions["hermes"]["fixed"] is True
        assert positions["consultant-a"]["fixed"] is False
        assert positions["lead-a"]["fixed"] is False

        changed = await client.patch(
            "/api/positions/consultant-a/agent",
            headers=ORIGIN,
            json={"agent_id": "claude"},
        )
        assert changed.status_code == 200
        assert changed.json()["agent_id"] == "claude"

        fixed = await client.patch(
            "/api/positions/hermes/agent",
            headers=ORIGIN,
            json={"agent_id": "dsh"},
        )
        assert fixed.status_code == 400
        assert fixed.json()["error"]["code"] == "fixed_position"


async def test_default_choice_returns_a_position_to_its_default(tmp_path, fake_peer):
    """Every project post offers 默认: it rebinds to the configured default."""
    app = create_app(_config(tmp_path, fake_peer.url, with_departments=True))
    async with _client(app) as client:
        await client.get("/")
        positions = {
            row["id"]: row for row in (await client.get("/api/positions")).json()
        }
        lead = positions["lead-a"]
        assert lead["use_default"] is True
        assert lead["default_agent_id"] == "claude"

        # Pick an explicit app: the default flag clears.
        chosen = await client.patch(
            "/api/positions/lead-a/agent",
            headers=ORIGIN,
            json={"agent_id": "dsh"},
        )
        assert chosen.status_code == 200
        assert chosen.json()["agent_id"] == "dsh"
        assert chosen.json()["use_default"] is False

        # 默认: back to the configured default, with or without an id.
        restored = await client.patch(
            "/api/positions/lead-a/agent",
            headers=ORIGIN,
            json={"use_default": True},
        )
        assert restored.status_code == 200
        assert restored.json()["agent_id"] == "claude"
        assert restored.json()["use_default"] is True


async def test_default_choice_keeps_a_previously_bound_agent_as_explicit(
    tmp_path, fake_peer
):
    """An explicit binding never silently turns back into the default."""
    settings = _config(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        await client.patch(
            "/api/positions/lead-a/agent",
            headers=ORIGIN,
            json={"agent_id": "dsh"},
        )

    from app.positions import list_positions, seed_positions

    seed_positions(app.state.conn, settings)
    lead = {row["id"]: row for row in list_positions(app.state.conn)}["lead-a"]
    assert lead["agent_id"] == "dsh"
    assert lead["use_default"] is False


async def test_a_position_without_a_configured_default_falls_back_to_itself(
    tmp_path, fake_peer
):
    """咨询官/核验员 have no configured application: their 默认 is themselves.

    The card picker offers 默认 on every post, so a post whose config names
    no default application must still have a default to return to — the
    post's own bridge role.
    """
    app = create_app(_config(tmp_path, fake_peer.url, with_departments=True))
    async with _client(app) as client:
        await client.get("/")
        positions = {
            row["id"]: row for row in (await client.get("/api/positions")).json()
        }
        consultant = positions["consultant-a"]
        assert consultant["fixed"] is False
        assert consultant["use_default"] is True
        assert consultant["default_agent_id"] == "consultant-a"

        # Rebind to an explicit application, then 默认 returns to itself.
        chosen = await client.patch(
            "/api/positions/consultant-a/agent",
            headers=ORIGIN,
            json={"agent_id": "dsh"},
        )
        assert chosen.status_code == 200
        assert chosen.json()["agent_id"] == "dsh"

        restored = await client.patch(
            "/api/positions/consultant-a/agent",
            headers=ORIGIN,
            json={"use_default": True},
        )
        assert restored.status_code == 200
        assert restored.json()["agent_id"] == "consultant-a"
        assert restored.json()["use_default"] is True

"""Permission requests raised from a position conversation."""

from __future__ import annotations

import asyncio
import json

import httpx

from app.config import load_settings
from app.db import connect, init_db
from app.events import EventBus
from app.main import create_app
from app.org import seed_org
from app.permissions import (
    PERMISSION_MARKER,
    create_permission_request,
    describe_ignored,
    extract_permission_request,
    get_permission,
    list_permissions,
    recover_permissions,
    rule_on_permission,
)
from app.positions import seed_positions

ORIGIN = {"Origin": "http://127.0.0.1:7801"}


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7801"
    )


def _position_config(tmp_path, endpoint: str, *, timeout_seconds: int = 30):
    """A chat position plus the 危险评定部 ruling endpoint."""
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
id = "risk"
name = "危险评定部"
kind = "agent"
protocol = "a2a"
endpoint = "{endpoint}"
auth_type = "none"
parent_id = "hermes"
timeout_seconds = {timeout_seconds}
chattable = false
entry = "approvals"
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
to = "risk"
label = "派发"
variant = "solid"
""")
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


def _artifact(payload: dict) -> dict:
    return {
        "artifactId": "a1",
        "parts": [{"text": json.dumps(payload, ensure_ascii=False)}],
    }


def test_extracts_permission_request_from_artifact_json():
    artifacts = [
        _artifact(
            {
                "summary": "我需要写文件才能继续。",
                "permission_request": {
                    "permission": "写入 /tmp/out.json",
                    "reason": "要保存中间结果",
                    "scope": "仅该文件",
                },
            }
        )
    ]
    text, request = extract_permission_request(artifacts, "我需要写文件才能继续。")
    assert text == "我需要写文件才能继续。"
    assert request == {
        "permission": "写入 /tmp/out.json",
        "reason": "要保存中间结果",
        "scope": "仅该文件",
    }


def test_ignores_extra_requests_and_reports_how_many():
    artifacts = [
        _artifact(
            {
                "summary": "第一件",
                "permission_request": {"permission": "A", "reason": "r1"},
            }
        )
    ]
    text, request = extract_permission_request(
        artifacts,
        "第一件\n" + PERMISSION_MARKER + ' {"permission": "B", "reason": "r2"}',
    )
    assert request == {"permission": "A", "reason": "r1", "scope": ""}
    assert text == f"第一件\n{describe_ignored(1)}"


def test_extracts_text_marker_for_peers_without_a_schema():
    text, request = extract_permission_request(
        [],
        "需要联网查资料。\n"
        + PERMISSION_MARKER
        + ' {"permission": "联网", "reason": "查文档"}',
    )
    assert request == {"permission": "联网", "reason": "查文档", "scope": ""}
    assert text == "需要联网查资料。"


def test_returns_none_when_no_request_is_made():
    text, request = extract_permission_request([], "普通的回答")
    assert request is None
    assert text == "普通的回答"


async def test_permission_request_is_stripped_from_the_chat_bubble(
    tmp_path, fake_peer
):
    fake_peer.reply_text = json.dumps(
        {
            "summary": "要改文件，需要权限。",
            "permission_request": {
                "permission": "写入仓库",
                "reason": "生成报告",
            },
        },
        ensure_ascii=False,
    )
    fake_peer.status_text = "要改文件，需要权限。"
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "写个报告"},
        )
        chat = await _wait_turn(client, "lead-a")
        reply = json.loads(chat["messages"][-1]["parts_json"])
        assert reply == [{"text": "要改文件，需要权限。"}]


def test_create_and_list_permissions(tmp_path, fake_peer):
    settings = _position_config(tmp_path, fake_peer.url)
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    seed_positions(conn, settings)
    bus = EventBus()
    created = create_permission_request(
        conn,
        bus,
        "lead-a",
        None,
        "claude",
        {"permission": "写入仓库", "reason": "生成报告", "scope": ""},
    )
    assert created["status"] == "pending"
    assert created["risk_level"] is None
    rows = list_permissions(conn, status="pending")
    assert [row["id"] for row in rows] == [created["id"]]
    assert rows[0]["position_name"] == "项目负责人 A"
    assert rows[0]["permission"] == "写入仓库"


async def test_pending_permission_locks_the_thread(tmp_path, fake_peer):
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "写入", "reason": "需要"},
        )
        blocked = await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "再来一句"},
        )
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "busy"
        assert "权限申请" in blocked.json()["error"]["message"]


async def test_permissions_route_filters_by_status(tmp_path, fake_peer):
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        created = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "写入仓库", "reason": "生成报告"},
        )
        response = await client.get("/api/permissions?status=pending")
        assert response.status_code == 200
        rows = response.json()
        assert [row["id"] for row in rows] == [created["id"]]
        assert rows[0]["permission"] == "写入仓库"
        assert rows[0]["position_name"] == "项目负责人 A"
        empty = await client.get("/api/permissions?status=approved")
        assert empty.json() == []


async def test_approving_a_pending_permission_continues_the_conversation(
    tmp_path, fake_peer
):
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "写入仓库", "reason": "生成报告"},
        )
        response = await client.post(
            f"/api/permissions/{permission['id']}/decision",
            headers=ORIGIN,
            json={"approve": True, "note": "只改 docs/"},
        )
        assert response.status_code == 202
        chat = await _wait_turn(client, "lead-a")
        assert chat["turn"]["state"] == "completed"
        last_user = [
            message
            for message in chat["messages"]
            if message["role"] == "user"
        ][-1]
        text = json.loads(last_user["parts_json"])[0]["text"]
        assert "[老板批准]" in text
        assert "写入仓库" in text
        assert "只改 docs/" in text
        rows = list_permissions(app.state.conn, status="approved")
        assert len(rows) == 1


async def test_decision_is_accepted_before_the_ruling_finishes(tmp_path, fake_peer):
    """Review Focus 1: 裁定中也能批，卡片记「未经裁定」。"""
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "联网", "reason": "查文档"},
        )
        assert permission["risk_level"] is None
        response = await client.post(
            f"/api/permissions/{permission['id']}/decision",
            headers=ORIGIN,
            json={"approve": True},
        )
        assert response.status_code == 202
        row = get_permission(app.state.conn, permission["id"])
        assert row["status"] == "approved"
        assert row["decided_by"] == "boss"
        assert row["decision_text"] == "未经裁定，老板直接批准"


async def test_failed_continuation_can_be_resent(tmp_path, fake_peer):
    """Review Focus 2: 续接失败可见、可重发、决定不回滚。"""
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "写入", "reason": "生成"},
        )
        await client.post(
            f"/api/permissions/{permission['id']}/decision",
            headers=ORIGIN,
            json={"approve": True},
        )
        await _wait_turn(client, "lead-a")
        with app.state.conn:
            app.state.conn.execute(
                "UPDATE position_permissions SET continuation_state = 'failed',"
                " continuation_error = '桥已停止。' WHERE id = ?",
                (permission["id"],),
            )
        resent = await client.post(
            f"/api/permissions/{permission['id']}/decision",
            headers=ORIGIN,
            json={"approve": True, "resend": True},
        )
        assert resent.status_code == 202
        row = get_permission(app.state.conn, permission["id"])
        assert row["status"] == "approved"


async def test_low_risk_is_auto_approved_and_the_conversation_continues(
    tmp_path, fake_peer
):
    risk_payload = {
        "summary": "只读操作",
        "level": "low",
        "needs_human": False,
        "reason": "读取公开文档",
        "permissions": ["读取"],
        "consequences": "几乎没有影响",
        "open_questions": [],
    }
    fake_peer.queue = ["completed", "completed"]
    fake_peer.reply_text = json.dumps(risk_payload, ensure_ascii=False)
    fake_peer.status_text = "只读操作"
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "读取文档", "reason": "确认接口"},
        )
        await rule_on_permission(
            app.state.conn, app.state.settings, app.state.bus, permission["id"]
        )
        row = get_permission(app.state.conn, permission["id"])
        assert row["status"] == "auto_approved"
        assert row["risk_level"] == "low"
        chat = await _wait_turn(client, "lead-a")
        assert chat["turn"]["state"] == "completed"
        texts = [
            json.loads(message["parts_json"])[0]["text"]
            for message in chat["messages"]
            if message["role"] == "user"
        ]
        assert any("低危自动批准" in text for text in texts)


async def test_medium_risk_stays_pending_with_the_three_facts(tmp_path, fake_peer):
    fake_peer.reply_text = json.dumps(
        {
            "summary": "要改文件",
            "level": "medium",
            "needs_human": True,
            "reason": "写入仓库",
            "permissions": ["写入"],
            "consequences": "可能覆盖已有内容",
            "open_questions": [],
        },
        ensure_ascii=False,
    )
    fake_peer.status_text = "要改文件"
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "写入仓库", "reason": "生成报告"},
        )
        await rule_on_permission(
            app.state.conn, app.state.settings, app.state.bus, permission["id"]
        )
        row = get_permission(app.state.conn, permission["id"])
        assert row["status"] == "pending"
        assert row["risk_level"] == "medium"
        assert row["consequences"] == "可能覆盖已有内容"


async def test_ruling_failure_becomes_unknown_risk(tmp_path, fake_peer):
    fake_peer.reply_text = "不是 JSON"
    fake_peer.status_text = "不是 JSON"
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "写入", "reason": "生成"},
        )
        await rule_on_permission(
            app.state.conn, app.state.settings, app.state.bus, permission["id"]
        )
        row = get_permission(app.state.conn, permission["id"])
        assert row["status"] == "pending"
        assert row["risk_level"] == "unknown"


def test_recover_permissions_settles_interrupted_rows(tmp_path, fake_peer):
    """Review Focus 3: 重启后卡片仍可批。"""
    settings = _position_config(tmp_path, fake_peer.url)
    conn = connect(settings.db_path)
    init_db(conn)
    seed_org(conn, settings)
    seed_positions(conn, settings)
    bus = EventBus()
    ruling = create_permission_request(
        conn, bus, "lead-a", None, "claude", {"permission": "A", "reason": "r"}
    )
    sending = create_permission_request(
        conn, bus, "lead-a", None, "claude", {"permission": "B", "reason": "r"}
    )
    with conn:
        conn.execute(
            "UPDATE position_permissions SET continuation_state = 'pending'"
            " WHERE id = ?",
            (sending["id"],),
        )
    assert recover_permissions(conn) == 2
    assert get_permission(conn, ruling["id"])["risk_level"] == "unknown"
    assert get_permission(conn, sending["id"])["continuation_state"] == "failed"


async def test_chat_turn_creates_and_rules_the_permission(tmp_path, fake_peer):
    """A reply carrying a request becomes a record and reaches 危险评定部."""
    fake_peer.queue = ["completed", "completed"]
    chat_reply = {
        "summary": "要改文件，需要权限。",
        "permission_request": {"permission": "写入仓库", "reason": "生成报告"},
    }
    risk_reply = {
        "summary": "要改文件",
        "level": "medium",
        "needs_human": True,
        "reason": "写入仓库",
        "permissions": ["写入"],
        "consequences": "可能覆盖已有内容",
        "open_questions": [],
    }
    replies = [
        json.dumps(chat_reply, ensure_ascii=False),
        json.dumps(risk_reply, ensure_ascii=False),
    ]
    fake_peer.reply_texts = list(replies)
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        await client.post(
            "/api/positions/lead-a/messages",
            headers=ORIGIN,
            json={"text": "写个报告"},
        )
        chat = await _wait_turn(client, "lead-a")
        assert chat["turn"]["state"] == "completed"
        for _ in range(200):
            rows = list_permissions(app.state.conn, position_id="lead-a")
            if rows and rows[-1]["risk_level"] is not None:
                break
            await asyncio.sleep(0.05)
        rows = list_permissions(app.state.conn, position_id="lead-a")
        assert len(rows) == 1
        assert rows[0]["permission"] == "写入仓库"
        assert rows[0]["risk_level"] == "medium"
        assert rows[0]["status"] == "pending"


async def test_ruling_never_overwrites_a_decision_made_while_it_ran(
    tmp_path, fake_peer, monkeypatch
):
    """Review Focus 1, the hard case: the boss decides *during* the ruling.

    The ruling's write must not resurrect a decided request, and a rejection
    must never be turned into a low-risk auto-approval.
    """
    from app import permissions as permissions_module

    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "删除生产库", "reason": "清理"},
        )

        release = asyncio.Event()
        ruling_started = asyncio.Event()

        async def slow_ruling(settings, agent, row):
            ruling_started.set()
            await release.wait()
            return {
                "level": "low",
                "reason": "只读",
                "consequences": "无",
                "permissions": ["删除生产库"],
                "needs_human": False,
                "summary": "低危",
            }

        monkeypatch.setattr(permissions_module, "_ask_risk", slow_ruling)
        ruling = asyncio.create_task(
            rule_on_permission(
                app.state.conn, app.state.settings, app.state.bus, permission["id"]
            )
        )
        await asyncio.wait_for(ruling_started.wait(), timeout=5)

        response = await client.post(
            f"/api/permissions/{permission['id']}/decision",
            headers=ORIGIN,
            json={"approve": False},
        )
        assert response.status_code == 202

        release.set()
        await asyncio.wait_for(ruling, timeout=5)

        row = get_permission(app.state.conn, permission["id"])
        # The rejection stands; the late ruling only annotates it.
        assert row["status"] == "rejected"
        assert row["decided_by"] == "boss"
        assert row["risk_level"] == "low"
        chat = await _wait_turn(client, "lead-a")
        texts = [
            json.loads(message["parts_json"])[0]["text"]
            for message in chat["messages"]
        ]
        assert not any("低危自动批准" in text for text in texts)
        assert any("[老板不批准]" in text for text in texts)


async def test_ruling_does_not_resurrect_an_approval(tmp_path, fake_peer, monkeypatch):
    """An approval made mid-ruling stays approved and continues exactly once."""
    from app import permissions as permissions_module

    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "写入仓库", "reason": "生成报告"},
        )
        release = asyncio.Event()
        started = asyncio.Event()

        async def slow_ruling(settings, agent, row):
            started.set()
            await release.wait()
            return {
                "level": "medium",
                "reason": "会改文件",
                "consequences": "可能覆盖文档",
                "permissions": ["写入仓库"],
                "needs_human": True,
                "summary": "中危",
            }

        monkeypatch.setattr(permissions_module, "_ask_risk", slow_ruling)
        ruling = asyncio.create_task(
            rule_on_permission(
                app.state.conn, app.state.settings, app.state.bus, permission["id"]
            )
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        await client.post(
            f"/api/permissions/{permission['id']}/decision",
            headers=ORIGIN,
            json={"approve": True},
        )
        release.set()
        await asyncio.wait_for(ruling, timeout=5)

        row = get_permission(app.state.conn, permission["id"])
        assert row["status"] == "approved"
        assert row["decided_by"] == "boss"
        assert row["risk_level"] == "medium"
        chat = await _wait_turn(client, "lead-a")
        approvals = [
            text
            for text in (
                json.loads(message["parts_json"])[0]["text"]
                for message in chat["messages"]
            )
            if "[老板批准]" in text
        ]
        assert len(approvals) == 1


async def test_auto_approval_that_hits_a_busy_thread_is_marked_failed(
    tmp_path, fake_peer
):
    """Review Focus: an auto-approval whose continuation cannot start is visible.

    The row must not stay ``auto_approved`` with no continuation state — L2
    would filter it out and the boss would never learn the approval never
    reached the conversation.
    """
    from app import permissions as permissions_module

    risk_payload = {
        "summary": "只读操作",
        "level": "low",
        "reason": "只是读文档",
        "consequences": "无",
        "permissions": ["读文档"],
        "needs_human": False,
    }
    fake_peer.reply_texts = [json.dumps(risk_payload, ensure_ascii=False)]
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "读文档", "reason": "总结"},
        )
        # Someone else's turn is in flight on this conversation line.
        with app.state.conn:
            app.state.conn.execute(
                "INSERT INTO position_turns(id, position_id, lead_id,"
                " agent_id, model, state, error, created_at, updated_at)"
                " VALUES ('busy-turn', 'lead-a', NULL, 'claude', NULL,"
                " 'working', NULL, ?, ?)",
                ("2026-12-16T00:00:00Z", "2026-12-16T00:00:00Z"),
            )
        await rule_on_permission(
            app.state.conn, app.state.settings, app.state.bus, permission["id"]
        )
        row = get_permission(app.state.conn, permission["id"])
        assert row["status"] == "auto_approved"
        assert row["continuation_state"] == "failed"
        assert row["continuation_error"]


async def test_auto_approval_failure_leaves_a_system_message(tmp_path, fake_peer):
    """The chat says the auto-approval never arrived, signed by 系统."""
    risk_payload = {
        "summary": "只读",
        "level": "low",
        "reason": "只读",
        "consequences": "无",
        "permissions": ["读文档"],
        "needs_human": False,
    }
    fake_peer.reply_texts = [json.dumps(risk_payload, ensure_ascii=False)]
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "读文档", "reason": "总结"},
        )
        with app.state.conn:
            app.state.conn.execute(
                "INSERT INTO position_turns(id, position_id, lead_id,"
                " agent_id, model, state, error, created_at, updated_at)"
                " VALUES ('busy-turn', 'lead-a', NULL, 'claude', NULL,"
                " 'working', NULL, ?, ?)",
                ("2026-12-16T00:00:00Z", "2026-12-16T00:00:00Z"),
            )
        await rule_on_permission(
            app.state.conn, app.state.settings, app.state.bus, permission["id"]
        )
        rows = app.state.conn.execute(
            "SELECT role, agent_id, parts_json FROM position_messages"
            " WHERE position_id = 'lead-a'"
        ).fetchall()
        system_messages = [
            json.loads(row["parts_json"])[0]["text"]
            for row in rows
            if row["role"] == "agent" and row["agent_id"] is None
        ]
        assert len(system_messages) == 1
        assert "自动批准" in system_messages[0]


async def test_an_auto_approved_failure_can_be_resent(tmp_path, fake_peer):
    """An auto-approved row whose continuation failed offers 重发, so accept it."""
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "读文档", "reason": "总结"},
        )
        with app.state.conn:
            app.state.conn.execute(
                "UPDATE position_permissions SET status = 'auto_approved',"
                " decided_by = 'auto', risk_level = 'low',"
                " continuation_state = 'failed',"
                " continuation_error = '对话忙。' WHERE id = ?",
                (permission["id"],),
            )
        response = await client.post(
            f"/api/permissions/{permission['id']}/decision",
            headers=ORIGIN,
            json={"approve": True, "resend": True},
        )
        assert response.status_code == 202
        row = get_permission(app.state.conn, permission["id"])
        assert row["continuation_state"] in ("pending", "sent")


async def test_pre_ruling_rejection_is_not_worded_as_an_approval(
    tmp_path, fake_peer
):
    """A rejection made before the ruling must not tell the agent it was approved."""
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "写入仓库", "reason": "生成报告"},
        )
        await client.post(
            f"/api/permissions/{permission['id']}/decision",
            headers=ORIGIN,
            json={"approve": False},
        )
        chat = await _wait_turn(client, "lead-a")
        texts = [
            json.loads(message["parts_json"])[0]["text"]
            for message in chat["messages"]
        ]
        rejection = next(text for text in texts if "[老板不批准]" in text)
        assert "批准" not in rejection.split("[老板不批准]")[1].replace(
            "不批准", ""
        )
        assert "未经裁定" in rejection


async def test_an_overlong_note_is_rejected_with_400(tmp_path, fake_peer):
    """A note past the message limit is the boss's input error, not a 500."""
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "写入", "reason": "生成"},
        )
        response = await client.post(
            f"/api/permissions/{permission['id']}/decision",
            headers=ORIGIN,
            json={"approve": True, "note": "长" * 25_000},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_note"
        row = get_permission(app.state.conn, permission["id"])
        assert row["status"] == "pending"


async def test_decision_on_a_busy_thread_is_kept_and_resendable(tmp_path, fake_peer):
    """A decision that cannot start its turn keeps the decision and says so."""
    app = create_app(_position_config(tmp_path, fake_peer.url))
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "写入", "reason": "生成"},
        )
        with app.state.conn:
            app.state.conn.execute(
                "INSERT INTO position_turns(id, position_id, lead_id,"
                " agent_id, model, state, error, created_at, updated_at)"
                " VALUES ('busy-turn', 'lead-a', NULL, 'claude', NULL,"
                " 'working', NULL, ?, ?)",
                ("2026-12-16T00:00:00Z", "2026-12-16T00:00:00Z"),
            )
        response = await client.post(
            f"/api/permissions/{permission['id']}/decision",
            headers=ORIGIN,
            json={"approve": True},
        )
        assert response.status_code == 202
        row = get_permission(app.state.conn, permission["id"])
        assert row["status"] == "approved"
        assert row["decided_by"] == "boss"
        assert row["continuation_state"] == "failed"
        assert row["continuation_error"]


# --- 3 分钟倒计时与超时拒绝 ----------------------------------------------


def _expire_row(conn, permission_id: str) -> None:
    """Back-date a pending row so the next sweep must settle it."""
    with conn:
        conn.execute(
            "UPDATE position_permissions SET expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00Z", permission_id),
        )


def test_a_new_request_carries_a_deadline(tmp_path, fake_peer):
    settings = _position_config(tmp_path, fake_peer.url)
    app = create_app(settings)
    create_permission_request(
        app.state.conn,
        app.state.bus,
        "lead-a",
        None,
        "claude",
        {"permission": "写入", "reason": "生成"},
    )
    rows = list_permissions(app.state.conn, status="pending")
    assert len(rows) == 1
    expires_at = rows[0]["expires_at"]
    assert expires_at is not None
    # The deadline is in the future, and it is the configured window.
    from app.db import now_iso

    assert expires_at > now_iso()
    assert rows[0]["deadline_seconds"] == 180


async def test_a_pending_request_expires_into_a_rejection(tmp_path, fake_peer):
    """超时未批 = 拒绝：记录标 expired，对话收到拒绝回执，卡片退出 L2。"""
    settings = _position_config(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "写入", "reason": "生成"},
        )
        _expire_row(app.state.conn, permission["id"])
        from app.permissions import sweep_expired_permissions

        settled = await sweep_expired_permissions(
            app.state.conn, app.state.settings, app.state.bus
        )
        assert settled == 1
        row = get_permission(app.state.conn, permission["id"])
        assert row["status"] == "expired"
        assert row["decided_by"] == "timeout"
        chat = await _wait_turn(client, "lead-a")
        last_user = [
            message for message in chat["messages"] if message["role"] == "user"
        ][-1]
        text = json.loads(last_user["parts_json"])[0]["text"]
        assert "[超时未批]" in text
        assert "写入" in text
        # Only pending rows are the card list; the expired one is gone.
        assert list_permissions(app.state.conn, status="pending") == []


async def test_sweep_never_touches_a_decided_request(tmp_path, fake_peer):
    settings = _position_config(tmp_path, fake_peer.url)
    app = create_app(settings)
    async with _client(app) as client:
        await client.get("/")
        permission = create_permission_request(
            app.state.conn,
            app.state.bus,
            "lead-a",
            None,
            "claude",
            {"permission": "写入", "reason": "生成"},
        )
        # The boss decides first; the sweep then back-dates nothing.
        with app.state.conn:
            app.state.conn.execute(
                "UPDATE position_permissions SET status='approved',"
                " decided_by='boss' WHERE id = ?",
                (permission["id"],),
            )
        _expire_row(app.state.conn, permission["id"])
        from app.permissions import sweep_expired_permissions

        settled = await sweep_expired_permissions(
            app.state.conn, app.state.settings, app.state.bus
        )
        assert settled == 0
        row = get_permission(app.state.conn, permission["id"])
        assert row["status"] == "approved"


def test_deadline_is_configurable(tmp_path, fake_peer):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[server]
host = "127.0.0.1"
port = 7801
[storage]
data_dir = "{tmp_path / 'data'}"
[permissions]
deadline_seconds = 45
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
endpoint = "{fake_peer.url}"
auth_type = "none"
parent_id = "boss"
timeout_seconds = 30
bindable = true
[[agents]]
id = "lead-a"
name = "项目负责人 A"
kind = "agent"
protocol = "a2a"
endpoint = "{fake_peer.url}"
auth_type = "none"
parent_id = "hermes"
timeout_seconds = 30
default_agent = "claude"
[[agents]]
id = "claude"
name = "Claude Code"
kind = "agent"
protocol = "a2a"
endpoint = "{fake_peer.url}"
auth_type = "none"
timeout_seconds = 30
position = false
bindable = true
""")
    settings = load_settings(cfg)
    app = create_app(settings)
    create_permission_request(
        app.state.conn,
        app.state.bus,
        "lead-a",
        None,
        "claude",
        {"permission": "写入", "reason": "生成"},
        deadline_seconds=settings.permission_deadline_seconds,
    )
    rows = list_permissions(app.state.conn, status="pending")
    assert rows[0]["deadline_seconds"] == 45

"""Position conversations: one persistent chat per org position.

A position is an ``agent`` node in the organization.  Its binding decides which
configured agent answers the conversation.  The CEO (a direct agent report of
a human) is fixed to its own agent; every other position may point at another
configured A2A agent.  History and context are keyed by position, so changing
the bound agent does not move earlier messages.

A department position may name project leads in ``chat_leads``.  It then keeps
one separate conversation per lead, each with its own A2A context, so lead A's
consultation never bleeds into lead B's.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import uuid
from typing import Any

from .a2a_client import A2AClient, A2AError, A2AResult, rpc_url
from .config import Settings
from .db import now_iso
from .events import EventBus
from .models import (
    PositionChatOut,
    PositionMessageOut,
    PositionOut,
    PositionThreadOut,
    PositionTurnOut,
)

logger = logging.getLogger("superagent")

CHAT_POLL_SECONDS = 1.5
POSITION_MESSAGE_LIMIT = 200
MAX_MESSAGE_LENGTH = 20_000
MAX_ERROR_LENGTH = 1_000

_POSITION_AGENT_COLUMNS = """
id, name, kind, protocol, endpoint, auth_type, auth_ref,
timeout_seconds, card_json, status, bindable, models_json
"""

_POSITION_SELECT = f"""
SELECT a.id, a.name, a.parent_id, a.status,
       b.agent_id, b.fixed, b.use_default,
       ba.name AS agent_name, ba.status AS agent_status
FROM agents a
JOIN position_bindings b ON b.position_id = a.id
LEFT JOIN agents ba ON ba.id = b.agent_id
WHERE a.kind = 'agent' AND a.is_position = 1
"""

# Strong references to fire-and-forget chat turns.  The event loop only keeps
# weak references, so without this a turn could be collected mid-flight.
_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()


class PositionNotFound(LookupError):
    """Raised when the requested position is not an agent in the org."""


class NotChattable(LookupError):
    """Raised when a department heading is treated as a conversation."""

    def __init__(self, position_id: str) -> None:
        super().__init__(f"{position_id} 是部门标题，不能对话。")
        self.position_id = position_id


class FixedPosition(Exception):
    """Raised when a caller tries to change the fixed CEO binding."""


class InvalidPositionAgent(Exception):
    """Raised when a binding target cannot serve A2A messages."""


class PositionBusy(Exception):
    """Raised when a position already has a turn in flight."""


class UnknownLead(LookupError):
    """Raised when a lead does not belong to a position's conversation."""


class LeadRequired(ValueError):
    """Raised when a lead-scoped position is addressed without a lead."""


class PositionValidationError(Exception):
    """Raised when a chat message is empty or too long."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _agent_row(
    conn: sqlite3.Connection, agent_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT {_POSITION_AGENT_COLUMNS} FROM agents WHERE id = ?",
        (agent_id,),
    ).fetchone()


def _binding_row(
    conn: sqlite3.Connection, position_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT position_id, agent_id, fixed, context_id FROM position_bindings "
        "WHERE position_id = ?",
        (position_id,),
    ).fetchone()


def _thread_rows(
    conn: sqlite3.Connection, position_id: str
) -> list[sqlite3.Row]:
    """Return the lead threads of *position_id* in configuration order."""
    return conn.execute(
        """
        SELECT t.lead_id, a.name AS lead_name
        FROM position_threads t
        LEFT JOIN agents a ON a.id = t.lead_id
        WHERE t.position_id = ?
        ORDER BY t.rowid
        """,
        (position_id,),
    ).fetchall()


def _default_agent_id(
    conn: sqlite3.Connection, position_id: str
) -> str | None:
    """Return the configured default application of a position, if any.

    ``seed_positions`` records it on the binding; reading it back needs no
    config access.
    """
    row = conn.execute(
        "SELECT default_agent_id FROM position_bindings WHERE position_id = ?",
        (position_id,),
    ).fetchone()
    if row is None:
        return None
    return row["default_agent_id"]


def _use_default(
    conn: sqlite3.Connection, row: sqlite3.Row
) -> bool:
    """Whether the binding follows the configured default.

    New columns are read defensively so old databases with a hand-applied
    schema keep working.
    """
    try:
        return bool(row["use_default"])
    except (IndexError, KeyError):
        return False


def _position_dict(
    conn: sqlite3.Connection, row: sqlite3.Row
) -> dict[str, Any]:
    return PositionOut(
        id=row["id"],
        name=row["name"],
        parent_id=row["parent_id"],
        fixed=bool(row["fixed"]),
        agent_id=row["agent_id"],
        agent_name=row["agent_name"],
        use_default=_use_default(conn, row),
        default_agent_id=_default_agent_id(conn, row["id"]),
        agent_status=row["agent_status"] or "unknown",
        status=row["status"],
        threads=[
            PositionThreadOut(
                lead_id=thread["lead_id"],
                lead_name=thread["lead_name"],
            )
            for thread in _thread_rows(conn, row["id"])
        ],
    ).model_dump()


def _message_dict(row: sqlite3.Row) -> dict[str, Any]:
    return PositionMessageOut(
        id=row["id"],
        position_id=row["position_id"],
        lead_id=row["lead_id"],
        role=row["role"],
        agent_id=row["agent_id"],
        parts_json=row["parts_json"],
        created_at=row["created_at"],
    ).model_dump()


def _turn_dict(row: sqlite3.Row) -> dict[str, Any]:
    return PositionTurnOut(
        id=row["id"],
        position_id=row["position_id"],
        lead_id=row["lead_id"],
        agent_id=row["agent_id"],
        model=row["model"],
        state=row["state"],
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    ).model_dump()


def _seed_threads(
    conn: sqlite3.Connection,
    position_id: str,
    lead_ids: tuple[str, ...],
    now: str,
) -> None:
    """Reconcile a position's lead threads with its configured leads.

    New leads get a fresh context; existing ones keep theirs.  Threads for
    leads that left the configuration are dropped (their messages stay in the
    table).  Rows written before the split are adopted by the first lead.  A
    position that drops ``chat_leads`` altogether merges every thread back
    into its single conversation, so no history disappears from the page.
    """
    if not lead_ids:
        conn.execute(
            "DELETE FROM position_threads WHERE position_id = ?", (position_id,)
        )
        for table in ("position_messages", "position_turns"):
            conn.execute(
                f"UPDATE {table} SET lead_id = NULL "
                "WHERE position_id = ? AND lead_id IS NOT NULL",
                (position_id,),
            )
        return
    existing = {
        row["lead_id"]
        for row in conn.execute(
            "SELECT lead_id FROM position_threads WHERE position_id = ?",
            (position_id,),
        )
    }
    for lead_id in lead_ids:
        if lead_id in existing:
            continue
        conn.execute(
            """
            INSERT INTO position_threads(
                position_id, lead_id, context_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (position_id, lead_id, str(uuid.uuid4()), now, now),
        )
    placeholders = ",".join("?" for _ in lead_ids)
    conn.execute(
        f"DELETE FROM position_threads "
        f"WHERE position_id = ? AND lead_id NOT IN ({placeholders})",
        (position_id, *lead_ids),
    )
    for table in ("position_messages", "position_turns"):
        conn.execute(
            f"UPDATE {table} SET lead_id = ? "
            "WHERE position_id = ? AND lead_id IS NULL",
            (lead_ids[0], position_id),
        )


def seed_positions(conn: sqlite3.Connection, settings: Settings) -> None:
    """Create missing bindings and reconcile fixed / default bindings.

    Positions are org nodes; bindings point at callable agents, which may be
    registry-only entries such as a single shared Claude Code endpoint.  A
    position's old self-binding is remapped to its configured
    ``default_agent`` once, while any other explicit binding is preserved.
    """
    human_ids = {agent.id for agent in settings.agents if agent.kind == "human"}
    agent_ids = {agent.id for agent in settings.agents if agent.kind == "agent"}
    bindable_ids = {
        agent.id
        for agent in settings.agents
        if agent.kind == "agent" and agent.bindable
    }
    now = now_iso()
    with conn:
        for agent in settings.agents:
            if agent.kind != "agent" or not agent.is_position:
                continue
            _seed_threads(conn, agent.id, agent.chat_leads, now)
            # A position is fixed when config pins it (``fixed = true``, the
            # six chat-only posts) or when it hangs directly off a human (the
            # CEO).  Spec §5.5.
            fixed = 1 if agent.fixed or agent.parent_id in human_ids else 0
            configured_default = agent.default_agent
            has_configured_default = configured_default in bindable_ids
            if not has_configured_default:
                # No application is configured: the post's own bridge role
                # (its A2A endpoint) is its default.  fixed CEO posts have
                # no choice at all, so they record no default.
                configured_default = agent.id
            recorded_default = (
                None
                if fixed
                else configured_default
            )
            row = conn.execute(
                "SELECT agent_id, fixed, use_default, default_agent_id "
                "FROM position_bindings WHERE position_id = ?",
                (agent.id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO position_bindings(
                        position_id, agent_id, fixed, use_default,
                        default_agent_id, context_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        agent.id,
                        agent.id if fixed else configured_default,
                        fixed,
                        # Every non-fixed post starts on its default
                        # (configured application or its own role).
                        1 if not fixed else 0,
                        recorded_default,
                        str(uuid.uuid4()),
                        now,
                        now,
                    ),
                )
                continue
            bound = row["agent_id"]
            use_default = bool(row["use_default"])
            if fixed:
                bound = agent.id
            elif bound == agent.id and configured_default != agent.id:
                # Old self-binding from the pre-registry layout: move it to
                # the configured real agent.  Other explicit choices stay.
                bound = configured_default
                use_default = has_configured_default
            elif bound not in agent_ids or (
                bound not in bindable_ids and bound != agent.id
            ):
                bound = configured_default
                use_default = has_configured_default
            # A default choice always has a target now (configured app or
            # the post itself), so it never needs to be downgraded.
            if (
                bound != row["agent_id"]
                or fixed != int(row["fixed"])
                or use_default != bool(row["use_default"])
                or recorded_default != row["default_agent_id"]
            ):
                conn.execute(
                    "UPDATE position_bindings "
                    "SET agent_id = ?, fixed = ?, use_default = ?, "
                    "default_agent_id = ?, updated_at = ? "
                    "WHERE position_id = ?",
                    (
                        bound,
                        fixed,
                        1 if use_default else 0,
                        recorded_default,
                        now,
                        agent.id,
                    ),
                )


def recover_positions(conn: sqlite3.Connection) -> int:
    """Fail turns left working by a crashed/restarted app.

    Returns the number of turns reconciled.
    """
    now = now_iso()
    with conn:
        cursor = conn.execute(
            "UPDATE position_turns SET state = 'failed', error = ?, "
            "updated_at = ? WHERE state = 'working'",
            ("应用重启，对话中断。", now),
        )
    return int(cursor.rowcount or 0)


def list_positions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return every configured position with its bound agent."""
    rows = conn.execute(_POSITION_SELECT + " ORDER BY a.rowid").fetchall()
    return [_position_dict(conn, row) for row in rows]


def list_position_tree(
    conn: sqlite3.Connection, settings: Settings
) -> dict[str, Any]:
    """Return the two-level sidebar tree: standalone positions + departments.

    A department is a position with ``chattable = false`` — not one that
    happens to have children: 危险评定部 has no sub-positions at all.
    """
    by_id = {agent.id: agent for agent in settings.agents}
    rows = list_positions(conn)
    department_ids = {
        row["id"]
        for row in rows
        if row["id"] in by_id and not by_id[row["id"]].chattable
    }
    grouped: dict[str, list[dict[str, Any]]] = {}
    standalone: list[dict[str, Any]] = []
    for row in rows:
        if row["id"] in department_ids:
            continue
        parent = row["parent_id"]
        if parent in department_ids:
            grouped.setdefault(parent, []).append(row)
        else:
            standalone.append(row)
    # Departments follow the configured order, not the row order, so the
    # sidebar is stable across reseeds.
    departments = [
        {
            "id": agent.id,
            "name": agent.name,
            "entry": agent.entry,
            "chattable": False,
            "positions": grouped.get(agent.id, []),
        }
        for agent in settings.agents
        if agent.id in department_ids
    ]
    return {"standalone": standalone, "departments": departments}


def _position_row(conn: sqlite3.Connection, position_id: str) -> sqlite3.Row:
    row = conn.execute(
        _POSITION_SELECT + " AND a.id = ?", (position_id,)
    ).fetchone()
    if row is None:
        raise PositionNotFound(position_id)
    return row


def get_position(
    conn: sqlite3.Connection, position_id: str
) -> dict[str, Any]:
    return _position_dict(conn, _position_row(conn, position_id))


def _resolve_thread(
    conn: sqlite3.Connection,
    position_id: str,
    lead_id: str | None,
    *,
    require: bool,
) -> tuple[str | None, str]:
    """Return the ``(lead_id, context_id)`` a turn addresses.

    A position without lead threads always uses its binding context and
    rejects a ``lead_id``.  A scoped position defaults to its first lead when
    reading, and refuses to guess when a message is written.
    """
    threads = conn.execute(
        "SELECT lead_id, context_id FROM position_threads "
        "WHERE position_id = ? ORDER BY rowid",
        (position_id,),
    ).fetchall()
    if not threads:
        if lead_id is not None:
            raise UnknownLead(
                f"{position_id} 没有按项目负责人拆分的对话。"
            )
        binding = _binding_row(conn, position_id)
        context_id = binding["context_id"] if binding is not None else ""
        return None, context_id
    if lead_id is None:
        if require:
            raise LeadRequired(
                f"{position_id} 的对话必须指定项目负责人。"
            )
        return str(threads[0]["lead_id"]), str(threads[0]["context_id"])
    for thread in threads:
        if str(thread["lead_id"]) == lead_id:
            return lead_id, str(thread["context_id"])
    raise UnknownLead(f"{lead_id!r} 不在 {position_id} 的项目负责人清单里。")


def _thread_where(lead_id: str | None) -> tuple[str, tuple[str, ...]]:
    """SQL fragment and parameters selecting one conversation thread."""
    if lead_id is None:
        return "position_id = ? AND lead_id IS NULL", ()
    return "position_id = ? AND lead_id = ?", (lead_id,)


def get_position_chat(
    conn: sqlite3.Connection,
    position_id: str,
    *,
    lead_id: str | None = None,
    limit: int = POSITION_MESSAGE_LIMIT,
) -> dict[str, Any]:
    """Return the position, one thread's recent messages, and latest turn."""
    position = get_position(conn, position_id)
    resolved_lead, _ = _resolve_thread(
        conn, position_id, lead_id, require=False
    )
    capped = max(1, min(int(limit), 500))
    where, extra = _thread_where(resolved_lead)
    rows = conn.execute(
        f"""
        SELECT id, position_id, lead_id, role, agent_id, parts_json, created_at
        FROM position_messages
        WHERE {where}
        ORDER BY rowid DESC
        LIMIT ?
        """,
        (position_id, *extra, capped),
    ).fetchall()
    messages = [_message_dict(row) for row in reversed(rows)]
    turn_row = conn.execute(
        f"""
        SELECT id, position_id, lead_id, agent_id, model, state, error,
               created_at, updated_at
        FROM position_turns
        WHERE {where}
        ORDER BY rowid DESC
        LIMIT 1
        """,
        (position_id, *extra),
    ).fetchone()
    turn = _turn_dict(turn_row) if turn_row is not None else None
    return PositionChatOut(
        position=PositionOut(**position),
        lead_id=resolved_lead,
        messages=[PositionMessageOut(**message) for message in messages],
        turn=PositionTurnOut(**turn) if turn is not None else None,
    ).model_dump()


def set_position_agent(
    conn: sqlite3.Connection,
    bus: EventBus,
    position_id: str,
    agent_id: str | None = None,
    *,
    use_default: bool = False,
) -> dict[str, Any]:
    """Bind a position to an application, or return it to its default.

    The fixed CEO binding is immutable.  ``use_default`` chooses the
    position's configured default application; ``agent_id`` picks one
    explicitly.  The conversation context is kept either way: history stays
    with the position, and a new agent starts its own session for that
    context if it has not seen it before.
    """
    position = _position_row(conn, position_id)
    if bool(position["fixed"]):
        raise FixedPosition(
            f"{position['name']} 的智能体是固定的，不能更换。"
        )
    if use_default:
        default_id = _default_agent_id(conn, position_id)
        if default_id is None:
            raise InvalidPositionAgent(
                f"{position_id} 没有配置默认智能体应用。"
            )
        target_id = default_id
    else:
        if agent_id is None:
            raise InvalidPositionAgent("agent_id 不能为空。")
        target_id = agent_id
    target = _agent_row(conn, target_id)
    # A post's own role is always a legal default even though it is not a
    # bindable *application* (it does not appear in the selector).
    self_role = use_default and target_id == position_id
    if (
        target is None
        or target["kind"] != "agent"
        or target["protocol"] != "a2a"
        or not target["endpoint"]
        or (not target["bindable"] and not self_role)
    ):
        raise InvalidPositionAgent(
            f"{target_id!r} 不在可绑定的智能体清单里。"
        )
    now = now_iso()
    with conn:
        conn.execute(
            "UPDATE position_bindings SET agent_id = ?, use_default = ?, "
            "updated_at = ? WHERE position_id = ?",
            (target_id, 1 if use_default else 0, now, position_id),
        )
    bus.publish(
        {
            "type": "position.updated",
            "data": {"position_id": position_id, "agent_id": target_id},
        }
    )
    return get_position(conn, position_id)


def _validate_text(text: str) -> str:
    value = text.strip()
    if not value:
        raise PositionValidationError("empty_message", "消息不能为空。")
    if len(value) > MAX_MESSAGE_LENGTH:
        raise PositionValidationError(
            "message_too_long",
            f"消息不能超过 {MAX_MESSAGE_LENGTH} 个字符。",
        )
    return value


def _allowed_models(agent: sqlite3.Row | None) -> list[str]:
    """Return an agent's model whitelist, tolerating a missing/bad column."""
    if agent is None:
        return []
    try:
        models = json.loads(agent["models_json"] or "[]")
    except (IndexError, KeyError, ValueError):
        return []
    if not isinstance(models, list):
        return []
    return [model for model in models if isinstance(model, str) and model]


def _validate_model(agent: sqlite3.Row | None, model: Any) -> None:
    """Reject a model the turn's bound agent does not offer."""
    if model is None:
        return
    if not isinstance(model, str) or not model.strip():
        raise PositionValidationError(
            "invalid_model", "model 必须是非空字符串。"
        )
    allowed = _allowed_models(agent)
    if not allowed:
        raise PositionValidationError(
            "invalid_model", "该职位绑定的智能体模型固定，不能指定模型。"
        )
    if model not in allowed:
        raise PositionValidationError(
            "invalid_model",
            f"模型 {model} 不在可选范围内，可选：{allowed}",
        )


def create_position_message(
    conn: sqlite3.Connection,
    bus: EventBus,
    position_id: str,
    text: str,
    *,
    lead_id: str | None = None,
    model: str | None = None,
    internal: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Persist a user message and a working turn in one conversation thread.

    The caller starts the actual A2A turn with :func:`start_position_turn`.
    Only the addressed thread is busy-locked, so different project leads can
    talk to the same department at the same time.

    ``internal`` marks the backend's own messages (a permission decision
    arriving back into the conversation).  They bypass the pending-permission
    lock, which exists to stop a person talking over an unanswered request.
    """
    position = _position_row(conn, position_id)
    value = _validate_text(text)
    _validate_model(_agent_row(conn, position["agent_id"]), model)
    resolved_lead, _ = _resolve_thread(
        conn, position_id, lead_id, require=True
    )
    where, extra = _thread_where(resolved_lead)
    busy = conn.execute(
        f"SELECT 1 FROM position_turns "
        f"WHERE {where} AND state = 'working' LIMIT 1",
        (position_id, *extra),
    ).fetchone()
    if busy is not None:
        raise PositionBusy("这个职位还在等待上一条回复。")
    if not internal:
        pending = conn.execute(
            "SELECT 1 FROM position_permissions "
            "WHERE position_id = ? AND lead_id IS ? AND status = 'pending' "
            "LIMIT 1",
            (position_id, resolved_lead),
        ).fetchone()
        if pending is not None:
            raise PositionBusy("这个职位有一条权限申请在等老板批复。")
    now = now_iso()
    message_id = str(uuid.uuid4())
    turn_id = str(uuid.uuid4())
    parts_json = json.dumps([{"text": value}], ensure_ascii=False)
    with conn:
        conn.execute(
            """
            INSERT INTO position_messages(
                id, position_id, lead_id, role, agent_id, parts_json, created_at
            ) VALUES (?, ?, ?, 'user', NULL, ?, ?)
            """,
            (message_id, position_id, resolved_lead, parts_json, now),
        )
        conn.execute(
            """
            INSERT INTO position_turns(
                id, position_id, lead_id, agent_id, model, state, error,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'working', NULL, ?, ?)
            """,
            (
                turn_id,
                position_id,
                resolved_lead,
                position["agent_id"],
                model,
                now,
                now,
            ),
        )
    message_row = conn.execute(
        "SELECT id, position_id, lead_id, role, agent_id, parts_json, "
        "created_at FROM position_messages WHERE id = ?",
        (message_id,),
    ).fetchone()
    turn_row = conn.execute(
        "SELECT id, position_id, lead_id, agent_id, model, state, error, "
        "created_at, updated_at FROM position_turns WHERE id = ?",
        (turn_id,),
    ).fetchone()
    bus.publish(
        {
            "type": "position.updated",
            "data": {
                "position_id": position_id,
                "lead_id": resolved_lead,
                "turn_id": turn_id,
                "state": "working",
            },
        }
    )
    return _message_dict(message_row), _turn_dict(turn_row)


def start_position_turn(
    conn: sqlite3.Connection,
    settings: Settings,
    bus: EventBus,
    position_id: str,
    turn_id: str,
    text: str,
) -> asyncio.Task[None]:
    """Schedule one A2A chat turn and return the background task."""
    task = asyncio.create_task(
        _run_turn(conn, settings, bus, position_id, turn_id, text)
    )
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


async def _run_turn(
    conn: sqlite3.Connection,
    settings: Settings,
    bus: EventBus,
    position_id: str,
    turn_id: str,
    text: str,
) -> None:
    """Resolve the bound agent, send one message, and persist the reply."""
    try:
        turn_row = conn.execute(
            "SELECT id, position_id, lead_id, agent_id, model, state, error, "
            "created_at, updated_at FROM position_turns WHERE id = ?",
            (turn_id,),
        ).fetchone()
        agent = _agent_row(
            conn, turn_row["agent_id"] if turn_row is not None else ""
        )
        if turn_row is None or agent is None:
            _finish_turn(
                conn,
                bus,
                position_id,
                turn_id,
                None,
                None,
                "职位或绑定智能体不存在。",
            )
            return
        try:
            lead_id, context_id = _resolve_thread(
                conn, position_id, turn_row["lead_id"], require=True
            )
        except (UnknownLead, LeadRequired):
            _finish_turn(
                conn,
                bus,
                position_id,
                turn_id,
                None,
                None,
                "职位对话的项目负责人配置已变更。",
            )
            return
        reply, permission, executor = await _collect_reply(
            conn,
            settings,
            bus,
            position_id,
            turn_id,
            agent,
            context_id,
            text,
            lead_id=lead_id,
            model=turn_row["model"],
        )
        _finish_turn(
            conn,
            bus,
            position_id,
            turn_id,
            agent["id"],
            reply,
            None,
        )
        if executor is not None:
            # Only a project lead may create executors; any other position's
            # request is silently ignored at this gate.
            from .projects import handle_executor_request

            handle_executor_request(
                conn, settings, bus, position_id, lead_id, executor
            )
        if permission is not None:
            # No await between _finish_turn and here: the thread unlocks when
            # the turn completes, and a person could slip a message in before
            # the pending row exists.
            from .permissions import (
                create_permission_request,
                rule_on_permission,
            )

            record = create_permission_request(
                conn,
                bus,
                position_id,
                lead_id,
                agent["id"],
                permission,
                deadline_seconds=settings.permission_deadline_seconds,
            )
            ruling = asyncio.create_task(
                rule_on_permission(conn, settings, bus, record["id"])
            )
            _BACKGROUND_TASKS.add(ruling)
            ruling.add_done_callback(_BACKGROUND_TASKS.discard)
    except asyncio.CancelledError:
        _finish_turn(
            conn,
            bus,
            position_id,
            turn_id,
            None,
            None,
            "应用关闭，对话中断。",
        )
        raise
    except Exception as exc:  # noqa: BLE001 - recorded on the turn
        logger.exception("position turn failed: %s", turn_id)
        _finish_turn(
            conn,
            bus,
            position_id,
            turn_id,
            None,
            None,
            _error_text(exc),
        )


def _parse_card(card_json: str | None) -> dict[str, Any] | None:
    if not card_json:
        return None
    try:
        parsed = json.loads(card_json)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


async def _resolve_card(
    conn: sqlite3.Connection,
    bus: EventBus,
    client: A2AClient,
    agent: sqlite3.Row,
) -> dict[str, Any] | None:
    """Return the stored agent card, fetching and persisting it when missing."""
    card = _parse_card(agent["card_json"])
    if card is not None:
        return card
    try:
        card = await client.discover(agent["endpoint"], timeout=5.0)
    except A2AError:
        # Fall back to the endpoint URL; the send error is reported instead.
        return None
    now = now_iso()
    with conn:
        conn.execute(
            """
            UPDATE agents
            SET status = 'online', last_seen_at = ?, card_json = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (now, json.dumps(card, ensure_ascii=False), now, agent["id"]),
        )
    bus.publish(
        {
            "type": "agent.updated",
            "data": {"id": agent["id"], "status": "online"},
        }
    )
    return card


def _display(result: A2AResult) -> str:
    """Prefer the peer's human-readable status text over raw artifacts.

    A structured role answers with JSON in an artifact and the same summary
    in the status message.  Showing the artifact would put raw JSON in the
    chat bubble.
    """
    return result.status_text.strip() or result.text.strip()


async def _collect_reply(
    conn: sqlite3.Connection,
    settings: Settings,
    bus: EventBus,
    position_id: str,
    turn_id: str,
    agent: sqlite3.Row,
    context_id: str,
    text: str,
    *,
    lead_id: str | None = None,
    model: str | None = None,
) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
    """Send one message and wait for the peer's terminal reply.

    Returns the text to show in the chat and, when the reply asks for one, a
    permission request and an executor request.
    """
    # Imported inside the function: ``permissions`` imports ``positions``.
    from .permissions import extract_permission_request
    from .projects import extract_executor_request

    def split(
        artifacts: list[dict[str, Any]], display: str
    ) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
        cleaned, permission = extract_permission_request(artifacts, display)
        cleaned, executor = extract_executor_request(artifacts, cleaned)
        return cleaned, permission, executor
    timeout_seconds = max(1, int(agent["timeout_seconds"] or 300))
    client = A2AClient(timeout_seconds=timeout_seconds)
    card = await _resolve_card(conn, bus, client, agent)
    rpc = rpc_url(card, agent["endpoint"])
    token: str | None = None
    if agent["auth_type"] == "bearer" and agent["auth_ref"]:
        token = settings.secrets.get(agent["auth_ref"])
    metadata: dict[str, Any] = {
        "positionId": position_id,
        "leadId": lead_id,
        "source": "position-chat",
    }
    if model is not None:
        metadata["model"] = model
    result = await client.send_message(
        endpoint=agent["endpoint"],
        rpc_url=rpc,
        token=token,
        text=text,
        context_id=context_id,
        message_id=turn_id,
        metadata=metadata,
        return_immediately=True,
    )
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while True:
        if result.kind == "message":
            # A bare message carries no artifacts, but a peer without a
            # schema can still ask via the marker line.
            display, permission, executor = split([], _display(result))
            return display or "（空回复）", permission, executor
        state = (result.state or "").upper()
        if state == "TASK_STATE_COMPLETED":
            display, permission, executor = split(
                result.artifacts, _display(result)
            )
            return display or "（空回复）", permission, executor
        if state == "TASK_STATE_INPUT_REQUIRED":
            display, permission, executor = split([], _display(result))
            return display or "（需要补充信息）", permission, executor
        if state in {
            "TASK_STATE_FAILED",
            "TASK_STATE_REJECTED",
            "TASK_STATE_CANCELED",
        }:
            detail = result.text.strip()
            raise A2AError(
                "peer_error",
                f"智能体返回 {state}" + (f"：{detail}" if detail else ""),
            )
        if not result.task_id:
            raise A2AError("peer_error", "智能体没有返回任务 id")
        if asyncio.get_running_loop().time() >= deadline:
            await _cancel_quietly(
                client,
                agent,
                rpc,
                token,
                result.task_id,
            )
            raise A2AError("timeout", "等待智能体回复超时")
        await asyncio.sleep(CHAT_POLL_SECONDS)
        result = await client.get_task(
            endpoint=agent["endpoint"],
            rpc_url=rpc,
            token=token,
            task_id=result.task_id,
        )


async def _cancel_quietly(
    client: A2AClient,
    agent: sqlite3.Row,
    rpc: str | None,
    token: str | None,
    task_id: str,
) -> None:
    try:
        await client.cancel_task(
            endpoint=agent["endpoint"],
            rpc_url=rpc,
            token=token,
            task_id=task_id,
            timeout=5.0,
        )
    except Exception:  # noqa: BLE001 - best-effort cleanup
        logger.info("could not cancel timed-out position turn %s", task_id)


def _finish_turn(
    conn: sqlite3.Connection,
    bus: EventBus,
    position_id: str,
    turn_id: str,
    agent_id: str | None,
    reply: str | None,
    error: str | None,
) -> None:
    """Settle a turn, keeping its reply in the turn's own thread."""
    now = now_iso()
    state = "failed" if error else "completed"
    row = conn.execute(
        "SELECT lead_id FROM position_turns WHERE id = ?", (turn_id,)
    ).fetchone()
    lead_id = row["lead_id"] if row is not None else None
    with conn:
        if reply is not None and agent_id is not None:
            conn.execute(
                """
                INSERT INTO position_messages(
                    id, position_id, lead_id, role, agent_id, parts_json,
                    created_at
                ) VALUES (?, ?, ?, 'agent', ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    position_id,
                    lead_id,
                    agent_id,
                    json.dumps([{"text": reply}], ensure_ascii=False),
                    now,
                ),
            )
        conn.execute(
            "UPDATE position_turns SET state = ?, error = ?, updated_at = ? "
            "WHERE id = ?",
            (state, error, now, turn_id),
        )
    bus.publish(
        {
            "type": "position.updated",
            "data": {
                "position_id": position_id,
                "lead_id": lead_id,
                "turn_id": turn_id,
                "state": state,
                "error": error,
            },
        }
    )


def insert_system_message(
    conn: sqlite3.Connection,
    bus: EventBus,
    position_id: str,
    lead_id: str | None,
    text: str,
) -> None:
    """Add a backend note to a conversation, signed by nobody.

    ``agent_id = NULL`` is how the UI tells a system notice from an agent
    reply: it renders the bubble as 「系统」.  Used when a permission flow
    ends somewhere the boss has to know about but no agent spoke.
    """
    now = now_iso()
    with conn:
        conn.execute(
            """
            INSERT INTO position_messages(
                id, position_id, lead_id, role, agent_id, parts_json, created_at
            ) VALUES (?, ?, ?, 'agent', NULL, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                position_id,
                lead_id,
                json.dumps([{"text": text}], ensure_ascii=False),
                now,
            ),
        )
    bus.publish(
        {
            "type": "position.updated",
            "data": {
                "position_id": position_id,
                "lead_id": lead_id,
                "state": "system",
            },
        }
    )


def _error_text(exc: Exception) -> str:
    if isinstance(exc, A2AError):
        message = f"{exc.code}: {exc.message}"
    else:
        message = str(exc) or exc.__class__.__name__
    return message[:MAX_ERROR_LENGTH]


async def shutdown_position_turns(conn: sqlite3.Connection) -> None:
    """Cancel in-flight chat turns and fail their persisted state."""
    tasks = list(_BACKGROUND_TASKS)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    now = now_iso()
    with conn:
        conn.execute(
            "UPDATE position_turns SET state = 'failed', error = ?, "
            "updated_at = ? WHERE state = 'working'",
            ("应用关闭，对话中断。", now),
        )

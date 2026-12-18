"""Organization seeding, listing, discovery, and peer health polling."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from typing import Any

from .a2a_client import A2AClient, A2AError
from .config import Settings
from .db import now_iso
from .models import AgentOut, EdgeOut

logger = logging.getLogger("superagent")

ACTIVE_TASK_STATES = ("queued", "working", "input_required", "canceling")

_AGENT_SELECT = f"""
SELECT a.id, a.name, a.kind, a.protocol, a.endpoint, a.parent_id,
       a.status, a.last_seen_at, a.models_json,
       (
           SELECT COUNT(*) FROM tasks t
           WHERE t.assignee_id = a.id
             AND t.state IN ({",".join("?" for _ in ACTIVE_TASK_STATES)})
       ) AS active_tasks
FROM agents a
"""

_AGENT_QUERY = (
    _AGENT_SELECT + " WHERE a.is_position = 1 ORDER BY a.rowid"
)
_AGENT_BY_ID = _AGENT_SELECT + " WHERE a.id = ?"
_BINDABLE_QUERY = (
    _AGENT_SELECT
    + " WHERE a.kind = 'agent' AND a.bindable = 1"
    + " AND a.protocol = 'a2a' AND a.endpoint IS NOT NULL"
    + " ORDER BY a.rowid"
)

_EDGE_QUERY = """
SELECT from_id, to_id, label, variant
FROM agent_edges
ORDER BY rowid
"""


class AgentNotFound(LookupError):
    """Raised when discovery targets an agent absent from the configured org."""


def seed_org(conn: sqlite3.Connection, settings: Settings) -> None:
    """Replace the read-only v1 org with the agents and edges from config.

    Dynamically created agents (``dynamic = 1``) are not config and must
    survive reseeding: they are project executors the leads created.
    """
    now = now_iso()
    with conn:
        conn.execute("DELETE FROM agent_edges")
        conn.execute("DELETE FROM agents WHERE dynamic = 0")
        for agent in settings.agents:
            conn.execute(
                """
                INSERT INTO agents(
                    id, name, kind, protocol, endpoint, auth_type, auth_ref,
                    parent_id, status, last_seen_at, card_json, timeout_seconds,
                    is_position, bindable, models_json, created_at, updated_at,
                    dispatchable
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unknown', NULL, NULL, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    agent.id,
                    agent.name,
                    agent.kind,
                    agent.protocol,
                    agent.endpoint,
                    agent.auth_type,
                    agent.auth_ref,
                    agent.parent_id,
                    agent.timeout_seconds,
                    1 if agent.is_position else 0,
                    1 if agent.bindable else 0,
                    json.dumps(list(agent.models), ensure_ascii=False),
                    now,
                    now,
                    1 if agent.dispatchable else 0,
                ),
            )
        for edge in settings.edges:
            conn.execute(
                """
                INSERT INTO agent_edges(from_id, to_id, label, variant)
                VALUES (?, ?, ?, ?)
                """,
                (edge.from_id, edge.to_id, edge.label, edge.variant),
            )


def _model_list(models_json: str | None) -> list[str]:
    """Decode an agent's stored model whitelist, tolerating bad rows."""
    try:
        models = json.loads(models_json or "[]")
    except ValueError:
        return []
    if not isinstance(models, list):
        return []
    return [model for model in models if isinstance(model, str) and model]


def _agent_node(row: sqlite3.Row) -> dict[str, Any]:
    return AgentOut(
        id=row["id"],
        name=row["name"],
        kind=row["kind"],
        protocol=row["protocol"],
        endpoint=row["endpoint"],
        parent_id=row["parent_id"],
        status=row["status"],
        last_seen_at=row["last_seen_at"],
        active_tasks=row["active_tasks"],
        models=_model_list(row["models_json"]),
    ).model_dump()


def list_position_agents(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return the real agents a position conversation can bind to."""
    return [
        _agent_node(row)
        for row in conn.execute(_BINDABLE_QUERY, ACTIVE_TASK_STATES)
    ]


def list_assignable_agents(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return every node a task may be dispatched to.

    Positions are org slots; the executors that actually run work may be
    registry-only agents with ``position = false``.  Chat-only positions
    (``dispatchable = false``) are excluded.  Executor agents are
    dispatchable but never listed here: their work always goes through the
    application pool agent they are bound to.
    """
    query = (
        _AGENT_SELECT
        + " WHERE a.kind = 'agent' AND a.protocol = 'a2a'"
        + " AND a.endpoint IS NOT NULL AND a.dispatchable = 1"
        + " AND a.dynamic = 0"
        + " ORDER BY a.rowid"
    )
    return [
        _agent_node(row)
        for row in conn.execute(query, ACTIVE_TASK_STATES)
    ]


def _agent_node_by_id(conn: sqlite3.Connection, agent_id: str) -> dict[str, Any]:
    row = conn.execute(
        _AGENT_BY_ID,
        (*ACTIVE_TASK_STATES, agent_id),
    ).fetchone()
    if row is None:  # pragma: no cover - guarded by discovery/config lookup
        raise AgentNotFound(agent_id)
    return _agent_node(row)


def list_org(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    """Return the org chart as plain node and edge dictionaries."""
    nodes = [
        _agent_node(row)
        for row in conn.execute(_AGENT_QUERY, ACTIVE_TASK_STATES)
    ]
    edges = [
        EdgeOut(
            from_id=row["from_id"],
            to_id=row["to_id"],
            label=row["label"],
            variant=row["variant"],
        ).model_dump()
        for row in conn.execute(_EDGE_QUERY)
    ]
    return {"nodes": nodes, "edges": edges}


async def discover_agent(
    conn: sqlite3.Connection,
    settings: Settings,
    client: A2AClient,
    agent_id: str,
    bus: Any = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Discover one agent's card and persist the resulting status."""
    agent = next((item for item in settings.agents if item.id == agent_id), None)
    if agent is None:
        raise AgentNotFound(agent_id)

    card: dict[str, Any] | None = None
    readiness: dict[str, Any] | None = None
    if agent.protocol != "a2a" or not agent.endpoint:
        status = "unknown"
    else:
        try:
            card = await client.discover(agent.endpoint, timeout=timeout)
        except A2AError as exc:
            if exc.code in ("offline", "timeout"):
                status = "offline"
            else:
                status = "degraded"
        else:
            token: str | None = None
            if agent.auth_type == "bearer" and agent.auth_ref:
                token = settings.secrets.get(agent.auth_ref)
            try:
                readiness = await client.readiness(
                    agent.endpoint, token=token, timeout=min(timeout, 3.0)
                )
            except Exception:
                logger.exception("readiness check failed for %s", agent_id)
                readiness = {"ready": False, "error": "readiness check failed"}
            if readiness is None or readiness.get("ready"):
                status = "online"
            else:
                # The card answered, but the executor cannot run tasks.
                status = "degraded"

    now = now_iso()
    with conn:
        if status == "online":
            conn.execute(
                """
                UPDATE agents
                SET status = ?, last_seen_at = ?, card_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    now,
                    json.dumps(card, ensure_ascii=False),
                    now,
                    agent_id,
                ),
            )
        elif status == "degraded":
            conn.execute(
                """
                UPDATE agents
                SET status = ?, last_seen_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, now, now, agent_id),
            )
        else:
            conn.execute(
                "UPDATE agents SET status = ?, updated_at = ? WHERE id = ?",
                (status, now, agent_id),
            )

    node = _agent_node_by_id(conn, agent_id)
    if readiness is not None:
        node["readiness"] = readiness
    if bus is not None:
        bus.publish({"type": "agent.updated", "data": node})
    return node


async def health_loop(
    conn: sqlite3.Connection,
    settings: Settings,
    client: A2AClient,
    stop_event: asyncio.Event,
    interval: float = 30.0,
    bus: Any = None,
) -> None:
    """Poll every configured agent until *stop_event* is set.

    The first pass runs inside the task so lifespan startup is not blocked.
    Each agent gets a 5 second timeout and its own error boundary.
    """
    while not stop_event.is_set():
        for agent in settings.agents:
            if agent.protocol != "a2a" or not agent.endpoint:
                continue
            try:
                await discover_agent(
                    conn,
                    settings,
                    client,
                    agent.id,
                    bus=bus,
                    timeout=5.0,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("health check failed for agent %s", agent.id)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except TimeoutError:
            pass

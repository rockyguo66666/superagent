"""Task creation, serial dispatch, completion, and detail queries.

Artifact persistence is delegated to :mod:`app.artifacts`. A dispatch is one
serial unit: mark the task working, send ``SendMessage`` to the assignee, poll
``GetTask`` while the peer reports WORKING/SUBMITTED, then persist the
terminal state, messages, and timeline events.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .a2a_client import A2AClient, A2AError, A2AResult, rpc_url
from .artifacts import store_artifacts
from .config import Settings
from .db import now_iso
from .events import EventBus
from .models import (
    ArtifactOut,
    EventOut,
    MessageOut,
    TaskDetailOut,
    TaskOut,
    TurnOut,
)
from .org import list_org
from .pool import (
    owner_for_new_task,
    pool_of,
    registry_of,
    task_conn,
)

logger = logging.getLogger("superagent")

IN_FLIGHT_STATES = ("working", "canceling")
TERMINAL_STATES = ("completed", "failed", "canceled")
POLLING_PEER_STATES = ("TASK_STATE_WORKING", "TASK_STATE_SUBMITTED")
PEER_TERMINAL_STATES = (
    "TASK_STATE_COMPLETED",
    "TASK_STATE_FAILED",
    "TASK_STATE_REJECTED",
    "TASK_STATE_CANCELED",
)
PEER_STATE_MAP = {
    "TASK_STATE_COMPLETED": "completed",
    "TASK_STATE_FAILED": "failed",
    "TASK_STATE_REJECTED": "failed",
    "TASK_STATE_CANCELED": "canceled",
    "TASK_STATE_INPUT_REQUIRED": "input_required",
}

# Circuit breaker: three consecutive peer failures put the agent on a
# 60 second cooldown during which queued work fails fast instead of hitting
# the peer again.
FAILURE_THRESHOLD = 3
COOLDOWN_SECONDS = 60.0

# Strong references to fire-and-forget tasks: the event loop only keeps weak
# references, so a scheduled abandon cancellation could otherwise be collected
# while awaiting the peer.
_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()

# Execution policy accepted in task metadata (spec §1): loopback-only or open
# network access, and a bounded verification command.
VALID_NETWORKS = frozenset({"loopback", "open"})
MAX_VERIFY_COMMAND_LENGTH = 2000

_TASK_COLUMNS = """
id, title, description, assignee_id, state, priority, context_id,
a2a_task_id, error, created_at, updated_at, started_at, completed_at,
created_by, parent_task_id, network, budget_credits, verify_command, model
"""

_AGENT_COLUMNS = """
id, kind, protocol, endpoint, auth_type, auth_ref, timeout_seconds, card_json,
failure_count, cooldown_until, last_error, models_json, dispatchable
"""


class InvalidAssignee(Exception):
    """Raised when a task targets something that cannot receive A2A tasks."""


class TaskValidationError(Exception):
    """Raised when a task field fails validation.

    ``code`` is a stable machine-readable identifier used by the API error
    envelope (e.g. ``invalid_network``).
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class UnauthorizedDispatch(Exception):
    """Raised when no path in the organization graph authorizes the dispatch."""


class InvalidParent(Exception):
    """Raised when ``parent_task_id`` does not reference an existing task."""


class PlanNotFound(LookupError):
    """Raised when a parent task has no stored ``plan.json`` artifact."""


class TaskNotFound(LookupError):
    """Raised when a task id does not exist."""


class InvalidTransition(Exception):
    """Raised when an action is not allowed from the task's current state."""


def _db(conn: sqlite3.Connection, task_id: str) -> sqlite3.Connection:
    """The database holding *task_id*: its project's shard, or main.

    With shards off this is always *conn*.  Every task-domain function calls
    this once on entry, so its statements run against the right file without
    any call site changing.
    """
    return task_conn(conn, task_id)


def _main(conn: sqlite3.Connection) -> sqlite3.Connection:
    """The registry database (main when sharded, *conn* otherwise)."""
    return registry_of(conn)


def _task_dict(row: sqlite3.Row) -> dict[str, Any]:
    return TaskOut(
        id=row["id"],
        title=row["title"],
        description=row["description"],
        assignee_id=row["assignee_id"],
        state=row["state"],
        priority=row["priority"],
        context_id=row["context_id"],
        a2a_task_id=row["a2a_task_id"],
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        created_by=row["created_by"],
        parent_task_id=row["parent_task_id"],
        network=row["network"],
        budget_credits=row["budget_credits"],
        verify_command=row["verify_command"],
        model=row["model"],
    ).model_dump()


def _fetch_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any]:
    conn = _db(conn, task_id)
    row = conn.execute(
        f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if row is None:
        raise TaskNotFound(task_id)
    return _task_dict(row)


def _agent_row(
    conn: sqlite3.Connection, agent_id: str
) -> sqlite3.Row | None:
    conn = _main(conn)
    return conn.execute(
        f"SELECT {_AGENT_COLUMNS} FROM agents WHERE id = ?", (agent_id,)
    ).fetchone()


def _resolve_assignee(
    conn: sqlite3.Connection, hint: str
) -> tuple[str, sqlite3.Row | None]:
    """Resolve a plan's ``assignee_hint`` to an agent id.

    A hint may be an agent id or an agent's display name: a lead's prompt
    shows the project's executor agents by name, so planning by name is the
    normal case.  A name shared by more than one agent is ambiguous and
    resolves to nothing.
    """
    conn = _main(conn)
    by_id = _agent_row(conn, hint)
    if by_id is not None:
        return hint, by_id
    rows = conn.execute(
        "SELECT id FROM agents WHERE name = ?", (hint,)
    ).fetchall()
    if len(rows) != 1:
        return hint, None
    resolved = str(rows[0]["id"])
    return resolved, _agent_row(conn, resolved)


def _runnable_agent(
    conn: sqlite3.Connection, assignee_id: str
) -> tuple[str, sqlite3.Row | None]:
    """Return the agent that actually runs a task assigned to *assignee_id*.

    An executor agent is a position with its own conversation: the work is
    sent to the application pool agent it is bound to, while the task keeps
    the executor as its assignee.  Every other assignee runs on itself.
    """
    from .projects import executor_binding_agent

    target_id = executor_binding_agent(conn, assignee_id) or assignee_id
    return target_id, _agent_row(conn, target_id)


def _assignee_problem(
    conn: sqlite3.Connection, row: sqlite3.Row | None, agent_id: str
) -> str | None:
    if row is None:
        return f"unknown assignee {agent_id!r}"
    if row["kind"] != "agent":
        return "assignee must be an agent"
    if not row["dispatchable"]:
        return "该职位只用于对话，不能直接派活。"
    # An executor agent is dispatched through its bound application; every
    # other assignee must speak A2A itself.
    from .projects import executor_binding_agent

    if executor_binding_agent(conn, agent_id) is not None:
        return None
    if row["protocol"] != "a2a":
        return "assignee must speak the a2a protocol"
    if not row["endpoint"]:
        return "assignee has no endpoint"
    return None


def _dispatch_adjacency(
    conn: sqlite3.Connection,
) -> dict[str, set[str]]:
    """Return the directed dispatch graph used by org-edge authorization.

    Explicit ``agent_edges`` are the primary authority.  Group nodes are
    containers (for example ``项目负责人 ×N`` or ``执行 Agent ×N``), so the
    membership relation between a group and its ``parent_id`` children is
    traversable in both directions.  This keeps dispatch reachable through a
    department without drawing a direct edge from every caller to every
    member.

    An executor agent is a position the lead created: its work goes through
    the application pool, and the lead that owns it is reachable along the
    org edges.  The lead→executor relation is therefore dispatchable in both
    directions, like a group container.
    """
    conn = _main(conn)
    adjacency: dict[str, set[str]] = {}
    rows = conn.execute(
        "SELECT id, kind, parent_id, dynamic FROM agents"
    ).fetchall()
    kinds = {str(row["id"]): str(row["kind"]) for row in rows}
    parents = {str(row["id"]): row["parent_id"] for row in rows}
    dynamic = {str(row["id"]): bool(row["dynamic"]) for row in rows}

    def add(source: str, target: str) -> None:
        adjacency.setdefault(source, set()).add(target)

    for row in conn.execute("SELECT from_id, to_id FROM agent_edges"):
        add(str(row["from_id"]), str(row["to_id"]))
    for agent_id, parent_id in parents.items():
        if parent_id is None or kinds.get(str(parent_id)) != "group":
            continue
        add(str(parent_id), agent_id)
        add(agent_id, str(parent_id))
    # Executor agents: reachable from (and back to) the lead that created
    # them, so a caller who can reach the lead can dispatch to its executors.
    for agent_id, is_dynamic in dynamic.items():
        if not is_dynamic:
            continue
        parent_id = parents.get(agent_id)
        if parent_id is None:
            continue
        add(str(parent_id), agent_id)
        add(agent_id, str(parent_id))
    return adjacency


def _edge_reachable(
    conn: sqlite3.Connection, from_id: str, to_id: str
) -> bool:
    """Whether a task may travel from *from_id* to *to_id* in the org graph."""
    conn = _main(conn)
    if from_id == to_id:
        return False
    adjacency = _dispatch_adjacency(conn)
    seen = {from_id}
    queue = [from_id]
    while queue:
        current = queue.pop()
        for target in adjacency.get(current, ()):
            if target == to_id:
                return True
            if target not in seen:
                seen.add(target)
                queue.append(target)
    return False


def _allowed_models(row: sqlite3.Row | None) -> list[str]:
    """Return an agent's model whitelist, tolerating a missing/bad column."""
    if row is None:
        return []
    try:
        models = json.loads(row["models_json"] or "[]")
    except (IndexError, KeyError, ValueError):
        return []
    if not isinstance(models, list):
        return []
    return [model for model in models if isinstance(model, str) and model]


def _validate_model(
    conn: sqlite3.Connection, assignee_id: str, model: Any
) -> None:
    """Reject a model the assignee does not offer.

    An agent with no whitelist has a fixed model, so naming one is an error
    rather than a silently ignored hint.  The messages are shown verbatim in
    the task forms, so they are written for the user.
    """
    conn = _main(conn)
    if model is None:
        return
    if not isinstance(model, str) or not model.strip():
        raise TaskValidationError(
            "invalid_model", "model 必须是非空字符串。"
        )
    allowed = _allowed_models(_agent_row(conn, assignee_id))
    if not allowed:
        raise TaskValidationError(
            "invalid_model",
            f"执行 Agent {assignee_id!r} 的模型固定，不能指定模型。",
        )
    if model not in allowed:
        raise TaskValidationError(
            "invalid_model",
            f"模型 {model} 不在执行 Agent {assignee_id!r} 的可选范围内，"
            f"可选：{allowed}。",
        )


def _inherited_model(
    conn: sqlite3.Connection, assignee_id: str, model: Any
) -> Any:
    """Return a model the assignee can run, or ``None`` when it cannot.

    A child task's model defaults to its parent's, but a parent and a child
    are often different agents with different whitelists.  A default must
    never be the reason a subtask is refused, so a model the assignee does
    not offer is dropped and the assignee runs on its own default.  A model
    the caller named explicitly is still validated by
    :func:`_validate_model` and still rejected.
    """
    conn = _main(conn)
    if model is None:
        return None
    if not isinstance(model, str) or not model.strip():
        return model
    if model not in _allowed_models(_agent_row(conn, assignee_id)):
        return None
    return model


def _validate_task_fields(
    conn: sqlite3.Connection,
    *,
    created_by: Any,
    network: Any,
    budget_credits: Any,
    verify_command: Any,
    assignee_id: str = "",
    model: Any = None,
) -> None:
    """Validate dispatch metadata before a task row is written (spec §5)."""
    conn = _main(conn)
    _validate_model(conn, assignee_id, model)
    if not isinstance(created_by, str) or not created_by.strip():
        raise TaskValidationError(
            "invalid_creator", "created_by must be a non-empty string"
        )
    # ``boss`` is the root of the org and has no agents row; every other
    # creator must be a configured agent.
    if created_by != "boss" and _agent_row(conn, created_by) is None:
        raise TaskValidationError(
            "invalid_creator", f"unknown creator {created_by!r}"
        )
    if not isinstance(network, str) or network not in VALID_NETWORKS:
        raise TaskValidationError(
            "invalid_network",
            f"network must be one of {sorted(VALID_NETWORKS)}",
        )
    if budget_credits is not None and (
        isinstance(budget_credits, bool)
        or not isinstance(budget_credits, (int, float))
        or not math.isfinite(budget_credits)
        or budget_credits <= 0
    ):
        raise TaskValidationError(
            "invalid_budget",
            "budget_credits must be a positive finite number",
        )
    if verify_command is not None and (
        not isinstance(verify_command, str)
        or not verify_command.strip()
        or len(verify_command) > MAX_VERIFY_COMMAND_LENGTH
    ):
        raise TaskValidationError(
            "invalid_verify_command",
            "verify_command must be a non-empty string of at most "
            f"{MAX_VERIFY_COMMAND_LENGTH} characters",
        )


def _append_event(
    conn: sqlite3.Connection,
    bus: EventBus,
    task_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Insert a timeline event and publish it to SSE subscribers."""
    conn = _db(conn, task_id)
    now = now_iso()
    payload_json = json.dumps(payload, ensure_ascii=False)
    with conn:
        cursor = conn.execute(
            """
            INSERT INTO task_events(task_id, type, payload_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (task_id, event_type, payload_json, now),
        )
    event = EventOut(
        id=int(cursor.lastrowid or 0),
        type=event_type,
        payload_json=payload_json,
        created_at=now,
    ).model_dump()
    bus.publish(
        {"type": "task.event", "data": {"task_id": task_id, "event": event}}
    )
    return event


def _publish_task(
    conn: sqlite3.Connection, bus: EventBus, task_id: str
) -> dict[str, Any]:
    task = _fetch_task(conn, task_id)
    bus.publish({"type": "task.updated", "data": task})
    return task


def create_task(
    conn: sqlite3.Connection,
    bus: EventBus,
    *,
    title: str,
    description: str,
    assignee_id: str,
    created_by: str = "boss",
    parent_task_id: str | None = None,
    network: str = "loopback",
    budget_credits: float | None = None,
    verify_command: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Create a queued task after validating the assignee and dispatch path."""
    registry = _main(conn)
    problem = _assignee_problem(registry, _agent_row(registry, assignee_id), assignee_id)
    if problem is not None:
        raise InvalidAssignee(problem)

    _validate_task_fields(
        registry,
        created_by=created_by,
        network=network,
        budget_credits=budget_credits,
        verify_command=verify_command,
        assignee_id=assignee_id,
        model=model,
    )
    pool = pool_of(conn)
    if parent_task_id is not None:
        parent_conn = _db(conn, parent_task_id)
        parent = parent_conn.execute(
            "SELECT 1 FROM tasks WHERE id = ?", (parent_task_id,)
        ).fetchone()
        if parent is None:
            raise InvalidParent(
                f"unknown parent task {parent_task_id!r}"
            )
    if not _edge_reachable(registry, created_by, assignee_id):
        raise UnauthorizedDispatch(
            f"no dispatch path {created_by}->{assignee_id}"
        )

    # The project that owns this task decides which file holds it (v9).
    owner = (
        owner_for_new_task(registry, assignee_id, created_by)
        if pool is not None
        else None
    )
    target = conn if pool is None or owner is None else pool.shard(owner)

    task_id = str(uuid.uuid4())
    context_id = str(uuid.uuid4())
    now = now_iso()
    with target:
        target.execute(
            """
            INSERT INTO tasks(
                id, title, description, assignee_id, state, priority,
                context_id, created_at, updated_at,
                created_by, parent_task_id, network, budget_credits,
                verify_command, model
            ) VALUES (?, ?, ?, ?, 'queued', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                title,
                description,
                assignee_id,
                context_id,
                now,
                now,
                created_by,
                parent_task_id,
                network,
                budget_credits,
                verify_command,
                model,
            ),
        )
    if pool is not None and owner is not None:
        pool.record(task_id, owner)
    _append_event(
        target,
        bus,
        task_id,
        "created",
        {"state": "queued", "assignee_id": assignee_id},
    )
    return _publish_task(target, bus, task_id)


def create_subtask(
    conn: sqlite3.Connection,
    bus: EventBus,
    parent_id: str,
    *,
    title: str,
    description: str = "",
    assignee_id: str,
    network: str | None = None,
    budget_credits: float | None = None,
    verify_command: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Create a child task dispatched by the parent task's assignee.

    ``None`` inherits the parent's execution policy; explicit values
    override it. All :func:`create_task` authorization checks apply, so a
    dispatch path from ``parent.assignee_id`` to ``assignee_id`` must exist.

    An inherited model is only a default: when ``assignee_id`` does not
    offer the parent's model the child runs without one instead of being
    refused. A model passed explicitly is still validated and rejected.
    """
    parent = _fetch_task(conn, parent_id)
    inherited = (
        _inherited_model(conn, assignee_id, parent["model"])
        if model is None
        else model
    )
    return create_task(
        conn,
        bus,
        title=title,
        description=description,
        assignee_id=assignee_id,
        created_by=parent["assignee_id"],
        parent_task_id=parent_id,
        network=parent["network"] if network is None else network,
        budget_credits=(
            parent["budget_credits"]
            if budget_credits is None
            else budget_credits
        ),
        verify_command=(
            parent["verify_command"]
            if verify_command is None
            else verify_command
        ),
        model=inherited,
    )


def create_plan_subtasks(
    conn: sqlite3.Connection, bus: EventBus, parent_id: str
) -> dict[str, Any]:
    """Create child tasks from the parent's latest stored ``plan.json``.

    Entries that cannot be dispatched (no hint, unknown/human assignee, no
    dispatch path in the organization graph, or invalid fields) are skipped
    and reported in ``skipped`` instead of aborting the batch.

    Each child inherits the parent's model as a default; an assignee that
    does not offer it runs on its own default, as in
    :func:`create_subtask`.
    """
    parent = _fetch_task(conn, parent_id)
    conn = _db(conn, parent_id)
    artifact = conn.execute(
        """
        SELECT path FROM artifacts
        WHERE task_id = ? AND name = 'plan.json' AND path IS NOT NULL
        ORDER BY rowid DESC LIMIT 1
        """,
        (parent_id,),
    ).fetchone()
    if artifact is None:
        raise PlanNotFound(parent_id)
    try:
        plan = json.loads(
            Path(artifact["path"]).read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        raise TaskValidationError(
            "invalid_plan", f"cannot read plan.json: {exc}"
        ) from None
    if isinstance(plan, dict):
        entries = plan.get("tasks")
    else:
        entries = plan
    if not isinstance(entries, list):
        raise TaskValidationError(
            "invalid_plan", "plan.json must contain a tasks list"
        )

    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            skipped.append(
                {"index": index, "title": None, "reason": "invalid_entry"}
            )
            continue
        raw_title = entry.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            skipped.append(
                {
                    "index": index,
                    "title": (
                        raw_title if isinstance(raw_title, str) else None
                    ),
                    "reason": "invalid_entry",
                }
            )
            continue
        title = raw_title
        raw_description = entry.get("description")
        description = (
            raw_description if isinstance(raw_description, str) else ""
        )
        raw_hint = entry.get("assignee_hint")
        hint = raw_hint.strip() if isinstance(raw_hint, str) else ""
        if not hint or hint == "unassigned":
            skipped.append(
                {"index": index, "title": title, "reason": "unassigned"}
            )
            continue
        resolved_hint, agent = _resolve_assignee(conn, hint)
        if agent is None:
            skipped.append(
                {
                    "index": index,
                    "title": title,
                    "reason": "unknown_assignee",
                }
            )
            continue
        if _assignee_problem(conn, agent, resolved_hint) is not None:
            skipped.append(
                {"index": index, "title": title, "reason": "not_assignable"}
            )
            continue
        if not _edge_reachable(
            conn, parent["assignee_id"], resolved_hint
        ):
            skipped.append(
                {
                    "index": index,
                    "title": title,
                    "reason": "unauthorized_edge",
                }
            )
            continue
        try:
            task = create_task(
                conn,
                bus,
                title=title,
                description=description,
                assignee_id=resolved_hint,
                created_by=parent["assignee_id"],
                parent_task_id=parent_id,
                network=parent["network"],
                budget_credits=parent["budget_credits"],
                verify_command=parent["verify_command"],
                model=_inherited_model(
                    conn, resolved_hint, parent["model"]
                ),
            )
        except TaskValidationError as exc:
            skipped.append(
                {"index": index, "title": title, "reason": exc.code}
            )
            continue
        created.append(task)

    _append_event(
        conn,
        bus,
        parent_id,
        "plan_subtasks",
        {
            "created": [task["id"] for task in created],
            "skipped": skipped,
        },
    )
    return {
        "parent_task_id": parent_id,
        "created": created,
        "skipped": skipped,
    }


def list_tasks(
    conn: sqlite3.Connection,
    *,
    state: str | None = None,
    assignee_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return tasks newest-first, optionally filtered.

    The console reads every task, so with shards on this aggregates the
    main database and each project shard into one newest-first list.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if state is not None:
        clauses.append("state = ?")
        params.append(state)
    if assignee_id is not None:
        clauses.append("assignee_id = ?")
        params.append(assignee_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    pool = pool_of(conn)
    if pool is None:
        rows = conn.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks{where} "
            "ORDER BY created_at DESC, rowid DESC",
            params,
        ).fetchall()
        return [_task_dict(row) for row in rows]
    pool.discover()
    tasks: list[tuple[str, int, dict[str, Any]]] = []
    for db in pool.task_dbs():
        rows = db.execute(
            f"SELECT {_TASK_COLUMNS}, rowid AS shard_rowid FROM tasks{where} "
            "ORDER BY created_at DESC, rowid DESC",
            params,
        ).fetchall()
        tasks.extend(
            (str(row["created_at"]), int(row["shard_rowid"]), _task_dict(row))
            for row in rows
        )
    # Shards interleave: newest first, insertion order within the same second.
    tasks.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [task for _created, _rowid, task in tasks]


def get_task_detail(
    conn: sqlite3.Connection, task_id: str
) -> dict[str, Any]:
    """Return a task with its events, messages, artifacts, and turns."""
    task = _fetch_task(conn, task_id)
    conn = _db(conn, task_id)
    events = [
        EventOut(
            id=row["id"],
            type=row["type"],
            payload_json=row["payload_json"],
            created_at=row["created_at"],
        ).model_dump()
        for row in conn.execute(
            """
            SELECT id, type, payload_json, created_at
            FROM task_events WHERE task_id = ? ORDER BY id
            """,
            (task_id,),
        )
    ]
    messages = [
        MessageOut(
            id=row["id"],
            role=row["role"],
            parts_json=row["parts_json"],
            created_at=row["created_at"],
        ).model_dump()
        for row in conn.execute(
            """
            SELECT id, role, parts_json, created_at
            FROM messages WHERE task_id = ? ORDER BY rowid
            """,
            (task_id,),
        )
    ]
    artifacts = [
        ArtifactOut(
            id=row["id"],
            name=row["name"],
            media_type=row["media_type"],
            path=row["path"],
            url=row["url"],
            size=row["size"],
            created_at=row["created_at"],
        ).model_dump()
        for row in conn.execute(
            """
            SELECT id, name, media_type, path, url, size, created_at
            FROM artifacts WHERE task_id = ? ORDER BY rowid
            """,
            (task_id,),
        )
    ]
    turns = [
        TurnOut(
            id=row["id"],
            task_id=row["task_id"],
            turn_no=row["turn_no"],
            context_id=row["context_id"],
            a2a_task_id=row["a2a_task_id"],
            message_id=row["message_id"],
            input_text=row["input_text"],
            state=row["state"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        ).model_dump()
        for row in conn.execute(
            """
            SELECT id, task_id, turn_no, context_id, a2a_task_id,
                   message_id, input_text, state, created_at, updated_at
            FROM task_turns WHERE task_id = ? ORDER BY turn_no
            """,
            (task_id,),
        )
    ]
    children = [
        _task_dict(row)
        for row in conn.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks "
            "WHERE parent_task_id = ? ORDER BY created_at ASC, rowid ASC",
            (task_id,),
        )
    ]
    return TaskDetailOut(
        task=TaskOut(**task),
        events=events,
        messages=messages,
        artifacts=artifacts,
        turns=turns,
        children=children,
    ).model_dump()


def _hold_for_mandate(
    conn: sqlite3.Connection,
    bus: EventBus,
    task_id: str,
    question: str,
) -> None:
    """Put a queued task in ``input_required`` with the mandate question.

    No peer turn is started: the task never leaves this machine, so the
    question is an ``agent`` message and an event whose payload says why.
    """
    conn = _db(conn, task_id)
    now = now_iso()
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET state = 'input_required', updated_at = ?
            WHERE id = ?
            """,
            (now, task_id),
        )
        conn.execute(
            """
            INSERT INTO messages(id, task_id, role, parts_json, created_at)
            VALUES (?, ?, 'agent', ?, ?)
            """,
            (
                str(uuid.uuid4()),
                task_id,
                json.dumps([{"text": question}], ensure_ascii=False),
                now,
            ),
        )
    _append_event(
        conn,
        bus,
        task_id,
        "mandate_required",
        {"state": "input_required"},
    )
    _publish_task(conn, bus, task_id)


def parse_mandate_answer(text: str) -> dict[str, str] | None:
    """Read a 立项书 answer from ``目标：… / 原因：… / KPI：… / 验收标准：…``.

    Returns None when the text does not carry usable labels for all four
    parts, so the caller can keep the task held and ask again.
    """
    labels = {
        "goal": ("目标",),
        "reason": ("原因",),
        "kpi": ("KPI", "kpi", "指标"),
        "acceptance_criteria": ("验收标准", "验收"),
    }
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    found: dict[str, list[str]] = {field: [] for field in labels}
    current: str | None = None
    for line in lines:
        matched = False
        for field, names in labels.items():
            for name in names:
                for separator in ("：", ":"):
                    prefix = name + separator
                    if line.startswith(prefix):
                        current = field
                        found[field].append(line[len(prefix):].strip())
                        matched = True
                        break
                if matched:
                    break
            if matched:
                break
        if not matched and current is not None:
            # A continuation line belongs to the part it follows.
            found[current].append(line)
    values = {
        field: " ".join(part for part in found[field] if part).strip()
        for field in labels
    }
    if all(values.values()):
        return values
    return None


def add_followup(
    conn: sqlite3.Connection,
    bus: EventBus,
    task_id: str,
    text: str,
) -> None:
    """Re-queue an ``input_required`` task with a user follow-up message."""
    conn = _db(conn, task_id)
    task = _fetch_task(conn, task_id)
    if task["state"] != "input_required":
        _append_event(
            conn,
            bus,
            task_id,
            "invalid_transition",
            {"from": task["state"], "action": "followup"},
        )
        raise InvalidTransition(
            f"cannot send a follow-up while task is {task['state']!r}"
        )

    # A task held for its project's 立项书 takes the answer as the mandate:
    # every part must be labelled, and the project records it before the
    # task goes back to the queue.  A task already released by the web form
    # only needs the plain follow-up message.
    from .projects import project_mandate_for_task, set_project_mandate

    project, _verdict = project_mandate_for_task(conn, task)
    if project is not None and not project["mandated"]:
        values = parse_mandate_answer(text)
        if values is None:
            _append_event(
                conn,
                bus,
                task_id,
                "invalid_transition",
                {"from": task["state"], "action": "followup"},
            )
            now = now_iso()
            with conn:
                conn.execute(
                    """
                    INSERT INTO messages(id, task_id, role, parts_json,
                                         created_at)
                    VALUES (?, ?, 'agent', ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        task_id,
                        json.dumps(
                            [{"text": "这次没看出四部分，请按四行回复："
                                     "目标：… 原因：… KPI：… 验收标准：…"}],
                            ensure_ascii=False,
                        ),
                        now,
                    ),
                )
            _publish_task(conn, bus, task_id)
            raise TaskValidationError(
                "mandate_incomplete",
                "立项书要按四行回复：目标：… 原因：… KPI：… 验收标准：…",
            )
        set_project_mandate(conn, bus, project["id"], values)

    now = now_iso()
    with conn:
        conn.execute(
            """
            INSERT INTO messages(id, task_id, role, parts_json, created_at)
            VALUES (?, ?, 'user', ?, ?)
            """,
            (
                str(uuid.uuid4()),
                task_id,
                json.dumps([{"text": text}], ensure_ascii=False),
                now,
            ),
        )
        conn.execute(
            """
            UPDATE tasks
            SET state = 'queued', completed_at = NULL,
                cancel_requested_at = NULL, updated_at = ?
            WHERE id = ?
            """,
            (now, task_id),
        )
    _append_event(
        conn, bus, task_id, "followup", {"state": "queued"}
    )
    _publish_task(conn, bus, task_id)


PAUSABLE_STATES = ("queued", "input_required")


def pause_task(
    conn: sqlite3.Connection, bus: EventBus, task_id: str
) -> dict[str, Any]:
    """Pause a task that has not started or is waiting for user input.

    A paused task is not picked up by the dispatcher because it only claims
    ``queued`` rows. The conditional update makes a concurrent dispatch that
    already claimed the task surface as an invalid transition instead of
    silently overwriting its state.
    """
    conn = _db(conn, task_id)
    task = _fetch_task(conn, task_id)
    state = task["state"]
    if state not in PAUSABLE_STATES:
        _append_event(
            conn,
            bus,
            task_id,
            "invalid_transition",
            {"from": state, "action": "pause"},
        )
        raise InvalidTransition(f"cannot pause a task that is {state!r}")

    now = now_iso()
    with conn:
        cursor = conn.execute(
            """
            UPDATE tasks
            SET state = 'paused', updated_at = ?
            WHERE id = ? AND state IN ('queued', 'input_required')
            """,
            (now, task_id),
        )
    if not cursor.rowcount:
        current = _fetch_task(conn, task_id)["state"]
        _append_event(
            conn,
            bus,
            task_id,
            "invalid_transition",
            {"from": current, "action": "pause"},
        )
        raise InvalidTransition(f"cannot pause a task that is {current!r}")

    _append_event(
        conn, bus, task_id, "paused", {"from": state, "state": "paused"}
    )
    return _publish_task(conn, bus, task_id)


def resume_task(
    conn: sqlite3.Connection, bus: EventBus, task_id: str
) -> dict[str, Any]:
    """Re-queue a paused task so the dispatcher can claim it again."""
    conn = _db(conn, task_id)
    task = _fetch_task(conn, task_id)
    state = task["state"]
    if state != "paused":
        _append_event(
            conn,
            bus,
            task_id,
            "invalid_transition",
            {"from": state, "action": "resume"},
        )
        raise InvalidTransition(f"cannot resume a task that is {state!r}")

    now = now_iso()
    with conn:
        cursor = conn.execute(
            """
            UPDATE tasks
            SET state = 'queued', completed_at = NULL,
                cancel_requested_at = NULL, updated_at = ?
            WHERE id = ? AND state = 'paused'
            """,
            (now, task_id),
        )
    if not cursor.rowcount:
        current = _fetch_task(conn, task_id)["state"]
        _append_event(
            conn,
            bus,
            task_id,
            "invalid_transition",
            {"from": current, "action": "resume"},
        )
        raise InvalidTransition(f"cannot resume a task that is {current!r}")

    _append_event(conn, bus, task_id, "resumed", {"state": "queued"})
    return _publish_task(conn, bus, task_id)


def _cancel_requested_at(
    conn: sqlite3.Connection, task_id: str
) -> str | None:
    conn = _db(conn, task_id)
    row = conn.execute(
        "SELECT cancel_requested_at FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    return None if row is None else row["cancel_requested_at"]


def _mark_canceling(
    conn: sqlite3.Connection, bus: EventBus, task_id: str
) -> None:
    """Move a working task into ``canceling`` once a cancel is requested."""
    conn = _db(conn, task_id)
    now = now_iso()
    with conn:
        cursor = conn.execute(
            """
            UPDATE tasks
            SET state = 'canceling', updated_at = ?
            WHERE id = ? AND state IN ('working', 'input_required')
            """,
            (now, task_id),
        )
    if cursor.rowcount:
        _publish_task(conn, bus, task_id)


def _persist_peer_task_id(
    conn: sqlite3.Connection,
    bus: EventBus,
    task_id: str,
    turn_no: int,
    a2a_task_id: str,
) -> None:
    """Persist the peer task id as soon as it is known (state unchanged)."""
    conn = _db(conn, task_id)
    task_row = conn.execute(
        "SELECT a2a_task_id FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    turn_row = conn.execute(
        """
        SELECT a2a_task_id FROM task_turns
        WHERE task_id = ? AND turn_no = ?
        """,
        (task_id, turn_no),
    ).fetchone()
    if (
        task_row is not None
        and task_row["a2a_task_id"] == a2a_task_id
        and turn_row is not None
        and turn_row["a2a_task_id"] == a2a_task_id
    ):
        return
    now = now_iso()
    with conn:
        conn.execute(
            "UPDATE tasks SET a2a_task_id = ?, updated_at = ? WHERE id = ?",
            (a2a_task_id, now, task_id),
        )
        conn.execute(
            """
            UPDATE task_turns SET a2a_task_id = ?, updated_at = ?
            WHERE task_id = ? AND turn_no = ?
            """,
            (a2a_task_id, now, task_id, turn_no),
        )
    _publish_task(conn, bus, task_id)


def request_cancel(
    conn: sqlite3.Connection, bus: EventBus, task_id: str
) -> dict[str, Any]:
    """Acknowledge a cancellation request locally.

    ``queued`` tasks are canceled immediately; ``working``/``input_required``
    tasks enter ``canceling`` until :func:`cancel_remote` confirms the peer
    outcome. Terminal tasks are rejected with ``InvalidTransition``.
    """
    conn = _db(conn, task_id)
    task = _fetch_task(conn, task_id)
    state = task["state"]
    if state in TERMINAL_STATES:
        _append_event(
            conn,
            bus,
            task_id,
            "invalid_transition",
            {"from": state, "action": "cancel"},
        )
        raise InvalidTransition(f"cannot cancel a task that is {state!r}")
    if state == "canceling":
        # A cancellation is already in flight; repeat requests are no-ops
        # instead of racing a second peer cancel.
        return task

    now = now_iso()
    if state == "queued":
        with conn:
            conn.execute(
                """
                UPDATE tasks
                SET state = 'canceled', completed_at = ?, updated_at = ?
                WHERE id = ? AND state = 'queued'
                """,
                (now, now, task_id),
            )
        _append_event(
            conn, bus, task_id, "cancel_requested", {"state": "canceled"}
        )
        _append_event(
            conn, bus, task_id, "canceled", {"state": "canceled"}
        )
        return _publish_task(conn, bus, task_id)

    if state in ("working", "input_required"):
        with conn:
            conn.execute(
                """
                UPDATE tasks
                SET state = 'canceling', cancel_requested_at = ?,
                    updated_at = ?
                WHERE id = ? AND state IN ('working', 'input_required')
                """,
                (now, now, task_id),
            )
        _append_event(
            conn, bus, task_id, "cancel_requested", {"state": "canceling"}
        )
        return _publish_task(conn, bus, task_id)

    _append_event(
        conn,
        bus,
        task_id,
        "invalid_transition",
        {"from": state, "action": "cancel"},
    )
    raise InvalidTransition(f"cannot cancel a task that is {state!r}")


def _cancel_unconfirmed(
    conn: sqlite3.Connection, bus: EventBus, task_id: str
) -> None:
    """Fail a task whose cancellation could not be confirmed by the peer."""
    conn = _db(conn, task_id)
    now = now_iso()
    with conn:
        cursor = conn.execute(
            """
            UPDATE tasks
            SET state = 'failed', error = 'cancel_unconfirmed',
                completed_at = ?, updated_at = ?
            WHERE id = ?
              AND state NOT IN ('completed', 'failed', 'canceled')
            """,
            (now, now, task_id),
        )
    if not cursor.rowcount:
        return
    with conn:
        conn.execute(
            """
            UPDATE task_turns SET state = 'failed', updated_at = ?
            WHERE task_id = ? AND turn_no = (
                SELECT MAX(turn_no) FROM task_turns WHERE task_id = ?
            )
            """,
            (now, task_id, task_id),
        )
    _append_event(
        conn,
        bus,
        task_id,
        "failed",
        {"state": "failed", "error": "cancel_unconfirmed"},
    )
    _publish_task(conn, bus, task_id)


def _apply_peer_terminal(
    conn: sqlite3.Connection,
    bus: EventBus,
    task_id: str,
    state: str,
    a2a_task_id: str | None,
) -> None:
    """Adopt a terminal peer state discovered during a remote cancel."""
    conn = _db(conn, task_id)
    now = now_iso()
    with conn:
        cursor = conn.execute(
            """
            UPDATE tasks
            SET state = ?, completed_at = ?, updated_at = ?,
                a2a_task_id = COALESCE(?, a2a_task_id)
            WHERE id = ?
              AND state NOT IN ('completed', 'failed', 'canceled')
            """,
            (state, now, now, a2a_task_id, task_id),
        )
    if not cursor.rowcount:
        return
    with conn:
        conn.execute(
            """
            UPDATE task_turns
            SET state = ?, a2a_task_id = COALESCE(?, a2a_task_id),
                updated_at = ?
            WHERE task_id = ? AND turn_no = (
                SELECT MAX(turn_no) FROM task_turns WHERE task_id = ?
            )
            """,
            (state, a2a_task_id, now, task_id, task_id),
        )
    payload: dict[str, Any] = {"state": state}
    if a2a_task_id:
        payload["a2a_task_id"] = a2a_task_id
    _append_event(conn, bus, task_id, state, payload)
    raced = (
        "cancel_raced_completion"
        if state == "completed"
        else "cancel_raced_terminal"
    )
    _append_event(conn, bus, task_id, raced, {"state": state})
    _publish_task(conn, bus, task_id)
    if state == "completed":
        row = conn.execute(
            "SELECT assignee_id FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is not None:
            _record_agent_success(conn, bus, row["assignee_id"])


def _cancel_succeeded(
    conn: sqlite3.Connection, bus: EventBus, task_id: str
) -> None:
    """Record a peer-confirmed cancellation without clobbering completion."""
    conn = _db(conn, task_id)
    task = _fetch_task(conn, task_id)
    if task["state"] == "completed":
        _append_event(
            conn,
            bus,
            task_id,
            "cancel_raced_completion",
            {"state": "completed"},
        )
        _publish_task(conn, bus, task_id)
        return
    now = now_iso()
    with conn:
        cursor = conn.execute(
            """
            UPDATE tasks
            SET state = 'canceled', completed_at = ?, updated_at = ?
            WHERE id = ?
              AND state NOT IN ('completed', 'failed', 'canceled')
            """,
            (now, now, task_id),
        )
    if not cursor.rowcount:
        return
    with conn:
        conn.execute(
            """
            UPDATE task_turns SET state = 'canceled', updated_at = ?
            WHERE task_id = ? AND turn_no = (
                SELECT MAX(turn_no) FROM task_turns WHERE task_id = ?
            )
            """,
            (now, task_id, task_id),
        )
    _append_event(conn, bus, task_id, "canceled", {"state": "canceled"})
    _publish_task(conn, bus, task_id)


async def _await_peer_task_id(
    conn: sqlite3.Connection, task_id: str
) -> tuple[bool, str | None]:
    """Wait up to 5s for the latest turn's persisted peer task id.

    Returns ``(terminal, a2a_task_id)``. ``terminal`` is True when the task
    reached a terminal state while waiting, meaning nothing is left to cancel.
    """
    conn = _db(conn, task_id)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while True:
        task_row = conn.execute(
            "SELECT state FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if task_row is None or task_row["state"] in TERMINAL_STATES:
            return True, None
        turn_row = conn.execute(
            """
            SELECT a2a_task_id FROM task_turns
            WHERE task_id = ? ORDER BY turn_no DESC LIMIT 1
            """,
            (task_id,),
        ).fetchone()
        if turn_row is not None and turn_row["a2a_task_id"]:
            return False, turn_row["a2a_task_id"]
        if loop.time() >= deadline:
            return False, None
        await asyncio.sleep(0.5)


async def _cancel_after_not_cancelable(
    conn: sqlite3.Connection,
    bus: EventBus,
    client: A2AClient,
    agent: sqlite3.Row,
    rpc: str,
    token: str | None,
    task_id: str,
    a2a_task_id: str,
) -> None:
    """Resolve a peer ``TaskNotCancelable`` by reading the peer's state."""
    try:
        result = await asyncio.wait_for(
            client.get_task(
                endpoint=agent["endpoint"],
                rpc_url=rpc,
                token=token,
                task_id=a2a_task_id,
                timeout=5.0,
            ),
            timeout=5.0,
        )
    except Exception:
        logger.exception(
            "cancel fallback GetTask failed for task %s", task_id
        )
        _cancel_unconfirmed(conn, bus, task_id)
        return
    mapped = PEER_STATE_MAP.get(result.state or "")
    if mapped not in TERMINAL_STATES:
        _cancel_unconfirmed(conn, bus, task_id)
        return
    _apply_peer_terminal(
        conn, bus, task_id, mapped, result.task_id or a2a_task_id
    )


async def _cancel_peer_quietly(
    client: A2AClient,
    *,
    endpoint: str,
    rpc_url: str | None,
    token: str | None,
    task_id: str | None,
) -> None:
    """Best-effort CancelTask after a timeout, so paid work stops.

    Failure is expected when the peer is gone or already finished; it must
    never mask the original timeout.
    """
    if not task_id:
        return
    try:
        await asyncio.wait_for(
            client.cancel_task(
                endpoint=endpoint,
                rpc_url=rpc_url,
                token=token,
                task_id=task_id,
                timeout=5.0,
            ),
            timeout=6.0,
        )
    except Exception:  # noqa: BLE001 - cancel is best effort
        logger.info("best-effort cancel failed for peer task %s", task_id)


async def cancel_remote(
    conn: sqlite3.Connection,
    settings: Settings,
    client: A2AClient,
    bus: EventBus,
    task_id: str,
) -> None:
    """Confirm a cancellation with the assignee and persist the outcome.

    The peer's terminal state always wins: if it completed, the local task
    stays completed and a ``cancel_raced_completion`` event is recorded.
    """
    conn = _db(conn, task_id)
    task_row = conn.execute(
        "SELECT state, assignee_id FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if task_row is None or task_row["state"] in TERMINAL_STATES:
        return

    terminal, a2a_task_id = await _await_peer_task_id(conn, task_id)
    if terminal:
        return
    if a2a_task_id is None:
        _cancel_unconfirmed(conn, bus, task_id)
        return

    task_row = conn.execute(
        "SELECT state, assignee_id FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if task_row is None or task_row["state"] in TERMINAL_STATES:
        return
    _run_id, agent = _runnable_agent(conn, task_row["assignee_id"])
    if agent is None or not agent["endpoint"]:
        _cancel_unconfirmed(conn, bus, task_id)
        return

    card = await _resolve_card(conn, bus, client, agent)
    rpc = rpc_url(card, agent["endpoint"])
    token: str | None = None
    if agent["auth_type"] == "bearer" and agent["auth_ref"]:
        token = settings.secrets.get(agent["auth_ref"])

    try:
        await asyncio.wait_for(
            client.cancel_task(
                endpoint=agent["endpoint"],
                rpc_url=rpc,
                token=token,
                task_id=a2a_task_id,
                timeout=10.0,
            ),
            timeout=10.0,
        )
    except A2AError as exc:
        if "TaskNotCancelable" in exc.message or "-32002" in exc.message:
            await _cancel_after_not_cancelable(
                conn,
                bus,
                client,
                agent,
                rpc,
                token,
                task_id,
                a2a_task_id,
            )
        else:
            _cancel_unconfirmed(conn, bus, task_id)
        return
    except Exception:
        logger.exception(
            "remote cancellation failed for task %s", task_id
        )
        _cancel_unconfirmed(conn, bus, task_id)
        return
    _cancel_succeeded(conn, bus, task_id)


def _latest_turn_state(
    conn: sqlite3.Connection, task_id: str
) -> str | None:
    conn = _db(conn, task_id)
    row = conn.execute(
        """
        SELECT state FROM task_turns
        WHERE task_id = ? ORDER BY turn_no DESC LIMIT 1
        """,
        (task_id,),
    ).fetchone()
    return None if row is None else str(row["state"])


def _abandon_needs_peer_cancel(
    conn: sqlite3.Connection, task: dict[str, Any]
) -> bool:
    """True when abandoning must stop a peer task that may still be live.

    ``working``/``canceling`` always own remote work (the peer task id may not
    have arrived yet). ``input_required`` and a task paused there still hold a
    non-terminal peer task when the last turn is active and its id is known.
    A task paused while queued has no live peer task and is canceled locally.
    """
    state = task["state"]
    if state in IN_FLIGHT_STATES:
        return True
    if state not in ("input_required", "paused"):
        return False
    return (
        bool(task["a2a_task_id"])
        and _latest_turn_state(conn, task["id"]) == "input_required"
    )


async def _finish_abandon(
    conn: sqlite3.Connection,
    settings: Settings,
    client: A2AClient,
    bus: EventBus,
    task_id: str,
    from_state: str,
) -> None:
    """Drive a peer cancellation to completion, then note the abandonment."""
    conn = _db(conn, task_id)
    try:
        await cancel_remote(conn, settings, client, bus, task_id)
    except Exception:  # abandon must never lose the event
        logger.exception("abandon cancellation failed for task %s", task_id)
    row = conn.execute(
        "SELECT state FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    final_state = "" if row is None else str(row["state"])
    _append_event(
        conn,
        bus,
        task_id,
        "abandoned",
        {
            "from": from_state,
            "state": final_state,
            "reason": "abandoned_by_user",
        },
    )


async def abandon_task(
    conn: sqlite3.Connection,
    settings: Settings,
    client: A2AClient,
    bus: EventBus,
    task_id: str,
) -> dict[str, Any]:
    """Abandon a task, releasing any peer task that may still be running.

    Terminal tasks are rejected. Tasks that never reached a peer (``queued``,
    or paused from ``queued``) are canceled locally. Tasks that may still own a
    non-terminal peer task go through the cancel path: they enter ``canceling``
    and a background task drives :func:`cancel_remote`, mirroring the cancel
    route which does not block the HTTP response on the peer.
    """
    conn = _db(conn, task_id)
    task = _fetch_task(conn, task_id)
    state = task["state"]
    if state in TERMINAL_STATES:
        _append_event(
            conn,
            bus,
            task_id,
            "invalid_transition",
            {"from": state, "action": "abandon"},
        )
        raise InvalidTransition(f"cannot abandon a task that is {state!r}")

    if _abandon_needs_peer_cancel(conn, task):
        if state == "paused":
            now = now_iso()
            with conn:
                cursor = conn.execute(
                    """
                    UPDATE tasks
                    SET state = 'canceling', cancel_requested_at = ?,
                        updated_at = ?
                    WHERE id = ? AND state = 'paused'
                    """,
                    (now, now, task_id),
                )
            if not cursor.rowcount:
                current = _fetch_task(conn, task_id)["state"]
                _append_event(
                    conn,
                    bus,
                    task_id,
                    "invalid_transition",
                    {"from": current, "action": "abandon"},
                )
                raise InvalidTransition(
                    f"cannot abandon a task that is {current!r}"
                )
            _append_event(
                conn,
                bus,
                task_id,
                "cancel_requested",
                {"state": "canceling"},
            )
            _publish_task(conn, bus, task_id)
        elif state != "canceling":
            # working/input_required: reuse the cancel path. ``canceling`` is
            # already a no-op there, so only the remote cancel is driven.
            request_cancel(conn, bus, task_id)

        background = asyncio.create_task(
            _finish_abandon(
                conn, settings, client, bus, task_id, state
            )
        )
        _BACKGROUND_TASKS.add(background)
        background.add_done_callback(_BACKGROUND_TASKS.discard)
        return _fetch_task(conn, task_id)

    # No peer task to stop: settle locally. input_required without a peer task
    # id is included defensively; normal input_required work has one.
    now = now_iso()
    with conn:
        cursor = conn.execute(
            """
            UPDATE tasks
            SET state = 'canceled', completed_at = ?, updated_at = ?
            WHERE id = ? AND state = ?
            """,
            (now, now, task_id, state),
        )
    if not cursor.rowcount:
        current = _fetch_task(conn, task_id)["state"]
        _append_event(
            conn,
            bus,
            task_id,
            "invalid_transition",
            {"from": current, "action": "abandon"},
        )
        raise InvalidTransition(f"cannot abandon a task that is {current!r}")

    _append_event(
        conn,
        bus,
        task_id,
        "abandoned",
        {
            "from": state,
            "state": "canceled",
            "reason": "abandoned_by_user",
        },
    )
    return _publish_task(conn, bus, task_id)


def _future_iso(seconds: float) -> str:
    """Return ``now + seconds`` in the same ISO format as :func:`now_iso`."""
    moment = datetime.now(UTC) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _agent_cooling_down(agent: sqlite3.Row) -> bool:
    """True when the agent's circuit breaker is currently open."""
    cooldown_until = agent["cooldown_until"]
    if not cooldown_until:
        return False
    return str(cooldown_until) > now_iso()


def _publish_agent(
    conn: sqlite3.Connection, bus: EventBus, agent_id: str
) -> None:
    node = next(
        (item for item in list_org(conn)["nodes"] if item["id"] == agent_id),
        None,
    )
    if node is not None:
        bus.publish({"type": "agent.updated", "data": node})


def _record_agent_failure(
    conn: sqlite3.Connection,
    bus: EventBus,
    agent_id: str,
    *,
    error: str | None = None,
) -> None:
    """Reflect a failed peer interaction in the agent's health status.

    Spec §7.3 maps a task failure caused by ``peer_error`` / ``timeout`` to
    ``degraded``; ``last_seen_at`` is only written for ``online`` /
    ``degraded``. Discovery/health-loop states are owned by :mod:`app.org`.

    Consecutive failures are counted here: at ``FAILURE_THRESHOLD`` the agent
    enters a ``COOLDOWN_SECONDS`` cooldown and further dispatches fail fast.
    """
    conn = _main(conn)
    row = conn.execute(
        "SELECT failure_count FROM agents WHERE id = ?", (agent_id,)
    ).fetchone()
    if row is None:
        return
    failure_count = int(row["failure_count"] or 0) + 1
    cooldown_until = (
        _future_iso(COOLDOWN_SECONDS)
        if failure_count >= FAILURE_THRESHOLD
        else None
    )
    now = now_iso()
    with conn:
        conn.execute(
            """
            UPDATE agents
            SET status = 'degraded', last_seen_at = ?, updated_at = ?,
                failure_count = ?,
                cooldown_until = COALESCE(?, cooldown_until),
                last_error = ?
            WHERE id = ?
            """,
            (now, now, failure_count, cooldown_until, error, agent_id),
        )
    _publish_agent(conn, bus, agent_id)


def _record_agent_success(
    conn: sqlite3.Connection, bus: EventBus, agent_id: str
) -> None:
    """Close the circuit and clear failure bookkeeping after a success."""
    conn = _main(conn)
    row = conn.execute(
        "SELECT id FROM agents WHERE id = ?", (agent_id,)
    ).fetchone()
    if row is None:
        return
    with conn:
        conn.execute(
            """
            UPDATE agents
            SET failure_count = 0, cooldown_until = NULL, last_error = NULL,
                updated_at = ?
            WHERE id = ?
            """,
            (now_iso(), agent_id),
        )
    _publish_agent(conn, bus, agent_id)


def _fail_task(
    conn: sqlite3.Connection,
    bus: EventBus,
    task_id: str,
    *,
    turn_no: int,
    error: str,
    agent_id: str | None = None,
    code: str | None = None,
    a2a_task_id: str | None = None,
    record_agent_failure: bool = True,
) -> None:
    """Mark a non-terminal task failed without recording any messages.

    Failure writes are conditional so a dispatcher timeout cannot overwrite
    a ``canceled``/``completed`` state that a concurrent ``cancel_remote``
    already confirmed with the peer.
    """
    conn = _db(conn, task_id)
    now = now_iso()
    with conn:
        cursor = conn.execute(
            """
            UPDATE tasks
            SET state = 'failed', error = ?,
                a2a_task_id = COALESCE(?, a2a_task_id),
                completed_at = ?, updated_at = ?
            WHERE id = ?
              AND state NOT IN ('completed', 'failed', 'canceled')
            """,
            (error, a2a_task_id, now, now, task_id),
        )
    if not cursor.rowcount:
        return
    with conn:
        conn.execute(
            """
            UPDATE task_turns
            SET state = 'failed',
                a2a_task_id = COALESCE(?, a2a_task_id),
                updated_at = ?
            WHERE task_id = ? AND turn_no = ?
              AND state NOT IN ('completed', 'failed', 'canceled')
            """,
            (a2a_task_id, now, task_id, turn_no),
        )
    payload: dict[str, Any] = {"state": "failed", "error": error}
    if a2a_task_id:
        payload["a2a_task_id"] = a2a_task_id
    _append_event(conn, bus, task_id, "failed", payload)
    _publish_task(conn, bus, task_id)
    if agent_id is not None and code is not None and record_agent_failure:
        _record_agent_failure(conn, bus, agent_id, error=error)


def _fail_internal(
    conn: sqlite3.Connection,
    bus: EventBus,
    task_id: str,
    *,
    turn_no: int,
    a2a_task_id: str | None = None,
) -> None:
    """Release an in-flight slot after an unexpected dispatcher error."""
    conn = _db(conn, task_id)
    row = conn.execute(
        "SELECT state, assignee_id FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if row is None or row["state"] not in IN_FLIGHT_STATES:
        return
    try:
        _fail_task(
            conn,
            bus,
            task_id,
            turn_no=turn_no,
            error="internal_error",
            agent_id=row["assignee_id"],
            code="internal_error",
            a2a_task_id=a2a_task_id,
        )
    except Exception:
        logger.exception(
            "could not record internal_error for task %s", task_id
        )
        now = now_iso()
        try:
            with conn:
                conn.execute(
                    """
                    UPDATE tasks
                    SET state = 'failed', error = 'internal_error',
                        completed_at = ?, updated_at = ?
                    WHERE id = ? AND state IN ('working', 'canceling')
                    """,
                    (now, now, task_id),
                )
        except Exception:
            logger.exception(
                "could not release task slot for task %s", task_id
            )


def _finish_task(
    conn: sqlite3.Connection,
    bus: EventBus,
    task_id: str,
    *,
    turn_no: int,
    state: str,
    a2a_task_id: str | None,
    text: str,
    input_text: str,
    error: str | None = None,
    write_user_message: bool = True,
) -> None:
    """Persist the result of a dispatched task and its conversation.

    ``write_user_message`` is False for follow-up turns because
    :func:`add_followup` already stored the user's message.

    Every settled turn clears ``cancel_requested_at`` so an ``input_required``
    task re-queued by a follow-up cannot inherit a stale cancel flag.
    ``dispatch_once`` reads the flag before calling this function, so the
    ``cancel_raced_*`` event semantics are unchanged.
    """
    conn = _db(conn, task_id)
    now = now_iso()
    completed_at = now if state in TERMINAL_STATES else None
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET state = ?, error = ?,
                a2a_task_id = COALESCE(?, a2a_task_id),
                cancel_requested_at = NULL,
                completed_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (state, error, a2a_task_id, completed_at, now, task_id),
        )
        conn.execute(
            """
            UPDATE task_turns
            SET state = ?, a2a_task_id = COALESCE(?, a2a_task_id),
                updated_at = ?
            WHERE task_id = ? AND turn_no = ?
            """,
            (state, a2a_task_id, now, task_id, turn_no),
        )
        if write_user_message:
            conn.execute(
                """
                INSERT INTO messages(id, task_id, role, parts_json, created_at)
                VALUES (?, ?, 'user', ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    task_id,
                    json.dumps([{"text": input_text}], ensure_ascii=False),
                    now,
                ),
            )
        if text:
            conn.execute(
                """
                INSERT INTO messages(id, task_id, role, parts_json, created_at)
                VALUES (?, ?, 'agent', ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    task_id,
                    json.dumps([{"text": text}], ensure_ascii=False),
                    now,
                ),
            )
    payload: dict[str, Any] = {"state": state}
    if error is not None:
        payload["error"] = error
    if a2a_task_id:
        payload["a2a_task_id"] = a2a_task_id
    _append_event(conn, bus, task_id, state, payload)
    _publish_task(conn, bus, task_id)
    if state == "completed":
        row = conn.execute(
            "SELECT assignee_id FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is not None:
            _record_agent_success(conn, bus, row["assignee_id"])


def _latest_user_text(
    conn: sqlite3.Connection, task_id: str
) -> str | None:
    """Return the text of the most recent user message, if any."""
    conn = _db(conn, task_id)
    row = conn.execute(
        """
        SELECT parts_json FROM messages
        WHERE task_id = ? AND role = 'user'
        ORDER BY rowid DESC LIMIT 1
        """,
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        parts = json.loads(row["parts_json"])
    except ValueError:
        return None
    if not isinstance(parts, list):
        return None
    texts = [
        part["text"]
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    ]
    if not texts:
        return None
    return "\n".join(texts)


def _parse_card(card_json: str | None) -> dict[str, Any] | None:
    if not card_json:
        return None
    try:
        parsed = json.loads(card_json)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def _resolve_card(
    conn: sqlite3.Connection,
    bus: EventBus,
    client: A2AClient,
    agent: sqlite3.Row,
) -> dict[str, Any] | None:
    """Return the stored agent card, fetching and persisting it when missing."""
    conn = _main(conn)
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
    node = next(
        (
            item
            for item in list_org(conn)["nodes"]
            if item["id"] == agent["id"]
        ),
        None,
    )
    if node is not None:
        bus.publish({"type": "agent.updated", "data": node})
    return card


def _error_text(exc: A2AError) -> str:
    """Map a client error to the task ``error`` column value."""
    if exc.code == "peer_error":
        return f"{exc.code}:{exc.message}"
    return exc.code


def _artifact_key(artifact: dict[str, Any]) -> tuple[str, ...]:
    """Return the dedupe key for one A2A artifact.

    ``artifactId`` is authoritative when present; otherwise the artifact name
    plus a hash of its parts identifies the same content across responses.
    """
    artifact_id = artifact.get("artifactId")
    if isinstance(artifact_id, str) and artifact_id:
        return ("artifactId", artifact_id)
    name = artifact.get("name")
    name = name if isinstance(name, str) else ""
    parts_json = json.dumps(
        artifact.get("parts"),
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    digest = hashlib.sha256(parts_json.encode("utf-8")).hexdigest()
    return ("content", name, digest)


def _merge_artifacts(
    merged: dict[tuple[str, ...], dict[str, Any]],
    artifacts: list[dict[str, Any]],
) -> None:
    """Accumulate artifacts across SendMessage and GetTask responses.

    Later responses replace an earlier artifact with the same key while the
    key keeps its first insertion position, so the final store order follows
    discovery order. Cross-turn re-storing by follow-up turns is unchanged.
    """
    for artifact in artifacts:
        if isinstance(artifact, dict):
            merged[_artifact_key(artifact)] = artifact


async def dispatch_once(
    conn: sqlite3.Connection,
    settings: Settings,
    client: A2AClient,
    bus: EventBus,
    *,
    poll_interval: float = 3.0,
) -> bool:
    """Dispatch the oldest queued task, returning False when idle."""
    pool = pool_of(conn)
    task_dbs = [conn]
    if pool is not None:
        pool.discover()
        task_dbs = pool.task_dbs()
    for db in task_dbs:
        in_flight = db.execute(
            "SELECT 1 FROM tasks WHERE state IN (?, ?) LIMIT 1",
            IN_FLIGHT_STATES,
        ).fetchone()
        if in_flight is not None:
            return False

    # One global queue: the oldest queued task across every shard goes next.
    candidates: list[tuple[str, int, sqlite3.Connection, sqlite3.Row]] = []
    for db in task_dbs:
        for row in db.execute(
            f"SELECT {_TASK_COLUMNS}, rowid AS shard_rowid FROM tasks "
            "WHERE state = 'queued' ORDER BY rowid LIMIT 20"
        ):
            candidates.append(
                (str(row["created_at"]), int(row["shard_rowid"]), db, row)
            )
    if not candidates:
        return False
    candidates.sort(key=lambda item: item[0])
    # A paused or canceled project holds its queued work: skip past it so the
    # head of the queue cannot wedge every other project.
    from .projects import stopped_for_agent

    row = next(
        (
            (candidate[2], candidate[3])
            for candidate in candidates
            if not stopped_for_agent(
                _main(conn), str(candidate[3]["assignee_id"])
            )
        ),
        None,
    )
    if row is None:
        return False
    conn, row = row

    # No work starts in a project without its 立项书 (goal, reason, KPI,
    # acceptance criteria).  The lead (or the CEO above it) may start the
    # first draft: its task is held with the mandate question instead of
    # sent.  An executor or the verifier is refused until the mandate exists.
    from .projects import mandate_question, project_mandate_for_task

    task = _task_dict(row)
    task_id = task["id"]
    assignee_id = task["assignee_id"]
    project, verdict = project_mandate_for_task(conn, task)
    if project is not None and verdict == "lead":
        _hold_for_mandate(conn, bus, task_id, mandate_question(project))
        return True
    if project is not None and verdict == "wait":
        now = now_iso()
        with conn:
            conn.execute(
                """
                UPDATE tasks
                SET state = 'failed', error = 'mandate_required',
                    completed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, task_id),
            )
        _append_event(
            conn,
            bus,
            task_id,
            "failed",
            {"state": "failed", "error": "mandate_required"},
        )
        _publish_task(conn, bus, task_id)
        return True

    # The executor is the assignee, but the application it is bound to is
    # what speaks A2A: endpoint, auth, timeout and health all come from it.
    run_agent_id, agent = _runnable_agent(conn, assignee_id)
    problem = _assignee_problem(conn, agent, assignee_id)
    if problem is not None:
        now = now_iso()
        with conn:
            conn.execute(
                """
                UPDATE tasks
                SET state = 'failed', error = 'invalid_assignee',
                    completed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, task_id),
            )
        _append_event(
            conn,
            bus,
            task_id,
            "failed",
            {"state": "failed", "error": "invalid_assignee"},
        )
        _publish_task(conn, bus, task_id)
        return True

    if _agent_cooling_down(agent):
        # The circuit is open: fail fast instead of sending paid work to an
        # agent that keeps failing. Do not count this as another failure.
        _append_event(
            conn,
            bus,
            task_id,
            "agent_cooling_down",
            {
                "state": "failed",
                "error": "agent_cooling_down",
                "agent_id": assignee_id,
                "cooldown_until": agent["cooldown_until"],
            },
        )
        _fail_task(
            conn,
            bus,
            task_id,
            turn_no=0,
            error="agent_cooling_down",
            record_agent_failure=False,
        )
        return True

    initial_text = f"{task['title']}\n\n{task['description']}"
    last_turn = conn.execute(
        """
        SELECT id, turn_no, state, a2a_task_id, message_id, input_text
        FROM task_turns WHERE task_id = ?
        ORDER BY turn_no DESC LIMIT 1
        """,
        (task_id,),
    ).fetchone()
    continue_peer_task_id: str | None = None
    retry_turn = last_turn is not None and str(last_turn["state"]) in (
        "working",
        "canceling",
    )
    if retry_turn:
        # An interrupted attempt at the latest turn: reuse its number and
        # message id so the peer can deduplicate instead of running twice.
        turn_no = int(last_turn["turn_no"])
        input_text = str(last_turn["input_text"])
        if last_turn["a2a_task_id"]:
            continue_peer_task_id = str(last_turn["a2a_task_id"])
        message_id = (
            str(last_turn["message_id"])
            if last_turn["message_id"]
            else str(uuid.uuid4())
        )
    elif last_turn is None:
        turn_no = 1
        input_text = initial_text
        message_id = str(uuid.uuid4())
    else:
        # Re-queued by a follow-up: continue the same peer task when possible.
        turn_no = int(last_turn["turn_no"]) + 1
        input_text = _latest_user_text(conn, task_id) or initial_text
        if last_turn["a2a_task_id"]:
            continue_peer_task_id = str(last_turn["a2a_task_id"])
        message_id = str(uuid.uuid4())
    existing_turn = last_turn if retry_turn else None
    metadata: dict[str, Any] = {"network": task["network"]}
    if task["budget_credits"] is not None:
        metadata["budgetCredits"] = task["budget_credits"]
    if task["verify_command"] is not None:
        metadata["verifyCommand"] = task["verify_command"]
    if task["model"] is not None:
        metadata["model"] = task["model"]

    timeout_seconds = float(agent["timeout_seconds"])
    now = now_iso()
    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET state = 'working', started_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, now, task_id),
        )
        if existing_turn is None:
            conn.execute(
                """
                INSERT INTO task_turns(
                    id, task_id, turn_no, context_id, a2a_task_id,
                    message_id, input_text, state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, 'working', ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    task_id,
                    turn_no,
                    task["context_id"],
                    message_id,
                    input_text,
                    now,
                    now,
                ),
            )
        elif existing_turn["message_id"] is None:
            conn.execute(
                """
                UPDATE task_turns
                SET message_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (message_id, now, existing_turn["id"]),
            )
    a2a_task_id: str | None = None
    collected_artifacts: dict[tuple[str, ...], dict[str, Any]] = {}
    try:
        _append_event(conn, bus, task_id, "dispatched", {"state": "working"})
        _publish_task(conn, bus, task_id)

        card = await _resolve_card(conn, bus, client, agent)
        rpc = rpc_url(card, agent["endpoint"]) if card is not None else None
        token: str | None = None
        if agent["auth_type"] == "bearer" and agent["auth_ref"]:
            token = settings.secrets.get(agent["auth_ref"])

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        try:
            result = await asyncio.wait_for(
                client.send_message(
                    endpoint=agent["endpoint"],
                    rpc_url=rpc,
                    token=token,
                    text=input_text,
                    context_id=task["context_id"],
                    task_id=continue_peer_task_id,
                    message_id=message_id,
                    metadata=metadata,
                ),
                timeout=timeout_seconds,
            )
        except TimeoutError:
            _fail_task(
                conn,
                bus,
                task_id,
                turn_no=turn_no,
                error="peer_timeout",
                agent_id=run_agent_id,
                code="timeout",
            )
            return True
        except A2AError as exc:
            _fail_task(
                conn,
                bus,
                task_id,
                turn_no=turn_no,
                error=_error_text(exc),
                agent_id=run_agent_id,
                code=exc.code,
            )
            return True

        peer_state = result.state
        a2a_task_id = result.task_id
        text = result.text
        latest_result = result
        _merge_artifacts(collected_artifacts, result.artifacts)
        if a2a_task_id:
            _persist_peer_task_id(
                conn, bus, task_id, turn_no, a2a_task_id
            )

        if (
            peer_state is not None
            and peer_state not in PEER_TERMINAL_STATES
            and _cancel_requested_at(conn, task_id) is not None
            and a2a_task_id
        ):
            # A cancel arrived while SendMessage was in flight and the peer
            # is still busy; hand the turn to cancel_remote.
            _mark_canceling(conn, bus, task_id)
            await cancel_remote(conn, settings, client, bus, task_id)
            return True

        try:
            while peer_state in POLLING_PEER_STATES:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                await asyncio.sleep(min(poll_interval, remaining))
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                polled = await asyncio.wait_for(
                    client.get_task(
                        endpoint=agent["endpoint"],
                        rpc_url=rpc,
                        token=token,
                        task_id=a2a_task_id or "",
                        timeout=max(0.01, min(5.0, remaining)),
                    ),
                    timeout=remaining,
                )
                peer_state = polled.state
                a2a_task_id = polled.task_id or a2a_task_id
                text = polled.text or text
                latest_result = polled
                _merge_artifacts(collected_artifacts, polled.artifacts)
                if a2a_task_id:
                    _persist_peer_task_id(
                        conn, bus, task_id, turn_no, a2a_task_id
                    )
                if (
                    peer_state in POLLING_PEER_STATES
                    and _cancel_requested_at(conn, task_id) is not None
                    and a2a_task_id
                ):
                    _mark_canceling(conn, bus, task_id)
                    await cancel_remote(
                        conn, settings, client, bus, task_id
                    )
                    return True
        except TimeoutError:
            await _cancel_peer_quietly(
                client,
                endpoint=agent["endpoint"],
                rpc_url=rpc,
                token=token,
                task_id=a2a_task_id,
            )
            _fail_task(
                conn,
                bus,
                task_id,
                turn_no=turn_no,
                error="peer_timeout",
                agent_id=run_agent_id,
                code="timeout",
                a2a_task_id=a2a_task_id,
            )
            return True
        except A2AError as exc:
            if exc.code in ("timeout", "offline"):
                await _cancel_peer_quietly(
                    client,
                    endpoint=agent["endpoint"],
                    rpc_url=rpc,
                    token=token,
                    task_id=a2a_task_id,
                )
            _fail_task(
                conn,
                bus,
                task_id,
                turn_no=turn_no,
                error=_error_text(exc),
                agent_id=run_agent_id,
                code=exc.code,
                a2a_task_id=a2a_task_id,
            )
            return True

        cancel_requested = _cancel_requested_at(conn, task_id) is not None
        if (
            peer_state is not None
            and peer_state not in PEER_TERMINAL_STATES
            and cancel_requested
            and a2a_task_id
        ):
            # The polled peer state is not terminal yet (e.g. input_required)
            # but a cancel is pending; release the slot via cancel_remote.
            _mark_canceling(conn, bus, task_id)
            await cancel_remote(conn, settings, client, bus, task_id)
            return True

        if collected_artifacts:
            try:
                store_artifacts(
                    conn,
                    settings,
                    task_id,
                    list(collected_artifacts.values()),
                )
            except Exception:
                # A failed or partial artifact set must not be recorded as a
                # successful completion; release the turn as artifact_error.
                logger.exception(
                    "artifact storage failed for task %s", task_id
                )
                _fail_task(
                    conn,
                    bus,
                    task_id,
                    turn_no=turn_no,
                    error="artifact_error",
                    a2a_task_id=a2a_task_id,
                )
                return True

        error: str | None = None
        if peer_state is None:
            # A direct message reply carries no task state; treat as complete.
            local_state = "completed"
        else:
            local_state = PEER_STATE_MAP.get(peer_state, "")
            if not local_state:
                local_state = "failed"
                error = f"peer_state:{peer_state}"

        if local_state == "failed" and error is None:
            # The peer failed without an unmapped state (e.g.
            # TASK_STATE_FAILED); surface its semantic error code instead of
            # leaving ``error`` empty.
            error = _peer_error_code(latest_result)

        _finish_task(
            conn,
            bus,
            task_id,
            turn_no=turn_no,
            state=local_state,
            a2a_task_id=a2a_task_id,
            text=text,
            input_text=input_text,
            error=error,
            write_user_message=turn_no == 1,
        )
        if cancel_requested and local_state in TERMINAL_STATES:
            # The operation's own peer terminal wins over a locally written
            # canceled/failed state from cancel_remote.
            _append_event(
                conn,
                bus,
                task_id,
                "cancel_raced_completion"
                if local_state == "completed"
                else "cancel_raced_terminal",
                {"state": local_state},
            )
    except Exception:
        # Never leave the in-flight slot wedged after an unexpected error
        # (client bug, malformed URL, sqlite failure). CancelledError is a
        # BaseException and still propagates to the dispatcher loop.
        logger.exception("dispatch failed unexpectedly for task %s", task_id)
        _fail_internal(
            conn, bus, task_id, turn_no=turn_no, a2a_task_id=a2a_task_id
        )
    return True


async def dispatcher_loop(
    conn: sqlite3.Connection,
    settings: Settings,
    client: A2AClient,
    bus: EventBus,
    stop_event: asyncio.Event,
    interval: float = 1.0,
) -> None:
    """Dispatch queued tasks one at a time until *stop_event* is set."""
    while not stop_event.is_set():
        try:
            await dispatch_once(conn, settings, client, bus)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("dispatcher iteration failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except TimeoutError:
            pass


@dataclass
class RecoveryReport:
    """Result of restart reconciliation.

    ``count`` is the number of in-flight tasks examined; ``adopted`` lists the
    task ids whose peer work is still running and must be followed by
    :func:`adopt_task`.
    """

    count: int = 0
    adopted: list[str] = field(default_factory=list)


def _latest_turn(
    conn: sqlite3.Connection, task_id: str
) -> sqlite3.Row | None:
    conn = _db(conn, task_id)
    return conn.execute(
        """
        SELECT turn_no, input_text, a2a_task_id FROM task_turns
        WHERE task_id = ? ORDER BY turn_no DESC LIMIT 1
        """,
        (task_id,),
    ).fetchone()


def _fail_interrupted(
    conn: sqlite3.Connection,
    bus: EventBus,
    task_id: str,
    error: str,
) -> None:
    """Fail an in-flight task that cannot be safely resumed.

    Restart/shutdown failures are not the peer's fault, so they do not count
    toward the agent circuit breaker.
    """
    turn = _latest_turn(conn, task_id)
    _fail_task(
        conn,
        bus,
        task_id,
        turn_no=int(turn["turn_no"]) if turn is not None else 0,
        error=error,
        record_agent_failure=False,
    )


async def _peer_rpc_and_token(
    conn: sqlite3.Connection,
    settings: Settings,
    client: A2AClient,
    bus: EventBus,
    agent: sqlite3.Row,
) -> tuple[str | None, str | None]:
    """Resolve the JSON-RPC URL and bearer token for one agent."""
    card = await _resolve_card(conn, bus, client, agent)
    rpc = rpc_url(card, agent["endpoint"]) if card is not None else None
    token: str | None = None
    if agent["auth_type"] == "bearer" and agent["auth_ref"]:
        token = settings.secrets.get(agent["auth_ref"])
    return rpc, token


def _peer_unavailable(exc: A2AError) -> bool:
    """True for "the peer no longer knows this task" style errors."""
    return exc.code in ("offline", "timeout", "not_found") or (
        "-32001" in exc.message
    )


def _peer_error_code(result: A2AResult) -> str | None:
    """Return the peer task's ``metadata.errorCode``, if it carries one.

    Peers report semantic failures (``verification_failed``,
    ``budget_exceeded``, ...) through the task metadata rather than the A2A
    state alone, so surface it as the local error string. The helper accepts
    both a bare Task and its ``{"task": ...}`` wrapper and never raises.
    """
    try:
        raw = result.raw
        if not isinstance(raw, dict):
            return None
        # ``raw`` is normally the full JSON-RPC envelope; tolerate callers
        # (and future clients) that pass the unwrapped result instead.
        inner = raw.get("result")
        if isinstance(inner, dict):
            raw = inner
        task = raw.get("task")
        if isinstance(task, dict):
            raw = task
        metadata = raw.get("metadata")
        if not isinstance(metadata, dict):
            return None
        code = metadata.get("errorCode")
        if isinstance(code, str) and code and len(code) <= 64:
            return code
    except Exception:  # pragma: no cover - defensive, never raise
        logger.exception("could not read peer errorCode")
    return None


def _settle_from_peer(
    conn: sqlite3.Connection,
    settings: Settings,
    bus: EventBus,
    task_id: str,
    *,
    peer_state: str | None,
    a2a_task_id: str | None,
    text: str,
    artifacts: list[dict[str, Any]],
    error_code: str | None = None,
) -> None:
    """Persist a peer-derived terminal/interrupted state for an in-flight task."""
    turn = _latest_turn(conn, task_id)
    turn_no = int(turn["turn_no"]) if turn is not None else 0
    input_text = str(turn["input_text"]) if turn is not None else ""
    local_state = PEER_STATE_MAP.get(peer_state or "")
    if local_state is None:
        _fail_task(
            conn,
            bus,
            task_id,
            turn_no=turn_no,
            error=f"peer_state:{peer_state}",
            a2a_task_id=a2a_task_id,
            record_agent_failure=False,
        )
        return
    if artifacts:
        try:
            store_artifacts(conn, settings, task_id, artifacts)
        except Exception:
            logger.exception(
                "artifact storage failed while settling task %s", task_id
            )
            _fail_task(
                conn,
                bus,
                task_id,
                turn_no=turn_no,
                error="artifact_error",
                a2a_task_id=a2a_task_id,
                record_agent_failure=False,
            )
            return
    _finish_task(
        conn,
        bus,
        task_id,
        turn_no=turn_no,
        state=local_state,
        a2a_task_id=a2a_task_id,
        text=text,
        input_text=input_text,
        error=error_code,
        write_user_message=turn_no == 1,
    )


async def recover_on_startup(
    conn: sqlite3.Connection,
    settings: Settings,
    client: A2AClient,
    bus: EventBus,
) -> RecoveryReport:
    """Reconcile tasks left mid-flight by a previous process.

    For each ``working``/``canceling`` task:

    * a pending cancel (``canceling`` state or ``cancel_requested_at`` set)
      is replayed through :func:`cancel_remote` first, so the request is not
      forgotten or turned into an adoption;
    * without a peer task id, fail it as ``interrupted_by_restart``;
    * with a peer task id, ask the peer (``GetTask``). A still-active peer
      task is adopted (local state stays ``working``) and later settled by
      :func:`adopt_task`; a terminal/input-required peer is settled now; an
      unavailable peer (``-32001``/offline/timeout) fails the local task.
    """
    pool = pool_of(conn)
    task_dbs = [conn]
    if pool is not None:
        pool.discover()
        task_dbs = pool.task_dbs()
    rows = [
        row
        for db in task_dbs
        for row in db.execute(
            f"""
            SELECT id, state, assignee_id, a2a_task_id, cancel_requested_at
            FROM tasks
            WHERE state IN ({",".join("?" for _ in IN_FLIGHT_STATES)})
            ORDER BY rowid
            """,
            IN_FLIGHT_STATES,
        )
    ]
    report = RecoveryReport(count=len(rows))
    for row in rows:
        task_id = row["id"]
        if row["state"] == "canceling" or row["cancel_requested_at"] is not None:
            # A cancel was requested before the restart. Replay it instead of
            # adopting the paid peer work. ``cancel_remote`` records
            # ``cancel_unconfirmed`` when there is no peer task id or the peer
            # is unreachable, so no branch here may block forever.
            await cancel_remote(conn, settings, client, bus, task_id)
            continue
        a2a_task_id = row["a2a_task_id"]
        if not a2a_task_id:
            _fail_interrupted(
                conn, bus, task_id, "interrupted_by_restart"
            )
            continue
        _run_id, agent = _runnable_agent(conn, row["assignee_id"])
        if agent is None or not agent["endpoint"]:
            _fail_interrupted(
                conn, bus, task_id, "interrupted_by_restart"
            )
            continue
        try:
            rpc, token = await _peer_rpc_and_token(
                conn, settings, client, bus, agent
            )
            result = await asyncio.wait_for(
                client.get_task(
                    endpoint=agent["endpoint"],
                    rpc_url=rpc,
                    token=token,
                    task_id=a2a_task_id,
                    timeout=5.0,
                ),
                timeout=6.0,
            )
        except asyncio.CancelledError:
            raise
        except A2AError as exc:
            logger.info(
                "restart recovery: peer task %s %s for task %s: %s",
                a2a_task_id,
                "unavailable" if _peer_unavailable(exc) else "errored",
                task_id,
                exc.message,
            )
            _fail_interrupted(
                conn, bus, task_id, "interrupted_by_restart"
            )
            continue
        except Exception:
            logger.exception(
                "restart recovery: GetTask failed for task %s", task_id
            )
            _fail_interrupted(
                conn, bus, task_id, "interrupted_by_restart"
            )
            continue

        peer_state = result.state or ""
        if peer_state in POLLING_PEER_STATES:
            # The paid peer work is still running: keep the local slot busy
            # so the dispatcher cannot send another task, and adopt it.
            now = now_iso()
            turn = _latest_turn(conn, task_id)
            with conn:
                conn.execute(
                    """
                    UPDATE tasks SET state = 'working', updated_at = ?
                    WHERE id = ? AND state IN (?, ?)
                    """,
                    (now, task_id, *IN_FLIGHT_STATES),
                )
                if turn is not None:
                    conn.execute(
                        """
                        UPDATE task_turns SET state = 'working', updated_at = ?
                        WHERE task_id = ? AND turn_no = ?
                          AND state IN (?, ?)
                        """,
                        (
                            now,
                            task_id,
                            int(turn["turn_no"]),
                            *IN_FLIGHT_STATES,
                        ),
                    )
            _publish_task(conn, bus, task_id)
            report.adopted.append(task_id)
        elif peer_state in PEER_STATE_MAP:
            _settle_from_peer(
                conn,
                settings,
                bus,
                task_id,
                peer_state=peer_state,
                a2a_task_id=result.task_id or a2a_task_id,
                text=result.text or "",
                artifacts=list(result.artifacts),
                error_code=_peer_error_code(result),
            )
        else:
            _fail_interrupted(
                conn, bus, task_id, "interrupted_by_restart"
            )
    return report


async def adopt_task(
    conn: sqlite3.Connection,
    settings: Settings,
    client: A2AClient,
    bus: EventBus,
    task_id: str,
    *,
    poll_interval: float = 3.0,
    max_seconds: float = 3600.0,
) -> None:
    """Follow a peer task adopted at startup until it settles locally.

    The dispatcher sees the task as in-flight and therefore stays idle while
    this coroutine holds the slot, so the follow-up is bounded by
    *max_seconds*: a peer that never leaves WORKING must not freeze the whole
    queue. On expiry the peer task is cancelled best-effort and the local
    task fails as ``adopt_timeout``. A pending cancel request observed on the
    row is delegated to :func:`cancel_remote` instead of being adopted.
    Offline/timeout/``-32001`` unavailability fails the local task as
    ``interrupted_by_restart``.
    """
    conn = _db(conn, task_id)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_seconds
    collected: dict[tuple[str, ...], dict[str, Any]] = {}
    text = ""
    # Endpoint/rpc/token resolved in the current round: the expiry path uses
    # them for a best-effort CancelTask without another round trip.
    rpc: str | None = None
    token: str | None = None
    while True:
        row = conn.execute(
            """
            SELECT state, assignee_id, a2a_task_id FROM tasks
            WHERE id = ?
            """,
            (task_id,),
        ).fetchone()
        if row is None or row["state"] not in IN_FLIGHT_STATES:
            return
        if (
            row["state"] == "canceling"
            or _cancel_requested_at(conn, task_id) is not None
        ):
            # The cancel intent survived a restart or arrived while the task
            # was being adopted: settle it through the normal cancel path
            # rather than following the paid peer work to completion.
            _mark_canceling(conn, bus, task_id)
            await cancel_remote(conn, settings, client, bus, task_id)
            return
        a2a_task_id = row["a2a_task_id"]
        if not a2a_task_id:
            _fail_interrupted(
                conn, bus, task_id, "interrupted_by_restart"
            )
            return
        _run_id, agent = _runnable_agent(conn, row["assignee_id"])
        if agent is None or not agent["endpoint"]:
            _fail_interrupted(
                conn, bus, task_id, "interrupted_by_restart"
            )
            return
        if loop.time() >= deadline:
            # Deadline reached before this poll: do not occupy the only
            # dispatch slot forever. Cancel with what this round has resolved
            # (rpc/token may still be None on the first round; the client
            # falls back to the agent endpoint).
            await _cancel_peer_quietly(
                client,
                endpoint=agent["endpoint"],
                rpc_url=rpc,
                token=token,
                task_id=a2a_task_id,
            )
            _fail_interrupted(conn, bus, task_id, "adopt_timeout")
            return
        try:
            rpc, token = await _peer_rpc_and_token(
                conn, settings, client, bus, agent
            )
            result = await asyncio.wait_for(
                client.get_task(
                    endpoint=agent["endpoint"],
                    rpc_url=rpc,
                    token=token,
                    task_id=a2a_task_id,
                    timeout=5.0,
                ),
                timeout=6.0,
            )
        except asyncio.CancelledError:
            raise
        except A2AError as exc:
            logger.info(
                "adopted task %s: peer task %s %s: %s",
                task_id,
                a2a_task_id,
                "unavailable" if _peer_unavailable(exc) else "errored",
                exc.message,
            )
            _fail_interrupted(
                conn, bus, task_id, "interrupted_by_restart"
            )
            return
        except Exception:
            logger.exception(
                "adopted task %s: GetTask failed", task_id
            )
            _fail_interrupted(
                conn, bus, task_id, "interrupted_by_restart"
            )
            return

        peer_state = result.state or ""
        text = result.text or text
        _merge_artifacts(collected, result.artifacts)
        if result.task_id and result.task_id != a2a_task_id:
            turn = _latest_turn(conn, task_id)
            if turn is not None:
                _persist_peer_task_id(
                    conn,
                    bus,
                    task_id,
                    int(turn["turn_no"]),
                    result.task_id,
                )
                a2a_task_id = result.task_id

        if peer_state in POLLING_PEER_STATES:
            remaining = deadline - loop.time()
            if remaining <= 0:
                await _cancel_peer_quietly(
                    client,
                    endpoint=agent["endpoint"],
                    rpc_url=rpc,
                    token=token,
                    task_id=a2a_task_id,
                )
                _fail_interrupted(conn, bus, task_id, "adopt_timeout")
                return
            await asyncio.sleep(min(poll_interval, remaining))
            continue
        if peer_state in PEER_STATE_MAP:
            _settle_from_peer(
                conn,
                settings,
                bus,
                task_id,
                peer_state=peer_state,
                a2a_task_id=result.task_id or a2a_task_id,
                text=text,
                artifacts=list(collected.values()),
                error_code=_peer_error_code(result),
            )
            return
        _fail_interrupted(conn, bus, task_id, "interrupted_by_restart")
        return


async def shutdown_in_flight(
    conn: sqlite3.Connection,
    settings: Settings,
    client: A2AClient,
    bus: EventBus,
) -> int:
    """Stop work at shutdown: cancel peers, then fail local in-flight tasks.

    Best-effort only: a peer that cannot be reached must never block process
    exit. Running work is recorded as ``interrupted_by_shutdown`` so the UI
    does not show a permanently wedged task.
    """
    pool = pool_of(conn)
    task_dbs = [conn]
    if pool is not None:
        pool.discover()
        task_dbs = pool.task_dbs()
    rows = [
        row
        for db in task_dbs
        for row in db.execute(
            f"""
            SELECT id, assignee_id, a2a_task_id FROM tasks
            WHERE state IN ({",".join("?" for _ in IN_FLIGHT_STATES)})
            ORDER BY rowid
            """,
            IN_FLIGHT_STATES,
        )
    ]
    for row in rows:
        task_id = row["id"]
        a2a_task_id = row["a2a_task_id"]
        try:
            _run_id, agent = _runnable_agent(conn, row["assignee_id"])
            if a2a_task_id and agent is not None and agent["endpoint"]:
                # Use the stored card only: shutdown must not wait on
                # network discovery.
                card = _parse_card(agent["card_json"])
                rpc = (
                    rpc_url(card, agent["endpoint"])
                    if card is not None
                    else None
                )
                token: str | None = None
                if agent["auth_type"] == "bearer" and agent["auth_ref"]:
                    token = settings.secrets.get(agent["auth_ref"])
                await _cancel_peer_quietly(
                    client,
                    endpoint=agent["endpoint"],
                    rpc_url=rpc,
                    token=token,
                    task_id=a2a_task_id,
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - shutdown must never fail hard
            logger.info(
                "shutdown: peer cancel failed for task %s", task_id
            )
        _fail_interrupted(
            conn, bus, task_id, "interrupted_by_shutdown"
        )
    return len(rows)

"""Concrete projects: A/B/C grouping, status actions, and executor agents.

A project is not a config section: it is derived from the org.  Project A is
the lead ``lead-a`` together with the consultant and verifier of the same
letter, plus every executor agent that hangs under that lead.  Status is the
only project state that needs persisting, so it lives in ``projects`` and
survives ``seed_org``.

A project lead may create executor agents from its own conversation.  The
reply carries an ``executor_request`` (structured field, or a marker line for
peers without a schema), and the backend materialises it as a dynamic org
position with its own conversation — never as a task assignee.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from .config import Settings
from .db import now_iso
from .events import EventBus
from .pool import task_conn, registry_of
from .tasks import (
    PAUSABLE_STATES,
    TERMINAL_STATES,
    abandon_task,
    pause_task,
    resume_task,
)

EXECUTOR_MARKER = "[SUPERAGENT-EXECUTOR]"
PROJECT_STATUSES = ("active", "paused", "canceled")
STOPPED_PROJECT_STATUSES = ("paused", "canceled")
MAX_EXECUTOR_NAME = 40
MANDATE_FIELDS = ("goal", "reason", "kpi", "acceptance_criteria")
MAX_MANDATE_FIELD = 2000


class ProjectNotFound(LookupError):
    """Raised when a project id does not belong to the configured org."""


class ProjectConflict(Exception):
    """Raised when a project action does not fit its current status."""


class ProjectValidationError(Exception):
    """Raised when an executor request is malformed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _lead_letter(lead_id: str) -> str | None:
    """Return the A/B/C letter of a project lead id, or None."""
    prefix = "lead-"
    if not lead_id.startswith(prefix):
        return None
    letter = lead_id[len(prefix):]
    return letter or None


def listed_projects(conn: sqlite3.Connection, settings: Settings) -> list[dict[str, Any]]:
    """Return the configured project rows joined with their lead agents."""
    conn = registry_of(conn)
    rows = []
    for agent in settings.agents:
        if agent.kind != "agent":
            continue
        letter = _lead_letter(agent.id)
        if letter is None:
            continue
        row = conn.execute(
            "SELECT id, lead_id, name, status, goal, reason, kpi, "
            "acceptance_criteria FROM projects WHERE lead_id = ?",
            (agent.id,),
        ).fetchone()
        if row is not None:
            rows.append(dict(row))
    return rows


def seed_projects(conn: sqlite3.Connection, settings: Settings) -> None:
    """Create the project row for every configured lead, keeping status."""
    now = now_iso()
    with conn:
        for agent in settings.agents:
            if agent.kind != "agent":
                continue
            letter = _lead_letter(agent.id)
            if letter is None:
                continue
            project_id = f"project-{letter}"
            name = f"项目 {letter.upper()}"
            existing = conn.execute(
                "SELECT id FROM projects WHERE id = ? OR lead_id = ?",
                (project_id, agent.id),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    "UPDATE projects SET lead_id = ?, name = ?, updated_at = ? "
                    "WHERE id = ?",
                    (agent.id, name, now, existing["id"]),
                )
                continue
            conn.execute(
                """
                INSERT INTO projects(id, lead_id, name, status, created_at,
                                     updated_at)
                VALUES (?, ?, ?, 'active', ?, ?)
                """,
                (project_id, agent.id, name, now, now),
            )


def _project_row(conn: sqlite3.Connection, project_id: str) -> sqlite3.Row:
    conn = registry_of(conn)
    row = conn.execute(
        "SELECT id, lead_id, name, status, goal, reason, kpi, "
        "acceptance_criteria FROM projects WHERE id = ?",
        (project_id,),
    ).fetchone()
    if row is None:
        raise ProjectNotFound(project_id)
    return row


def _agent_row(
    conn: sqlite3.Connection, agent_id: str
) -> sqlite3.Row | None:
    conn = registry_of(conn)
    return conn.execute(
        "SELECT id, name, parent_id, kind, is_position, dynamic, "
        "protocol, endpoint, timeout_seconds "
        "FROM agents WHERE id = ?",
        (agent_id,),
    ).fetchone()


def _default_pool_agent(
    conn: sqlite3.Connection, settings: Settings, lead_id: str
) -> str | None:
    """Pick the application an executor agent runs on by default.

    Preference: the first dispatchable application hanging under the lead
    (``dsh`` under ``lead-a``), then any bindable dispatchable application.
    """
    conn = registry_of(conn)
    under_lead = conn.execute(
        "SELECT id FROM agents WHERE parent_id = ? AND kind = 'agent' "
        "AND protocol = 'a2a' AND endpoint IS NOT NULL AND dispatchable = 1 "
        "AND bindable = 1 ORDER BY rowid LIMIT 1",
        (lead_id,),
    ).fetchone()
    if under_lead is not None:
        return str(under_lead["id"])
    any_pool = conn.execute(
        "SELECT id FROM agents WHERE kind = 'agent' "
        "AND protocol = 'a2a' AND endpoint IS NOT NULL AND dispatchable = 1 "
        "AND bindable = 1 ORDER BY rowid LIMIT 1"
    ).fetchone()
    return str(any_pool["id"]) if any_pool is not None else None


def executor_binding_agent(
    conn: sqlite3.Connection, agent_id: str
) -> str | None:
    """Return the application an executor agent is bound to, if any.

    Only dynamic executor agents redirect work; a configured position is
    dispatched to itself as before.
    """
    conn = registry_of(conn)
    row = conn.execute(
        "SELECT id, dynamic FROM agents WHERE id = ?", (agent_id,)
    ).fetchone()
    if row is None or not bool(row["dynamic"]):
        return None
    binding = conn.execute(
        "SELECT agent_id FROM position_bindings WHERE position_id = ?",
        (agent_id,),
    ).fetchone()
    if binding is None:
        return None
    target = str(binding["agent_id"])
    if target == agent_id:
        return None
    return target


def project_members(
    conn: sqlite3.Connection, lead_id: str
) -> list[dict[str, Any]]:
    """Return the project's members in role order (lead → executors).

    Only positions belong to a project: the lead, its letter-matched
    consultant and verifier, and the executor agents hanging directly under
    the lead.  The application pool (``position = false`` agents such as
    ``dsh``) hangs under a lead for convenience but is not a member; it is
    what an executor agent runs on.
    """
    conn = registry_of(conn)
    letter = _lead_letter(lead_id)
    members: list[dict[str, Any]] = []

    def with_binding(row: sqlite3.Row) -> dict[str, Any]:
        binding = conn.execute(
            "SELECT b.agent_id, ba.name AS agent_name FROM position_bindings b "
            "LEFT JOIN agents ba ON ba.id = b.agent_id "
            "WHERE b.position_id = ?",
            (row["id"],),
        ).fetchone()
        return {
            "id": row["id"],
            "name": row["name"],
            "agent_id": binding["agent_id"] if binding is not None else None,
            "agent_name": binding["agent_name"] if binding is not None else None,
        }

    lead = _agent_row(conn, lead_id)
    if lead is not None:
        members.append(
            {**with_binding(lead), "role": "lead", "dynamic": False}
        )
    for role, prefix in (("consultant", "consultant-"), ("verifier", "verifier-")):
        if letter is None:
            continue
        row = _agent_row(conn, f"{prefix}{letter}")
        if row is not None:
            members.append(
                {**with_binding(row), "role": role,
                 "dynamic": bool(row["dynamic"])}
            )
    # Executor agents are positions under the lead; the application pool
    # (``is_position = 0``) stays out of the member list.
    for row in conn.execute(
        "SELECT id, name, dynamic, is_position FROM agents "
        "WHERE parent_id = ? AND is_position = 1 ORDER BY rowid",
        (lead_id,),
    ):
        members.append(
            {**with_binding(row), "role": "executor",
             "dynamic": bool(row["dynamic"])}
        )
    return members


def _member_ids(conn: sqlite3.Connection, lead_id: str) -> set[str]:
    conn = registry_of(conn)
    return {member["id"] for member in project_members(conn, lead_id)}


def mandate_of(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    """Return a project row's 立项书 fields and whether all four are filled."""
    values = {
        "goal": str(row["goal"] or ""),
        "reason": str(row["reason"] or ""),
        "kpi": str(row["kpi"] or ""),
        "acceptance_criteria": str(row["acceptance_criteria"] or ""),
    }
    return {
        **values,
        "mandated": all(values[field].strip() for field in MANDATE_FIELDS),
    }


def set_project_mandate(
    conn: sqlite3.Connection,
    bus: EventBus,
    project_id: str,
    values: dict[str, Any],
) -> dict[str, Any]:
    """Record a project's 立项书; every field must be non-blank."""
    _project_row(conn, project_id)
    cleaned: dict[str, str] = {}
    for field in MANDATE_FIELDS:
        text = str(values.get(field, "")).strip()
        if not text:
            raise ProjectValidationError(
                "invalid_mandate",
                "立项书四项都要填：目标、原因、KPI、验收标准。",
            )
        if len(text) > MAX_MANDATE_FIELD:
            raise ProjectValidationError(
                "invalid_mandate",
                f"立项书每项不能超过 {MAX_MANDATE_FIELD} 个字符。",
            )
        cleaned[field] = text
    now = now_iso()
    with conn:
        conn.execute(
            "UPDATE projects SET goal = ?, reason = ?, kpi = ?, "
            "acceptance_criteria = ?, updated_at = ? WHERE id = ?",
            (
                cleaned["goal"],
                cleaned["reason"],
                cleaned["kpi"],
                cleaned["acceptance_criteria"],
                now,
                project_id,
            ),
        )
    row = _project_row(conn, project_id)
    result = project_dict(conn, dict(row))
    bus.publish(
        {"type": "project.updated", "data": {"id": project_id,
                                              "mandated": True}}
    )
    return result


def mandate_question(project: dict[str, Any]) -> str:
    """The question a held task carries until the project is mandated."""
    return (
        f"项目「{project['name']}」还没有立项书，任务先停在等待立项。"
        "请补齐四件事：① 目标——这个项目要做什么、做完交付什么；"
        "② 原因——为什么要做它；③ KPI——用哪些数字衡量成功；"
        "④ 验收标准——达到什么才算完成。"
        f"在网页上打开项目卡片填写，或 PATCH /api/projects/{project['id']}"
        "/mandate；也可以直接回复本任务，按四行填写："
        "目标：… 原因：… KPI：… 验收标准：…。四步都填好之后任务即继续。"
    )


def project_mandate_for_task(
    conn: sqlite3.Connection, task_row: Any
) -> tuple[dict[str, Any] | None, str]:
    """Return the task's project and whether the task may start.

    A task belongs to a project when its assignee is a member or its creator
    is the lead.  The verdict is one of:

    * ``"lead"`` — the project has no 立项书 yet, but the task is assigned to
      the lead or to a position above it (the CEO): it may start the first
      draft, so the dispatcher holds it with the mandate question.
    * ``"wait"`` — the project has no 立项书 and an executor or the verifier
      wants to start: no work happens before the mandate exists.
    * ``"ok"`` — the project is mandated, or the task belongs to no project.
    """
    conn = registry_of(conn)
    for row in conn.execute(
        "SELECT id, lead_id, name, status, goal, reason, kpi, "
        "acceptance_criteria FROM projects"
    ):
        members = _member_ids(conn, row["lead_id"])
        if (
            task_row["assignee_id"] not in members
            and task_row["created_by"] != row["lead_id"]
        ):
            continue
        project = project_dict(conn, dict(row))
        if project["mandated"]:
            return project, "ok"
        if _is_lead_or_above(conn, str(task_row["assignee_id"]), row["lead_id"]):
            return project, "lead"
        return project, "wait"
    return None, "ok"


def _is_lead_or_above(
    conn: sqlite3.Connection, agent_id: str, lead_id: str
) -> bool:
    """Whether *agent_id* is the lead itself or its ancestor in the org."""
    conn = registry_of(conn)
    cursor: str | None = lead_id
    for _ in range(16):
        if cursor == agent_id:
            return True
        row = conn.execute(
            "SELECT parent_id FROM agents WHERE id = ?", (cursor,)
        ).fetchone()
        if row is None:
            return False
        cursor = row["parent_id"]
    return False


def _task_dbs(conn: sqlite3.Connection) -> list[sqlite3.Connection]:
    """The databases holding task rows: every shard when v9 isolation is on."""
    from .pool import pool_of

    pool = pool_of(conn)
    if pool is None:
        return [conn]
    pool.discover()
    return pool.task_dbs()


def project_task_ids(
    conn: sqlite3.Connection, lead_id: str
) -> list[str]:
    """Tasks that belong to the project: assigned to a member or created by it."""
    members = _member_ids(conn, lead_id)
    ids: list[str] = []
    for db in _task_dbs(conn):
        for row in db.execute(
            "SELECT id, assignee_id, created_by, state FROM tasks "
            "ORDER BY created_at DESC, rowid DESC"
        ):
            if row["assignee_id"] in members or row["created_by"] == lead_id:
                ids.append(row["id"])
    return ids


def project_dict(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    settings: Settings | None = None,
) -> dict[str, Any]:
    conn = registry_of(conn)
    lead_id = str(row["lead_id"])
    lead = _agent_row(conn, lead_id)
    members = project_members(conn, lead_id)
    member_ids = {member["id"] for member in members}
    counts = {"active": 0, "paused": 0, "terminal": 0, "total": 0}
    for db in _task_dbs(conn):
        for task in db.execute(
            "SELECT id, assignee_id, created_by, state FROM tasks"
        ):
            if (
                task["assignee_id"] not in member_ids
                and task["created_by"] != lead_id
            ):
                continue
            counts["total"] += 1
            state = str(task["state"])
            if state in ("queued", "working", "input_required", "canceling"):
                counts["active"] += 1
            elif state == "paused":
                counts["paused"] += 1
            elif state in TERMINAL_STATES:
                counts["terminal"] += 1
    return {
        "id": row["id"],
        "name": row["name"],
        "lead_id": lead_id,
        "lead_name": lead["name"] if lead is not None else lead_id,
        "status": row["status"],
        "members": members,
        "executors": [
            member for member in members if member["role"] == "executor"
        ],
        "task_counts": counts,
        "goal": row["goal"],
        "reason": row["reason"],
        "kpi": row["kpi"],
        "acceptance_criteria": row["acceptance_criteria"],
        "mandated": mandate_of(row)["mandated"],
    }


def list_projects(
    conn: sqlite3.Connection, settings: Settings
) -> list[dict[str, Any]]:
    conn = registry_of(conn)
    return [
        project_dict(conn, row, settings)
        for row in listed_projects(conn, settings)
    ]


def _transition(
    conn: sqlite3.Connection, project_id: str, *, allowed: tuple[str, ...],
    new_status: str,
) -> sqlite3.Row:
    conn = registry_of(conn)
    row = _project_row(conn, project_id)
    if row["status"] not in allowed:
        raise ProjectConflict(
            f"项目当前是 {row['status']}，不能这样操作。"
        )
    now = now_iso()
    with conn:
        conn.execute(
            "UPDATE projects SET status = ?, updated_at = ? WHERE id = ?",
            (new_status, now, project_id),
        )
    return _project_row(conn, project_id)


def pause_project(
    conn: sqlite3.Connection, bus: EventBus, project_id: str
) -> dict[str, Any]:
    """Set the project paused and pause every pausable task it owns."""
    conn = registry_of(conn)
    row = _transition(
        conn, project_id, allowed=("active",), new_status="paused"
    )
    for task_id in project_task_ids(conn, row["lead_id"]):
        state = task_conn(conn, task_id).execute(
            "SELECT state FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()["state"]
        if state in PAUSABLE_STATES:
            pause_task(conn, bus, task_id)
    result = project_dict(conn, dict(row))
    bus.publish({"type": "project.updated", "data": {"id": project_id,
                                                     "status": "paused"}})
    return result


def resume_project(
    conn: sqlite3.Connection, bus: EventBus, project_id: str
) -> dict[str, Any]:
    """Set the project active and requeue every task paused in it."""
    conn = registry_of(conn)
    row = _transition(
        conn, project_id, allowed=("paused",), new_status="active"
    )
    for task_id in project_task_ids(conn, row["lead_id"]):
        state = task_conn(conn, task_id).execute(
            "SELECT state FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()["state"]
        if state == "paused":
            resume_task(conn, bus, task_id)
    result = project_dict(conn, dict(row))
    bus.publish({"type": "project.updated", "data": {"id": project_id,
                                                     "status": "active"}})
    return result


def restart_project(
    conn: sqlite3.Connection, bus: EventBus, project_id: str
) -> dict[str, Any]:
    """Reopen a canceled project; abandoned tasks stay canceled."""
    conn = registry_of(conn)
    row = _transition(
        conn, project_id, allowed=("canceled",), new_status="active"
    )
    result = project_dict(conn, dict(row))
    bus.publish({"type": "project.updated", "data": {"id": project_id,
                                                     "status": "active"}})
    return result


async def cancel_project(
    conn: sqlite3.Connection,
    settings: Settings,
    client: Any,
    bus: EventBus,
    project_id: str,
) -> dict[str, Any]:
    """Set the project canceled and abandon every task that can still run."""
    conn = registry_of(conn)
    row = _transition(
        conn, project_id, allowed=("active", "paused"),
        new_status="canceled",
    )
    for task_id in project_task_ids(conn, row["lead_id"]):
        state = task_conn(conn, task_id).execute(
            "SELECT state FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()["state"]
        if state in TERMINAL_STATES:
            continue
        await abandon_task(conn, settings, client, bus, task_id)
    result = project_dict(conn, dict(row))
    bus.publish({"type": "project.updated", "data": {"id": project_id,
                                                     "status": "canceled"}})
    return result


def _validate_executor_request(request: dict[str, Any]) -> dict[str, str]:
    name = str(request.get("name", "")).strip()
    purpose = str(request.get("purpose", "")).strip()
    if not name:
        raise ProjectValidationError(
            "invalid_executor", "执行 Agent 必须有名字。"
        )
    if len(name) > MAX_EXECUTOR_NAME:
        raise ProjectValidationError(
            "invalid_executor",
            f"执行 Agent 名字不能超过 {MAX_EXECUTOR_NAME} 个字符。",
        )
    return {"name": name, "purpose": purpose}


def create_executor(
    conn: sqlite3.Connection,
    settings: Settings,
    bus: EventBus,
    project_id: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    """Create a dispatchable executor agent under the lead.

    An executor is a position with its own conversation *and* its own work:
    tasks assigned to it are executed by the application pool agent it is
    bound to (``position_bindings.agent_id``), so the assignee stays the
    executor while the endpoint belongs to the application.
    """
    conn = registry_of(conn)
    row = _project_row(conn, project_id)
    values = _validate_executor_request(request)
    lead_id = str(row["lead_id"])
    binding = conn.execute(
        "SELECT agent_id FROM position_bindings WHERE position_id = ?",
        (lead_id,),
    ).fetchone()
    pool = _default_pool_agent(conn, settings, lead_id)
    executor_id = f"executor-{uuid.uuid4().hex[:10]}"
    # The executor needs an endpoint only so it can be dispatched; work never
    # goes there.  Mirror the pool agent's protocol/timeout we would otherwise
    # have to look up per task.
    pool_row = _agent_row(conn, pool) if pool is not None else None
    protocol = "a2a" if pool_row is not None else "none"
    endpoint = pool_row["endpoint"] if pool_row is not None else None
    timeout = int(pool_row["timeout_seconds"]) if pool_row is not None else 300
    now = now_iso()
    with conn:
        conn.execute(
            """
            INSERT INTO agents(
                id, name, kind, protocol, endpoint, auth_type, auth_ref,
                parent_id, status, last_seen_at, card_json, timeout_seconds,
                is_position, bindable, models_json, created_at, updated_at,
                dispatchable, dynamic
            ) VALUES (?, ?, 'agent', ?, ?, 'none', NULL, ?,
                      'unknown', NULL, NULL, ?, 1, 0, '[]', ?, ?, 1, 1)
            """,
            (executor_id, values["name"], protocol, endpoint, lead_id,
             timeout, now, now),
        )
        conn.execute(
            """
            INSERT INTO position_bindings(
                position_id, agent_id, fixed, use_default, default_agent_id,
                context_id, created_at, updated_at)
            VALUES (?, ?, 0, 1, ?, ?, ?, ?)
            """,
            (
                executor_id,
                pool if pool is not None else executor_id,
                pool if pool is not None else None,
                str(uuid.uuid4()),
                now,
                now,
            ),
        )
    bus.publish(
        {"type": "agent.updated", "data": {"id": executor_id,
                                            "parent_id": lead_id}}
    )
    bus.publish(
        {"type": "project.updated", "data": {"id": project_id,
                                              "executor_id": executor_id}}
    )
    pool_name = (
        pool_row["name"] if pool_row is not None
        else (binding["agent_id"] if binding is not None else executor_id)
    )
    return {
        "id": executor_id,
        "name": values["name"],
        "purpose": values["purpose"],
        "parent_id": lead_id,
        "agent_id": pool if pool is not None else executor_id,
        "agent_name": pool_name,
        "dynamic": True,
    }


def project_for_position(
    conn: sqlite3.Connection, position_id: str
) -> sqlite3.Row | None:
    """Return the project a position leads, or None."""
    conn = registry_of(conn)
    return conn.execute(
        "SELECT id, lead_id, name, status FROM projects WHERE lead_id = ?",
        (position_id,),
    ).fetchone()


def _insert_system_note(
    conn: sqlite3.Connection,
    bus: EventBus,
    position_id: str,
    lead_id: str | None,
    text: str,
) -> None:
    """Add a backend note to the lead's conversation (agent_id NULL)."""
    conn = registry_of(conn)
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
            "data": {"position_id": position_id, "lead_id": lead_id,
                     "state": "system"},
        }
    )


def handle_executor_request(
    conn: sqlite3.Connection,
    settings: Settings,
    bus: EventBus,
    position_id: str,
    lead_id: str | None,
    request: dict[str, Any],
) -> dict[str, Any] | None:
    """Create the requested executor when *position_id* leads a project."""
    conn = registry_of(conn)
    project = project_for_position(conn, position_id)
    if project is None:
        return None
    executor = create_executor(conn, settings, bus, project["id"], request)
    _insert_system_note(
        conn,
        bus,
        position_id,
        lead_id,
        f"已创建执行 Agent「{executor['name']}」，它有自己的对话，"
        f"接到的任务由 {executor['agent_id']} 执行；本项目完成前它归你管理。",
    )
    return executor


def extract_executor_request(
    artifacts: list[dict[str, Any]], text: str
) -> tuple[str, dict[str, Any] | None]:
    """Split a reply into display text and at most one executor request."""
    requests: list[dict[str, Any]] = []
    for artifact in artifacts:
        for part in artifact.get("parts") or []:
            raw = part.get("text") if isinstance(part, dict) else None
            if not isinstance(raw, str):
                continue
            try:
                parsed = json.loads(raw)
            except ValueError:
                continue
            if isinstance(parsed, dict) and isinstance(
                parsed.get("executor_request"), dict
            ):
                requests.append(parsed["executor_request"])
    kept: list[str] = []
    for line in text.splitlines():
        if EXECUTOR_MARKER in line:
            try:
                parsed = json.loads(line.split(EXECUTOR_MARKER, 1)[1])
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                requests.append(parsed)
            continue
        kept.append(line)
    cleaned = "\n".join(kept).strip()
    if not requests:
        return cleaned, None
    first = requests[0]
    request = {
        "name": str(first.get("name", "")).strip(),
        "purpose": str(first.get("purpose", "")).strip(),
    }
    if not request["name"]:
        return cleaned, None
    if len(requests) > 1:
        cleaned = (
            f"{cleaned}\n（本轮另有 {len(requests) - 1} 条执行 Agent 申请已忽略，"
            "请逐条提出。）"
        ).strip()
    return cleaned, request


def stopped_for_agent(conn: sqlite3.Connection, agent_id: str) -> bool:
    """Whether *agent_id* belongs to a paused or canceled project.

    Walks the ``parent_id`` chain from the agent up to a project lead.  Used
    by the dispatcher so a paused project's queued work never leaves the
    queue even when it was created bypassing the project actions.
    """
    conn = registry_of(conn)
    cursor: str | None = agent_id
    seen: set[str] = set()
    for _ in range(16):
        if cursor is None or cursor in seen:
            return False
        seen.add(cursor)
        row = conn.execute(
            "SELECT 1 FROM projects WHERE lead_id = ? AND status IN (?, ?) "
            "LIMIT 1",
            (cursor, *STOPPED_PROJECT_STATUSES),
        ).fetchone()
        if row is not None:
            return True
        parent = conn.execute(
            "SELECT parent_id FROM agents WHERE id = ?", (cursor,)
        ).fetchone()
        if parent is None:
            return False
        cursor = parent["parent_id"]
    return False

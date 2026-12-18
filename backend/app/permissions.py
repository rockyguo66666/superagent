"""Position permission requests and their 危险评定部 ruling.

A position conversation that needs a permission it does not have answers with
a ``permission_request``.  The record lives in ``position_permissions``,
independent of any A2A task's lifetime: the ruling is one direct call to the
危险评定部 endpoint, and an approval is a *new* message on the same context.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from .config import Settings
from .db import now_iso
from .events import EventBus

PERMISSION_MARKER = "[SUPERAGENT-PERMISSION]"
APPROVED_PREFIX = "[老板批准]"
REJECTED_PREFIX = "[老板不批准]"
TIMEOUT_PREFIX = "[超时未批]"
AUTO_APPROVED_PREFIX = "[危险评定部 · 低危自动批准]"
DEFAULT_DEADLINE_SECONDS = 180


class PermissionNotFound(LookupError):
    """Raised when a permission id does not exist."""


class PermissionConflict(Exception):
    """Raised when a decision does not fit the record's current state."""


def extract_permission_request(
    artifacts: list[dict[str, Any]], text: str
) -> tuple[str, dict[str, Any] | None]:
    """Split a reply into display text and at most one permission request.

    Structured roles put the request in their JSON artifact; peers without a
    schema (Hermes) emit a marker line instead.  Extra requests in the same
    reply are dropped, and the reply says how many.
    """
    requests: list[dict[str, Any]] = []
    for artifact in artifacts:
        for raw in _text_parts(artifact.get("parts")):
            parsed = _json_object(raw)
            if parsed is not None and isinstance(
                parsed.get("permission_request"), dict
            ):
                requests.append(parsed["permission_request"])
    kept_lines: list[str] = []
    for line in text.splitlines():
        if PERMISSION_MARKER in line:
            parsed = _json_object(line.split(PERMISSION_MARKER, 1)[1])
            if parsed is not None:
                requests.append(parsed)
            continue
        kept_lines.append(line)
    cleaned = "\n".join(kept_lines).strip()
    if not requests:
        return cleaned, None
    first = requests[0]
    request = {
        "permission": str(first.get("permission", "")).strip(),
        "reason": str(first.get("reason", "")).strip(),
        "scope": str(first.get("scope", "")).strip(),
    }
    if not request["permission"] or not request["reason"]:
        return cleaned, None
    if len(requests) > 1:
        cleaned = f"{cleaned}\n{describe_ignored(len(requests) - 1)}".strip()
    return cleaned, request


def describe_ignored(count: int) -> str:
    return f"（本轮另有 {count} 条权限申请已忽略，请逐条提出。）"


_PERMISSION_SELECT = """
SELECT p.id, p.position_id, p.lead_id, p.agent_id, p.request_json,
       p.risk_json, p.risk_level, p.status, p.continuation_state,
       p.continuation_error, p.decision_text, p.decided_by,
       p.expires_at, p.created_at, p.updated_at,
       a.name AS position_name,
       l.name AS lead_name
FROM position_permissions p
LEFT JOIN agents a ON a.id = p.position_id
LEFT JOIN agents l ON l.id = p.lead_id
"""


def create_permission_request(
    conn: sqlite3.Connection,
    bus: EventBus,
    position_id: str,
    lead_id: str | None,
    agent_id: str,
    request: dict[str, Any],
    *,
    deadline_seconds: int = DEFAULT_DEADLINE_SECONDS,
) -> dict[str, Any]:
    """Record a pending permission request and announce it.

    A card carries ``expires_at``: a request the boss leaves unanswered past
    that instant is treated as a rejection by
    :func:`sweep_expired_permissions`.  ``deadline_seconds=0`` disables the
    clock for this record.
    """
    permission_id = str(uuid.uuid4())
    now = now_iso()
    expires_at = None
    if deadline_seconds > 0:
        expires_at = (
            datetime.now(UTC) + timedelta(seconds=deadline_seconds)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn:
        conn.execute(
            """
            INSERT INTO position_permissions(
                id, position_id, lead_id, agent_id, request_json, status,
                expires_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (
                permission_id,
                position_id,
                lead_id,
                agent_id,
                json.dumps(request, ensure_ascii=False),
                expires_at,
                now,
                now,
            ),
        )
    record = get_permission(conn, permission_id)
    bus.publish(
        {
            "type": "permission.updated",
            "data": {
                "id": permission_id,
                "position_id": position_id,
                "lead_id": lead_id,
                "status": "pending",
            },
        }
    )
    return record


def list_permissions(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    position_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return permission records, newest last."""
    clauses: list[str] = []
    params: list[Any] = []
    if status is not None:
        clauses.append("p.status = ?")
        params.append(status)
    if position_id is not None:
        clauses.append("p.position_id = ?")
        params.append(position_id)
    query = _PERMISSION_SELECT
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY p.rowid"
    return [_row_dict(row) for row in conn.execute(query, params)]


def get_permission(
    conn: sqlite3.Connection, permission_id: str
) -> dict[str, Any]:
    row = conn.execute(
        _PERMISSION_SELECT + " WHERE p.id = ?", (permission_id,)
    ).fetchone()
    if row is None:
        raise PermissionNotFound(permission_id)
    return _row_dict(row)


async def decide_permission(
    conn: sqlite3.Connection,
    settings: Settings,
    bus: EventBus,
    permission_id: str,
    *,
    approve: bool,
    note: str | None = None,
    resend: bool = False,
) -> dict[str, Any]:
    """Record the boss's decision and send it back into the conversation.

    A decision is never blocked on the ruling: approving while 危险评定部 is
    still thinking is allowed, and the record says the approval was made
    without one.
    """
    # Imported inside the function: ``positions`` imports ``permissions``.
    from .positions import PositionBusy

    row = get_permission(conn, permission_id)
    if resend:
        # ``auto_approved`` is included because the card offers 重发 for any
        # failed continuation, and an interrupted auto-approval is one.
        if row["status"] not in ("approved", "rejected", "auto_approved"):
            raise PermissionConflict("这条申请还没有批复，不能重发。")
        if row["continuation_state"] != "failed":
            raise PermissionConflict("这条申请的批复已经送达对话，无需重发。")
        status = row["status"]
        if note is None:
            note = row["decision_text"]
    else:
        if row["status"] != "pending":
            raise PermissionConflict("这条申请已经处理过了。")
        status = "approved" if approve else "rejected"
        if row["risk_level"] is None and note is None:
            # The record and the message differ: the record says the boss
            # acted without a ruling, the message must not claim an approval
            # the boss did not give.
            note = (
                "未经裁定，老板直接批准"
                if approve
                else "未经裁定，老板直接拒绝"
            )
    auto = status == "auto_approved"
    approved = status in ("approved", "auto_approved")
    if auto:
        text = f"{AUTO_APPROVED_PREFIX} 权限：{row['permission']}。请继续完成任务。"
    else:
        text = _decision_text(row, approved=approved, note=note)
    decided_by = "auto" if auto else "boss"
    try:
        turn = _continue_conversation(conn, settings, bus, row, text)
    except PositionBusy as exc:
        # The thread is mid-turn: keep the decision, record that it did not
        # land, and let the card offer 重发.
        _transition(
            conn,
            permission_id,
            expect_status=row["status"],
            status=status,
            decided_by=decided_by,
            decision_text=note,
            continuation_state="failed",
            continuation_error=str(exc),
            updated_at=now_iso(),
        )
        record = get_permission(conn, permission_id)
        bus.publish(
            {
                "type": "permission.updated",
                "data": {
                    "id": permission_id,
                    "position_id": record["position_id"],
                    "lead_id": record["lead_id"],
                    "status": record["status"],
                    "continuation_state": record["continuation_state"],
                },
            }
        )
        return record
    # The decision is written only if nobody else moved the row: a resend of
    # an auto-approved request must not relabel it as the boss's.
    _transition(
        conn,
        permission_id,
        expect_status=row["status"],
        status=status,
        decided_by=decided_by,
        decision_text=note,
        continuation_state="pending",
        continuation_error=None,
        updated_at=now_iso(),
    )
    bus.publish(
        {
            "type": "permission.updated",
            "data": {
                "id": permission_id,
                "position_id": row["position_id"],
                "lead_id": row["lead_id"],
                "status": status,
                "turn_id": turn["id"],
            },
        }
    )
    return get_permission(conn, permission_id)


def _decision_text(
    row: dict[str, Any], *, approved: bool, note: str | None
) -> str:
    """Build the message that carries the decision back into the chat."""
    if approved:
        head = f"{APPROVED_PREFIX} 权限：{row['permission']}。"
        tail = "请继续完成任务。"
        middle = f"备注：{note}。" if note else ""
    else:
        head = f"{REJECTED_PREFIX} 权限：{row['permission']}。"
        tail = "请给出替代方案，或说明为什么无法继续。"
        reason = note or row.get("risk_reason")
        middle = f"裁定：{reason}。" if reason else ""
    return f"{head}{middle}{tail}"


def _continue_conversation(
    conn: sqlite3.Connection,
    settings: Settings,
    bus: EventBus,
    row: dict[str, Any],
    text: str,
) -> dict[str, Any]:
    """Send one backend message into the chat and track its delivery."""
    # Imported inside the function: ``positions`` imports ``permissions``.
    from .positions import create_position_message, start_position_turn

    _, turn = create_position_message(
        conn,
        bus,
        row["position_id"],
        text,
        lead_id=row["lead_id"],
        internal=True,
    )
    task = start_position_turn(
        conn, settings, bus, row["position_id"], turn["id"], text
    )
    delivery = asyncio.create_task(
        _deliver(conn, bus, row["id"], turn["id"], task)
    )
    _BACKGROUND_TASKS.add(delivery)
    delivery.add_done_callback(_BACKGROUND_TASKS.discard)
    return turn


async def _deliver(
    conn: sqlite3.Connection,
    bus: EventBus,
    permission_id: str,
    turn_id: str,
    task: asyncio.Task[None],
) -> None:
    """Record whether the continuation turn reached the conversation."""
    try:
        await task
    except Exception:  # noqa: BLE001 - the turn row carries the reason
        pass
    turn = conn.execute(
        "SELECT state, error FROM position_turns WHERE id = ?", (turn_id,)
    ).fetchone()
    delivered = turn is not None and turn["state"] == "completed"
    error = None
    if not delivered:
        error = (
            turn["error"]
            if turn is not None and turn["error"]
            else "对话没有收到这条批复。"
        )
    with conn:
        conn.execute(
            "UPDATE position_permissions SET continuation_state = ?,"
            " continuation_error = ?, updated_at = ? WHERE id = ?",
            ("sent" if delivered else "failed", error, now_iso(), permission_id),
        )
    record = get_permission(conn, permission_id)
    bus.publish(
        {
            "type": "permission.updated",
            "data": {
                "id": permission_id,
                "position_id": record["position_id"],
                "lead_id": record["lead_id"],
                "status": record["status"],
                "continuation_state": record["continuation_state"],
            },
        }
    )


_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()

# One ruling at a time: the bridge runs one turn per slug anyway, and a
# serialized ruling keeps the 危险评定部 answer ordered with the cards.
_RULING_LOCK = asyncio.Lock()
BUSY_RETRY_DELAYS = (2, 4, 8)


def _is_busy_error(exc: Exception) -> bool:
    """True when the bridge refused the call because that slug is busy."""
    message = str(exc)
    return "-32004" in message or "is busy" in message


async def rule_on_permission(
    conn: sqlite3.Connection,
    settings: Settings,
    bus: EventBus,
    permission_id: str,
) -> None:
    """Ask 危险评定部 about one permission request.

    A low-risk request with ``needs_human = false`` is approved here and the
    conversation continues; everything else (including a failed ruling) stays
    pending for the boss, with the risk fields filled in as far as we got.
    """
    async with _RULING_LOCK:
        row = get_permission(conn, permission_id)
        if row["status"] != "pending":
            return
        risk_agent = next(
            (agent for agent in settings.agents if agent.id == "risk"), None
        )
        if risk_agent is None or not risk_agent.endpoint:
            _settle_unknown(conn, bus, permission_id, "没有配置危险评定部。")
            return
        payload = await _ask_risk(settings, risk_agent, row)
        if payload is None:
            _settle_unknown(
                conn, bus, permission_id, "危险评定部没有给出可解析的裁定。"
            )
            return
        level = str(payload.get("level", "")).strip().lower()
        risk = {
            "reason": str(payload.get("reason", "")),
            "consequences": str(payload.get("consequences", "")),
            "permissions": payload.get("permissions", []),
            "needs_human": payload.get("needs_human"),
            "summary": str(payload.get("summary", "")),
        }
        auto = level == "low" and payload.get("needs_human") is False
        # The ruling awaited a network call for up to ``timeout_seconds``; the
        # boss may have decided meanwhile.  Only a row still pending at this
        # instant may be auto-approved or have its risk fields filled in.
        # A decided row keeps its decision (a rejection is never turned into
        # an auto-approval) and only gains the risk annotation.
        if auto:
            applied = _transition(
                conn,
                permission_id,
                expect_status="pending",
                risk_json=json.dumps(risk, ensure_ascii=False),
                risk_level=level or "unknown",
                status="auto_approved",
                decided_by="auto",
                updated_at=now_iso(),
            )
        else:
            applied = _transition(
                conn,
                permission_id,
                risk_json=json.dumps(risk, ensure_ascii=False),
                risk_level=level or "unknown",
                updated_at=now_iso(),
            )
        if not applied:
            # Decided while the ruling ran: annotate risk on the decided row
            # without touching its status, and do not continue the chat.
            _transition(
                conn,
                permission_id,
                risk_json=json.dumps(risk, ensure_ascii=False),
                risk_level=level or "unknown",
                updated_at=now_iso(),
            )
            current = get_permission(conn, permission_id)
            bus.publish(
                {
                    "type": "permission.updated",
                    "data": {
                        "id": permission_id,
                        "position_id": current["position_id"],
                        "lead_id": current["lead_id"],
                        "status": current["status"],
                        "risk_level": level or "unknown",
                    },
                }
            )
            return
        status = "auto_approved" if auto else "pending"
        bus.publish(
            {
                "type": "permission.updated",
                "data": {
                    "id": permission_id,
                    "position_id": row["position_id"],
                    "lead_id": row["lead_id"],
                    "status": status,
                    "risk_level": level or "unknown",
                },
            }
        )
        if auto:
            text = (
                f"{AUTO_APPROVED_PREFIX} 权限：{row['permission']}。"
                "请继续完成任务。"
            )
            _start_auto_continuation(conn, settings, bus, permission_id, row, text)


async def sweep_expired_permissions(
    conn: sqlite3.Connection,
    settings: Settings,
    bus: EventBus,
) -> int:
    """Treat every overdue pending card as a rejection.

    A request the boss leaves unanswered past ``expires_at`` is a "no": the
    record becomes ``expired``, the conversation receives the timeout note,
    and the card leaves L2 (which lists only pending rows).  The decision is
    written with an expected status of ``pending``, so a boss who answers
    while the sweep is running keeps their own decision.

    Returns the number of records settled this call.
    """
    now = now_iso()
    due = [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM position_permissions WHERE status = 'pending'"
            " AND expires_at IS NOT NULL AND expires_at <= ?",
            (now,),
        )
    ]
    settled = 0
    for permission_id in due:
        row = get_permission(conn, permission_id)
        applied = _transition(
            conn,
            permission_id,
            expect_status="pending",
            status="expired",
            decided_by="timeout",
            continuation_state="pending",
            updated_at=now,
        )
        if not applied:
            continue
        settled += 1
        text = (
            f"{TIMEOUT_PREFIX} 权限：{row['permission']}。"
            "老板在时限内没有批复，按不批准处理。"
            "请给出替代方案，或说明为什么无法继续。"
        )
        try:
            _continue_conversation(conn, settings, bus, row, text)
        except Exception:  # noqa: BLE001 - the failure is recorded on the row
            from .positions import insert_system_message

            _transition(
                conn,
                permission_id,
                continuation_state="failed",
                continuation_error="超时后没有把回执送回对话。",
                updated_at=now_iso(),
            )
            insert_system_message(
                conn,
                bus,
                row["position_id"],
                row["lead_id"],
                f"{TIMEOUT_PREFIX} 权限：{row['permission']}。"
                "超时按不批准处理，但回执没能送回对话，请重新发一句。",
            )
        bus.publish(
            {
                "type": "permission.updated",
                "data": {
                    "id": permission_id,
                    "position_id": row["position_id"],
                    "lead_id": row["lead_id"],
                    "status": "expired",
                },
            }
        )
    return settled


async def permissions_loop(
    conn: sqlite3.Connection,
    settings: Settings,
    bus: EventBus,
    stop_event: asyncio.Event,
    interval: float = 5.0,
) -> None:
    """Sweep expired permission cards until *stop_event* is set."""
    while not stop_event.is_set():
        try:
            await sweep_expired_permissions(conn, settings, bus)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - one bad pass must not end the loop
            import logging

            logging.getLogger("superagent").exception(
                "permission sweep iteration failed"
            )
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except TimeoutError:
            pass


def _start_auto_continuation(
    conn: sqlite3.Connection,
    settings: Settings,
    bus: EventBus,
    permission_id: str,
    row: dict[str, Any],
    text: str,
) -> None:
    """Continue the chat after an auto-approval, or say why it could not.

    A busy conversation line is the normal race here: the boss's own decision
    continuation is a working turn, so a ruling finishing during it lands
    exactly on this path.  Leaving the row ``auto_approved`` with no
    continuation state would hide it from L2 (the card list keeps only
    ``pending`` or ``failed``), so the failure is recorded and announced in
    the conversation itself.
    """
    # Imported inside the function: ``positions`` imports ``permissions``.
    from .positions import PositionBusy, insert_system_message

    try:
        _continue_conversation(conn, settings, bus, row, text)
    except PositionBusy as exc:
        reason = f"自动批准后对话未收到：{exc} 请重新发一句。"
        _transition(
            conn,
            permission_id,
            continuation_state="failed",
            continuation_error=str(exc),
            updated_at=now_iso(),
        )
        insert_system_message(conn, bus, row["position_id"], row["lead_id"], reason)
        record = get_permission(conn, permission_id)
        bus.publish(
            {
                "type": "permission.updated",
                "data": {
                    "id": permission_id,
                    "position_id": record["position_id"],
                    "lead_id": record["lead_id"],
                    "status": record["status"],
                    "continuation_state": record["continuation_state"],
                },
            }
        )


def _settle_unknown(
    conn: sqlite3.Connection,
    bus: EventBus,
    permission_id: str,
    reason: str,
) -> None:
    """Record an unusable ruling without ever releasing the request."""
    record = get_permission(conn, permission_id)
    if record["status"] != "pending":
        return
    risk = {"reason": reason, "consequences": reason}
    applied = _transition(
        conn,
        permission_id,
        expect_status="pending",
        risk_json=json.dumps(risk, ensure_ascii=False),
        risk_level="unknown",
        updated_at=now_iso(),
    )
    if not applied:
        # Decided between the read above and this write; the decision wins.
        return
    bus.publish(
        {
            "type": "permission.updated",
            "data": {
                "id": permission_id,
                "position_id": record["position_id"],
                "lead_id": record["lead_id"],
                "status": record["status"],
                "risk_level": "unknown",
            },
        }
    )


def _ruling_text(row: dict[str, Any]) -> str:
    """The question handed to 危险评定部, in Chinese, with the facts it needs."""
    lines = [
        "请对下面这条权限申请做风险裁定。",
        f"职位：{row['position_name'] or row['position_id']}",
    ]
    if row["lead_name"]:
        lines.append(f"项目负责人：{row['lead_name']}")
    lines.append(f"申请权限：{row['permission']}")
    lines.append(f"申请理由：{row['reason']}")
    if row["scope"]:
        lines.append(f"影响范围：{row['scope']}")
    return "\n".join(lines)


async def _ask_risk(
    settings: Settings, agent: Any, row: dict[str, Any]
) -> dict[str, Any] | None:
    """Send the ruling request, retrying while the bridge reports busy."""
    # Imported inside the function: ``positions`` imports ``permissions``.
    from .a2a_client import A2AClient, A2AError, rpc_url

    timeout_seconds = max(1, int(agent.timeout_seconds or 300))
    client = A2AClient(timeout_seconds=timeout_seconds)
    token: str | None = None
    if agent.auth_type == "bearer" and agent.auth_ref:
        token = settings.secrets.get(agent.auth_ref)
    try:
        card = await client.discover(agent.endpoint)
    except Exception:  # noqa: BLE001 - a card is optional
        card = None
    rpc = rpc_url(card, agent.endpoint)
    text = _ruling_text(row)
    for delay in (*BUSY_RETRY_DELAYS, None):
        try:
            result = await client.send_message(
                endpoint=agent.endpoint,
                rpc_url=rpc,
                token=token,
                text=text,
                context_id=f"risk-{row['id']}",
                message_id=f"risk-{row['id']}",
                metadata={"source": "risk-ruling", "permissionId": row["id"]},
                return_immediately=False,
            )
        except A2AError as exc:
            if delay is not None and _is_busy_error(exc):
                await asyncio.sleep(delay)
                continue
            return None
        except Exception:  # noqa: BLE001 - reported as an unknown ruling
            return None
        return _risk_payload(result)
    return None


def _risk_payload(result: Any) -> dict[str, Any] | None:
    """Return the first artifact JSON object that carries a ``level``."""
    for artifact in result.artifacts:
        for raw in _text_parts(artifact.get("parts")):
            parsed = _json_object(raw)
            if parsed is not None and "level" in parsed:
                return parsed
    return None


def recover_permissions(conn: sqlite3.Connection) -> int:
    """Settle permissions a restart interrupted.

    A ruling that never finished becomes ``unknown`` risk (still approvable);
    a continuation that never landed becomes ``failed`` so the card offers a
    resend.  Nothing is re-run: the bridge may still be working on it, and a
    second ruling would be paid twice.
    """
    now = now_iso()
    settled = {
        row["id"]
        for row in conn.execute(
            "SELECT id FROM position_permissions WHERE"
            " (status = 'pending' AND risk_level IS NULL)"
            " OR continuation_state = 'pending'"
        )
    }
    with conn:
        conn.execute(
            "UPDATE position_permissions SET risk_level = 'unknown',"
            " risk_json = COALESCE(risk_json, ?),"
            " updated_at = ? WHERE status = 'pending' AND risk_level IS NULL",
            (
                json.dumps(
                    {
                        "reason": "后端重启，裁定中断，请人工判断。",
                        "consequences": "后端重启，裁定中断，请人工判断。",
                    },
                    ensure_ascii=False,
                ),
                now,
            ),
        )
        conn.execute(
            "UPDATE position_permissions SET continuation_state = 'failed',"
            " continuation_error = '后端重启，对话未收到。', updated_at = ?"
            " WHERE continuation_state = 'pending'",
            (now,),
        )
    return len(settled)


def _row_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Flatten a record into the shape the API and the card both use."""
    request = _json_object(row["request_json"] or "") or {}
    risk = _json_object(row["risk_json"] or "") or {}
    deadline_seconds = 0
    if row["expires_at"]:
        try:
            created = datetime.strptime(
                row["created_at"], "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=UTC)
            expires = datetime.strptime(
                row["expires_at"], "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=UTC)
            deadline_seconds = max(0, int((expires - created).total_seconds()))
        except ValueError:
            deadline_seconds = 0
    return {
        "id": row["id"],
        "position_id": row["position_id"],
        "position_name": row["position_name"],
        "lead_id": row["lead_id"],
        "lead_name": row["lead_name"],
        "agent_id": row["agent_id"],
        "permission": str(request.get("permission", "")),
        "reason": str(request.get("reason", "")),
        "scope": str(request.get("scope", "")),
        "risk_level": row["risk_level"],
        "risk_reason": risk.get("reason"),
        "consequences": risk.get("consequences"),
        "status": row["status"],
        "continuation_state": row["continuation_state"],
        "continuation_error": row["continuation_error"],
        "decision_text": row["decision_text"],
        "decided_by": row["decided_by"],
        "expires_at": row["expires_at"],
        "deadline_seconds": deadline_seconds,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _transition(
    conn: sqlite3.Connection,
    permission_id: str,
    *,
    expect_status: str | None = None,
    expect_continuation: str | None = None,
    **fields: Any,
) -> bool:
    """Write fields only while the row still matches the expected state.

    Every write to ``position_permissions`` races: a ruling runs for minutes
    while the boss may decide at any moment.  Reading "it was pending" before
    an ``await`` proves nothing about the row afterwards, so each transition
    states the state it expects and reports whether it applied.  A ``False``
    return means someone else moved the row first and this writer must stand
    down instead of overwriting the newer decision.
    """
    if not fields:
        return False
    clauses = ["id = ?"]
    params: list[Any] = [permission_id]
    if expect_status is not None:
        clauses.append("status = ?")
        params.append(expect_status)
    if expect_continuation is not None:
        clauses.append("continuation_state = ?")
        params.append(expect_continuation)
    assignments = ", ".join(f"{name} = ?" for name in fields)
    params = [*fields.values(), *params]
    with conn:
        cursor = conn.execute(
            f"UPDATE position_permissions SET {assignments} WHERE "
            + " AND ".join(clauses),
            params,
        )
    return cursor.rowcount == 1


def _json_object(raw: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _text_parts(parts: Any) -> list[str]:
    if not isinstance(parts, list):
        return []
    return [
        part["text"]
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    ]

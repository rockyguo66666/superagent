"""Pydantic models shared by the API layer."""

from __future__ import annotations

from pydantic import BaseModel, Field


class TaskCreate(BaseModel):
    title: str = Field(min_length=1)
    description: str = ""
    assignee_id: str
    created_by: str = "boss"
    parent_task_id: str | None = None
    network: str = "loopback"
    # ``bool`` is kept distinct from ``float`` so the API can reject boolean
    # budgets with ``invalid_budget`` instead of silently coercing True to 1.0.
    budget_credits: float | bool | None = None
    verify_command: str | None = None
    # Model id for this task; ``None`` uses the assignee's own default.
    model: str | None = None


class SubtaskCreate(BaseModel):
    """Body of ``POST /api/tasks/{parent_id}/subtasks``."""

    title: str = Field(min_length=1)
    description: str = ""
    assignee_id: str
    network: str | None = None
    budget_credits: float | bool | None = None
    verify_command: str | None = None
    # ``None`` inherits the parent task's model.
    model: str | None = None


class AgentOut(BaseModel):
    id: str
    name: str
    kind: str
    protocol: str
    endpoint: str | None = None
    parent_id: str | None = None
    status: str
    last_seen_at: str | None = None
    active_tasks: int = 0
    # Model ids a caller may choose for this agent; empty means its model is
    # fixed and a request must not name one.
    models: list[str] = Field(default_factory=list)


class EdgeOut(BaseModel):
    from_id: str
    to_id: str
    label: str
    variant: str = "solid"


class PositionThreadOut(BaseModel):
    """One lead-scoped conversation of a department position."""

    lead_id: str
    lead_name: str | None = None


class PositionOut(BaseModel):
    id: str
    name: str
    parent_id: str | None = None
    fixed: bool = False
    agent_id: str
    agent_name: str | None = None
    # True when the binding follows the configured default rather than an
    # explicit application choice.  ``default_agent_id`` names what that is.
    use_default: bool = False
    default_agent_id: str | None = None
    agent_status: str = "unknown"
    status: str = "unknown"
    # Empty for a position with a single shared conversation.
    threads: list[PositionThreadOut] = Field(default_factory=list)


class DepartmentOut(BaseModel):
    """A department heading in the two-level sidebar.

    ``entry`` names a special department: ``"approvals"`` marks 危险评定部,
    whose heading opens the L2 permission console instead of a conversation.
    """

    id: str
    name: str
    entry: str | None = None
    chattable: bool = False
    positions: list[PositionOut] = Field(default_factory=list)


class PositionTreeOut(BaseModel):
    standalone: list[PositionOut] = Field(default_factory=list)
    departments: list[DepartmentOut] = Field(default_factory=list)


class PermissionOut(BaseModel):
    """One permission request raised from a position conversation.

    The L2 card needs the three facts the spec fixes: what the permission is
    (``permission``), why the conversation needs it (``reason``), and what
    granting it risks (``consequences``).
    """

    id: str
    position_id: str
    position_name: str | None = None
    lead_id: str | None = None
    lead_name: str | None = None
    agent_id: str | None = None
    permission: str
    reason: str
    scope: str = ""
    risk_level: str | None = None
    risk_reason: str | None = None
    consequences: str | None = None
    status: str
    continuation_state: str | None = None
    continuation_error: str | None = None
    decision_text: str | None = None
    decided_by: str | None = None
    created_at: str
    updated_at: str


class PermissionDecision(BaseModel):
    approve: bool
    note: str | None = None
    resend: bool = False


class PositionMessageOut(BaseModel):
    id: str
    position_id: str
    lead_id: str | None = None
    role: str
    agent_id: str | None = None
    parts_json: str
    created_at: str


class PositionTurnOut(BaseModel):
    id: str
    position_id: str
    lead_id: str | None = None
    agent_id: str
    # Model id chosen for this turn; ``None`` used the agent's default.
    model: str | None = None
    state: str
    error: str | None = None
    created_at: str
    updated_at: str


class PositionChatOut(BaseModel):
    position: PositionOut
    # ``None`` for a position with a single shared conversation.
    lead_id: str | None = None
    messages: list[PositionMessageOut]
    turn: PositionTurnOut | None = None


class PositionMessageCreate(BaseModel):
    text: str = Field(min_length=1)
    lead_id: str | None = None
    # Model id for this turn; ``None`` uses the bound agent's default.
    model: str | None = None


class PositionAgentUpdate(BaseModel):
    # ``agent_id`` binds an explicit application.  ``use_default = true``
    # returns the position to its configured default; ``agent_id`` is then
    # optional.
    agent_id: str | None = Field(default=None, min_length=1)
    use_default: bool = False


class ExecutorCreate(BaseModel):
    """Body of ``POST /api/projects/{id}/executors``."""

    name: str = Field(min_length=1, max_length=40)
    purpose: str = ""


class ProjectMandate(BaseModel):
    """Body of ``PATCH /api/projects/{id}/mandate``.

    The 立项书 has four parts and no partial mandates: an unmendated project
    starts no work, so a blank part is a 400, not a silent overwrite.
    """

    goal: str = Field(min_length=1, max_length=2000)
    reason: str = Field(min_length=1, max_length=2000)
    kpi: str = Field(min_length=1, max_length=2000)
    acceptance_criteria: str = Field(min_length=1, max_length=2000)


class TaskOut(BaseModel):
    id: str
    title: str
    description: str
    assignee_id: str
    state: str
    priority: int
    context_id: str
    a2a_task_id: str | None = None
    error: str | None = None
    created_at: str
    updated_at: str
    started_at: str | None = None
    completed_at: str | None = None
    created_by: str = "boss"
    parent_task_id: str | None = None
    network: str = "loopback"
    budget_credits: float | None = None
    verify_command: str | None = None
    model: str | None = None


class EventOut(BaseModel):
    id: int
    type: str
    payload_json: str
    created_at: str


class MessageOut(BaseModel):
    id: str
    role: str
    parts_json: str
    created_at: str


class ArtifactOut(BaseModel):
    id: str
    name: str | None = None
    media_type: str | None = None
    path: str | None = None
    url: str | None = None
    size: int = 0
    created_at: str


class TurnOut(BaseModel):
    id: str
    task_id: str
    turn_no: int
    context_id: str
    a2a_task_id: str | None = None
    message_id: str | None = None
    input_text: str
    state: str
    created_at: str
    updated_at: str


class TaskDetailOut(BaseModel):
    task: TaskOut
    events: list[EventOut]
    messages: list[MessageOut]
    artifacts: list[ArtifactOut]
    turns: list[TurnOut]
    children: list[TaskOut] = Field(default_factory=list)

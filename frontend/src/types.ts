// Mirrors the backend API models (AgentOut / EdgeOut / TaskOut / TaskDetailOut).

export interface Agent {
  id: string;
  name: string;
  kind: string;
  protocol: string;
  endpoint: string | null;
  parent_id: string | null;
  status: string;
  last_seen_at: string | null;
  active_tasks: number;
  /** Model ids this agent accepts; empty or absent means its model is fixed. */
  models?: string[];
}

export interface Edge {
  from_id: string;
  to_id: string;
  label: string;
  variant: string;
}

export interface OrgResponse {
  nodes: Agent[];
  edges: Edge[];
}

/** One lead-scoped conversation of a department position. */
export interface PositionThread {
  lead_id: string;
  lead_name: string | null;
}

/** One org position (an ``agent`` node) with the agent currently answering it. */
export interface Position {
  id: string;
  name: string;
  parent_id: string | null;
  fixed: boolean;
  agent_id: string;
  agent_name: string | null;
  agent_status: string;
  status: string;
  /** Empty for a position with a single shared conversation. */
  threads: PositionThread[];
}

/** A department heading in the two-level sidebar. */
export interface PositionDepartment {
  id: string;
  name: string;
  /** ``"approvals"`` marks 危险评定部: the heading opens the L2 console. */
  entry: string | null;
  chattable: boolean;
  positions: Position[];
}

export interface PositionTree {
  standalone: Position[];
  departments: PositionDepartment[];
}

/** One permission request raised from a position conversation. */
export interface Permission {
  id: string;
  position_id: string;
  position_name: string | null;
  lead_id: string | null;
  lead_name: string | null;
  permission: string;
  reason: string;
  scope: string;
  risk_level: string | null;
  risk_reason: string | null;
  consequences: string | null;
  status: string;
  continuation_state: string | null;
  continuation_error: string | null;
  /** Deadline for a pending card; null means the clock is off. */
  expires_at: string | null;
  /** Length of the window in seconds (0 when there is none). */
  deadline_seconds: number;
  created_at: string;
}

export interface PositionMessage {
  id: string;
  position_id: string;
  lead_id?: string | null;
  role: "user" | "agent";
  agent_id: string | null;
  parts_json: string;
  created_at: string;
}

export interface PositionTurn {
  id: string;
  position_id: string;
  lead_id?: string | null;
  agent_id: string;
  /** Model id chosen for this turn; null used the agent's default. */
  model?: string | null;
  state: "working" | "completed" | "failed";
  error: string | null;
  created_at: string;
  updated_at: string;
}

export interface PositionChat {
  position: Position;
  /** ``null`` for a position with a single shared conversation. */
  lead_id?: string | null;
  messages: PositionMessage[];
  turn: PositionTurn | null;
}

export type TaskState =
  | "queued"
  | "working"
  | "input_required"
  | "paused"
  | "completed"
  | "failed"
  | "canceling"
  | "canceled";

export type NetworkMode = "loopback" | "open";

export interface Task {
  id: string;
  title: string;
  description: string;
  assignee_id: string;
  state: TaskState;
  priority: number;
  context_id: string;
  a2a_task_id: string | null;
  error: string | null;
  created_at: string;
  updated_at: string;
  started_at: string | null;
  completed_at: string | null;
  created_by: string;
  parent_task_id: string | null;
  network: NetworkMode;
  budget_credits: number | null;
  verify_command: string | null;
  /** Model id chosen for this task; null uses the assignee's default. */
  model?: string | null;
}

export interface TaskEvent {
  id: number;
  type: string;
  payload_json: string;
  created_at: string;
}

export interface TaskMessage {
  id: string;
  role: string;
  parts_json: string;
  created_at: string;
}

export interface TaskArtifact {
  id: string;
  name: string | null;
  media_type: string | null;
  path: string | null;
  url: string | null;
  size: number;
  created_at: string;
}

export interface TaskTurn {
  id: string;
  task_id: string;
  turn_no: number;
  context_id: string;
  a2a_task_id: string | null;
  input_text: string;
  state: string;
  created_at: string;
  updated_at: string;
}

export interface TaskDetail {
  task: Task;
  events: TaskEvent[];
  messages: TaskMessage[];
  artifacts: TaskArtifact[];
  turns: TaskTurn[];
  children: Task[];
}

/** Per-agent operational stats the system snapshot may include. */
export interface SystemAgentStat {
  id: string;
  active_tasks?: number;
  completed?: number;
  failed?: number;
  completed_tasks?: number;
  failed_tasks?: number;
}

export interface SystemInfo {
  queue_depth: number;
  in_flight: number;
  task_states: Partial<Record<TaskState, number>>;
  /** Optional per-agent counters used by the console L1 tiles. */
  agents?: SystemAgentStat[];
}

export interface PlanSubtasksResult {
  parent_task_id: string;
  created: Task[];
  skipped: Array<{ index: number; title: string | null; reason: string }>;
}

/** A member of a concrete project: its lead, consultant, verifier or executor. */
export interface ProjectMember {
  id: string;
  name: string;
  role: "lead" | "consultant" | "verifier" | "executor";
  dynamic: boolean;
  /** The application this position's conversation is bound to. */
  agent_id: string | null;
  agent_name: string | null;
}

export type ProjectStatus = "active" | "paused" | "canceled";

/** The four parts of a project's 立项书; all blank means 待立项. */
export interface ProjectMandateValues {
  goal: string;
  reason: string;
  kpi: string;
  acceptance_criteria: string;
}

/** One concrete project: a lead with its team and its task counts. */
export interface Project extends ProjectMandateValues {
  id: string;
  name: string;
  lead_id: string;
  lead_name: string;
  status: ProjectStatus;
  members: ProjectMember[];
  executors: ProjectMember[];
  task_counts: {
    active: number;
    paused: number;
    terminal: number;
    total: number;
  };
  /** Every part of the 立项书 is filled; false means 待立项. */
  mandated: boolean;
}

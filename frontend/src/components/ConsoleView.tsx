import { useEffect, useState } from "react";
import { OrgChart, buildProjectOrg, filterConsoleOrg } from "./OrgChart";
import { StatusBadge } from "./StatusBadge";
import { formatWaitDuration } from "./TaskBoard";
import type {
  Agent,
  Edge,
  Permission,
  Project,
  SystemInfo,
  Task,
  TaskDetail as TaskDetailData,
  TaskState,
} from "../types";

export type ConsoleFocus = "all" | "approvals" | "tasks";

export interface ConsoleViewProps {
  agents: Agent[];
  edges: Edge[];
  tasks: Task[];
  system: SystemInfo | null;
  details: Record<string, TaskDetailData>;
  activeTaskCounts: Record<string, number>;
  /** Department position ids; the console org never draws them. */
  departmentIds: string[];
  /** Concrete projects; only running ones appear in the console org. */
  projects: Project[];
  /** Position-chat permission requests, newest last. */
  permissions: Permission[];
  busyTaskId: string | null;
  actionError: string | null;
  focus?: ConsoleFocus;
  onPause: (taskId: string) => void;
  onResume: (taskId: string) => void;
  onAbandon: (taskId: string) => void;
  onApprove: (taskId: string, text: string) => void;
  onDecidePermission: (
    permissionId: string,
    approve: boolean,
    note?: string,
  ) => void;
  onResendPermission: (permissionId: string) => void;
  onSelectTask: (taskId: string) => void;
  onSelectAgent: (agentId: string) => void;
  /** Opens the task workbench (新建任务 + 任务板 + 详情). */
  onOpenTasks?: () => void;
}

const RISK_LABELS: Record<string, string> = {
  low: "低危",
  medium: "中危",
  high: "高危",
  unknown: "未评定",
};

type ConsoleFilter =
  | "all"
  | "active"
  | "completed"
  | "paused"
  | "canceled"
  | "failed";

const FILTERS: Array<{ value: ConsoleFilter; label: string }> = [
  { value: "all", label: "全部" },
  { value: "active", label: "进行中" },
  { value: "completed", label: "已完成" },
  { value: "paused", label: "暂停" },
  { value: "canceled", label: "放弃" },
  { value: "failed", label: "失败" },
];

const ACTIVE_STATES: ReadonlySet<TaskState> = new Set([
  "queued",
  "working",
  "input_required",
  "canceling",
]);

const TERMINAL_STATES: ReadonlySet<TaskState> = new Set([
  "completed",
  "failed",
  "canceled",
]);

function isPausable(state: TaskState): boolean {
  return state === "queued" || state === "input_required";
}

function isResumable(state: TaskState): boolean {
  return state === "paused";
}

function isAbandonable(state: TaskState): boolean {
  return !TERMINAL_STATES.has(state);
}

function matchesFilter(task: Task, filter: ConsoleFilter): boolean {
  switch (filter) {
    case "all":
      return true;
    case "active":
      return ACTIVE_STATES.has(task.state);
    case "completed":
      return task.state === "completed";
    case "paused":
      return task.state === "paused";
    case "canceled":
      return task.state === "canceled";
    case "failed":
      return task.state === "failed";
  }
}

function formatClock(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return date.toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

function waitingLabel(updatedAt: string, now: number): string {
  const updated = Date.parse(updatedAt);
  if (Number.isNaN(updated)) {
    return "等待时间未知";
  }
  return `已等待 ${formatWaitDuration(Math.max(0, now - updated))}`;
}

/**
 * Latest agent message text for the L2 approval card. Malformed message
 * payloads are treated as empty instead of showing raw JSON.
 */
export function pendingQuestion(detail: TaskDetailData | undefined): string {
  if (detail === undefined) {
    return "";
  }
  const latest = [...detail.messages]
    .reverse()
    .find((message) => message.role === "agent");
  if (latest === undefined) {
    return "";
  }
  try {
    const parts: unknown = JSON.parse(latest.parts_json);
    if (!Array.isArray(parts)) {
      return "";
    }
    return parts
      .map((part) =>
        typeof (part as { text?: unknown })?.text === "string"
          ? (part as { text: string }).text
          : "",
      )
      .filter((text) => text !== "")
      .join("\n");
  } catch {
    return "";
  }
}

interface ApprovalCardProps {
  task: Task;
  assigneeName: string;
  question: string;
  busy: boolean;
  now: number;
  onAbandon: (taskId: string) => void;
  onApprove: (taskId: string, text: string) => void;
  onSelectTask: (taskId: string) => void;
}

function ApprovalCard({
  task,
  assigneeName,
  question,
  busy,
  now,
  onAbandon,
  onApprove,
  onSelectTask,
}: ApprovalCardProps) {
  const [reply, setReply] = useState("");
  const answer = reply.trim() || "同意，请继续完成任务。";

  return (
    <article className="approval-card">
      <div className="console-section-head">
        <button
          type="button"
          className="task-title-button"
          onClick={() => onSelectTask(task.id)}
        >
          {task.title}
        </button>
        <span className="console-subtitle">
          {assigneeName} · {waitingLabel(task.updated_at, now)}
        </span>
      </div>
      <p className="approval-question">
        {question !== "" ? question : "（暂无问题描述）"}
      </p>
      <textarea
        className="approval-reply"
        rows={2}
        placeholder="自定义回复（可选）"
        value={reply}
        disabled={busy}
        onChange={(event) => setReply(event.target.value)}
      />
      <div className="approval-actions">
        <button
          type="button"
          className="danger-button"
          disabled={busy}
          onClick={() => onAbandon(task.id)}
        >
          不同意
        </button>
        <button
          type="button"
          className="filter-button"
          disabled={busy}
          onClick={() => onApprove(task.id, answer)}
        >
          只同意一次
        </button>
        <button
          type="button"
          className="submit-button"
          disabled={busy}
          onClick={() =>
            onApprove(
              task.id,
              `${answer}\n\n本次任务后续同类操作无需再询问，请继续。`,
            )
          }
        >
          同意且不再提醒
        </button>
      </div>
    </article>
  );
}

interface PermissionCardProps {
  permission: Permission;
  onDecide: (permissionId: string, approve: boolean) => void;
  onResend: (permissionId: string) => void;
}

/**
 * One permission request raised from a position conversation.
 *
 * The card answers the three questions the boss needs before deciding: what
 * the permission is, why the conversation needs it, and what granting it
 * risks. A request the 危险评定部 has not ruled on yet cannot be decided.
 */
function PermissionCard({
  permission,
  onDecide,
  onResend,
  now,
}: PermissionCardProps & { now: number }) {
  const pending = permission.status === "pending";
  const ruled = permission.risk_level !== null;
  const deadline = permission.expires_at
    ? Date.parse(permission.expires_at)
    : Number.NaN;
  const overdue = !Number.isNaN(deadline) && deadline <= now;
  const remaining = Number.isNaN(deadline) ? null : deadline - now;
  const countdown =
    remaining === null || remaining < 0
      ? null
      : `剩 ${Math.floor(remaining / 60_000)}:${String(
          Math.floor((remaining % 60_000) / 1000),
        ).padStart(2, "0")}`;
  const who =
    permission.lead_name ?? permission.lead_id ?? permission.position_name;
  return (
    <article className="approval-card">
      <div className="console-section-head">
        <span className="task-title-button">
          {permission.position_name ?? permission.position_id}
          {who !== null && who !== permission.position_name ? ` · ${who}` : ""}
        </span>
        <span className="console-subtitle">
          {ruled ? (
            <span className={`risk-badge risk-${permission.risk_level}`}>
              {RISK_LABELS[permission.risk_level ?? ""] ??
                permission.risk_level}
            </span>
          ) : (
            "危险评定部裁定中…"
          )}
          {pending && countdown !== null && (
            <span className="permission-countdown"> · {countdown}</span>
          )}
          {pending && overdue && (
            <span className="permission-countdown permission-overdue">
              {" "}· 已超时，按不批准处理
            </span>
          )}
        </span>
      </div>
      <dl className="permission-facts">
        <dt>权限</dt>
        <dd>{permission.permission}</dd>
        <dt>为什么需要</dt>
        <dd>{permission.reason}</dd>
        <dt>授予风险</dt>
        <dd>{permission.consequences ?? permission.risk_reason ?? "未评估"}</dd>
      </dl>
      {permission.continuation_state === "failed" && (
        <p className="permission-error">
          批复未能送回对话：
          <span>{permission.continuation_error ?? "原因未知"}</span>
        </p>
      )}
      <div className="approval-actions">
        {pending && !overdue ? (
          <>
            <button
              type="button"
              className="danger-button"
              disabled={!ruled}
              onClick={() => onDecide(permission.id, false)}
            >
              不批准
            </button>
            <button
              type="button"
              className="submit-button"
              disabled={!ruled}
              onClick={() => onDecide(permission.id, true)}
            >
              批准
            </button>
          </>
        ) : pending ? null : permission.continuation_state === "failed" ? (
          <button
            type="button"
            className="filter-button"
            onClick={() => onResend(permission.id)}
          >
            重发
          </button>
        ) : null}
      </div>
    </article>
  );
}

export function ConsoleView({
  agents,
  edges,
  tasks,
  system,
  details,
  activeTaskCounts,
  departmentIds,
  projects,
  permissions,
  busyTaskId,
  actionError,
  focus = "all",
  onPause,
  onResume,
  onAbandon,
  onApprove,
  onDecidePermission,
  onResendPermission,
  onSelectTask,
  onSelectAgent,
  onOpenTasks,
}: ConsoleViewProps) {
  const [filter, setFilter] = useState<ConsoleFilter>("all");
  const [now, setNow] = useState(() => Date.now());

  // The permission countdown is shown to the second, so the clock ticks at
  // one second; nothing else in the console changes that fast.
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1_000);
    return () => window.clearInterval(timer);
  }, []);

  const assigneeName = (agentId: string): string =>
    agents.find((agent) => agent.id === agentId)?.name ?? agentId;
  // Group nodes (dashboard, data stores, ×N containers) are structural only;
  // L1 is about agents that can actually execute work. Departments are
  // structure too — they are headings in the sidebar, not posts — so they
  // get no tile (spec §5.6).
  const departments = new Set(departmentIds);
  const agentNodes = agents.filter(
    (agent) => agent.kind === "agent" && !departments.has(agent.id),
  );
  // Each concrete project gets a node of its own in the 项目层, with its
  // team beneath it; the console then keeps only the running ones.
  const projectOrg = buildProjectOrg(agents, edges, projects);
  const visibleOrg = filterConsoleOrg(
    projectOrg.nodes,
    projectOrg.edges,
    activeTaskCounts,
    new Set(departmentIds),
    projects,
  );
  const pendingApprovals = tasks.filter(
    (task) => task.state === "input_required",
  );
  // Only requests the boss still owes an answer to: undecided ones, plus a
  // decided one whose answer never reached the conversation.
  const openPermissions = permissions.filter(
    (permission) =>
      permission.status === "pending" ||
      permission.continuation_state === "failed",
  );

  const filterCounts: Record<ConsoleFilter, number> = {
    all: tasks.length,
    active: tasks.filter((task) => matchesFilter(task, "active")).length,
    completed: tasks.filter((task) => matchesFilter(task, "completed")).length,
    paused: tasks.filter((task) => matchesFilter(task, "paused")).length,
    canceled: tasks.filter((task) => matchesFilter(task, "canceled")).length,
    failed: tasks.filter((task) => matchesFilter(task, "failed")).length,
  };
  const visibleTasks = tasks.filter((task) => matchesFilter(task, filter));
  const showOverview = focus === "all";
  const showApprovals = focus === "all" || focus === "approvals";
  const showTasks = focus === "all" || focus === "tasks";

  return (
    <div className="console-view">
      {actionError !== null && (
        <div className="error-bar" role="alert">
          操作失败：{actionError}
        </div>
      )}
      {showOverview && (
        <>
          <section className="console-section" aria-label="组织图">
            <div className="console-section-head">
              <h2>组织图</h2>
              <span className="console-subtitle">
                {`${visibleOrg.nodes.length} 节点 · ${visibleOrg.edges.length} 条边 · 仅显示运行中的项目与在跑的职位`}
              </span>
            </div>
            {visibleOrg.nodes.length === 0 ? (
              <p className="status-muted">组织图为空。</p>
            ) : (
              <OrgChart
                nodes={visibleOrg.nodes}
                edges={visibleOrg.edges}
                activeTaskCounts={activeTaskCounts}
                departmentIds={departmentIds}
                onSelectAgent={onSelectAgent}
              />
            )}
          </section>

          <section
            className="console-section"
            aria-label="L1 · 职位状态"
          >
        <div className="console-section-head">
          <h2>L1 · 职位状态</h2>
          <span className="console-subtitle">进行中的任务 · 实时</span>
        </div>
        {agentNodes.length === 0 ? (
          <p className="status-muted">暂无职位。</p>
        ) : (
          <div className="agent-tiles">
            {agentNodes.map((agent) => {
              const stat = system?.agents?.find(
                (item) => item.id === agent.id,
              );
              const assigned = tasks.filter(
                (task) => task.assignee_id === agent.id,
              );
              const active =
                stat?.active_tasks ??
                activeTaskCounts[agent.id] ??
                agent.active_tasks;
              const completed =
                stat?.completed ??
                stat?.completed_tasks ??
                assigned.filter((task) => task.state === "completed").length;
              const failed =
                stat?.failed ??
                stat?.failed_tasks ??
                assigned.filter((task) => task.state === "failed").length;
              return (
                <button
                  key={agent.id}
                  type="button"
                  className="agent-tile"
                  onClick={() => onSelectAgent(agent.id)}
                >
                  <span className="agent-tile-name">
                    <span className={`status-dot status-${agent.status}`} />
                    {agent.name}
                  </span>
                  <span className="agent-tile-meta">
                    {agent.id} · {agent.protocol}
                  </span>
                  <span className="agent-tile-counts">
                    <span>进行中 {active}</span>
                    <span>已完成 {completed}</span>
                    <span>失败 {failed}</span>
                  </span>
                </button>
              );
            })}
          </div>
        )}
          </section>
        </>
      )}

      {showApprovals && (
        <section className="console-section" aria-label="L2 · 权限给予">
        <div className="console-section-head">
          <h2>L2 · 权限给予</h2>
          <span className="console-subtitle">待批准 / 需回答</span>
        </div>
        {pendingApprovals.length === 0 ? (
          <p className="status-muted">暂无待批准事项</p>
        ) : (
          pendingApprovals.map((task) => (
            <ApprovalCard
              key={task.id}
              task={task}
              assigneeName={assigneeName(task.assignee_id)}
              question={pendingQuestion(details[task.id])}
              busy={busyTaskId === task.id}
              now={now}
              onAbandon={onAbandon}
              onApprove={onApprove}
              onSelectTask={onSelectTask}
            />
          ))
        )}
        {openPermissions.length > 0 && (
          <>
            <div className="console-section-head">
              <h3>职位对话权限</h3>
              <span className="console-subtitle">
                由危险评定部裁定后送到这里
              </span>
            </div>
            {openPermissions.map((permission) => (
              <PermissionCard
                key={permission.id}
                permission={permission}
                now={now}
                onDecide={onDecidePermission}
                onResend={onResendPermission}
              />
            ))}
          </>
        )}
        </section>
      )}

      {showTasks && (
        <section className="console-section" aria-label="L3 · 任务详情">
        <div className="console-section-head">
          <h2>L3 · 任务详情</h2>
          <span className="console-subtitle">已完成 / 暂停 / 放弃</span>
          {onOpenTasks !== undefined && (
            <button
              type="button"
              className="filter-button console-section-action"
              onClick={onOpenTasks}
            >
              任务工作台
            </button>
          )}
        </div>
        <div className="filter-bar" role="group" aria-label="任务状态筛选">
          {FILTERS.map(({ value, label }) => (
            <button
              key={value}
              type="button"
              className={
                filter === value ? "filter-button active" : "filter-button"
              }
              aria-label={label}
              aria-pressed={filter === value}
              onClick={() => setFilter(value)}
            >
              {label}（{filterCounts[value]}）
            </button>
          ))}
        </div>
        {visibleTasks.length === 0 ? (
          <p className="status-muted">没有符合条件的任务</p>
        ) : (
          <table className="task-table" aria-label="任务详情列表">
            <thead>
              <tr>
                <th>标题</th>
                <th>指派</th>
                <th>状态</th>
                <th>策略</th>
                <th>更新时间</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {visibleTasks.map((task) => {
                const isChild = task.parent_task_id !== null;
                const busy = busyTaskId === task.id;
                const policy =
                  task.budget_credits === null
                    ? task.network
                    : `${task.network} · ${task.budget_credits} credits`;
                return (
                  <tr
                    key={task.id}
                    className={
                      isChild
                        ? "task-table-row task-row-child"
                        : "task-table-row"
                    }
                    onClick={() => onSelectTask(task.id)}
                  >
                    <td>
                      <button
                        type="button"
                        className="task-title-button"
                        onClick={(event) => {
                          event.stopPropagation();
                          onSelectTask(task.id);
                        }}
                      >
                        {isChild && <span aria-hidden="true">↳ </span>}
                        {task.title}
                      </button>
                    </td>
                    <td className="task-assignee">
                      {assigneeName(task.assignee_id)}
                    </td>
                    <td>
                      <StatusBadge state={task.state} />
                    </td>
                    <td className="task-assignee">{policy}</td>
                    <td className="task-updated">
                      {formatClock(task.updated_at)}
                    </td>
                    <td>
                      <div className="task-table-actions">
                        {isPausable(task.state) && (
                          <button
                            type="button"
                            className="filter-button"
                            disabled={busy}
                            onClick={(event) => {
                              event.stopPropagation();
                              onPause(task.id);
                            }}
                          >
                            暂停
                          </button>
                        )}
                        {isResumable(task.state) && (
                          <button
                            type="button"
                            className="filter-button"
                            disabled={busy}
                            onClick={(event) => {
                              event.stopPropagation();
                              onResume(task.id);
                            }}
                          >
                            继续
                          </button>
                        )}
                        {isAbandonable(task.state) && (
                          <button
                            type="button"
                            className="danger-button"
                            disabled={busy}
                            onClick={(event) => {
                              event.stopPropagation();
                              onAbandon(task.id);
                            }}
                          >
                            放弃
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
        </section>
      )}
    </div>
  );
}

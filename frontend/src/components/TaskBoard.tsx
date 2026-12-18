import { useEffect, useState } from "react";
import { STATE_LABELS, StatusBadge } from "./StatusBadge";
import type { Task, TaskState } from "../types";

const FILTER_ORDER: Array<TaskState | "all"> = [
  "all",
  "queued",
  "working",
  "input_required",
  "paused",
  "completed",
  "failed",
  "canceling",
  "canceled",
];

export interface TaskBoardProps {
  tasks: Task[];
  filter: TaskState | "all";
  onFilterChange: (filter: TaskState | "all") => void;
  onSelect: (id: string) => void;
}

export function formatWaitDuration(milliseconds: number): string {
  const minutes = Math.floor(milliseconds / 60_000);
  if (minutes < 1) {
    return "不足 1 分钟";
  }
  if (minutes < 60) {
    return `${minutes} 分钟`;
  }
  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    return `${hours} 小时 ${minutes % 60} 分钟`;
  }
  const days = Math.floor(hours / 24);
  return `${days} 天 ${hours % 24} 小时`;
}

function formatDateTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return date.toLocaleString("zh-CN", { hour12: false });
}

function queueOrder(tasks: Task[]): Task[] {
  return tasks
    .filter((task) => task.state === "queued")
    .slice()
    .sort((a, b) => {
      const delta = Date.parse(a.created_at) - Date.parse(b.created_at);
      if (Number.isNaN(delta) || delta === 0) {
        return a.id.localeCompare(b.id);
      }
      return delta;
    });
}

function waitingLabel(createdAt: string, now: number): string {
  const created = Date.parse(createdAt);
  if (Number.isNaN(created)) {
    return "等待时间未知";
  }
  return `已等待 ${formatWaitDuration(Math.max(0, now - created))}`;
}

export function TaskBoard({
  tasks,
  filter,
  onFilterChange,
  onSelect,
}: TaskBoardProps) {
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);

  const queuedPositions = new Map<string, number>();
  queueOrder(tasks).forEach((task, index) => {
    queuedPositions.set(task.id, index + 1);
  });

  const stateCounts: Record<TaskState, number> = {
    queued: 0,
    working: 0,
    input_required: 0,
    paused: 0,
    completed: 0,
    failed: 0,
    canceling: 0,
    canceled: 0,
  };
  for (const task of tasks) {
    stateCounts[task.state] += 1;
  }

  const visible =
    filter === "all" ? tasks : tasks.filter((task) => task.state === filter);

  return (
    <section className="task-board" aria-label="任务列表">
      <div className="filter-bar" role="group" aria-label="按状态筛选">
        {FILTER_ORDER.map((value) => {
          const label = value === "all" ? "全部" : STATE_LABELS[value];
          return (
            <button
              key={value}
              type="button"
              className={
                filter === value ? "filter-button active" : "filter-button"
              }
              aria-label={label}
              aria-pressed={filter === value}
              onClick={() => onFilterChange(value)}
            >
              {value === "all" ? "全部" : `${label}（${stateCounts[value]}）`}
            </button>
          );
        })}
      </div>
      {tasks.length === 0 ? (
        <p className="empty-hint">暂无任务。</p>
      ) : visible.length === 0 ? (
        <p className="empty-hint">没有符合条件的任务。</p>
      ) : (
        <table className="task-table">
          <thead>
            <tr>
              <th>标题</th>
              <th>状态</th>
              <th>指派</th>
              <th>更新时间</th>
            </tr>
          </thead>
          <tbody>
            {visible.map((task) => {
              const position = queuedPositions.get(task.id);
              const isChild = task.parent_task_id !== null;
              return (
                <tr
                  key={task.id}
                  className={isChild ? "task-row task-row-child" : "task-row"}
                  onClick={() => onSelect(task.id)}
                >
                  <td>
                    {isChild && (
                      <span className="subtask-marker">子任务</span>
                    )}
                    <button
                      type="button"
                      className="task-title-button"
                      onClick={(event) => {
                        event.stopPropagation();
                        onSelect(task.id);
                      }}
                    >
                      {isChild && <span aria-hidden="true">↳ </span>}
                      {task.title}
                    </button>
                  </td>
                  <td>
                    <StatusBadge state={task.state} />
                  </td>
                  <td className="task-assignee">{task.assignee_id}</td>
                  <td className="task-updated">
                    <span>{formatDateTime(task.updated_at)}</span>
                    {position !== undefined && (
                      <span className="task-queue">
                        队列第 {position} 位 · {waitingLabel(task.created_at, now)}
                      </span>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </section>
  );
}

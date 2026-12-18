import type { TaskState } from "../types";

export const STATE_LABELS: Record<TaskState, string> = {
  queued: "排队",
  working: "执行中",
  input_required: "待补充",
  paused: "已暂停",
  completed: "完成",
  failed: "失败",
  canceling: "取消中",
  canceled: "已取消",
};

export interface StatusBadgeProps {
  state: TaskState;
}

export function StatusBadge({ state }: StatusBadgeProps) {
  return (
    <span className={`status-badge status-badge-${state}`}>
      {STATE_LABELS[state] ?? state}
    </span>
  );
}

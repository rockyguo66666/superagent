import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { TaskBoard } from "./TaskBoard";
import type { Task } from "../types";

const task: Task = {
  id: "t1",
  title: "任务 A",
  description: "",
  assignee_id: "hermes",
  state: "queued",
  priority: 0,
  context_id: "ctx-1",
  a2a_task_id: null,
  error: null,
  created_at: "2026-12-13T10:00:00Z",
  updated_at: "2026-12-13T10:00:00Z",
  started_at: null,
  completed_at: null,
  created_by: "boss",
  parent_task_id: null,
  network: "loopback",
  budget_credits: null,
  verify_command: null,
};

it("renders states and selects a task", () => {
  const onSelect = vi.fn();
  render(<TaskBoard tasks={[task]} filter="all"
    onFilterChange={vi.fn()} onSelect={onSelect} />);
  expect(screen.getByText("排队")).toBeInTheDocument();
  fireEvent.click(screen.getByText("任务 A"));
  expect(onSelect).toHaveBeenCalledWith("t1");
});

it("filters tasks by state and reports filter changes", () => {
  const onFilterChange = vi.fn();
  const completedTask: Task = {
    ...task,
    id: "t2",
    title: "任务 B",
    state: "completed",
  };
  render(
    <TaskBoard
      tasks={[task, completedTask]}
      filter="queued"
      onFilterChange={onFilterChange}
      onSelect={vi.fn()}
    />,
  );
  expect(screen.getByText("任务 A")).toBeInTheDocument();
  expect(screen.queryByText("任务 B")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "完成" }));
  expect(onFilterChange).toHaveBeenCalledWith("completed");
});

it("orders queued tasks by creation time and shows waiting durations", () => {
  const first: Task = {
    ...task,
    id: "t1",
    title: "先来的",
    created_at: "2026-12-13T10:00:00Z",
  };
  const second: Task = {
    ...task,
    id: "t3",
    title: "后来的",
    created_at: "2026-12-13T10:05:00Z",
  };
  render(
    <TaskBoard
      tasks={[second, first]}
      filter="all"
      onFilterChange={vi.fn()}
      onSelect={vi.fn()}
    />,
  );
  const firstRow = screen.getByText("先来的").closest("tr");
  const secondRow = screen.getByText("后来的").closest("tr");
  expect(firstRow).not.toBeNull();
  expect(secondRow).not.toBeNull();
  expect(within(firstRow as HTMLElement).getByText(/队列第 1 位/))
    .toBeInTheDocument();
  expect(within(secondRow as HTMLElement).getByText(/队列第 2 位/))
    .toBeInTheDocument();
  expect(within(firstRow as HTMLElement).getByText(/已等待/))
    .toBeInTheDocument();
});

it("marks child task rows with a subtask label and indent class", () => {
  const child: Task = {
    ...task,
    id: "t-child",
    title: "子任务 A",
    parent_task_id: "t1",
  };
  render(
    <TaskBoard
      tasks={[task, child]}
      filter="all"
      onFilterChange={vi.fn()}
      onSelect={vi.fn()}
    />,
  );
  const childRow = screen.getByText("子任务 A").closest("tr");
  expect(childRow).not.toBeNull();
  expect(childRow).toHaveClass("task-row-child");
  expect(within(childRow as HTMLElement).getByText("子任务"))
    .toHaveClass("subtask-marker");
  expect(within(childRow as HTMLElement).getByText(/↳/))
    .toBeInTheDocument();
  const parentRow = screen.getByText("任务 A").closest("tr");
  expect(parentRow).not.toHaveClass("task-row-child");
});

it("shows an empty hint when there are no tasks", () => {
  render(
    <TaskBoard
      tasks={[]}
      filter="all"
      onFilterChange={vi.fn()}
      onSelect={vi.fn()}
    />,
  );
  expect(screen.getByText("暂无任务。")).toBeInTheDocument();
});

import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { ConsoleView } from "./ConsoleView";
import type { ConsoleViewProps } from "./ConsoleView";
import type {
  Agent,
  Edge,
  Permission,
  Project,
  SystemInfo,
  Task,
  TaskDetail as TaskDetailData,
} from "../types";

function makeAgent(
  id: string,
  name: string,
  kind = "agent",
  status = "online",
): Agent {
  return {
    id,
    name,
    kind,
    protocol: kind === "human" ? "none" : "a2a",
    endpoint: kind === "human" ? null : `http://127.0.0.1/${id}`,
    parent_id: "boss",
    status,
    last_seen_at: null,
    active_tasks: 0,
  };
}

function makeTask(overrides: Partial<Task> = {}): Task {
  return {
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
    ...overrides,
  };
}

function makeDetail(task: Task, question?: string): TaskDetailData {
  return {
    task,
    events: [],
    messages:
      question === undefined
        ? []
        : [
            {
              id: "m-q",
              role: "agent",
              parts_json: JSON.stringify([{ text: question }]),
              created_at: "2026-12-13T10:01:00Z",
            },
          ],
    artifacts: [],
    turns: [],
    children: [],
  };
}

const edges: Edge[] = [
  { from_id: "boss", to_id: "hermes", label: "派发", variant: "solid" },
];

const hermes = makeAgent("hermes", "Hermes");
const worker = makeAgent("worker", "Worker");
const admin = makeAgent("admin", "项目");
const risk = makeAgent("risk", "危险评定部");

function baseProps(
  overrides: Partial<ConsoleViewProps> = {},
): ConsoleViewProps {
  return {
    agents: [hermes, worker, admin, risk],
    edges,
    tasks: [],
    system: null,
    details: {},
    activeTaskCounts: {},
    departmentIds: [],
    projects: [],
    permissions: [],
    busyTaskId: null,
    actionError: null,
    onPause: vi.fn(),
    onResume: vi.fn(),
    onAbandon: vi.fn(),
    onApprove: vi.fn(),
    onDecidePermission: vi.fn(),
    onResendPermission: vi.fn(),
    onSelectTask: vi.fn(),
    onSelectAgent: vi.fn(),
    onOpenTasks: vi.fn(),
    ...overrides,
  };
}

function makePermission(overrides: Partial<Permission> = {}): Permission {
  return {
    id: "p1",
    position_id: "consultant-a",
    position_name: "咨询官 · 项目 A",
    lead_id: null,
    lead_name: null,
    permission: "写入仓库",
    reason: "生成报告",
    scope: "docs/",
    risk_level: "medium",
    risk_reason: "会改文件",
    consequences: "可能覆盖已有文档",
    status: "pending",
    continuation_state: null,
    continuation_error: null,
    // Relative to the moment the test runs: a pending card keeps a window.
    expires_at: new Date(Date.now() + 180_000).toISOString(),
    deadline_seconds: 180,
    created_at: new Date(Date.now() - 0).toISOString(),
    ...overrides,
  };
}

it("shows a countdown on a pending card and hides it once ruled", () => {
  const pendingView = render(
    <ConsoleView {...baseProps({ permissions: [makePermission()] })} />,
  );
  const l2 = screen.getByRole("region", { name: "L2 · 权限给予" });
  expect(within(l2).getByText(/剩 \d+:\d+/)).toBeInTheDocument();
  pendingView.unmount();
  render(
    <ConsoleView
      {...baseProps({
        permissions: [makePermission({ status: "approved" })],
      })}
    />,
  );
  expect(screen.queryByText(/剩 \d+:\d+/)).toBeNull();
});

it("a card past its deadline reads as expired and offers no buttons", () => {
  render(
    <ConsoleView
      {...baseProps({
        permissions: [
          makePermission({
            expires_at: "2020-01-01T00:00:00Z",
            deadline_seconds: 180,
          }),
        ],
      })}
    />,
  );
  const l2 = screen.getByRole("region", { name: "L2 · 权限给予" });
  expect(within(l2).getByText(/已超时，按不批准处理/)).toBeInTheDocument();
  expect(within(l2).queryByRole("button", { name: "批准" })).toBeNull();
  expect(within(l2).queryByRole("button", { name: "不批准" })).toBeNull();
});

it("ticks the countdown once a second while a deadline is running", () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-18T10:00:00Z"));
  try {
    render(
      <ConsoleView
        {...baseProps({
          permissions: [
            makePermission({
              expires_at: new Date(
                Date.now() + 125_000,
              ).toISOString(),
              deadline_seconds: 180,
            }),
          ],
        })}
      />,
    );
    const l2 = screen.getByRole("region", { name: "L2 · 权限给予" });
    expect(within(l2).getByText(/剩 2:05/)).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(within(l2).getByText(/剩 2:04/)).toBeInTheDocument();
  } finally {
    vi.useRealTimers();
  }
});

it("renders L1 agent tiles with per-agent counts and the L2 question", () => {
  const task = makeTask({
    id: "t1",
    title: "申请部署权限",
    state: "input_required",
    assignee_id: "hermes",
  });
  const system: SystemInfo = {
    queue_depth: 0,
    in_flight: 0,
    task_states: {},
    agents: [{ id: "hermes", active_tasks: 2, completed: 7, failed: 1 }],
  };
  render(
    <ConsoleView
      {...baseProps({
        tasks: [task],
        system,
        details: { t1: makeDetail(task, "请提供部署密钥") },
        activeTaskCounts: { worker: 3 },
      })}
    />,
  );

  const l1 = screen.getByRole("region", { name: "L1 · 职位状态" });
  expect(within(l1).getByText("Hermes")).toBeInTheDocument();
  expect(within(l1).getByText("Worker")).toBeInTheDocument();
  expect(within(l1).getByText("进行中 2")).toBeInTheDocument();
  expect(within(l1).getByText("已完成 7")).toBeInTheDocument();
  expect(within(l1).getByText("失败 1")).toBeInTheDocument();
  expect(within(l1).getByText("进行中 3")).toBeInTheDocument();

  const l2 = screen.getByRole("region", { name: "L2 · 权限给予" });
  expect(within(l2).getByText("申请部署权限")).toBeInTheDocument();
  expect(within(l2).getByText("请提供部署密钥")).toBeInTheDocument();
});

it("focuses only the approvals pane", () => {
  const pending = makeTask({
    id: "t1",
    title: "申请权限",
    state: "input_required",
  });
  render(
    <ConsoleView {...baseProps({ tasks: [pending] })} focus="approvals" />,
  );

  const l2 = screen.getByRole("region", { name: "L2 · 权限给予" });
  expect(within(l2).getByText("申请权限")).toBeInTheDocument();
  expect(
    screen.queryByRole("region", { name: "组织图" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("region", { name: "L1 · 职位状态" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("region", { name: "L3 · 任务详情" }),
  ).not.toBeInTheDocument();
});

it("focuses only the task list pane", () => {
  const done = makeTask({ id: "t2", title: "完成任务", state: "completed" });
  render(<ConsoleView {...baseProps({ tasks: [done] })} focus="tasks" />);

  const l3 = screen.getByRole("region", { name: "L3 · 任务详情" });
  expect(within(l3).getByText("完成任务")).toBeInTheDocument();
  expect(
    screen.queryByRole("region", { name: "组织图" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("region", { name: "L1 · 职位状态" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("region", { name: "L2 · 权限给予" }),
  ).not.toBeInTheDocument();
});

it("shows the L2 and L3 empty states", () => {
  render(<ConsoleView {...baseProps({ agents: [], edges: [] })} />);
  expect(screen.getByText("组织图为空。")).toBeInTheDocument();
  expect(screen.getByText("暂无职位。")).toBeInTheDocument();
  expect(screen.getByText("暂无待批准事项")).toBeInTheDocument();
  expect(screen.getByText("没有符合条件的任务")).toBeInTheDocument();
});

it("sends the default approval answer for once-only and no-reminder", () => {
  const task = makeTask({ id: "t1", title: "申请权限", state: "input_required" });
  const onApprove = vi.fn();
  const onAbandon = vi.fn();
  render(
    <ConsoleView
      {...baseProps({ tasks: [task], onApprove, onAbandon })}
    />,
  );
  const l2 = screen.getByRole("region", { name: "L2 · 权限给予" });

  fireEvent.click(within(l2).getByRole("button", { name: "只同意一次" }));
  expect(onApprove).toHaveBeenLastCalledWith(
    "t1",
    "同意，请继续完成任务。",
  );

  fireEvent.click(
    within(l2).getByRole("button", { name: "同意且不再提醒" }),
  );
  expect(onApprove).toHaveBeenLastCalledWith(
    "t1",
    "同意，请继续完成任务。\n\n本次任务后续同类操作无需再询问，请继续。",
  );

  fireEvent.click(within(l2).getByRole("button", { name: "不同意" }));
  expect(onAbandon).toHaveBeenCalledWith("t1");
});

it("posts the custom reply text and disables buttons while busy", () => {
  const task = makeTask({ id: "t1", title: "申请权限", state: "input_required" });
  const onApprove = vi.fn();
  const { rerender } = render(
    <ConsoleView {...baseProps({ tasks: [task], onApprove })} />,
  );
  const l2 = screen.getByRole("region", { name: "L2 · 权限给予" });
  fireEvent.change(within(l2).getByPlaceholderText("自定义回复（可选）"), {
    target: { value: "仅允许本次部署" },
  });
  fireEvent.click(within(l2).getByRole("button", { name: "只同意一次" }));
  expect(onApprove).toHaveBeenLastCalledWith("t1", "仅允许本次部署");

  rerender(
    <ConsoleView
      {...baseProps({ tasks: [task], onApprove, busyTaskId: "t1" })}
    />,
  );
  expect(
    within(l2).getByRole("button", { name: "只同意一次" }),
  ).toBeDisabled();
  expect(
    within(l2).getByRole("button", { name: "同意且不再提醒" }),
  ).toBeDisabled();
  expect(within(l2).getByRole("button", { name: "不同意" })).toBeDisabled();
});

it("filters L3 by 暂停 / 放弃 / 进行中 and shows actions by state", () => {
  const queued = makeTask({ id: "q", title: "排队任务", state: "queued" });
  const working = makeTask({ id: "w", title: "执行任务", state: "working" });
  const paused = makeTask({ id: "p", title: "暂停任务", state: "paused" });
  const completed = makeTask({
    id: "d",
    title: "完成任务",
    state: "completed",
  });
  const canceled = makeTask({ id: "c", title: "放弃任务", state: "canceled" });
  const failed = makeTask({ id: "f", title: "失败任务", state: "failed" });
  const onPause = vi.fn();
  const onResume = vi.fn();
  const onAbandon = vi.fn();
  const onSelectTask = vi.fn();
  render(
    <ConsoleView
      {...baseProps({
        tasks: [queued, working, paused, completed, canceled, failed],
        onPause,
        onResume,
        onAbandon,
        onSelectTask,
      })}
    />,
  );
  const l3 = screen.getByRole("region", { name: "L3 · 任务详情" });
  const filters = within(l3).getByRole("group", { name: "任务状态筛选" });

  // 暂停: only the paused task remains.
  fireEvent.click(within(filters).getByRole("button", { name: "暂停" }));
  expect(within(l3).getByText("暂停任务")).toBeInTheDocument();
  expect(within(l3).queryByText("排队任务")).not.toBeInTheDocument();

  // 放弃: only the canceled task remains.
  fireEvent.click(within(filters).getByRole("button", { name: "放弃" }));
  expect(within(l3).getByText("放弃任务")).toBeInTheDocument();
  expect(within(l3).queryByText("暂停任务")).not.toBeInTheDocument();

  // 进行中: queued + working, not paused.
  fireEvent.click(within(filters).getByRole("button", { name: "进行中" }));
  expect(within(l3).getByText("排队任务")).toBeInTheDocument();
  expect(within(l3).getByText("执行任务")).toBeInTheDocument();
  expect(within(l3).queryByText("暂停任务")).not.toBeInTheDocument();

  fireEvent.click(within(filters).getByRole("button", { name: "全部" }));

  const pausedRow = screen.getByText("暂停任务").closest("tr") as HTMLElement;
  expect(within(pausedRow).getByText("已暂停")).toBeInTheDocument();
  expect(
    within(pausedRow).queryByRole("button", { name: "暂停" }),
  ).not.toBeInTheDocument();
  fireEvent.click(within(pausedRow).getByRole("button", { name: "继续" }));
  expect(onResume).toHaveBeenCalledWith("p");
  fireEvent.click(within(pausedRow).getByRole("button", { name: "放弃" }));
  expect(onAbandon).toHaveBeenCalledWith("p");

  const queuedRow = screen.getByText("排队任务").closest("tr") as HTMLElement;
  fireEvent.click(within(queuedRow).getByRole("button", { name: "暂停" }));
  expect(onPause).toHaveBeenCalledWith("q");
  expect(onSelectTask).not.toHaveBeenCalledWith("q");
  fireEvent.click(queuedRow);
  expect(onSelectTask).toHaveBeenCalledWith("q");

  const workingRow = screen.getByText("执行任务").closest("tr") as HTMLElement;
  expect(
    within(workingRow).queryByRole("button", { name: "暂停" }),
  ).not.toBeInTheDocument();
  expect(
    within(workingRow).queryByRole("button", { name: "继续" }),
  ).not.toBeInTheDocument();
  fireEvent.click(within(workingRow).getByRole("button", { name: "放弃" }));
  expect(onAbandon).toHaveBeenCalledWith("w");

  const completedRow = screen
    .getByText("完成任务")
    .closest("tr") as HTMLElement;
  expect(
    within(completedRow).queryByRole("button", { name: "暂停" }),
  ).not.toBeInTheDocument();
  expect(
    within(completedRow).queryByRole("button", { name: "继续" }),
  ).not.toBeInTheDocument();
  expect(
    within(completedRow).queryByRole("button", { name: "放弃" }),
  ).not.toBeInTheDocument();

  const failedRow = screen.getByText("失败任务").closest("tr") as HTMLElement;
  expect(
    within(failedRow).queryByRole("button", { name: "放弃" }),
  ).not.toBeInTheDocument();
});

it("marks child tasks with the ↳ prefix", () => {
  const parent = makeTask({ id: "p", title: "父任务" });
  const child = makeTask({
    id: "c",
    title: "子任务甲",
    parent_task_id: "p",
  });
  render(<ConsoleView {...baseProps({ tasks: [parent, child] })} />);
  const row = screen.getByText("子任务甲").closest("tr") as HTMLElement;
  expect(row).toHaveClass("task-row-child");
  expect(row).toHaveTextContent("↳");
});

it("opens the workbench from the L3 section head", () => {
  const onOpenTasks = vi.fn();
  render(<ConsoleView {...baseProps({ onOpenTasks })} />);
  const section = screen
    .getByRole("region", { name: "L3 · 任务详情" });
  const button = within(section).getByRole("button", { name: "任务工作台" });
  fireEvent.click(button);
  expect(onOpenTasks).toHaveBeenCalledTimes(1);
});

it("selects agents from the org chart and L1 tiles", () => {
  const onSelectAgent = vi.fn();
  render(<ConsoleView {...baseProps({ onSelectAgent })} />);
  const org = screen.getByRole("region", { name: "组织图" });
  fireEvent.click(within(org).getByText("Hermes"));
  expect(onSelectAgent).toHaveBeenCalledWith("hermes");

  const l1 = screen.getByRole("region", { name: "L1 · 职位状态" });
  fireEvent.click(
    within(l1).getByRole("button", { name: /Worker/ }),
  );
  expect(onSelectAgent).toHaveBeenCalledWith("worker");
});

it("shows what the permission is, why it is needed and what it risks", () => {
  render(<ConsoleView {...baseProps({ permissions: [makePermission()] })} />);
  const l2 = screen.getByRole("region", { name: "L2 · 权限给予" });
  expect(within(l2).getByText("咨询官 · 项目 A")).toBeInTheDocument();
  expect(within(l2).getByText("写入仓库")).toBeInTheDocument();
  expect(within(l2).getByText("生成报告")).toBeInTheDocument();
  expect(within(l2).getByText("可能覆盖已有文档")).toBeInTheDocument();
});

it("sends the boss's decision for a position permission", () => {
  const onDecidePermission = vi.fn();
  render(
    <ConsoleView
      {...baseProps({
        permissions: [makePermission()],
        onDecidePermission,
      })}
    />,
  );
  const l2 = screen.getByRole("region", { name: "L2 · 权限给予" });
  fireEvent.click(within(l2).getByRole("button", { name: "批准" }));
  expect(onDecidePermission).toHaveBeenCalledWith("p1", true);

  fireEvent.click(within(l2).getByRole("button", { name: "不批准" }));
  expect(onDecidePermission).toHaveBeenLastCalledWith("p1", false);
});

it("disables the decision while 危险评定部 is still ruling", () => {
  render(
    <ConsoleView
      {...baseProps({
        permissions: [
          makePermission({ risk_level: null, consequences: null }),
        ],
      })}
    />,
  );
  const l2 = screen.getByRole("region", { name: "L2 · 权限给予" });
  expect(within(l2).getByText("危险评定部裁定中…")).toBeInTheDocument();
  expect(within(l2).getByRole("button", { name: "批准" })).toBeDisabled();
  expect(within(l2).getByRole("button", { name: "不批准" })).toBeDisabled();
});

it("offers a resend when the approved decision never reached the chat", () => {
  const onResendPermission = vi.fn();
  render(
    <ConsoleView
      {...baseProps({
        permissions: [
          makePermission({
            status: "approved",
            continuation_state: "failed",
            continuation_error: "对话正在处理上一条消息",
          }),
        ],
        onResendPermission,
      })}
    />,
  );
  const l2 = screen.getByRole("region", { name: "L2 · 权限给予" });
  expect(
    within(l2).getByText("对话正在处理上一条消息"),
  ).toBeInTheDocument();
  fireEvent.click(within(l2).getByRole("button", { name: "重发" }));
  expect(onResendPermission).toHaveBeenCalledWith("p1");
});

it("leaves department headings out of the L1 tiles", () => {
  render(
    <ConsoleView
      {...baseProps({ departmentIds: ["admin", "risk"] })}
    />,
  );
  const l1 = screen.getByRole("region", { name: "L1 · 职位状态" });
  expect(within(l1).getByText("Hermes")).toBeInTheDocument();
  // 项目 is a department: a heading, not a post that takes work.
  expect(within(l1).queryByText("项目")).toBeNull();
  expect(within(l1).queryByText("危险评定部")).toBeNull();
});

it("console org shows only running projects and no departments", () => {
  // The raw org has no project nodes; the console builds them from projects.
  const boss = { ...makeAgent("boss", "老板", "human"), parent_id: null };
  const rawNodes: Agent[] = [
    boss,
    ...baseProps().agents.map((agent) => ({ ...agent, parent_id: "boss" })),
    makeAgent("lead-a", "项目负责人 A"),
    makeAgent("consultant-a", "咨询官 · 项目 A"),
    makeAgent("lead-b", "项目负责人 B"),
  ];
  const projects: Project[] = [
    {
      id: "project-a",
      name: "项目 A",
      lead_id: "lead-a",
      lead_name: "项目负责人 A",
      status: "active",
      goal: "",
      reason: "",
      kpi: "",
      acceptance_criteria: "",
      mandated: false,
      members: [
        { id: "lead-a", name: "项目负责人 A", role: "lead", dynamic: false,
          agent_id: "claude", agent_name: "Claude Code" },
        { id: "consultant-a", name: "咨询官 · 项目 A", role: "consultant",
          dynamic: false, agent_id: "claude", agent_name: "Claude Code" },
      ],
      executors: [],
      task_counts: { active: 2, paused: 0, terminal: 0, total: 2 },
    },
    {
      id: "project-b",
      name: "项目 B",
      lead_id: "lead-b",
      lead_name: "项目负责人 B",
      status: "active",
      goal: "",
      reason: "",
      kpi: "",
      acceptance_criteria: "",
      mandated: false,
      members: [
        { id: "lead-b", name: "项目负责人 B", role: "lead", dynamic: false,
          agent_id: "claude", agent_name: "Claude Code" },
      ],
      executors: [],
      task_counts: { active: 0, paused: 0, terminal: 0, total: 0 },
    },
  ];
  render(
    <ConsoleView
      {...baseProps({
        agents: rawNodes,
        projects,
        departmentIds: ["admin"],
      })}
    />,
  );
  const org = screen.getByRole("region", { name: "组织图" });
  expect(within(org).getByText("项目 A")).toBeInTheDocument();
  expect(within(org).getByText("项目负责人 A")).toBeInTheDocument();
  // Idle project B and the 项目 department heading are not drawn.
  expect(within(org).queryByText("项目 B")).toBeNull();
  expect(org.querySelector('g[aria-label="项目"]')).toBeNull();
  expect(
    screen.getByText(/节点.*条边.*仅显示运行中的项目/),
  ).toBeInTheDocument();
});

import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ApiError } from "../api";
import { TaskDetail } from "./TaskDetail";
import type { TaskDetailProps } from "./TaskDetail";
import type {
  Agent,
  Task,
  TaskArtifact,
  TaskDetail as TaskDetailData,
  TaskEvent,
  TaskMessage,
} from "../types";

function makeAgent(id: string, name: string): Agent {
  return {
    id,
    name,
    kind: "agent",
    protocol: "a2a",
    endpoint: `http://127.0.0.1/${id}`,
    parent_id: "boss",
    status: "online",
    last_seen_at: null,
    active_tasks: 0,
  };
}

function makeTask(overrides: Partial<Task> = {}): Task {
  return {
    id: "t1",
    title: "任务 A",
    description: "描述",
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

function makeDetail(
  overrides: Partial<TaskDetailData> = {},
  taskOverrides: Partial<Task> = {},
): TaskDetailData {
  return {
    task: makeTask(taskOverrides),
    events: [],
    messages: [],
    artifacts: [],
    turns: [],
    children: [],
    ...overrides,
  };
}

function makeArtifact(overrides: Partial<TaskArtifact>): TaskArtifact {
  return {
    id: "a1",
    name: "产物",
    media_type: null,
    path: null,
    url: null,
    size: 0,
    created_at: "2026-12-13T10:00:00Z",
    ...overrides,
  };
}

const inputRequiredDetail = makeDetail({}, { state: "input_required" });
const completedDetail = makeDetail({}, { state: "completed" });

const noopProps = {
  agents: [] as Agent[],
  edges: [],
  onFollowup: vi.fn().mockResolvedValue(undefined),
  onCancel: vi.fn().mockResolvedValue(undefined),
  onDownloadArtifact: vi.fn(),
  onSelectTask: vi.fn(),
  onCreateSubtask: vi.fn().mockResolvedValue(undefined),
  onPlanSubtasks: vi.fn().mockResolvedValue({
    parent_task_id: "t1",
    created: [],
    skipped: [],
  }),
};

const hermesAgent = makeAgent("hermes", "Hermes");
const workerAgent = {
  ...makeAgent("worker", "Worker"),
  models: ["workbuddy/minimax-m4", "workbuddy/deepseek-v4.1-flash"],
};
const observerAgent = makeAgent("observer", "Observer");
const delegationEdge = {
  from_id: "hermes",
  to_id: "worker",
  label: "派发",
  variant: "solid",
};

function renderSubtaskDetail(
  taskOverrides: Partial<Task> = {},
  props: Partial<TaskDetailProps> = {},
) {
  return render(
    <TaskDetail
      detail={makeDetail({}, { assignee_id: "hermes", ...taskOverrides })}
      {...noopProps}
      agents={[hermesAgent, workerAgent, observerAgent]}
      edges={[delegationEdge]}
      {...props}
    />,
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

it("shows follow-up form only for input_required", () => {
  render(<TaskDetail detail={inputRequiredDetail} {...noopProps} />);
  expect(screen.getByLabelText("补充说明")).toBeInTheDocument();
});

it("hides follow-up form for completed", () => {
  render(<TaskDetail detail={completedDetail} {...noopProps} />);
  expect(screen.queryByLabelText("补充说明")).not.toBeInTheDocument();
});

it("sends follow-up text", async () => {
  const onFollowup = vi.fn().mockResolvedValue(undefined);
  render(
    <TaskDetail
      detail={inputRequiredDetail}
      {...noopProps}
      onFollowup={onFollowup}
    />,
  );
  fireEvent.change(screen.getByLabelText("补充说明"), {
    target: { value: "补充内容" },
  });
  fireEvent.click(screen.getByRole("button", { name: "发送补充" }));
  await waitFor(() => expect(onFollowup).toHaveBeenCalledWith("补充内容"));
});

it("shows the cancel button only while working", () => {
  const workingDetail = makeDetail({}, { state: "working" });
  const { unmount } = render(
    <TaskDetail detail={workingDetail} {...noopProps} />,
  );
  expect(screen.getByRole("button", { name: "取消任务" }))
    .toBeInTheDocument();
  unmount();
  render(<TaskDetail detail={completedDetail} {...noopProps} />);
  expect(screen.queryByRole("button", { name: "取消任务" }))
    .not.toBeInTheDocument();
});

it("renders timeline events and message bubbles", () => {
  const events: TaskEvent[] = [
    {
      id: 1,
      type: "created",
      payload_json: '{"state":"queued"}',
      created_at: "2026-12-13T10:00:00Z",
    },
  ];
  const messages: TaskMessage[] = [
    {
      id: "m1",
      role: "user",
      parts_json: '[{"text":"你好"}]',
      created_at: "2026-12-13T10:00:00Z",
    },
    {
      id: "m2",
      role: "agent",
      parts_json: '[{"text":"收到"}]',
      created_at: "2026-12-13T10:01:00Z",
    },
  ];
  render(
    <TaskDetail detail={makeDetail({ events, messages })} {...noopProps} />,
  );
  expect(screen.getByText("created")).toBeInTheDocument();
  expect(screen.getByText("你好")).toBeInTheDocument();
  expect(screen.getByText("收到")).toBeInTheDocument();
});

it("previews local text artifacts inline and links URL-only artifacts externally", async () => {
  const fetchMock = vi.fn(
    async () =>
      ({
        ok: true,
        status: 200,
        text: async () => "artifact text",
      }) as unknown as Response,
  );
  vi.stubGlobal("fetch", fetchMock);
  const detail = makeDetail({
    artifacts: [
      makeArtifact({
        id: "a1",
        name: "note.txt",
        media_type: "text/plain",
        path: "store/note.txt",
      }),
      makeArtifact({
        id: "a2",
        name: "report",
        media_type: "text/html",
        url: "https://example.com/report",
      }),
    ],
  });
  render(<TaskDetail detail={detail} {...noopProps} />);
  expect(await screen.findByText("artifact text")).toBeInTheDocument();
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(fetchMock).toHaveBeenCalledWith(
    "/api/tasks/t1/artifacts/a1",
    expect.objectContaining({ credentials: "same-origin" }),
  );
  const external = screen.getByRole("link", {
    name: "https://example.com/report",
  });
  expect(external).toHaveAttribute("target", "_blank");
  expect(external).toHaveAttribute("rel", "noopener noreferrer");
});

it("does not repeat artifact text already shown in an agent message", async () => {
  const sharedText = "同一段产物文本";
  const fetchMock = vi.fn(
    async () =>
      ({
        ok: true,
        status: 200,
        text: async () => sharedText,
      }) as unknown as Response,
  );
  vi.stubGlobal("fetch", fetchMock);
  const detail = makeDetail({
    messages: [
      {
        id: "m1",
        role: "agent",
        parts_json: JSON.stringify([{ text: sharedText }]),
        created_at: "2026-12-13T10:01:00Z",
      },
    ],
    artifacts: [
      makeArtifact({
        id: "a1",
        name: "same.txt",
        media_type: "text/plain",
        path: "store/same.txt",
      }),
    ],
  });
  render(<TaskDetail detail={detail} {...noopProps} />);
  expect(
    await screen.findByText("正文与上方消息相同，已省略。"),
  ).toBeInTheDocument();
  expect(screen.getAllByText(sharedText)).toHaveLength(1);
  expect(document.querySelector(".artifact-preview")).toBeNull();
});

it("links local binary artifacts for download", () => {
  const detail = makeDetail({
    artifacts: [
      makeArtifact({
        id: "a3",
        name: "data.bin",
        media_type: "application/octet-stream",
        path: "store/data.bin",
        size: 12,
      }),
    ],
  });
  render(<TaskDetail detail={detail} {...noopProps} />);
  expect(screen.getByRole("link", { name: "下载" }))
    .toHaveAttribute("href", "/api/tasks/t1/artifacts/a3");
});

it("renders dispatch metadata and follows the parent task", () => {
  const onSelectTask = vi.fn();
  const detail = makeDetail(
    {},
    {
      parent_task_id: "p0",
      created_by: "boss",
      network: "open",
      budget_credits: 3,
      verify_command: "npm run build",
    },
  );
  render(
    <TaskDetail
      detail={detail}
      {...noopProps}
      onSelectTask={onSelectTask}
    />,
  );
  expect(screen.getByText("boss")).toBeInTheDocument();
  expect(document.querySelector(".detail-meta")).toHaveTextContent(
    "open（允许出网）",
  );
  expect(screen.getByText("3 credits")).toBeInTheDocument();
  expect(screen.getByText("npm run build")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "p0" }));
  expect(onSelectTask).toHaveBeenCalledWith("p0");
});

it("lists child tasks and selects one", () => {
  const onSelectTask = vi.fn();
  const child = makeTask({
    id: "c1",
    title: "子任务甲",
    parent_task_id: "t1",
    state: "working",
  });
  render(
    <TaskDetail
      detail={makeDetail({ children: [child] })}
      {...noopProps}
      onSelectTask={onSelectTask}
    />,
  );
  expect(screen.getByText("子任务甲")).toBeInTheDocument();
  expect(screen.getByText("执行中")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "子任务甲" }));
  expect(onSelectTask).toHaveBeenCalledWith("c1");
});

it("shows the model a task was created with", () => {
  render(
    <TaskDetail
      detail={makeDetail({}, { model: "workbuddy/minimax-m4" })}
      {...noopProps}
    />,
  );
  const meta = document.querySelector(".detail-meta") as HTMLElement;
  expect(within(meta).getByText("模型")).toBeInTheDocument();
  expect(within(meta).getByText("workbuddy/minimax-m4")).toBeInTheDocument();
});

it("says a task without a model uses the assignee's default", () => {
  render(<TaskDetail detail={makeDetail()} {...noopProps} />);
  const meta = document.querySelector(".detail-meta") as HTMLElement;
  expect(within(meta).getByText("模型")).toBeInTheDocument();
  expect(within(meta).getByText("未指定（用执行 Agent 默认）")).toBeInTheDocument();
});

it("shows each child's model next to it", () => {
  const children = [
    makeTask({
      id: "c1",
      title: "子任务甲",
      parent_task_id: "t1",
      model: "workbuddy/minimax-m4",
    }),
    makeTask({ id: "c2", title: "子任务乙", parent_task_id: "t1" }),
  ];
  render(
    <TaskDetail
      detail={makeDetail({ children })}
      {...noopProps}
    />,
  );
  const item = screen.getByRole("button", { name: "子任务甲" }).closest("li");
  expect(item).not.toBeNull();
  expect(within(item as HTMLElement).getByText("workbuddy/minimax-m4")).toBeInTheDocument();
  const other = screen.getByRole("button", { name: "子任务乙" }).closest("li");
  expect(
    within(other as HTMLElement).getByText("未指定（用执行 Agent 默认）"),
  ).toBeInTheDocument();
});

it("shows the pending question and allows cancel when input_required", async () => {
  const onCancel = vi.fn().mockResolvedValue(undefined);
  const messages: TaskMessage[] = [
    {
      id: "m1",
      role: "agent",
      parts_json: JSON.stringify([{ text: "旧问题" }]),
      created_at: "2026-12-13T10:01:00Z",
    },
    {
      id: "m2",
      role: "user",
      parts_json: JSON.stringify([{ text: "补充" }]),
      created_at: "2026-12-13T10:02:00Z",
    },
    {
      id: "m3",
      role: "agent",
      parts_json: JSON.stringify([{ text: "最新问题：缺少密钥" }]),
      created_at: "2026-12-13T10:03:00Z",
    },
  ];
  render(
    <TaskDetail
      detail={makeDetail({ messages }, { state: "input_required" })}
      {...noopProps}
      onCancel={onCancel}
    />,
  );
  const callout = document.querySelector(".question-callout");
  expect(callout).not.toBeNull();
  expect(callout).toHaveTextContent("待补充问题");
  expect(callout).toHaveTextContent("最新问题：缺少密钥");
  expect(callout).not.toHaveTextContent("旧问题");
  const cancelButton = screen.getByRole("button", { name: "取消任务" });
  expect(cancelButton).toBeEnabled();
  fireEvent.click(cancelButton);
  await waitFor(() => expect(onCancel).toHaveBeenCalled());
});

it("disables the cancel button while canceling", () => {
  render(
    <TaskDetail
      detail={makeDetail({}, { state: "canceling" })}
      {...noopProps}
    />,
  );
  expect(screen.getByRole("button", { name: "取消中" })).toBeDisabled();
});

it("creates a subtask with the selected execution policy", async () => {
  const onCreateSubtask = vi.fn().mockResolvedValue(undefined);
  renderSubtaskDetail({}, { onCreateSubtask });
  fireEvent.click(screen.getByText("新建子任务"));
  const assigneeSelect = screen.getByLabelText("指派人");
  expect(within(assigneeSelect).getByRole("option", { name: "Worker" }))
    .toBeInTheDocument();
  // No self-edge: the parent assignee is not a valid target for itself.
  expect(within(assigneeSelect).queryByRole("option", { name: "Hermes" }))
    .not.toBeInTheDocument();
  // Eligible but not reachable from the parent assignee.
  expect(within(assigneeSelect).queryByRole("option", { name: "Observer" }))
    .not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("标题"), {
    target: { value: "子任务一" },
  });
  fireEvent.change(screen.getByLabelText("描述"), {
    target: { value: "拆分工作" },
  });
  fireEvent.change(assigneeSelect, {
    target: { value: "worker" },
  });
  fireEvent.change(screen.getByLabelText("网络"), {
    target: { value: "open" },
  });
  fireEvent.change(screen.getByLabelText("预算"), {
    target: { value: "1.5" },
  });
  fireEvent.change(screen.getByLabelText("验收命令"), {
    target: { value: "npm run build" },
  });
  fireEvent.click(screen.getByRole("button", { name: "创建子任务" }));
  await waitFor(() =>
    expect(onCreateSubtask).toHaveBeenCalledWith("t1", {
      title: "子任务一",
      description: "拆分工作",
      assignee_id: "worker",
      network: "open",
      budget_credits: 1.5,
      verify_command: "npm run build",
    }),
  );
});

it("initializes the subtask policy from the parent task", () => {
  renderSubtaskDetail({
    network: "open",
    budget_credits: 2,
    verify_command: "make test",
  });
  expect(screen.getByLabelText("网络")).toHaveValue("open");
  expect(screen.getByLabelText("预算")).toHaveValue(2);
  expect(screen.getByLabelText("验收命令")).toHaveValue("make test");
  expect(screen.getAllByPlaceholderText("留空继承父任务")).toHaveLength(2);
});

it("creates a subtask with the model chosen for its assignee", async () => {
  const onCreateSubtask = vi.fn().mockResolvedValue(undefined);
  renderSubtaskDetail({}, { onCreateSubtask });
  fireEvent.click(screen.getByText("新建子任务"));
  fireEvent.change(screen.getByLabelText("标题"), {
    target: { value: "子任务一" },
  });
  fireEvent.change(screen.getByLabelText("指派人"), {
    target: { value: "worker" },
  });
  const select = screen.getByLabelText("模型");
  expect(select).toHaveTextContent("不指定（用智能体默认）");
  expect(select).toHaveTextContent("workbuddy/minimax-m4");
  fireEvent.change(select, {
    target: { value: "workbuddy/deepseek-v4.1-flash" },
  });
  fireEvent.click(screen.getByRole("button", { name: "创建子任务" }));
  await waitFor(() =>
    expect(onCreateSubtask).toHaveBeenCalledWith("t1", {
      title: "子任务一",
      description: "",
      assignee_id: "worker",
      network: "loopback",
      model: "workbuddy/deepseek-v4.1-flash",
    }),
  );
});

it("omits the subtask model when none is chosen", async () => {
  const onCreateSubtask = vi.fn().mockResolvedValue(undefined);
  renderSubtaskDetail({}, { onCreateSubtask });
  fireEvent.click(screen.getByText("新建子任务"));
  fireEvent.change(screen.getByLabelText("标题"), {
    target: { value: "子任务一" },
  });
  fireEvent.change(screen.getByLabelText("指派人"), {
    target: { value: "worker" },
  });
  fireEvent.click(screen.getByRole("button", { name: "创建子任务" }));
  await waitFor(() =>
    expect(onCreateSubtask).toHaveBeenCalledWith("t1", {
      title: "子任务一",
      description: "",
      assignee_id: "worker",
      network: "loopback",
    }),
  );
});

it("drops a subtask model chosen for a previous assignee", async () => {
  const onCreateSubtask = vi.fn().mockResolvedValue(undefined);
  renderSubtaskDetail(
    {},
    {
      onCreateSubtask,
      edges: [
        delegationEdge,
        { from_id: "hermes", to_id: "observer", label: "派发", variant: "solid" },
      ],
    },
  );
  fireEvent.click(screen.getByText("新建子任务"));
  fireEvent.change(screen.getByLabelText("标题"), {
    target: { value: "子任务一" },
  });
  fireEvent.change(screen.getByLabelText("指派人"), {
    target: { value: "worker" },
  });
  fireEvent.change(screen.getByLabelText("模型"), {
    target: { value: "workbuddy/minimax-m4" },
  });
  fireEvent.change(screen.getByLabelText("指派人"), {
    target: { value: "observer" },
  });
  fireEvent.click(screen.getByRole("button", { name: "创建子任务" }));
  await waitFor(() =>
    expect(onCreateSubtask).toHaveBeenCalledWith("t1", {
      title: "子任务一",
      description: "",
      assignee_id: "observer",
      network: "loopback",
    }),
  );
});

it("shows a fixed-model subtask assignee as not selectable", () => {
  renderSubtaskDetail();
  fireEvent.click(screen.getByText("新建子任务"));
  fireEvent.change(screen.getByLabelText("指派人"), {
    target: { value: "worker" },
  });
  const select = screen.getByLabelText("模型");
  expect(select).toHaveTextContent("workbuddy/minimax-m4");
  fireEvent.change(screen.getByLabelText("指派人"), {
    target: { value: "observer" },
  });
  expect(select).toBeDisabled();
  expect(select).toHaveTextContent("模型固定");
});

it("disables subtask actions when the parent has no outgoing edge", () => {
  renderSubtaskDetail(
    {},
    {
      edges: [
        { from_id: "boss", to_id: "hermes", label: "派发", variant: "solid" },
      ],
    },
  );
  expect(
    screen.getByText(
      "父任务执行 Agent 没有可派发的组织边（请在 org 配置中补充 agent→agent 边）。",
    ),
  ).toBeInTheDocument();
  expect(screen.getByText("新建子任务")).toHaveAttribute(
    "aria-disabled",
    "true",
  );
  expect(
    screen.getByRole("button", { name: "从 plan.json 创建子任务" }),
  ).toBeDisabled();
  expect(screen.getByLabelText("指派人")).toBeDisabled();
});

it("shows an error when creating a subtask fails", async () => {
  const onCreateSubtask = vi
    .fn()
    .mockRejectedValue(
      new ApiError("没有派发边 hermes->worker", "unauthorized_dispatch", 400),
    );
  renderSubtaskDetail({}, { onCreateSubtask });
  fireEvent.click(screen.getByText("新建子任务"));
  fireEvent.change(screen.getByLabelText("标题"), {
    target: { value: "子任务一" },
  });
  fireEvent.change(screen.getByLabelText("指派人"), {
    target: { value: "worker" },
  });
  fireEvent.click(screen.getByRole("button", { name: "创建子任务" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "没有派发边 hermes->worker",
  );
});

it("creates subtasks from plan.json and reports skipped reasons", async () => {
  const onPlanSubtasks = vi.fn().mockResolvedValue({
    parent_task_id: "t1",
    created: [makeTask({ id: "c1" }), makeTask({ id: "c2" })],
    skipped: [{ index: 0, title: "外部任务", reason: "unknown_assignee" }],
  });
  renderSubtaskDetail({}, { onPlanSubtasks });
  fireEvent.click(
    screen.getByRole("button", { name: "从 plan.json 创建子任务" }),
  );
  expect(
    await screen.findByText(/已创建 2 个；跳过 1 个/),
  ).toBeInTheDocument();
  expect(screen.getByText(/未知执行 Agent/)).toBeInTheDocument();
  expect(onPlanSubtasks).toHaveBeenCalledWith("t1");
});

it("summarizes usage.json artifacts above the preview", async () => {
  const fetchMock = vi.fn(
    async () =>
      ({
        ok: true,
        status: 200,
        text: async () =>
          JSON.stringify({
            requests: 3,
            credits: 1.25,
            in: 1200,
            out: 340,
          }),
      }) as unknown as Response,
  );
  vi.stubGlobal("fetch", fetchMock);
  const detail = makeDetail({
    artifacts: [
      makeArtifact({
        id: "a4",
        name: "usage.json",
        media_type: "application/json",
        path: "store/usage.json",
      }),
    ],
  });
  render(<TaskDetail detail={detail} {...noopProps} />);
  await screen.findByText("requests");
  const summary = document.querySelector(".artifact-summary");
  expect(summary).not.toBeNull();
  expect(summary).toHaveTextContent("requests");
  expect(summary).toHaveTextContent("3");
  expect(summary).toHaveTextContent("credits");
  expect(summary).toHaveTextContent("1.25");
  expect(document.querySelector(".artifact-preview")).not.toBeNull();
});

it("falls back to the raw preview when usage.json is not valid JSON", async () => {
  const fetchMock = vi.fn(
    async () =>
      ({
        ok: true,
        status: 200,
        text: async () => "not-json",
      }) as unknown as Response,
  );
  vi.stubGlobal("fetch", fetchMock);
  const detail = makeDetail({
    artifacts: [
      makeArtifact({
        id: "a5",
        name: "usage.json",
        media_type: "application/json",
        path: "store/usage.json",
      }),
    ],
  });
  render(<TaskDetail detail={detail} {...noopProps} />);
  await waitFor(() =>
    expect(document.querySelector(".artifact-preview")?.textContent).toBe(
      "not-json",
    ),
  );
  expect(document.querySelector(".artifact-summary")).toBeNull();
});

it("allows canceling a queued task", async () => {
  const onCancel = vi.fn().mockResolvedValue(undefined);
  render(
    <TaskDetail
      detail={makeDetail({}, { state: "queued" })}
      {...noopProps}
      onCancel={onCancel}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "取消任务" }));
  await waitFor(() => expect(onCancel).toHaveBeenCalled());
});

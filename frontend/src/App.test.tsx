import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  expect,
  it,
  vi,
} from "vitest";
import App from "./App";
import type { TaskState } from "./types";

const BaseEventSource = globalThis.EventSource;

class ControlledEventSource {
  static last: ControlledEventSource | null = null;
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  close = vi.fn();
  constructor(public url: string) {
    ControlledEventSource.last = this;
  }
}

function makeTask(id: string, title: string, state: TaskState = "queued") {
  return {
    id,
    title,
    description: "",
    assignee_id: "hermes",
    state,
    priority: 0,
    context_id: "",
    a2a_task_id: null,
    error: null,
    created_at: "2026-12-13T00:00:00Z",
    updated_at: "2026-12-13T00:00:00Z",
    started_at: null,
    completed_at: null,
    created_by: "boss",
    parent_task_id: null,
    network: "loopback",
    budget_credits: null,
    verify_command: null,
  };
}

function makeDetail(task: ReturnType<typeof makeTask>, question?: string) {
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
              created_at: "2026-12-13T00:00:00Z",
            },
          ],
    artifacts: [],
    turns: [],
    children: [],
  };
}

function orgChart(): HTMLElement {
  return screen.getByRole("img", { name: "组织图" });
}

function makeDelegationOrg() {
  return {
    nodes: [
      { id: "boss", name: "老板", kind: "human", protocol: "none",
        endpoint: null, parent_id: null, status: "unknown",
        last_seen_at: null, active_tasks: 0 },
      { id: "hermes", name: "Hermes", kind: "agent", protocol: "a2a",
        endpoint: "http://127.0.0.1:9900", parent_id: "boss", status: "online",
        last_seen_at: null, active_tasks: 0 },
      { id: "worker", name: "Worker", kind: "agent", protocol: "a2a",
        endpoint: "http://127.0.0.1:9901", parent_id: "hermes", status: "online",
        last_seen_at: null, active_tasks: 0 },
    ],
    edges: [
      { from_id: "boss", to_id: "hermes", label: "派发", variant: "solid" },
      { from_id: "hermes", to_id: "worker", label: "派发", variant: "solid" },
    ],
  };
}

const server = setupServer(
  http.get("/session", () => HttpResponse.json({ ok: true })),
  http.get("/api/org", () => HttpResponse.json({
    nodes: [
      { id: "boss", name: "老板", kind: "human", protocol: "none",
        endpoint: null, parent_id: null, status: "unknown",
        last_seen_at: null, active_tasks: 0 },
      { id: "hermes", name: "Hermes", kind: "agent", protocol: "a2a",
        endpoint: "http://127.0.0.1:9900", parent_id: "boss", status: "online",
        last_seen_at: null, active_tasks: 0 },
    ],
    edges: [{ from_id: "boss", to_id: "hermes", label: "派发", variant: "solid" }],
  })),
  http.get("/api/tasks", () => HttpResponse.json([])),
  http.get("/api/projects", () => HttpResponse.json([])),
  http.get("/api/system", () =>
    HttpResponse.json({ queue_depth: 0, in_flight: 0, task_states: {} }),
  ),
  http.get("/api/position-tree", () =>
    HttpResponse.json({
      standalone: [
        {
          id: "hermes",
          name: "Hermes",
          parent_id: "boss",
          fixed: true,
          agent_id: "hermes",
          agent_name: "Hermes",
          agent_status: "online",
          status: "online",
          threads: [],
        },
      ],
      departments: [
        {
          id: "admin",
          name: "项目",
          entry: null,
          chattable: false,
          positions: ["a", "b", "c"].map((letter) => ({
            id: `lead-${letter}`,
            name: `项目负责人 ${letter.toUpperCase()}`,
            parent_id: "admin",
            fixed: true,
            agent_id: "claude",
            agent_name: "Claude Code",
            agent_status: "online",
            status: "online",
            threads: [],
          })),
        },
        {
          id: "risk",
          name: "危险评定部",
          entry: "approvals",
          chattable: false,
          positions: [],
        },
      ],
    }),
  ),
  http.get("/api/position-agents", () =>
    HttpResponse.json([
      { id: "hermes", name: "Hermes", kind: "agent", protocol: "a2a",
        endpoint: "http://127.0.0.1:9900", parent_id: "boss", status: "online",
        last_seen_at: null, active_tasks: 0 },
      { id: "claude", name: "Claude Code", kind: "agent", protocol: "a2a",
        endpoint: "http://127.0.0.1:9901/claude", parent_id: null,
        status: "online", last_seen_at: null, active_tasks: 0 },
    ]),
  ),
  // The dispatch pool the task form and discovery use; mirrors /api/org.
  http.get("/api/assignable-agents", () =>
    HttpResponse.json([
      { id: "hermes", name: "Hermes", kind: "agent", protocol: "a2a",
        endpoint: "http://127.0.0.1:9900", parent_id: "boss", status: "online",
        last_seen_at: null, active_tasks: 0 },
    ]),
  ),
);

beforeAll(() => server.listen({ onUnhandledRequest: "bypass" }));
beforeEach(() => {
  window.localStorage.clear();
});
afterEach(() => {
  server.resetHandlers();
  vi.stubGlobal("EventSource", BaseEventSource);
});
afterAll(() => server.close());

it("loads org from the API", async () => {
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  expect(within(orgChart()).getByText("Hermes")).toBeInTheDocument();
});

it("shows queue depth and in-flight stats from /api/system", async () => {
  server.use(
    http.get("/api/system", () =>
      HttpResponse.json({
        queue_depth: 3,
        in_flight: 1,
        task_states: { queued: 3, working: 1 },
      }),
    ),
  );
  render(<App />);
  expect(await screen.findByText("队列 3 · 执行中 1")).toBeInTheDocument();
});

it("keeps the newer /api/system snapshot when an older response arrives late", async () => {
  let systemCalls = 0;
  let resolveFirst: ((response: Response) => void) | undefined;
  server.use(
    http.get("/api/system", () => {
      systemCalls += 1;
      if (systemCalls === 1) {
        return new Promise<Response>((resolve) => {
          resolveFirst = resolve;
        });
      }
      return HttpResponse.json({
        queue_depth: 1,
        in_flight: 0,
        task_states: { queued: 1 },
      });
    }),
  );
  vi.stubGlobal("EventSource", ControlledEventSource);
  render(<App />);
  await waitFor(() => expect(resolveFirst).toBeDefined());
  act(() => {
    ControlledEventSource.last?.onmessage?.({
      data: JSON.stringify({ type: "task.updated", data: {} }),
    } as MessageEvent);
  });
  expect(
    await screen.findByText("队列 1 · 执行中 0"),
  ).toBeInTheDocument();

  await act(async () => {
    resolveFirst?.(
      HttpResponse.json({
        queue_depth: 9,
        in_flight: 9,
        task_states: { queued: 9, working: 9 },
      }),
    );
  });

  expect(screen.getByText("队列 1 · 执行中 0")).toBeInTheDocument();
  expect(screen.queryByText("队列 9 · 执行中 9")).not.toBeInTheDocument();
});

it("filters the task list by the selected org node", async () => {
  let taskQuery: string | null = null;
  server.use(
    http.get("/api/tasks", ({ request }) => {
      taskQuery = new URL(request.url).search;
      return HttpResponse.json([]);
    }),
  );
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  fireEvent.click(within(orgChart()).getByText("Hermes"));
  expect(await screen.findByText("指派筛选：Hermes")).toBeInTheDocument();
  await waitFor(() => expect(taskQuery).toBe("?assignee_id=hermes"));
});

it("re-discovers every eligible agent", async () => {
  const discovered: string[] = [];
  server.use(
    http.post("/api/agents/:id/discover", ({ params }) => {
      discovered.push(String(params.id));
      return HttpResponse.json({ id: params.id });
    }),
  );
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "刷新发现" }));
  await waitFor(() => expect(discovered).toEqual(["hermes"]));
});

it("shows SSE status and refreshes tasks on task.updated", async () => {
  let listRequests = 0;
  let detailRequests = 0;
  const task = makeTask("ta", "Task A");
  server.use(
    http.get("/api/tasks", () => {
      listRequests += 1;
      return HttpResponse.json([task]);
    }),
    http.get("/api/tasks/:id", ({ params }) => {
      detailRequests += 1;
      return HttpResponse.json(
        makeDetail(makeTask(String(params.id), `Detail ${params.id}`)),
      );
    }),
  );
  vi.stubGlobal("EventSource", ControlledEventSource);
  render(<App />);
  fireEvent.click(
    await screen.findByRole("button", { name: "任务工作台" }),
  );
  fireEvent.click(await screen.findByRole("button", { name: "Task A" }));
  expect(
    await screen.findByRole("heading", { name: "Detail ta" }),
  ).toBeInTheDocument();
  expect(screen.getByText("连接中")).toBeInTheDocument();
  const listsBefore = listRequests;
  const detailsBefore = detailRequests;

  act(() => {
    ControlledEventSource.last?.onopen?.();
    ControlledEventSource.last?.onmessage?.({
      data: JSON.stringify({ type: "task.updated", data: task }),
    } as MessageEvent);
  });

  expect(screen.getByText("在线")).toBeInTheDocument();
  await waitFor(() => expect(listRequests).toBeGreaterThan(listsBefore));
  await waitFor(() => expect(detailRequests).toBeGreaterThan(detailsBefore));
});

it("does not refresh a task cancelled after the selection moved on", async () => {
  const taskA = makeTask("ta", "Task A", "working");
  const taskB = makeTask("tb", "Task B");
  let resolveCancel: ((response: Response) => void) | undefined;
  let listRequests = 0;
  let detailARequests = 0;
  server.use(
    http.get("/api/tasks", () => {
      listRequests += 1;
      return HttpResponse.json([taskA, taskB]);
    }),
    http.get("/api/tasks/:id", ({ params }) => {
      if (params.id === "ta") {
        detailARequests += 1;
        return HttpResponse.json(makeDetail(taskA));
      }
      return HttpResponse.json(makeDetail(taskB));
    }),
    http.post("/api/tasks/:id/cancel", () => {
      return new Promise<Response>((resolve) => {
        resolveCancel = resolve;
      });
    }),
  );
  vi.stubGlobal("EventSource", ControlledEventSource);
  render(<App />);
  fireEvent.click(
    await screen.findByRole("button", { name: "任务工作台" }),
  );
  fireEvent.click(await screen.findByRole("button", { name: "Task A" }));
  fireEvent.click(await screen.findByRole("button", { name: "取消任务" }));
  await waitFor(() => expect(resolveCancel).toBeDefined());
  fireEvent.click(screen.getByRole("button", { name: "Task B" }));
  expect(
    await screen.findByRole("heading", { name: "Task B" }),
  ).toBeInTheDocument();
  const listsBefore = listRequests;
  const detailsBefore = detailARequests;

  await act(async () => {
    resolveCancel?.(HttpResponse.json({ ok: true }));
  });

  await waitFor(() => expect(listRequests).toBeGreaterThan(listsBefore));
  expect(detailARequests).toBe(detailsBefore);
  expect(
    screen.getByRole("heading", { name: "Task B" }),
  ).toBeInTheDocument();
  expect(
    screen.queryByRole("heading", { name: "Task A" }),
  ).not.toBeInTheDocument();
});

it("creates a subtask and refreshes the task list and detail", async () => {
  const parent = makeTask("tp", "父任务");
  let listRequests = 0;
  let detailRequests = 0;
  let subtaskRequest: { id: string; body: unknown } | null = null;
  server.use(
    http.get("/api/org", () => HttpResponse.json(makeDelegationOrg())),
    http.get("/api/assignable-agents", () =>
      HttpResponse.json(makeDelegationOrg().nodes.slice(1)),
    ),
    http.get("/api/tasks", () => {
      listRequests += 1;
      return HttpResponse.json([parent]);
    }),
    http.get("/api/tasks/:id", () => {
      detailRequests += 1;
      return HttpResponse.json(makeDetail(parent));
    }),
    http.post("/api/tasks/:id/subtasks", async ({ params, request }) => {
      subtaskRequest = { id: String(params.id), body: await request.json() };
      return HttpResponse.json(makeTask("tc", "子任务 X"), { status: 201 });
    }),
  );
  render(<App />);
  fireEvent.click(
    await screen.findByRole("button", { name: "任务工作台" }),
  );
  fireEvent.click(await screen.findByRole("button", { name: "父任务" }));
  const detailRegion = await screen.findByRole("region", {
    name: "任务详情",
  });
  const listsBefore = listRequests;
  const detailsBefore = detailRequests;

  fireEvent.click(within(detailRegion).getByText("新建子任务"));
  fireEvent.change(within(detailRegion).getByLabelText("标题"), {
    target: { value: "子任务 X" },
  });
  fireEvent.change(within(detailRegion).getByLabelText("指派人"), {
    target: { value: "worker" },
  });
  fireEvent.click(
    within(detailRegion).getByRole("button", { name: "创建子任务" }),
  );

  await waitFor(() =>
    expect(subtaskRequest).toEqual({
      id: "tp",
      body: {
        title: "子任务 X",
        description: "",
        assignee_id: "worker",
        network: "loopback",
      },
    }),
  );
  await waitFor(() => expect(listRequests).toBeGreaterThan(listsBefore));
  await waitFor(() => expect(detailRequests).toBeGreaterThan(detailsBefore));
});

it("creates subtasks from plan.json and refreshes with the result", async () => {
  const parent = makeTask("tp", "父任务");
  let listRequests = 0;
  let detailRequests = 0;
  let planPath: string | null = null;
  server.use(
    http.get("/api/org", () => HttpResponse.json(makeDelegationOrg())),
    http.get("/api/assignable-agents", () =>
      HttpResponse.json(makeDelegationOrg().nodes.slice(1)),
    ),
    http.get("/api/tasks", () => {
      listRequests += 1;
      return HttpResponse.json([parent]);
    }),
    http.get("/api/tasks/:id", () => {
      detailRequests += 1;
      return HttpResponse.json(makeDetail(parent));
    }),
    http.post("/api/tasks/:id/plan-subtasks", ({ params }) => {
      planPath = `/api/tasks/${params.id}/plan-subtasks`;
      return HttpResponse.json(
        {
          parent_task_id: "tp",
          created: [makeTask("tc", "计划子任务")],
          skipped: [
            { index: 0, title: "外部任务", reason: "unknown_assignee" },
          ],
        },
        { status: 201 },
      );
    }),
  );
  render(<App />);
  fireEvent.click(
    await screen.findByRole("button", { name: "任务工作台" }),
  );
  fireEvent.click(await screen.findByRole("button", { name: "父任务" }));
  const detailRegion = await screen.findByRole("region", {
    name: "任务详情",
  });
  const listsBefore = listRequests;
  const detailsBefore = detailRequests;

  fireEvent.click(
    within(detailRegion).getByRole("button", {
      name: "从 plan.json 创建子任务",
    }),
  );

  await waitFor(() =>
    expect(planPath).toBe("/api/tasks/tp/plan-subtasks"),
  );
  expect(
    await within(detailRegion).findByText(/已创建 1 个；跳过 1 个/),
  ).toBeInTheDocument();
  expect(
    within(detailRegion).getByText(/未知执行 Agent/),
  ).toBeInTheDocument();
  await waitFor(() => expect(listRequests).toBeGreaterThan(listsBefore));
  await waitFor(() => expect(detailRequests).toBeGreaterThan(detailsBefore));
});

it("keeps the unfiltered list when discovery finishes after clearing the filter", async () => {
  const taskA = makeTask("ta", "Task A");
  const taskB = makeTask("tb", "Task B");
  const listQueries: string[] = [];
  let resolveDiscover: ((response: Response) => void) | undefined;
  server.use(
    http.get("/api/tasks", ({ request }) => {
      const query = new URL(request.url).search;
      listQueries.push(query);
      return HttpResponse.json(
        query === "?assignee_id=hermes" ? [taskA] : [taskA, taskB],
      );
    }),
    http.post("/api/agents/:id/discover", () => {
      return new Promise<Response>((resolve) => {
        resolveDiscover = resolve;
      });
    }),
  );
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  fireEvent.click(within(orgChart()).getByText("Hermes"));
  expect(
    await screen.findByRole("button", { name: "Task A" }),
  ).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "刷新发现" }));
  await waitFor(() => expect(resolveDiscover).toBeDefined());
  fireEvent.click(screen.getByRole("button", { name: "清除筛选" }));
  expect(
    await screen.findByRole("button", { name: "Task B" }),
  ).toBeInTheDocument();
  const unfilteredBefore = listQueries.filter((query) => query === "").length;

  await act(async () => {
    resolveDiscover?.(HttpResponse.json({ id: "hermes" }));
  });

  await waitFor(() =>
    expect(
      listQueries.filter((query) => query === "").length,
    ).toBeGreaterThan(unfilteredBefore),
  );
  expect(listQueries[listQueries.length - 1]).toBe("");
  expect(
    screen.getByRole("button", { name: "Task B" }),
  ).toBeInTheDocument();
});

it("opens on the console and shows pending approvals with a nav badge", async () => {
  const task = makeTask("tp", "待批准任务", "input_required");
  server.use(
    http.get("/api/tasks", () => HttpResponse.json([task])),
    http.get("/api/tasks/:id", () =>
      HttpResponse.json(makeDetail(task, "请确认是否允许部署")),
    ),
  );
  render(<App />);

  expect(
    await screen.findByRole("region", { name: "L2 · 权限给予" }),
  ).toBeInTheDocument();
  expect(await screen.findByText("请确认是否允许部署")).toBeInTheDocument();
  const consoleButton = screen.getByRole("button", { name: /指挥台/ });
  expect(consoleButton).toHaveClass("active");
  const approvalsButton = screen.getByRole("button", { name: /权限批复/ });
  expect(approvalsButton).toHaveTextContent("1");
});

it("no longer lists positions in the sidebar; the nav carries the approval entry", async () => {
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  // The whole 职位对话 section is gone from the sidebar.
  expect(screen.queryByRole("group", { name: "职位对话" })).toBeNull();
  expect(screen.queryByRole("button", { name: /项目负责人 A/ })).toBeNull();
  expect(screen.queryByRole("button", { name: /CEO · Hermes/ })).toBeNull();
  // 危险评定部 moves into the main navigation, still opening the L2 console.
  const nav = screen.getByRole("navigation", { name: "主导航" });
  const approvals = within(nav).getByRole("button", { name: /权限批复/ });
  fireEvent.click(approvals);
  expect(
    await screen.findByRole("region", { name: "L2 · 权限给予" }),
  ).toBeInTheDocument();
});

it("opens a member's position conversation from the projects view", async () => {
  server.use(
    http.get("/api/positions/:id", () =>
      HttpResponse.json({
        position: {
          id: "lead-a",
          name: "项目负责人 A",
          parent_id: "admin",
          fixed: false,
          agent_id: "claude",
          agent_name: "Claude Code",
          use_default: true,
          default_agent_id: "claude",
          agent_status: "online",
          status: "online",
          threads: [],
        },
        messages: [
          {
            id: "m1",
            position_id: "lead-a",
            role: "agent",
            agent_id: "claude",
            parts_json: JSON.stringify([{ text: "我已接手这个项目" }]),
            created_at: "2026-12-14T00:00:00Z",
          },
        ],
        turn: null,
      }),
    ),
    http.get("/api/projects", () =>
      HttpResponse.json([
        {
          id: "project-a",
          name: "项目 A",
          lead_id: "lead-a",
          lead_name: "项目负责人 A",
          goal: "整理资料",
          reason: "老板要看",
          kpi: "三份报告",
          acceptance_criteria: "齐全",
          mandated: true,
          status: "active",
          members: [
            {
              id: "lead-a",
              name: "项目负责人 A",
              role: "lead",
              dynamic: false,
              agent_id: "claude",
              agent_name: "Claude Code",
            },
          ],
          executors: [],
          task_counts: { active: 1, paused: 0, terminal: 0, total: 1 },
        },
      ]),
    ),
  );
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  fireEvent.click(
    within(screen.getByRole("navigation", { name: "主导航" })).getByRole(
      "button",
      { name: /^项目 \d+$/ },
    ),
  );
  const region = await screen.findByRole("region", { name: "项目" });
  const card = await within(region).findByRole("article", { name: /项目 A/ });
  fireEvent.click(within(card).getByRole("button", { name: "项目负责人 A" }));
  expect(
    await screen.findByRole("region", { name: "职位对话：项目负责人 A" }),
  ).toBeInTheDocument();
  expect(screen.getByText("我已接手这个项目")).toBeInTheDocument();
});

it("returns from a position conversation to the projects view", async () => {
  server.use(
    http.get("/api/positions/:id", () =>
      HttpResponse.json({
        position: {
          id: "lead-a",
          name: "项目负责人 A",
          parent_id: "admin",
          fixed: false,
          agent_id: "claude",
          agent_name: "Claude Code",
          use_default: true,
          default_agent_id: "claude",
          agent_status: "online",
          status: "online",
          threads: [],
        },
        messages: [],
        turn: null,
      }),
    ),
    http.get("/api/projects", () =>
      HttpResponse.json([
        {
          id: "project-a",
          name: "项目 A",
          lead_id: "lead-a",
          lead_name: "项目负责人 A",
          goal: "整理资料",
          reason: "老板要看",
          kpi: "三份报告",
          acceptance_criteria: "齐全",
          mandated: true,
          status: "active",
          members: [
            {
              id: "lead-a",
              name: "项目负责人 A",
              role: "lead",
              dynamic: false,
              agent_id: "claude",
              agent_name: "Claude Code",
            },
          ],
          executors: [],
          task_counts: { active: 1, paused: 0, terminal: 0, total: 1 },
        },
      ]),
    ),
  );
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  fireEvent.click(
    within(screen.getByRole("navigation", { name: "主导航" })).getByRole(
      "button",
      { name: /^项目 \d+$/ },
    ),
  );
  const region = await screen.findByRole("region", { name: "项目" });
  const card = await within(region).findByRole("article", { name: /项目 A/ });
  fireEvent.click(within(card).getByRole("button", { name: "项目负责人 A" }));
  const chat = await screen.findByRole("region", {
    name: "职位对话：项目负责人 A",
  });
  fireEvent.click(within(chat).getByRole("button", { name: "返回项目" }));
  expect(
    await screen.findByRole("region", { name: "项目" }),
  ).toBeInTheDocument();
});

it("creates an executor agent from the project card", async () => {
  let executorPath: string | null = null;
  let executorBody: Record<string, unknown> | null = null;
  const project = (executors: unknown[] = []) => ({
    id: "project-a",
    name: "项目 A",
    lead_id: "lead-a",
    lead_name: "项目负责人 A",
    goal: "整理资料",
    reason: "老板要看",
    kpi: "三份报告",
    acceptance_criteria: "齐全",
    mandated: true,
    status: "active",
    members: [
      {
        id: "lead-a",
        name: "项目负责人 A",
        role: "lead",
        dynamic: false,
        agent_id: "claude",
        agent_name: "Claude Code",
      },
    ],
    executors,
    task_counts: { active: 0, paused: 0, terminal: 0, total: 0 },
  });
  server.use(
    http.get("/api/projects", () => HttpResponse.json([project()])),
    http.post("/api/projects/:id/executors", async ({ params, request }) => {
      executorPath = `/api/projects/${params.id}/executors`;
      executorBody = (await request.json()) as Record<string, unknown>;
      return HttpResponse.json(
        {
          id: "executor-1",
          name: executorBody.name,
          purpose: executorBody.purpose ?? "",
          parent_id: "lead-a",
          agent_id: "dsh",
          agent_name: "DeepSeek Harness",
          dynamic: true,
        },
        { status: 201 },
      );
    }),
  );
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  fireEvent.click(
    within(screen.getByRole("navigation", { name: "主导航" })).getByRole(
      "button",
      { name: /^项目 \d+$/ },
    ),
  );
  const region = await screen.findByRole("region", { name: "项目" });
  const card = await within(region).findByRole("article", { name: /项目 A/ });
  fireEvent.click(within(card).getByRole("button", { name: "展开 项目 A" }));
  const panel = await screen.findByLabelText("项目 A 设置");
  fireEvent.change(within(panel).getByLabelText("执行 Agent 名称"), {
    target: { value: "资料员" },
  });
  fireEvent.change(within(panel).getByLabelText("执行 Agent 职责"), {
    target: { value: "找资料" },
  });
  fireEvent.click(within(panel).getByRole("button", { name: "新建执行 Agent" }));
  await waitFor(() =>
    expect(executorPath).toBe("/api/projects/project-a/executors"),
  );
  expect(executorBody).toEqual({ name: "资料员", purpose: "找资料" });
});

it("lists only the selectable agent applications, with positions kept apart", async () => {
  const agentNode = (id: string, name: string, endpoint: string) => ({
    id,
    name,
    kind: "agent",
    protocol: "a2a",
    endpoint,
    parent_id: null,
    status: "online",
    last_seen_at: null,
    active_tasks: 0,
  });
  server.use(
    // The org lists positions too; lead-a is a position, not an application.
    http.get("/api/org", () =>
      HttpResponse.json({
        nodes: [
          { id: "boss", name: "老板", kind: "human", protocol: "none",
            endpoint: null, parent_id: null, status: "unknown",
            last_seen_at: null, active_tasks: 0 },
          agentNode("hermes", "Hermes", "http://127.0.0.1:9900"),
          agentNode("lead-a", "项目负责人 A", "http://127.0.0.1:9901/lead-a"),
        ],
        edges: [
          { from_id: "boss", to_id: "hermes", label: "派发", variant: "solid" },
        ],
      }),
    ),
    http.get("/api/position-tree", () =>
      HttpResponse.json({
        standalone: [
          { id: "hermes", name: "CEO · Hermes", parent_id: "boss",
            fixed: true, agent_id: "hermes", agent_name: "Hermes",
            agent_status: "online", status: "online", threads: [] },
          { id: "lead-a", name: "项目负责人 A", parent_id: "hermes",
            fixed: false, agent_id: "claude", agent_name: "Claude Code",
            agent_status: "online", status: "online", threads: [] },
        ],
        departments: [],
      }),
    ),
    http.get("/api/position-agents", () =>
      HttpResponse.json([
        agentNode("hermes", "Hermes", "http://127.0.0.1:9900"),
        agentNode("claude", "Claude Code", "http://127.0.0.1:9901/claude"),
      ]),
    ),
  );
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });

  // The nav button carries the count, so its accessible name is "智能体应用连接 2".
  fireEvent.click(screen.getByRole("button", { name: /智能体应用连接/ }));

  const region = await screen.findByRole("region", { name: "智能体应用连接" });
  expect(
    within(region).getByText("2 个可选的智能体应用"),
  ).toBeInTheDocument();

  const pool = within(region).getByRole("table", {
    name: "智能体应用连接列表",
  });
  // Header plus the two selectable applications; no position is mixed in.
  expect(within(pool).getAllByRole("row")).toHaveLength(3);
  expect(within(pool).getByText("Hermes")).toBeInTheDocument();
  expect(within(pool).getByText("Claude Code")).toBeInTheDocument();
  expect(within(pool).queryByText("项目负责人 A")).not.toBeInTheDocument();
  expect(within(pool).queryByText("lead-a")).not.toBeInTheDocument();

  const bindings = within(region).getByRole("table", {
    name: "职位绑定列表",
  });
  expect(within(bindings).getAllByRole("row")).toHaveLength(3);
  const leadRow = within(bindings)
    .getByText("项目负责人 A")
    .closest("tr") as HTMLElement;
  expect(within(leadRow).getByText("Claude Code")).toBeInTheDocument();
  expect(within(leadRow).getByText("可更换")).toBeInTheDocument();
});

it("reports a failed application pool load in the connections view", async () => {
  server.use(
    http.get("/api/position-agents", () =>
      HttpResponse.json(
        { error: { code: "boom", message: "应用池不可用" } },
        { status: 500 },
      ),
    ),
  );
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });

  fireEvent.click(screen.getByRole("button", { name: /智能体应用连接/ }));

  const region = await screen.findByRole("region", { name: "智能体应用连接" });
  expect(within(region).getByRole("alert")).toHaveTextContent("应用池不可用");
  expect(
    within(region).queryByRole("table", { name: "智能体应用连接列表" }),
  ).not.toBeInTheDocument();
  // The position bindings still load, so they are still shown.
  expect(
    within(region).getByRole("table", { name: "职位绑定列表" }),
  ).toBeInTheDocument();
});

it("opens focused approval and project views from the sidebar", async () => {
  const pending = makeTask("tp", "待批准任务", "input_required");
  const done = makeTask("td", "完成任务", "completed");
  server.use(
    http.get("/api/tasks", () => HttpResponse.json([pending, done])),
    http.get("/api/tasks/:id", () =>
      HttpResponse.json(makeDetail(pending, "请确认是否允许部署")),
    ),
    http.get("/api/projects", () =>
      HttpResponse.json([
        {
          id: "project-a",
          name: "项目 A",
          lead_id: "lead-a",
          lead_name: "项目负责人 A",
          goal: "整理资料",
          reason: "老板要看",
          kpi: "三份报告",
          acceptance_criteria: "齐全",
          mandated: true,
          status: "active",
          members: [
            {
              id: "lead-a",
              name: "项目负责人 A",
              role: "lead",
              dynamic: false,
              agent_id: "claude",
              agent_name: "Claude Code",
            },
          ],
          executors: [],
          task_counts: { active: 2, paused: 0, terminal: 1, total: 3 },
        },
      ]),
    ),
  );
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });

  fireEvent.click(
    within(screen.getByRole("navigation", { name: "主导航" })).getByRole(
      "button",
      { name: /权限批复/ },
    ),
  );
  expect(
    await screen.findByRole("region", { name: "L2 · 权限给予" }),
  ).toBeInTheDocument();
  expect(
    screen.queryByRole("img", { name: "组织图" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("region", { name: "L3 · 任务详情" }),
  ).not.toBeInTheDocument();

  // The sidebar's 项目 entry replaced the old L3 任务列表 button.
  fireEvent.click(
    within(screen.getByRole("navigation", { name: "主导航" })).getByRole(
      "button",
      { name: /^项目 \d+$/ },
    ),
  );
  expect(await screen.findByRole("region", { name: "项目" })).toBeInTheDocument();
  expect(await screen.findByText("项目 A")).toBeInTheDocument();
  expect(
    screen.queryByRole("img", { name: "组织图" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("region", { name: "L2 · 权限给予" }),
  ).not.toBeInTheDocument();
  // The sidebar no longer carries a 任务 entry: the workbench entry lives
  // in the console's L3 section head instead.
  expect(
    within(screen.getByRole("navigation", { name: "主导航" })).queryByRole(
      "button",
      { name: "任务" },
    ),
  ).toBeNull();
});

it("opens the task workbench from the console's L3 section head", async () => {
  const task = makeTask("ta", "Task A");
  server.use(
    http.get("/api/tasks", () => HttpResponse.json([task])),
    http.get("/api/tasks/:id", () => HttpResponse.json(makeDetail(task))),
  );
  render(<App />);
  const l3 = await screen.findByRole("region", { name: "L3 · 任务详情" });
  fireEvent.click(
    within(l3).getByRole("button", { name: "任务工作台" }),
  );
  expect(
    await screen.findByRole("region", { name: "新建任务" }),
  ).toBeInTheDocument();
});

it("pauses and resumes a project from the projects view", async () => {
  let status = "active";
  const project = () => ({
    id: "project-a",
    name: "项目 A",
    lead_id: "lead-a",
    lead_name: "项目负责人 A",
    goal: "整理资料",
    reason: "老板要看",
    kpi: "三份报告",
    acceptance_criteria: "齐全",
    mandated: true,
    status,
    members: [
      {
        id: "lead-a",
        name: "项目负责人 A",
        role: "lead",
        dynamic: false,
        agent_id: "claude",
        agent_name: "Claude Code",
      },
    ],
    executors: [],
    task_counts: { active: 0, paused: 0, terminal: 0, total: 0 },
  });
  let pausePath: string | null = null;
  let resumePath: string | null = null;
  server.use(
    http.get("/api/tasks", () => HttpResponse.json([])),
    http.get("/api/projects", () => HttpResponse.json([project()])),
    http.post("/api/projects/:id/pause", ({ params }) => {
      pausePath = `/api/projects/${params.id}/pause`;
      status = "paused";
      return HttpResponse.json(project());
    }),
    http.post("/api/projects/:id/resume", ({ params }) => {
      resumePath = `/api/projects/${params.id}/resume`;
      status = "active";
      return HttpResponse.json(project());
    }),
  );
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });

  fireEvent.click(
    within(screen.getByRole("navigation", { name: "主导航" })).getByRole(
      "button",
      { name: /^项目 \d+$/ },
    ),
  );
  const region = await screen.findByRole("region", { name: "项目" });
  const card = await within(region).findByRole("article", { name: /项目 A/ });
  fireEvent.click(within(card).getByRole("button", { name: "暂停" }));
  await waitFor(() => expect(pausePath).toBe("/api/projects/project-a/pause"));
  // After the reload the card offers 继续 instead.
  await waitFor(() =>
    expect(
      within(screen.getByRole("article", { name: /项目 A/ })).getByRole(
        "button",
        { name: "继续" },
      ),
    ).toBeInTheDocument(),
  );
  fireEvent.click(
    within(screen.getByRole("article", { name: /项目 A/ })).getByRole(
      "button",
      { name: "继续" },
    ),
  );
  await waitFor(() =>
    expect(resumePath).toBe("/api/projects/project-a/resume"),
  );
});

it("binds a project position to an application from the projects view", async () => {
  let patchPath: string | null = null;
  let patchBody: Record<string, unknown> | null = null;
  const project = () => ({
    id: "project-a",
    name: "项目 A",
    lead_id: "lead-a",
    lead_name: "项目负责人 A",
    goal: "整理资料",
    reason: "老板要看",
    kpi: "三份报告",
    acceptance_criteria: "齐全",
    mandated: true,
    status: "active",
    members: [
      {
        id: "lead-a",
        name: "项目负责人 A",
        role: "lead",
        dynamic: false,
        agent_id: "claude",
        agent_name: "Claude Code",
      },
    ],
    executors: [],
    task_counts: { active: 0, paused: 0, terminal: 0, total: 0 },
  });
  server.use(
    http.get("/api/tasks", () => HttpResponse.json([])),
    http.get("/api/projects", () => HttpResponse.json([project()])),
    http.get("/api/position-agents", () =>
      HttpResponse.json([
        { id: "claude", name: "Claude Code", kind: "agent", protocol: "a2a",
          endpoint: "http://127.0.0.1:9901/claude", parent_id: null,
          status: "online", last_seen_at: null, active_tasks: 0 },
        { id: "dsh", name: "DeepSeek Harness", kind: "agent", protocol: "a2a",
          endpoint: "http://127.0.0.1:9902/dsh", parent_id: "lead-a",
          status: "online", last_seen_at: null, active_tasks: 0 },
      ]),
    ),
    http.patch("/api/positions/:id/agent", async ({ params, request }) => {
      patchPath = `/api/positions/${params.id}/agent`;
      patchBody = (await request.json()) as Record<string, unknown>;
      return HttpResponse.json({
        id: params.id,
        name: "项目负责人 A",
        parent_id: null,
        fixed: false,
        agent_id: "dsh",
        agent_name: "DeepSeek Harness",
        use_default: false,
        default_agent_id: "claude",
        agent_status: "online",
        status: "online",
        threads: [],
      });
    }),
  );
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });

  fireEvent.click(
    within(screen.getByRole("navigation", { name: "主导航" })).getByRole(
      "button",
      { name: /^项目 \d+$/ },
    ),
  );
  const region = await screen.findByRole("region", { name: "项目" });
  fireEvent.click(
    within(await within(region).findByRole("article", { name: /项目 A/ }))
      .getByRole("button", { name: "展开 项目 A" }),
  );
  const panel = await screen.findByLabelText("项目 A 设置");
  const leadPicker = within(panel).getByLabelText("负责人 应用");
  fireEvent.click(
    within(leadPicker).getByRole("button", { name: "DeepSeek Harness" }),
  );
  await waitFor(() =>
    expect(patchPath).toBe("/api/positions/lead-a/agent"),
  );
  expect(patchBody).toEqual({ agent_id: "dsh" });

  // The 默认 card returns the position to its configured default.
  fireEvent.click(within(leadPicker).getByRole("button", { name: "默认" }));
  await waitFor(() =>
    expect(patchBody).toEqual({ use_default: true }),
  );
});

it("pauses a task from the console via POST /pause", async () => {
  const task = makeTask("tq", "等待暂停", "queued");
  let pausePath: string | null = null;
  server.use(
    http.get("/api/tasks", () => HttpResponse.json([task])),
    http.post("/api/tasks/:id/pause", ({ params }) => {
      pausePath = `/api/tasks/${params.id}/pause`;
      return HttpResponse.json({ ...task, state: "paused" });
    }),
  );
  render(<App />);

  const l3 = await screen.findByRole("region", { name: "L3 · 任务详情" });
  const row = (await within(l3).findByText("等待暂停")).closest("tr");
  expect(row).not.toBeNull();
  fireEvent.click(
    within(row as HTMLElement).getByRole("button", { name: "暂停" }),
  );
  await waitFor(() => expect(pausePath).toBe("/api/tasks/tq/pause"));
});

it("resumes a paused task from the console via POST /resume", async () => {
  const task = makeTask("tp2", "等待继续", "paused");
  let resumePath: string | null = null;
  server.use(
    http.get("/api/tasks", () => HttpResponse.json([task])),
    http.post("/api/tasks/:id/resume", ({ params }) => {
      resumePath = `/api/tasks/${params.id}/resume`;
      return HttpResponse.json({ ...task, state: "working" });
    }),
  );
  render(<App />);

  const l3 = await screen.findByRole("region", { name: "L3 · 任务详情" });
  const row = (await within(l3).findByText("等待继续")).closest("tr");
  expect(row).not.toBeNull();
  fireEvent.click(
    within(row as HTMLElement).getByRole("button", { name: "继续" }),
  );
  await waitFor(() => expect(resumePath).toBe("/api/tasks/tp2/resume"));
});

it("abandons a task from the console via POST /abandon", async () => {
  const task = makeTask("ta2", "等待放弃", "queued");
  let abandonPath: string | null = null;
  server.use(
    http.get("/api/tasks", () => HttpResponse.json([task])),
    http.post("/api/tasks/:id/abandon", ({ params }) => {
      abandonPath = `/api/tasks/${params.id}/abandon`;
      return HttpResponse.json({ ...task, state: "canceled" });
    }),
  );
  render(<App />);

  const l3 = await screen.findByRole("region", { name: "L3 · 任务详情" });
  const row = (await within(l3).findByText("等待放弃")).closest("tr");
  expect(row).not.toBeNull();
  fireEvent.click(
    within(row as HTMLElement).getByRole("button", { name: "放弃" }),
  );
  await waitFor(() => expect(abandonPath).toBe("/api/tasks/ta2/abandon"));
});

it("abandons a paused task from the detail view via POST /abandon", async () => {
  const task = makeTask("tp4", "暂停详情任务", "paused");
  let abandonPath: string | null = null;
  server.use(
    http.get("/api/tasks", () => HttpResponse.json([task])),
    http.get("/api/tasks/:id", () => HttpResponse.json(makeDetail(task))),
    http.post("/api/tasks/:id/abandon", ({ params }) => {
      abandonPath = `/api/tasks/${params.id}/abandon`;
      return HttpResponse.json({ ...task, state: "canceled" });
    }),
  );
  render(<App />);

  fireEvent.click(
    await screen.findByRole("button", { name: "任务工作台" }),
  );
  fireEvent.click(await screen.findByRole("button", { name: "暂停详情任务" }));
  fireEvent.click(await screen.findByRole("button", { name: "放弃任务" }));
  await waitFor(() => expect(abandonPath).toBe("/api/tasks/tp4/abandon"));
});

it("approves a pending task via POST /messages", async () => {
  const task = makeTask("tp3", "待批准任务", "input_required");
  let messagesPath: string | null = null;
  let messagesBody: unknown = null;
  server.use(
    http.get("/api/tasks", () => HttpResponse.json([task])),
    http.get("/api/tasks/:id", () =>
      HttpResponse.json(makeDetail(task, "需要确认")),
    ),
    http.post("/api/tasks/:id/messages", async ({ params, request }) => {
      messagesPath = `/api/tasks/${params.id}/messages`;
      messagesBody = await request.json();
      return HttpResponse.json({ ok: true });
    }),
  );
  render(<App />);

  const l2 = await screen.findByRole("region", { name: "L2 · 权限给予" });
  await within(l2).findByText("需要确认");
  fireEvent.click(
    within(l2).getByRole("button", { name: "只同意一次" }),
  );
  await waitFor(() =>
    expect(messagesPath).toBe("/api/tasks/tp3/messages"),
  );
  expect(messagesBody).toEqual({ text: "同意，请继续完成任务。" });
});

it("decides a position permission from the L2 console", async () => {
  const decided: unknown[] = [];
  server.use(
    http.get("/api/permissions", () =>
      HttpResponse.json([
        {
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
          created_at: "2026-12-16T00:00:00Z",
        },
      ]),
    ),
    http.post("/api/permissions/:id/decision", async ({ request, params }) => {
      decided.push({ id: params.id, body: await request.json() });
      return HttpResponse.json({ ok: true }, { status: 202 });
    }),
  );
  render(<App />);

  const l2 = await screen.findByRole("region", { name: "L2 · 权限给予" });
  expect(await within(l2).findByText("可能覆盖已有文档")).toBeInTheDocument();
  fireEvent.click(within(l2).getByRole("button", { name: "批准" }));
  await waitFor(() => expect(decided).toEqual([{ id: "p1", body: { approve: true } }]));
});

it("offers only the dispatch pool as task assignees", async () => {
  const node = (id: string, name: string, parentId: string | null) => ({
    id,
    name,
    kind: "agent",
    protocol: "a2a",
    endpoint: `http://127.0.0.1/${id}`,
    parent_id: parentId,
    status: "online",
    last_seen_at: null,
    active_tasks: 0,
  });
  server.use(
    // The org carries the departments and positions; the dispatch pool does not.
    http.get("/api/org", () =>
      HttpResponse.json({
        nodes: [
          { id: "boss", name: "老板", kind: "human", protocol: "none",
            endpoint: null, parent_id: null, status: "unknown",
            last_seen_at: null, active_tasks: 0 },
          node("hermes", "Hermes", "boss"),
          node("admin", "项目", "hermes"),
          node("lead-a", "项目负责人 A", "admin"),
          node("worker", "Worker", "hermes"),
        ],
        // The org graph reaches the positions, so only the dispatch pool
        // keeps them out of the assignee list.
        edges: [
          { from_id: "boss", to_id: "hermes", label: "派发", variant: "solid" },
          { from_id: "hermes", to_id: "admin", label: "下发", variant: "solid" },
          { from_id: "admin", to_id: "lead-a", label: "下发", variant: "solid" },
        ],
      }),
    ),
    http.get("/api/assignable-agents", () =>
      HttpResponse.json([node("hermes", "Hermes", "boss"), node("worker", "Worker", "hermes")]),
    ),
  );
  render(<App />);
  fireEvent.click(
    await screen.findByRole("button", { name: "任务工作台" }),
  );

  const assignee = await screen.findByLabelText("指派给");
  expect(within(assignee).getByText("Hermes")).toBeInTheDocument();
  expect(within(assignee).queryByText("项目负责人 A")).toBeNull();
  expect(within(assignee).queryByText("项目")).toBeNull();
});

it("leaves departments out of the console org when nothing is running", async () => {
  const node = (id: string, name: string, kind: string, parentId: string | null) => ({
    id,
    name,
    kind,
    protocol: kind === "human" ? "none" : "a2a",
    endpoint: kind === "human" ? null : `http://127.0.0.1/${id}`,
    parent_id: parentId,
    status: "online",
    last_seen_at: null,
    active_tasks: 0,
  });
  server.use(
    http.get("/api/org", () =>
      HttpResponse.json({
        nodes: [
          node("boss", "老板", "human", null),
          node("hermes", "Hermes", "agent", "boss"),
          node("admin", "项目", "agent", "hermes"),
          node("lead-a", "项目负责人 A", "agent", "admin"),
        ],
        edges: [{ from_id: "boss", to_id: "hermes", label: "派发", variant: "solid" }],
      }),
    ),
    http.get("/api/position-tree", () =>
      HttpResponse.json({
        standalone: [],
        departments: [
          { id: "admin", name: "项目", entry: null, chattable: false, positions: [] },
        ],
      }),
    ),
  );
  render(<App />);

  const chart = await screen.findByRole("img", { name: "组织图" });
  // The console org shows only what is running: departments are sidebar
  // headings, so the 项目 heading and its idle lead are not drawn.
  expect(chart.querySelector('g[aria-label="项目"]')).toBeNull();
  expect(within(chart).queryByText("项目负责人 A")).toBeNull();
  expect(within(chart).getByText("Hermes")).toBeInTheDocument();
});

it("draws a running project's node in the console org", async () => {
  server.use(
    http.get("/api/projects", () =>
      HttpResponse.json([
        {
          id: "project-a",
          name: "项目 A",
          lead_id: "lead-a",
          lead_name: "项目负责人 A",
          goal: "整理资料",
          reason: "老板要看",
          kpi: "三份报告",
          acceptance_criteria: "齐全",
          mandated: true,
          status: "active",
          members: [
            {
              id: "lead-a",
              name: "项目负责人 A",
              role: "lead",
              dynamic: false,
              agent_id: "claude",
              agent_name: "Claude Code",
            },
          ],
          executors: [],
          task_counts: { active: 2, paused: 0, terminal: 0, total: 2 },
        },
      ]),
    ),
    http.get("/api/org", () =>
      HttpResponse.json({
        nodes: [
          { id: "boss", name: "老板", kind: "human", protocol: "none",
            endpoint: null, parent_id: null, status: "unknown",
            last_seen_at: null, active_tasks: 0 },
          { id: "hermes", name: "Hermes", kind: "agent", protocol: "a2a",
            endpoint: "http://127.0.0.1:9900", parent_id: "boss",
            status: "online", last_seen_at: null, active_tasks: 0 },
          { id: "lead-a", name: "项目负责人 A", kind: "agent", protocol: "a2a",
            endpoint: "http://127.0.0.1:9901/lead-a", parent_id: "hermes",
            status: "online", last_seen_at: null, active_tasks: 0 },
        ],
        edges: [
          { from_id: "boss", to_id: "hermes", label: "派发", variant: "solid" },
        ],
      }),
    ),
  );
  render(<App />);
  const chart = await screen.findByRole("img", { name: "组织图" });
  // The console org is the only org chart now: a running project appears
  // as its own static node with its team beneath it.
  expect(await within(chart).findByText("项目 A")).toBeInTheDocument();
  expect(within(chart).getByText("项目负责人 A")).toBeInTheDocument();
});

it("no longer offers the org view in the sidebar", async () => {
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  const nav = screen.getByRole("navigation", { name: "主导航" });
  expect(within(nav).queryByRole("button", { name: "组织" })).toBeNull();
  // The console keeps its own running-only org chart.
  expect(
    await screen.findByRole("img", { name: "组织图" }),
  ).toBeInTheDocument();
});

it("zooms the whole page with ctrl+wheel and the topbar buttons", async () => {
  const { container } = render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  const app = container.querySelector(".app") as HTMLElement;
  expect(app.style.zoom).toBe("1");

  fireEvent.wheel(window, { deltaY: -100, ctrlKey: true });
  expect(app.style.zoom).toBe("1.1");
  expect(
    screen.getByRole("button", { name: /当前 110%/ }),
  ).toBeInTheDocument();

  fireEvent.wheel(window, { deltaY: 100, ctrlKey: true });
  fireEvent.wheel(window, { deltaY: 100, ctrlKey: true });
  expect(app.style.zoom).toBe("0.9");

  fireEvent.click(screen.getByRole("button", { name: "放大页面" }));
  expect(app.style.zoom).toBe("1");
  fireEvent.click(screen.getByRole("button", { name: "放大页面" }));
  expect(app.style.zoom).toBe("1.1");
  fireEvent.click(screen.getByRole("button", { name: "缩小页面" }));
  expect(app.style.zoom).toBe("1");
  fireEvent.click(screen.getByRole("button", { name: "放大页面" }));
  fireEvent.click(screen.getByRole("button", { name: /当前 110%/ }));
  expect(app.style.zoom).toBe("1");
});

it("ignores an unmodified wheel so normal scrolling still works", async () => {
  const { container } = render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  const app = container.querySelector(".app") as HTMLElement;

  fireEvent.wheel(window, { deltaY: -100 });
  expect(app.style.zoom).toBe("1");
});

it("clamps page zoom between 50% and 200%", async () => {
  const { container } = render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  const app = container.querySelector(".app") as HTMLElement;

  for (let i = 0; i < 20; i += 1) {
    fireEvent.wheel(window, { deltaY: -100, metaKey: true });
  }
  expect(app.style.zoom).toBe("2");
  for (let i = 0; i < 40; i += 1) {
    fireEvent.wheel(window, { deltaY: 100, metaKey: true });
  }
  expect(app.style.zoom).toBe("0.5");
});

it("remembers the page zoom across a reload", async () => {
  const first = render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  fireEvent.wheel(window, { deltaY: -100, ctrlKey: true });
  expect(
    (first.container.querySelector(".app") as HTMLElement).style.zoom,
  ).toBe("1.1");
  first.unmount();

  const second = render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  expect(
    (second.container.querySelector(".app") as HTMLElement).style.zoom,
  ).toBe("1.1");
  expect(
    screen.getByRole("button", { name: /当前 110%/ }),
  ).toBeInTheDocument();
});

it("saves a project's 立项书 from the projects view", async () => {
  let patchPath: string | null = null;
  let patchBody: Record<string, unknown> | null = null;
  let saved: Record<string, unknown> | null = null;
  const project = () => ({
    id: "project-a",
    name: "项目 A",
    lead_id: "lead-a",
    lead_name: "项目负责人 A",
    goal: "",
    reason: "",
    kpi: "",
    acceptance_criteria: "",
    mandated: false,
    status: "active",
    members: [
      {
        id: "lead-a",
        name: "项目负责人 A",
        role: "lead",
        dynamic: false,
        agent_id: "claude",
        agent_name: "Claude Code",
      },
    ],
    executors: [],
    task_counts: { active: 0, paused: 0, terminal: 0, total: 0 },
  });
  server.use(
    http.get("/api/tasks", () => HttpResponse.json([])),
    http.get("/api/projects", () =>
      HttpResponse.json([
        saved === null ? project() : { ...project(), ...saved, mandated: true },
      ]),
    ),
    http.patch("/api/projects/:id/mandate", async ({ params, request }) => {
      patchPath = `/api/projects/${params.id}/mandate`;
      patchBody = (await request.json()) as Record<string, unknown>;
      saved = patchBody;
      return HttpResponse.json({
        ...project(),
        ...patchBody,
        mandated: true,
      });
    }),
  );
  render(<App />);
  await screen.findByRole("img", { name: "组织图" });
  fireEvent.click(
    within(screen.getByRole("navigation", { name: "主导航" })).getByRole(
      "button",
      { name: /^项目 \d+$/ },
    ),
  );
  const region = await screen.findByRole("region", { name: "项目" });
  const card = await within(region).findByRole("article", { name: /项目 A/ });
  expect(within(card).getByText("待立项")).toBeInTheDocument();
  fireEvent.click(within(card).getByRole("button", { name: "展开 项目 A" }));
  const form = await screen.findByLabelText("项目 A 立项书");
  fireEvent.change(within(form).getByLabelText("目标"), {
    target: { value: "整理资料" },
  });
  fireEvent.change(within(form).getByLabelText("原因"), {
    target: { value: "老板下周要看" },
  });
  fireEvent.change(within(form).getByLabelText("KPI"), {
    target: { value: "三份报告" },
  });
  fireEvent.change(within(form).getByLabelText("验收标准"), {
    target: { value: "资料齐全" },
  });
  fireEvent.click(within(form).getByRole("button", { name: "保存立项书" }));
  await waitFor(() =>
    expect(patchPath).toBe("/api/projects/project-a/mandate"),
  );
  expect(patchBody).toEqual({
    goal: "整理资料",
    reason: "老板下周要看",
    kpi: "三份报告",
    acceptance_criteria: "资料齐全",
  });
  // The card reloads without the 待立项 badge.
  await waitFor(() =>
    expect(
      within(screen.getByRole("article", { name: /项目 A/ })).queryByText(
        "待立项",
      ),
    ).toBeNull(),
  );
});

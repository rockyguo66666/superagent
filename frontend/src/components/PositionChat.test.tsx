import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { afterAll, afterEach, beforeAll, expect, it, vi } from "vitest";
import { PositionChat } from "./PositionChat";
import type {
  Agent,
  Position,
  PositionChat as PositionChatData,
  PositionMessage,
} from "../types";

function makeAgent(id: string, name: string): Agent {
  return {
    id,
    name,
    kind: "agent",
    protocol: "a2a",
    endpoint: `http://127.0.0.1/${id}`,
    parent_id: "hermes",
    status: "online",
    last_seen_at: null,
    active_tasks: 0,
  };
}

function makePosition(overrides: Partial<Position> = {}): Position {
  return {
    id: "lead-a",
    name: "项目负责人 A",
    parent_id: "hermes",
    fixed: false,
    agent_id: "claude",
    agent_name: "Claude Code",
    agent_status: "online",
    status: "online",
    threads: [],
    ...overrides,
  };
}

function makeMessage(
  id: string,
  role: "user" | "agent",
  text: string,
  agentId: string | null = null,
): PositionMessage {
  return {
    id,
    position_id: "lead-a",
    role,
    agent_id: agentId,
    parts_json: JSON.stringify([{ text }]),
    created_at: "2026-12-14T05:00:00Z",
  };
}

const agents = [
  makeAgent("hermes", "Hermes"),
  { ...makeAgent("claude", "Claude Code"), models: ["workbuddy/minimax-m4", "workbuddy/deepseek-v4.1-flash"] },
  makeAgent("dsh", "DSH"),
];

const server = setupServer(
  http.get("/session", () => HttpResponse.json({ ok: true })),
  // Every conversation checks for a pending permission; tests that care
  // about the lock override this.
  http.get("/api/permissions", () => HttpResponse.json([])),
);

beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

it("renders history and posts a new message", async () => {
  const chat: PositionChatData = {
    position: makePosition(),
    messages: [
      makeMessage("m1", "user", "上次进度如何"),
      makeMessage("m2", "agent", "已完成第一步", "claude"),
    ],
    turn: { ...makeTurn("completed") },
  };
  const sent: unknown[] = [];
  server.use(
    http.get("/api/positions/lead-a", () => HttpResponse.json(chat)),
    http.post("/api/positions/lead-a/messages", async ({ request }) => {
      sent.push(await request.json());
      chat.messages = [
        ...chat.messages,
        makeMessage("m3", "user", "下一步做什么"),
        makeMessage("m4", "agent", "继续排查", "claude"),
      ];
      chat.turn = makeTurn("completed");
      return HttpResponse.json(
        { message: chat.messages[2], turn: makeTurn("working") },
        { status: 202 },
      );
    }),
  );

  render(<PositionChat positionId="lead-a" agents={agents} />);

  expect(await screen.findByText("上次进度如何")).toBeInTheDocument();
  expect(screen.getByText("已完成第一步")).toBeInTheDocument();
  expect(
    screen.getByRole("region", { name: "职位对话：项目负责人 A" }),
  ).toBeInTheDocument();

  fireEvent.change(screen.getByLabelText("消息"), {
    target: { value: "下一步做什么" },
  });
  fireEvent.click(screen.getByRole("button", { name: "发送" }));

  await waitFor(() =>
    expect(sent).toEqual([{ text: "下一步做什么" }]),
  );
  expect(await screen.findByText("继续排查")).toBeInTheDocument();
});

function makeTurn(
  state: "working" | "completed" | "failed",
  model: string | null = null,
) {
  return {
    id: "turn-1",
    position_id: "lead-a",
    agent_id: "claude",
    model,
    state,
    error: state === "failed" ? "timeout: 等待智能体回复超时" : null,
    created_at: "2026-12-14T05:00:00Z",
    updated_at: "2026-12-14T05:00:00Z",
  };
}

it("locks the fixed CEO agent selector", async () => {
  const chat: PositionChatData = {
    position: makePosition({
      id: "hermes",
      name: "Hermes",
      parent_id: "boss",
      fixed: true,
      agent_id: "hermes",
      agent_name: "Hermes",
    }),
    messages: [],
    turn: null,
  };
  server.use(
    http.get("/api/positions/hermes", () => HttpResponse.json(chat)),
  );

  render(<PositionChat positionId="hermes" agents={agents} />);

  const select = await screen.findByLabelText("负责智能体");
  expect(select).toBeDisabled();
  expect(select).toHaveValue("hermes");
  expect(
    screen.getByText("Hermes 固定由 Hermes 担任，不能更换智能体。"),
  ).toBeInTheDocument();
});

it("changing the bound agent PATCHes and keeps the conversation", async () => {
  const updated = makePosition({
    agent_id: "dsh",
    agent_name: "DSH",
  });
  const chat: PositionChatData = {
    position: makePosition(),
    messages: [makeMessage("m1", "user", "保留历史")],
    turn: null,
  };
  let patched: unknown = null;
  server.use(
    http.get("/api/positions/lead-a", () => HttpResponse.json(chat)),
    http.patch("/api/positions/lead-a/agent", async ({ request }) => {
      patched = await request.json();
      return HttpResponse.json(updated);
    }),
  );
  const onPositionUpdated = vi.fn();

  render(
    <PositionChat
      positionId="lead-a"
      agents={agents}
      onPositionUpdated={onPositionUpdated}
    />,
  );

  const select = await screen.findByLabelText("负责智能体");
  fireEvent.change(select, { target: { value: "dsh" } });

  await waitFor(() => expect(patched).toEqual({ agent_id: "dsh" }));
  await waitFor(() => expect(select).toHaveValue("dsh"));
  expect(onPositionUpdated).toHaveBeenCalledWith(updated);
  expect(screen.getByText("保留历史")).toBeInTheDocument();
});

it("shows the working turn and reveals the reply after a refresh", async () => {
  const workingChat: PositionChatData = {
    position: makePosition(),
    messages: [makeMessage("m1", "user", "请处理")],
    turn: makeTurn("working"),
  };
  const completedChat: PositionChatData = {
    ...workingChat,
    messages: [
      ...workingChat.messages,
      makeMessage("m2", "agent", "处理完了", "claude"),
    ],
    turn: makeTurn("completed"),
  };
  let calls = 0;
  server.use(
    http.get("/api/positions/lead-a", () => {
      calls += 1;
      return HttpResponse.json(calls === 1 ? workingChat : completedChat);
    }),
  );

  const { rerender } = render(
    <PositionChat positionId="lead-a" agents={agents} />,
  );

  expect(
    await screen.findByText("Claude Code 正在回复…"),
  ).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "发送" })).toBeDisabled();

  rerender(
    <PositionChat
      positionId="lead-a"
      agents={agents}
      refreshToken={1}
    />,
  );

  expect(await screen.findByText("处理完了")).toBeInTheDocument();
});

it("offers the bound agent's models and posts the chosen one", async () => {
  const chat: PositionChatData = {
    position: makePosition(),
    messages: [],
    turn: null,
  };
  const sent: unknown[] = [];
  server.use(
    http.get("/api/positions/lead-a", () => HttpResponse.json(chat)),
    http.post("/api/positions/lead-a/messages", async ({ request }) => {
      sent.push(await request.json());
      return HttpResponse.json(
        { message: makeMessage("m1", "user", "用便宜的模型"), turn: { id: "t1" } },
        { status: 202 },
      );
    }),
  );

  render(<PositionChat positionId="lead-a" agents={agents} />);

  const select = await screen.findByLabelText("模型");
  expect(select).toHaveTextContent("不指定（用智能体默认）");
  expect(select).toHaveTextContent("workbuddy/deepseek-v4.1-flash");
  fireEvent.change(select, {
    target: { value: "workbuddy/deepseek-v4.1-flash" },
  });
  fireEvent.change(screen.getByLabelText("消息"), {
    target: { value: "用便宜的模型" },
  });
  fireEvent.click(screen.getByRole("button", { name: "发送" }));

  await waitFor(() =>
    expect(sent).toEqual([
      { text: "用便宜的模型", model: "workbuddy/deepseek-v4.1-flash" },
    ]),
  );
});

it("clears the model choice after a message is sent", async () => {
  const chat: PositionChatData = {
    position: makePosition(),
    messages: [],
    turn: null,
  };
  const sent: unknown[] = [];
  server.use(
    http.get("/api/positions/lead-a", () => HttpResponse.json(chat)),
    http.post("/api/positions/lead-a/messages", async ({ request }) => {
      sent.push(await request.json());
      return HttpResponse.json(
        { message: makeMessage("m1", "user", "第一条"), turn: { id: "t1" } },
        { status: 202 },
      );
    }),
  );

  render(<PositionChat positionId="lead-a" agents={agents} />);

  fireEvent.change(await screen.findByLabelText("模型"), {
    target: { value: "workbuddy/minimax-m4" },
  });
  fireEvent.change(screen.getByLabelText("消息"), {
    target: { value: "第一条" },
  });
  fireEvent.click(screen.getByRole("button", { name: "发送" }));

  await waitFor(() =>
    expect(sent).toEqual([{ text: "第一条", model: "workbuddy/minimax-m4" }]),
  );
  // The choice was for that one message, so the next one starts from scratch.
  await waitFor(() => expect(screen.getByLabelText("模型")).toHaveValue(""));
  await waitFor(() => expect(screen.getByLabelText("消息")).toBeEnabled());
  fireEvent.change(screen.getByLabelText("消息"), {
    target: { value: "第二条" },
  });
  fireEvent.click(screen.getByRole("button", { name: "发送" }));

  await waitFor(() =>
    expect(sent).toEqual([
      { text: "第一条", model: "workbuddy/minimax-m4" },
      { text: "第二条" },
    ]),
  );
});

it("keeps the model choice when sending fails", async () => {
  const chat: PositionChatData = {
    position: makePosition(),
    messages: [],
    turn: null,
  };
  server.use(
    http.get("/api/positions/lead-a", () => HttpResponse.json(chat)),
    http.post("/api/positions/lead-a/messages", () =>
      HttpResponse.json(
        { error: { code: "invalid_model", message: "模型不在可选范围内" } },
        { status: 400 },
      ),
    ),
  );

  render(<PositionChat positionId="lead-a" agents={agents} />);

  fireEvent.change(await screen.findByLabelText("模型"), {
    target: { value: "workbuddy/minimax-m4" },
  });
  fireEvent.change(screen.getByLabelText("消息"), {
    target: { value: "会被拒绝" },
  });
  fireEvent.click(screen.getByRole("button", { name: "发送" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(
    "模型不在可选范围内",
  );
  expect(screen.getByLabelText("模型")).toHaveValue("workbuddy/minimax-m4");
  expect(screen.getByLabelText("消息")).toHaveValue("会被拒绝");
});

it("shows which model the latest turn used", async () => {
  const chat: PositionChatData = {
    position: makePosition(),
    messages: [
      makeMessage("m1", "user", "问题"),
      makeMessage("m2", "agent", "回答", "claude"),
    ],
    turn: makeTurn("completed", "workbuddy/minimax-m4"),
  };
  server.use(
    http.get("/api/positions/lead-a", () => HttpResponse.json(chat)),
  );

  render(<PositionChat positionId="lead-a" agents={agents} />);

  expect(
    await screen.findByText("最近一轮的模型：workbuddy/minimax-m4"),
  ).toBeInTheDocument();
});

it("says the latest turn used the agent default when no model was chosen", async () => {
  const chat: PositionChatData = {
    position: makePosition(),
    messages: [makeMessage("m1", "user", "问题")],
    turn: makeTurn("completed"),
  };
  server.use(
    http.get("/api/positions/lead-a", () => HttpResponse.json(chat)),
  );

  render(<PositionChat positionId="lead-a" agents={agents} />);

  expect(
    await screen.findByText("最近一轮的模型：未指定（用智能体默认）"),
  ).toBeInTheDocument();
});

it("posts no model when none is chosen", async () => {
  const chat: PositionChatData = {
    position: makePosition(),
    messages: [],
    turn: null,
  };
  const sent: unknown[] = [];
  server.use(
    http.get("/api/positions/lead-a", () => HttpResponse.json(chat)),
    http.post("/api/positions/lead-a/messages", async ({ request }) => {
      sent.push(await request.json());
      return HttpResponse.json(
        { message: makeMessage("m1", "user", "默认模型"), turn: { id: "t1" } },
        { status: 202 },
      );
    }),
  );

  render(<PositionChat positionId="lead-a" agents={agents} />);

  await screen.findByLabelText("模型");
  fireEvent.change(screen.getByLabelText("消息"), {
    target: { value: "默认模型" },
  });
  fireEvent.click(screen.getByRole("button", { name: "发送" }));

  await waitFor(() => expect(sent).toEqual([{ text: "默认模型" }]));
});

it("shows a fixed-model bound agent as not selectable", async () => {
  const chat: PositionChatData = {
    position: makePosition({ agent_id: "dsh", agent_name: "DSH" }),
    messages: [],
    turn: null,
  };
  server.use(
    http.get("/api/positions/lead-a", () => HttpResponse.json(chat)),
  );

  render(<PositionChat positionId="lead-a" agents={agents} />);

  const select = await screen.findByLabelText("模型");
  expect(select).toBeDisabled();
  expect(select).toHaveTextContent("模型固定");
});

it("drops a model chosen for a previous bound agent", async () => {
  const chat: PositionChatData = {
    position: makePosition(),
    messages: [],
    turn: null,
  };
  const sent: unknown[] = [];
  server.use(
    http.get("/api/positions/lead-a", () => HttpResponse.json(chat)),
    http.patch("/api/positions/lead-a/agent", () =>
      HttpResponse.json(makePosition({ agent_id: "dsh", agent_name: "DSH" })),
    ),
    http.post("/api/positions/lead-a/messages", async ({ request }) => {
      sent.push(await request.json());
      return HttpResponse.json(
        { message: makeMessage("m1", "user", "换人之后"), turn: { id: "t1" } },
        { status: 202 },
      );
    }),
  );

  render(<PositionChat positionId="lead-a" agents={agents} />);

  fireEvent.change(await screen.findByLabelText("模型"), {
    target: { value: "workbuddy/minimax-m4" },
  });
  fireEvent.change(screen.getByLabelText("负责智能体"), {
    target: { value: "dsh" },
  });
  await waitFor(() =>
    expect(screen.getByLabelText("模型")).toBeDisabled(),
  );
  fireEvent.change(screen.getByLabelText("消息"), {
    target: { value: "换人之后" },
  });
  fireEvent.click(screen.getByRole("button", { name: "发送" }));

  await waitFor(() => expect(sent).toEqual([{ text: "换人之后" }]));
});

// -- department positions: one conversation per project lead --------------

function makeDepartmentChat(
  leadId: string,
  messages: PositionMessage[],
): PositionChatData {
  return {
    position: makePosition({
      id: "strategy",
      name: "战略咨询部",
      threads: [
        { lead_id: "lead-a", lead_name: "项目负责人 A" },
        { lead_id: "lead-b", lead_name: "项目负责人 B" },
      ],
    }),
    lead_id: leadId,
    messages,
    turn: null,
  };
}

it("shows a lead tab per project lead and loads that lead's thread", async () => {
  const requested: Array<string | null> = [];
  server.use(
    http.get("/api/positions/strategy", ({ request }) => {
      const requestedLead = new URL(request.url).searchParams.get("lead_id");
      requested.push(requestedLead);
      const leadId = requestedLead ?? "lead-a";
      return HttpResponse.json(
        makeDepartmentChat(leadId, [
          {
            ...makeMessage("m1", "user", `${leadId} 的问题`),
            position_id: "strategy",
            lead_id: leadId,
          },
        ]),
      );
    }),
  );

  render(<PositionChat positionId="strategy" agents={agents} />);

  const tabs = await screen.findByRole("tablist", { name: "项目负责人" });
  expect(within(tabs).getAllByRole("tab").map((tab) => tab.textContent)).toEqual(
    ["项目负责人 A", "项目负责人 B"],
  );
  expect(await screen.findByText("lead-a 的问题")).toBeInTheDocument();
  expect(
    within(tabs).getByRole("tab", { name: "项目负责人 A" }),
  ).toHaveAttribute("aria-selected", "true");
  // The first read lets the backend pick the first lead.
  expect(requested).toEqual([null]);

  fireEvent.click(within(tabs).getByRole("tab", { name: "项目负责人 B" }));

  expect(await screen.findByText("lead-b 的问题")).toBeInTheDocument();
  expect(
    within(tabs).getByRole("tab", { name: "项目负责人 B" }),
  ).toHaveAttribute("aria-selected", "true");
  expect(requested).toEqual([null, "lead-b"]);
});

it("posts a department message with the selected lead", async () => {
  const sent: Array<Record<string, unknown>> = [];
  const chats: Record<string, PositionChatData> = {
    "lead-a": makeDepartmentChat("lead-a", []),
    "lead-b": makeDepartmentChat("lead-b", []),
  };
  server.use(
    http.get("/api/positions/strategy", ({ request }) => {
      const requestedLead = new URL(request.url).searchParams.get("lead_id");
      return HttpResponse.json(chats[requestedLead ?? "lead-a"]);
    }),
    http.post("/api/positions/strategy/messages", async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      sent.push(body);
      const leadId = String(body.lead_id);
      chats[leadId] = {
        ...chats[leadId],
        messages: [
          {
            ...makeMessage("m2", "user", String(body.text)),
            position_id: "strategy",
            lead_id: leadId,
          },
        ],
      };
      return HttpResponse.json(
        { message: chats[leadId].messages[0], turn: { id: "t1" } },
        { status: 202 },
      );
    }),
  );

  render(<PositionChat positionId="strategy" agents={agents} />);

  const tabs = await screen.findByRole("tablist", { name: "项目负责人" });
  fireEvent.click(within(tabs).getByRole("tab", { name: "项目负责人 B" }));
  fireEvent.change(await screen.findByLabelText("消息"), {
    target: { value: "B 的咨询" },
  });
  fireEvent.click(screen.getByRole("button", { name: "发送" }));

  await waitFor(() =>
    expect(sent).toEqual([{ text: "B 的咨询", lead_id: "lead-b" }]),
  );
  expect(await screen.findByText("B 的咨询")).toBeInTheDocument();
});

it("does not show lead tabs for a single-conversation position", async () => {
  server.use(
    http.get("/api/positions/lead-a", () =>
      HttpResponse.json({
        position: makePosition(),
        lead_id: null,
        messages: [],
        turn: null,
      }),
    ),
  );

  render(<PositionChat positionId="lead-a" agents={agents} />);

  expect(await screen.findByLabelText("负责智能体")).toBeInTheDocument();
  expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
});

it("switching leads with a pending refresh loads the thread once", async () => {
  const requested: Array<string | null> = [];
  server.use(
    http.get("/api/positions/strategy", ({ request }) => {
      const requestedLead = new URL(request.url).searchParams.get("lead_id");
      requested.push(requestedLead);
      return HttpResponse.json(
        makeDepartmentChat(requestedLead ?? "lead-a", []),
      );
    }),
  );

  render(
    <PositionChat positionId="strategy" agents={agents} refreshToken={3} />,
  );

  const tabs = await screen.findByRole("tablist", { name: "项目负责人" });
  fireEvent.click(within(tabs).getByRole("tab", { name: "项目负责人 B" }));
  expect(await screen.findByText(/还没有消息/)).toBeInTheDocument();

  // One read per lead: the SSE refresh token must not re-fetch on a tab switch.
  expect(requested).toEqual([null, null, "lead-b"]);
});

it("shows a load error when a lead thread fails to load", async () => {
  let failLeadB = true;
  server.use(
    http.get("/api/positions/strategy", ({ request }) => {
      const requestedLead = new URL(request.url).searchParams.get("lead_id");
      if (requestedLead === "lead-b" && failLeadB) {
        return HttpResponse.json(
          { error: { code: "unknown_lead", message: "负责人已不在清单里" } },
          { status: 404 },
        );
      }
      return HttpResponse.json(
        makeDepartmentChat(requestedLead ?? "lead-a", []),
      );
    }),
  );

  render(<PositionChat positionId="strategy" agents={agents} />);

  const tabs = await screen.findByRole("tablist", { name: "项目负责人" });
  fireEvent.click(within(tabs).getByRole("tab", { name: "项目负责人 B" }));

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("加载职位对话失败：负责人已不在清单里");
  expect(screen.getByRole("button", { name: "发送" })).toBeDisabled();

  failLeadB = false;
  fireEvent.click(within(alert).getByRole("button", { name: "重新加载" }));

  expect(await screen.findByText(/还没有消息/)).toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("locks the composer while a permission is waiting for the boss", async () => {
  const chat: PositionChatData = {
    position: makePosition(),
    messages: [makeMessage("m1", "user", "开始写报告")],
    turn: null,
  };
  server.use(
    http.get("/api/positions/lead-a", () => HttpResponse.json(chat)),
    http.get("/api/permissions", () =>
      HttpResponse.json([
        {
          id: "p1",
          position_id: "lead-a",
          position_name: "项目负责人 A",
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
  );
  render(<PositionChat positionId="lead-a" agents={agents} />);

  expect(await screen.findByText(/等待批复/)).toBeInTheDocument();
  expect(screen.getByLabelText("消息")).toBeDisabled();
});

it("keeps the composer open when no permission is pending", async () => {
  const chat: PositionChatData = {
    position: makePosition(),
    messages: [],
    turn: null,
  };
  server.use(
    http.get("/api/positions/lead-a", () => HttpResponse.json(chat)),
    http.get("/api/permissions", () => HttpResponse.json([])),
  );
  render(<PositionChat positionId="lead-a" agents={agents} />);

  expect(await screen.findByLabelText("消息")).toBeEnabled();
  expect(screen.queryByText(/等待批复/)).toBeNull();
});

it("signs a system message as 系统", async () => {
  const chat: PositionChatData = {
    position: makePosition(),
    messages: [makeMessage("m1", "agent", "低危权限已自动批准。", null)],
    turn: null,
  };
  server.use(
    http.get("/api/positions/lead-a", () => HttpResponse.json(chat)),
    http.get("/api/permissions", () => HttpResponse.json([])),
  );
  render(<PositionChat positionId="lead-a" agents={agents} />);

  expect(await screen.findByText("系统")).toBeInTheDocument();
});

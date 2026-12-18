import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { NewTaskForm } from "./NewTaskForm";
import type { Agent, Edge } from "../types";

const boss: Agent = {
  id: "boss",
  name: "老板",
  kind: "human",
  protocol: "none",
  endpoint: null,
  parent_id: null,
  status: "unknown",
  last_seen_at: null,
  active_tasks: 0,
};

const hermes: Agent = {
  id: "hermes",
  name: "Hermes",
  kind: "agent",
  protocol: "a2a",
  endpoint: "http://127.0.0.1:9900",
  parent_id: "boss",
  status: "online",
  last_seen_at: null,
  active_tasks: 0,
};

const worker: Agent = {
  id: "worker",
  name: "Worker",
  kind: "agent",
  protocol: "a2a",
  endpoint: "http://127.0.0.1:9901",
  parent_id: "boss",
  status: "online",
  last_seen_at: null,
  active_tasks: 0,
};

const bossHermesEdge: Edge = {
  from_id: "boss",
  to_id: "hermes",
  label: "派发",
  variant: "solid",
};

it("only offers eligible agents and submits", async () => {
  const onCreate = vi.fn().mockResolvedValue(undefined);
  render(<NewTaskForm agents={[boss, hermes]} edges={[]} onCreate={onCreate} />);
  expect(screen.queryByText("老板")).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("标题"), { target: { value: "ping" } });
  fireEvent.change(screen.getByLabelText("指派给"), { target: { value: "hermes" } });
  fireEvent.click(screen.getByText("创建"));
  await waitFor(() => expect(onCreate).toHaveBeenCalledWith({
    title: "ping", description: "", assignee_id: "hermes", network: "loopback",
  }));
});

it("shows the server error message", async () => {
  const onCreate = vi.fn().mockRejectedValue(new Error("执行 Agent 不可用"));
  render(<NewTaskForm agents={[hermes]} edges={[]} onCreate={onCreate} />);
  fireEvent.change(screen.getByLabelText("标题"), { target: { value: "ping" } });
  fireEvent.change(screen.getByLabelText("指派给"), { target: { value: "hermes" } });
  fireEvent.click(screen.getByText("创建"));
  expect(await screen.findByRole("alert")).toHaveTextContent("执行 Agent 不可用");
});

it("disables the submit button while submitting", async () => {
  const onCreate = vi.fn(() => new Promise<void>(() => {}));
  render(<NewTaskForm agents={[hermes]} edges={[]} onCreate={onCreate} />);
  fireEvent.change(screen.getByLabelText("标题"), { target: { value: "ping" } });
  fireEvent.change(screen.getByLabelText("指派给"), { target: { value: "hermes" } });
  fireEvent.click(screen.getByText("创建"));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "创建中…" })).toBeDisabled(),
  );
});

it("submits the execution policy fields", async () => {
  const onCreate = vi.fn().mockResolvedValue(undefined);
  render(<NewTaskForm agents={[hermes]} edges={[]} onCreate={onCreate} />);
  fireEvent.click(screen.getByText("执行策略"));
  fireEvent.change(screen.getByLabelText("标题"), { target: { value: "ping" } });
  fireEvent.change(screen.getByLabelText("指派给"), { target: { value: "hermes" } });
  fireEvent.change(screen.getByLabelText("网络"), { target: { value: "open" } });
  fireEvent.change(screen.getByLabelText("预算"), { target: { value: "2.5" } });
  fireEvent.change(screen.getByLabelText("验收命令"), {
    target: { value: "npm test" },
  });
  fireEvent.click(screen.getByText("创建"));
  await waitFor(() =>
    expect(onCreate).toHaveBeenCalledWith({
      title: "ping",
      description: "",
      assignee_id: "hermes",
      network: "open",
      budget_credits: 2.5,
      verify_command: "npm test",
    }),
  );
});

it("rejects a non-positive budget without submitting", async () => {
  const onCreate = vi.fn().mockResolvedValue(undefined);
  render(<NewTaskForm agents={[hermes]} edges={[]} onCreate={onCreate} />);
  fireEvent.change(screen.getByLabelText("标题"), { target: { value: "ping" } });
  fireEvent.change(screen.getByLabelText("指派给"), { target: { value: "hermes" } });
  fireEvent.change(screen.getByLabelText("预算"), { target: { value: "0" } });
  fireEvent.click(screen.getByText("创建"));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "预算必须为大于 0 的数字。",
  );
  expect(onCreate).not.toHaveBeenCalled();
});

const claude: Agent = {
  ...worker,
  id: "claude",
  name: "Claude Code",
  models: ["workbuddy/minimax-m4", "workbuddy/deepseek-v4.1-flash"],
};

it("offers the selected agent's models and submits the chosen one", async () => {
  const onCreate = vi.fn().mockResolvedValue(undefined);
  render(
    <NewTaskForm agents={[boss, claude]} edges={[]} onCreate={onCreate} />,
  );
  fireEvent.change(screen.getByLabelText("标题"), { target: { value: "ping" } });
  fireEvent.change(screen.getByLabelText("指派给"), { target: { value: "claude" } });
  const select = screen.getByLabelText("模型");
  expect(select).toHaveTextContent("不指定（用智能体默认）");
  expect(select).toHaveTextContent("workbuddy/minimax-m4");
  expect(select).toHaveTextContent("workbuddy/deepseek-v4.1-flash");
  fireEvent.change(select, {
    target: { value: "workbuddy/deepseek-v4.1-flash" },
  });
  fireEvent.click(screen.getByText("创建"));
  await waitFor(() =>
    expect(onCreate).toHaveBeenCalledWith({
      title: "ping",
      description: "",
      assignee_id: "claude",
      network: "loopback",
      model: "workbuddy/deepseek-v4.1-flash",
    }),
  );
});

it("omits the model when none is chosen", async () => {
  const onCreate = vi.fn().mockResolvedValue(undefined);
  render(
    <NewTaskForm agents={[boss, claude]} edges={[]} onCreate={onCreate} />,
  );
  fireEvent.change(screen.getByLabelText("标题"), { target: { value: "ping" } });
  fireEvent.change(screen.getByLabelText("指派给"), { target: { value: "claude" } });
  fireEvent.click(screen.getByText("创建"));
  await waitFor(() =>
    expect(onCreate).toHaveBeenCalledWith({
      title: "ping",
      description: "",
      assignee_id: "claude",
      network: "loopback",
    }),
  );
});

it("drops a model chosen for a previous agent", async () => {
  const onCreate = vi.fn().mockResolvedValue(undefined);
  render(
    <NewTaskForm
      agents={[boss, claude, hermes]}
      edges={[]}
      onCreate={onCreate}
    />,
  );
  fireEvent.change(screen.getByLabelText("标题"), { target: { value: "ping" } });
  fireEvent.change(screen.getByLabelText("指派给"), { target: { value: "claude" } });
  fireEvent.change(screen.getByLabelText("模型"), {
    target: { value: "workbuddy/minimax-m4" },
  });
  fireEvent.change(screen.getByLabelText("指派给"), { target: { value: "hermes" } });
  fireEvent.click(screen.getByText("创建"));
  await waitFor(() =>
    expect(onCreate).toHaveBeenCalledWith({
      title: "ping",
      description: "",
      assignee_id: "hermes",
      network: "loopback",
    }),
  );
});

it("shows a fixed-model agent as not selectable", () => {
  render(<NewTaskForm agents={[boss, hermes]} edges={[]} onCreate={vi.fn()} />);
  fireEvent.change(screen.getByLabelText("指派给"), { target: { value: "hermes" } });
  const select = screen.getByLabelText("模型");
  expect(select).toBeDisabled();
  expect(select).toHaveTextContent("模型固定");
});

it("only offers agents reachable from boss when the org has edges", () => {
  render(
    <NewTaskForm
      agents={[boss, hermes, worker]}
      edges={[bossHermesEdge]}
      onCreate={vi.fn()}
    />,
  );
  const select = screen.getByLabelText("指派给");
  expect(select).toHaveTextContent("Hermes");
  expect(select).not.toHaveTextContent("Worker");
});

it("offers agents reachable through a chain of org edges", () => {
  const chain: Edge[] = [
    bossHermesEdge,
    { from_id: "hermes", to_id: "worker", label: "委派", variant: "solid" },
  ];
  render(
    <NewTaskForm
      agents={[boss, hermes, worker]}
      edges={chain}
      onCreate={vi.fn()}
    />,
  );
  const select = screen.getByLabelText("指派给");
  expect(select).toHaveTextContent("Hermes");
  expect(select).toHaveTextContent("Worker");
});

it("offers members of a reachable group container", () => {
  const leads: Agent = {
    ...worker,
    id: "leads",
    name: "项目负责人 ×N",
    kind: "group",
    protocol: "none",
    endpoint: null,
    parent_id: "hermes",
  };
  const leadA: Agent = {
    ...worker,
    id: "lead-a",
    name: "项目负责人 A",
    parent_id: "leads",
  };
  const edges: Edge[] = [
    bossHermesEdge,
    { from_id: "hermes", to_id: "leads", label: "下发", variant: "solid" },
  ];
  render(
    <NewTaskForm
      agents={[boss, hermes, leads, leadA]}
      edges={edges}
      onCreate={vi.fn()}
    />,
  );
  const select = screen.getByLabelText("指派给");
  expect(select).toHaveTextContent("Hermes");
  expect(select).toHaveTextContent("项目负责人 A");
});

it("lets the boss pick the department that originates the task", async () => {
  const onCreate = vi.fn().mockResolvedValue(undefined);
  const admin: Agent = {
    ...worker,
    id: "admin",
    name: "项目",
    protocol: "none",
    endpoint: null,
    parent_id: "hermes",
  };
  const leadA: Agent = {
    ...worker,
    id: "lead-a",
    name: "项目负责人 A",
    parent_id: "admin",
  };
  const edges: Edge[] = [
    bossHermesEdge,
    { from_id: "hermes", to_id: "admin", label: "下发", variant: "solid" },
    { from_id: "admin", to_id: "lead-a", label: "下发", variant: "solid" },
  ];
  render(
    <NewTaskForm
      agents={[boss, hermes, admin, leadA]}
      edges={edges}
      origins={[{ id: "admin", name: "项目" }]}
      onCreate={onCreate}
    />,
  );

  fireEvent.change(screen.getByLabelText("发起方"), {
    target: { value: "admin" },
  });
  const select = screen.getByLabelText("指派给");
  expect(select).toHaveTextContent("项目负责人 A");
  expect(select).not.toHaveTextContent("Hermes");

  fireEvent.change(screen.getByLabelText("标题"), { target: { value: "盘点" } });
  fireEvent.change(screen.getByLabelText("指派给"), {
    target: { value: "lead-a" },
  });
  fireEvent.click(screen.getByText("创建"));
  await waitFor(() =>
    expect(onCreate).toHaveBeenCalledWith({
      title: "盘点",
      description: "",
      assignee_id: "lead-a",
      created_by: "admin",
      network: "loopback",
    }),
  );
});

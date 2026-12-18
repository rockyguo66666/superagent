import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { AgentConnections, isConnectedAgent } from "./AgentConnections";
import type { Agent, Position } from "../types";

function makeAgent(overrides: Partial<Agent> & Pick<Agent, "id">): Agent {
  return {
    name: overrides.id,
    kind: "agent",
    protocol: "a2a",
    endpoint: `http://127.0.0.1:9902/${overrides.id}`,
    parent_id: null,
    status: "online",
    last_seen_at: null,
    active_tasks: 0,
    ...overrides,
  };
}

function makePosition(
  overrides: Partial<Position> & Pick<Position, "id">,
): Position {
  return {
    name: overrides.id,
    parent_id: null,
    fixed: false,
    agent_id: "claude",
    agent_name: "Claude Code",
    agent_status: "online",
    status: "online",
    threads: [],
    ...overrides,
  };
}

describe("isConnectedAgent", () => {
  it("accepts an agent application that speaks a protocol and has an endpoint", () => {
    expect(isConnectedAgent(makeAgent({ id: "dsh", name: "DSH" }))).toBe(true);
  });

  it("rejects a node without a connection protocol even when it has an endpoint", () => {
    expect(
      isConnectedAgent(
        makeAgent({
          id: "stale",
          name: "残留端点",
          protocol: "none",
          endpoint: "http://127.0.0.1:9999/stale",
        }),
      ),
    ).toBe(false);
  });

  it("rejects a node without an endpoint", () => {
    expect(
      isConnectedAgent(
        makeAgent({ id: "no-endpoint", name: "没有端点", endpoint: null }),
      ),
    ).toBe(false);
  });

  it("rejects humans and group containers even when they carry a protocol and an endpoint", () => {
    expect(
      isConnectedAgent(
        makeAgent({
          id: "boss",
          name: "老板",
          kind: "human",
          endpoint: "http://127.0.0.1:9998/boss",
        }),
      ),
    ).toBe(false);
    expect(
      isConnectedAgent(
        makeAgent({
          id: "leads",
          name: "项目负责人 ×N",
          kind: "group",
          endpoint: "http://127.0.0.1:9998/leads",
        }),
      ),
    ).toBe(false);
  });
});

const pool: Agent[] = [
  makeAgent({
    id: "claude",
    name: "Claude Code",
    endpoint: "http://127.0.0.1:9901/claude",
    last_seen_at: "2026-12-15T04:47:33Z",
  }),
  makeAgent({ id: "dsh", name: "DSH", status: "offline", last_seen_at: null }),
];

const positions: Position[] = [
  makePosition({
    id: "hermes",
    name: "CEO · Hermes",
    fixed: true,
    agent_id: "hermes",
    agent_name: "Hermes",
  }),
  makePosition({ id: "lead-a", name: "项目负责人 A" }),
  makePosition({ id: "qa", name: "质量保障部" }),
];

function poolTable(): HTMLElement {
  return screen.getByRole("table", { name: "智能体应用连接列表" });
}

function bindingTable(): HTMLElement {
  return screen.getByRole("table", { name: "职位绑定列表" });
}

function rowContaining(table: HTMLElement, text: string): HTMLElement {
  return within(table).getByText(text).closest("tr") as HTMLElement;
}

describe("AgentConnections", () => {
  it("lists every application in the pool with its protocol, endpoint and status", () => {
    render(
      <AgentConnections
        agents={pool}
        positions={positions}
        agentsError={null}
      />,
    );
    const table = poolTable();
    // One header row plus one row per application.
    expect(within(table).getAllByRole("row")).toHaveLength(3);

    const claudeRow = rowContaining(table, "Claude Code");
    expect(within(claudeRow).getByText("claude")).toBeInTheDocument();
    expect(within(claudeRow).getByText("A2A")).toBeInTheDocument();
    expect(
      within(claudeRow).getByText("http://127.0.0.1:9901/claude"),
    ).toBeInTheDocument();
    expect(within(claudeRow).getByText("在线")).toBeInTheDocument();
    expect(within(claudeRow).queryByText("从未")).not.toBeInTheDocument();

    const dshRow = rowContaining(table, "DSH");
    expect(within(dshRow).getByText("离线")).toBeInTheDocument();
    expect(within(dshRow).getByText("从未")).toBeInTheDocument();
  });

  it("never lists a position in the application table, however many share one application", () => {
    render(
      <AgentConnections
        agents={pool}
        positions={positions}
        agentsError={null}
      />,
    );
    const table = poolTable();
    expect(within(table).queryByText("项目负责人 A")).not.toBeInTheDocument();
    expect(within(table).queryByText("质量保障部")).not.toBeInTheDocument();
    expect(within(table).queryByText("lead-a")).not.toBeInTheDocument();
    expect(within(table).queryByText("qa")).not.toBeInTheDocument();
    // Two positions use Claude Code; the pool still lists the application once.
    expect(within(table).getAllByText("Claude Code")).toHaveLength(1);
  });

  it("shows which application each position is bound to and whether it can change", () => {
    render(
      <AgentConnections
        agents={pool}
        positions={positions}
        agentsError={null}
      />,
    );
    const table = bindingTable();
    expect(within(table).getAllByRole("row")).toHaveLength(4);

    const leadRow = rowContaining(table, "项目负责人 A");
    expect(within(leadRow).getByText("Claude Code")).toBeInTheDocument();
    expect(within(leadRow).getByText("可更换")).toBeInTheDocument();

    const ceoRow = rowContaining(table, "CEO · Hermes");
    expect(within(ceoRow).getByText("Hermes")).toBeInTheDocument();
    expect(within(ceoRow).getByText("固定")).toBeInTheDocument();
    expect(within(ceoRow).queryByText("可更换")).not.toBeInTheDocument();
  });

  it("counts the applications in the pool", () => {
    render(
      <AgentConnections
        agents={pool}
        positions={positions}
        agentsError={null}
      />,
    );
    expect(screen.getByText("2 个可选的智能体应用")).toBeInTheDocument();
  });

  it("reports a failed pool load instead of saying nothing is connected", () => {
    render(
      <AgentConnections
        agents={[]}
        positions={positions}
        agentsError="请求失败（HTTP 500）"
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("请求失败（HTTP 500）");
    expect(
      screen.queryByRole("table", { name: "智能体应用连接列表" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("暂无已建立连接协议的智能体应用。"),
    ).not.toBeInTheDocument();
  });

  it("says so when no application is connected", () => {
    render(
      <AgentConnections agents={[]} positions={[]} agentsError={null} />,
    );
    expect(
      screen.getByText("暂无已建立连接协议的智能体应用。"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("table", { name: "智能体应用连接列表" }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("暂无职位数据。")).toBeInTheDocument();
    expect(
      screen.queryByRole("table", { name: "职位绑定列表" }),
    ).not.toBeInTheDocument();
  });
});

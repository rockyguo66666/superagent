import { render, screen, fireEvent, within } from "@testing-library/react";
import { beforeEach, describe, it, expect, vi } from "vitest";
import {
  OrgChart,
  buildProjectOrg,
  filterConsoleOrg,
  layoutOrg,
} from "./OrgChart";
import type { Agent, Edge, Project } from "../types";

beforeEach(() => {
  window.localStorage.clear();
});

const nodes: Agent[] = [
  { id: "boss", name: "老板", kind: "human", protocol: "none",
    endpoint: null, parent_id: null, status: "unknown",
    last_seen_at: null, active_tasks: 0 },
  { id: "hermes", name: "Hermes", kind: "agent", protocol: "a2a",
    endpoint: "http://127.0.0.1:9900", parent_id: "boss", status: "online",
    last_seen_at: null, active_tasks: 1 },
];
const edges: Edge[] = [
  { from_id: "boss", to_id: "hermes", label: "派发", variant: "solid" },
];

it("renders nodes and reports selection", () => {
  const onSelectAgent = vi.fn();
  render(<OrgChart nodes={nodes} edges={edges}
    activeTaskCounts={{ hermes: 1 }} onSelectAgent={onSelectAgent} />);
  expect(screen.getByText("老板")).toBeInTheDocument();
  expect(screen.getByText("Hermes")).toBeInTheDocument();
  fireEvent.click(screen.getByText("Hermes"));
  expect(onSelectAgent).toHaveBeenCalledWith("hermes");
});

it("lays parent above child", () => {
  const { positions } = layoutOrg(nodes, edges);
  expect(positions.boss.y).toBeLessThan(positions.hermes.y);
});

it("uses the specified top margin for each depth", () => {
  const { positions } = layoutOrg(nodes, edges);
  expect(positions.boss.y).toBe(80);
  expect(positions.hermes.y).toBe(220);
});

const flatNodes: Agent[] = [
  { id: "boss", name: "老板", kind: "human", protocol: "none",
    endpoint: null, parent_id: null, status: "unknown",
    last_seen_at: null, active_tasks: 0 },
  { id: "hermes", name: "Hermes", kind: "agent", protocol: "a2a",
    endpoint: "http://127.0.0.1:9900", parent_id: null, status: "online",
    last_seen_at: null, active_tasks: 0 },
  { id: "coordinator", name: "项目协调", kind: "agent", protocol: "a2a",
    endpoint: "http://127.0.0.1:9901/coordinator", parent_id: null,
    status: "online", last_seen_at: null, active_tasks: 0 },
  { id: "reviewer", name: "评审官", kind: "agent", protocol: "a2a",
    endpoint: "http://127.0.0.1:9901/reviewer", parent_id: null,
    status: "online", last_seen_at: null, active_tasks: 0 },
  { id: "dsh", name: "DSH", kind: "agent", protocol: "a2a",
    endpoint: "http://127.0.0.1:9902/dsh", parent_id: null,
    status: "online", last_seen_at: null, active_tasks: 0 },
];

const flatEdges: Edge[] = [
  { from_id: "boss", to_id: "hermes", label: "派发", variant: "solid" },
  { from_id: "boss", to_id: "coordinator", label: "派发", variant: "solid" },
  { from_id: "boss", to_id: "reviewer", label: "派发", variant: "solid" },
  { from_id: "boss", to_id: "dsh", label: "派发", variant: "solid" },
  { from_id: "coordinator", to_id: "reviewer", label: "委派",
    variant: "solid" },
  { from_id: "coordinator", to_id: "dsh", label: "委派", variant: "solid" },
  { from_id: "hermes", to_id: "dsh", label: "委派", variant: "solid" },
];

it("honors explicit parent_id for the three console layers", () => {
  const withParents = flatNodes.map((node) => ({
    ...node,
    parent_id:
      node.id === "boss"
        ? null
        : node.id === "dsh"
          ? "coordinator"
          : "boss",
  }));
  const { positions } = layoutOrg(withParents, flatEdges);
  expect(positions.hermes.y).toBe(positions.reviewer.y);
  expect(positions.coordinator.y).toBe(positions.hermes.y);
  expect(positions.dsh.y).toBeGreaterThan(positions.coordinator.y);
});

it("derives a hierarchy from edges when parent_id is absent", () => {
  const { positions } = layoutOrg(flatNodes, flatEdges);
  expect(positions.boss.y).toBeLessThan(positions.hermes.y);
  expect(positions.boss.y).toBeLessThan(positions.coordinator.y);
  expect(positions.coordinator.y).toBe(positions.hermes.y);
  expect(positions.reviewer.y).toBeGreaterThan(positions.coordinator.y);
  expect(positions.dsh.y).toBeGreaterThan(positions.coordinator.y);
  expect(positions.dsh.y).toBe(positions.reviewer.y);
});

it("draws cross-row edges dashed and lateral edges as arcs", () => {
  const { container } = render(
    <OrgChart nodes={flatNodes} edges={flatEdges}
      activeTaskCounts={{}} onSelectAgent={() => {}} />,
  );
  expect(container.querySelectorAll("g.org-edge").length).toBe(
    flatEdges.length,
  );
  // boss → reviewer / boss → dsh span two rows and are drawn dashed.
  expect(container.querySelectorAll("g.org-edge-long").length).toBe(2);
  const lateral = container.querySelector(
    'g.org-edge[data-from="coordinator"][data-to="reviewer"]',
  );
  expect(lateral).not.toBeNull();
  expect(lateral?.classList.contains("org-edge-long")).toBe(false);
  expect(screen.getByText("决策层")).toBeInTheDocument();
  expect(screen.getByText("职能层")).toBeInTheDocument();
  expect(screen.getByText("项目层")).toBeInTheDocument();
});

it("renders group containers as static component nodes", () => {
  const onSelectAgent = vi.fn();
  const groupNodes: Agent[] = [
    ...nodes,
    {
      id: "leads",
      name: "项目负责人 ×N",
      kind: "group",
      protocol: "none",
      endpoint: null,
      parent_id: "hermes",
      status: "unknown",
      last_seen_at: null,
      active_tasks: 0,
    },
  ];
  const { container } = render(
    <OrgChart
      nodes={groupNodes}
      edges={edges}
      activeTaskCounts={{}}
      onSelectAgent={onSelectAgent}
    />,
  );
  expect(container.querySelector(".org-chart-scroll")).not.toBeNull();
  expect(screen.getByText("项目负责人 ×N")).toBeInTheDocument();
  expect(screen.getByText("组件")).toBeInTheDocument();
  const group = container.querySelector(".org-node-group");
  expect(group).not.toBeNull();
  expect(group?.querySelector(".status-dot")).toBeNull();
  fireEvent.click(screen.getByText("项目负责人 ×N"));
  expect(onSelectAgent).not.toHaveBeenCalled();
});

it("lays out the full v9 org across six layers", () => {
  const spec: Array<[string, string, string, string | null]> = [
    ["boss", "老板", "human", null],
    ["dash", "作战指挥台", "group", "boss"],
    ["hermes", "CEO · Hermes", "agent", "boss"],
    ["boss-data", "老板数据", "group", "boss"],
    ["leads", "项目负责人 ×N", "group", "hermes"],
    ["lead-a", "项目负责人 A", "agent", "leads"],
    ["lead-b", "项目负责人 B", "agent", "leads"],
    ["lead-c", "项目负责人 C", "agent", "leads"],
    ["exec", "执行 Agent ×N", "group", "leads"],
    ["dsh", "DSH", "agent", "exec"],
    ["codex", "Codex", "agent", "exec"],
    ["opencode", "OpenCode", "agent", "exec"],
    ["qa", "质量保障部", "agent", "hermes"],
    ["risk", "危险评定部", "agent", "hermes"],
    ["strategy", "战略咨询部", "agent", "hermes"],
    ["coordinator", "项目协调", "agent", "hermes"],
    ["reviewer", "评审官", "agent", "hermes"],
    ["architect", "架构师", "agent", "hermes"],
    ["researcher", "调研员", "agent", "hermes"],
    ["archive", "咨询归档", "group", "strategy"],
    ["task-a", "任务数据 · 项目 A", "group", "dsh"],
    ["task-b", "任务数据 · 项目 B", "group", "codex"],
    ["task-c", "任务数据 · 项目 C", "group", "opencode"],
  ];
  const v9Nodes: Agent[] = spec.map(([id, name, kind, parent_id]) => ({
    id,
    name,
    kind,
    protocol: kind === "agent" ? "a2a" : "none",
    endpoint: kind === "agent" ? `http://127.0.0.1/${id}` : null,
    parent_id,
    status: kind === "agent" ? "online" : "unknown",
    last_seen_at: null,
    active_tasks: 0,
  }));
  const v9Edges: Edge[] = [
    ["boss", "dash", "命令 ⇅ 进度"],
    ["boss", "hermes", "发任务 ⇅ 请批"],
    ["boss", "boss-data", "直聊"],
    ["boss-data", "hermes", "CEO 读"],
    ["hermes", "leads", "下发 ⇅ 上交权限"],
    ["leads", "exec", "派子任务 ⇅ 回报"],
    ["exec", "qa", "送审"],
    ["qa", "leads", "打回"],
    ["qa", "dash", "状态上报"],
    ["qa", "hermes", "验收结论"],
    ["exec", "risk", "权限请求"],
    ["risk", "dash", "权限卡 3min"],
    ["leads", "strategy", "咨询 ⇅ 致谢"],
    ["strategy", "archive", "归档"],
    ["exec", "task-a", "写 A 库"],
    ["exec", "task-b", "写 B 库"],
    ["exec", "task-c", "写 C 库"],
    ["hermes", "qa", "定验收标准"],
    ["hermes", "risk", "制定规则"],
    ["hermes", "strategy", "管理"],
    ["hermes", "coordinator", "委派"],
    ["hermes", "reviewer", "委派"],
    ["hermes", "architect", "委派"],
    ["hermes", "researcher", "委派"],
    ["coordinator", "exec", "委派"],
    ["coordinator", "reviewer", "委派"],
    ["coordinator", "architect", "委派"],
    ["coordinator", "researcher", "委派"],
  ].map(([from_id, to_id, label]) => ({
    from_id,
    to_id,
    label,
    variant: "solid",
  }));
  const { positions, width } = layoutOrg(v9Nodes, v9Edges);
  expect(Object.keys(positions)).toHaveLength(23);
  expect(new Set(Object.values(positions).map((p) => p.y)).size).toBe(6);
  expect(positions["lead-a"].y).toBe(positions["exec"].y);
  expect(positions["dsh"].y).toBeGreaterThan(positions["lead-a"].y);
  expect(positions["task-a"].y).toBeGreaterThan(positions["dsh"].y);
  expect(width).toBeGreaterThan(2000);
  const { container } = render(
    <OrgChart
      nodes={v9Nodes}
      edges={v9Edges}
      activeTaskCounts={{}}
      onSelectAgent={() => {}}
    />,
  );
  expect(container.querySelectorAll("g.org-edge")).toHaveLength(28);
  expect(screen.getByText("数据层")).toBeInTheDocument();
});

it("labels the minimal four-layer org with the execution layer", () => {
  const minimal: Agent[] = [
    ["boss", "老板", "human", null],
    ["hermes", "CEO · Hermes", "agent", "boss"],
    ["lead-a", "项目负责人 A", "agent", "hermes"],
    ["dsh", "DSH", "agent", "lead-a"],
  ].map(([id, name, kind, parent_id]) => ({
    id: id as string,
    name: name as string,
    kind: kind as string,
    protocol: kind === "agent" ? "a2a" : "none",
    endpoint: kind === "agent" ? `http://127.0.0.1/${id}` : null,
    parent_id: parent_id as string | null,
    status: "online",
    last_seen_at: null,
    active_tasks: 0,
  }));
  render(
    <OrgChart
      nodes={minimal}
      edges={[]}
      activeTaskCounts={{}}
      onSelectAgent={() => {}}
    />,
  );
  expect(screen.getByText("决策层")).toBeInTheDocument();
  expect(screen.getByText("职能层")).toBeInTheDocument();
  expect(screen.getByText("项目层")).toBeInTheDocument();
  expect(screen.getByText("执行层")).toBeInTheDocument();
});

it("renders a department as a static node labelled 部门", () => {
  const nodesWithDepartment: Agent[] = [
    ...nodes,
    { id: "admin", name: "项目", kind: "agent", protocol: "none",
      endpoint: null, parent_id: "hermes", status: "unknown",
      last_seen_at: null, active_tasks: 0 },
  ];
  const departmentEdges: Edge[] = [
    ...edges,
    { from_id: "hermes", to_id: "admin", label: "管理", variant: "solid" },
  ];
  const onSelectAgent = vi.fn();
  render(
    <OrgChart
      nodes={nodesWithDepartment}
      edges={departmentEdges}
      activeTaskCounts={{ hermes: 1 }}
      departmentIds={["admin"]}
      onSelectAgent={onSelectAgent}
    />,
  );
  const department = screen.getByText("项目").closest("g") as unknown as HTMLElement;
  expect(department).toHaveClass("org-node-static");
  expect(department).not.toHaveAttribute("role", "button");
  expect(within(department).getByText("部门")).toBeInTheDocument();
  fireEvent.click(screen.getByText("项目"));
  expect(onSelectAgent).not.toHaveBeenCalled();
});

function orgTree(): { nodes: Agent[]; edges: Edge[] } {
  const make = (id: string, parent_id: string | null): Agent => ({
    id,
    name: id,
    kind: "agent",
    protocol: "a2a",
    endpoint: `http://127.0.0.1/${id}`,
    parent_id,
    status: "online",
    last_seen_at: null,
    active_tasks: 0,
  });
  return {
    nodes: [
      make("boss", null),
      make("hermes", "boss"),
      make("lead-a", "hermes"),
      make("lead-b", "hermes"),
      make("dsh", "lead-a"),
    ],
    edges: [
      { from_id: "boss", to_id: "hermes", label: "派发", variant: "solid" },
      { from_id: "hermes", to_id: "lead-a", label: "下发", variant: "solid" },
      { from_id: "hermes", to_id: "lead-b", label: "下发", variant: "solid" },
      { from_id: "lead-a", to_id: "dsh", label: "派单", variant: "solid" },
    ],
  };
}

it("collapses a node's subtree and shows how many are hidden", () => {
  const { nodes: treeNodes, edges: treeEdges } = orgTree();
  const onSelectAgent = vi.fn();
  const { container } = render(
    <OrgChart
      nodes={treeNodes}
      edges={treeEdges}
      activeTaskCounts={{}}
      onSelectAgent={onSelectAgent}
    />,
  );
  expect(screen.getByText("dsh")).toBeInTheDocument();
  const hermes = screen.getByText("hermes").closest("g") as unknown as HTMLElement;
  const toggle = within(hermes).getByRole("button", { name: /折叠/ });
  expect(toggle).toHaveAttribute("aria-expanded", "true");

  fireEvent.click(toggle);

  // hermes, lead-a, lead-b, dsh → hidden: lead-a, lead-b, dsh
  expect(screen.queryByText("lead-a")).not.toBeInTheDocument();
  expect(screen.queryByText("lead-b")).not.toBeInTheDocument();
  expect(screen.queryByText("dsh")).not.toBeInTheDocument();
  expect(screen.getByText("hermes")).toBeInTheDocument();
  expect(within(hermes).getByText("+3")).toBeInTheDocument();
  // edges to hidden nodes are not drawn
  expect(
    container.querySelector('g.org-edge[data-to="lead-a"]'),
  ).toBeNull();
  // folding is not selecting
  expect(onSelectAgent).not.toHaveBeenCalled();

  fireEvent.click(within(hermes).getByRole("button", { name: /展开/ }));
  expect(screen.getByText("dsh")).toBeInTheDocument();
  expect(within(hermes).queryByText("+3")).toBeNull();
});

it("labels the toggle with the node name for accessibility", () => {
  const { nodes: treeNodes, edges: treeEdges } = orgTree();
  render(
    <OrgChart
      nodes={treeNodes}
      edges={treeEdges}
      activeTaskCounts={{}}
      onSelectAgent={() => {}}
    />,
  );
  expect(
    screen.getByRole("button", { name: "折叠 hermes 的下属" }),
  ).toHaveAttribute("aria-expanded", "true");
  expect(
    screen.queryByRole("button", { name: /折叠 dsh/ }),
  ).toBeNull();
});

it("remembers a collapsed node across a reload", () => {
  const { nodes: treeNodes, edges: treeEdges } = orgTree();
  const first = render(
    <OrgChart
      nodes={treeNodes}
      edges={treeEdges}
      activeTaskCounts={{}}
      onSelectAgent={() => {}}
    />,
  );
  const hermes = screen.getByText("hermes").closest("g") as unknown as HTMLElement;
  fireEvent.click(within(hermes).getByRole("button", { name: /折叠/ }));
  expect(screen.queryByText("lead-a")).not.toBeInTheDocument();
  first.unmount();

  render(
    <OrgChart
      nodes={treeNodes}
      edges={treeEdges}
      activeTaskCounts={{}}
      onSelectAgent={() => {}}
    />,
  );
  expect(screen.queryByText("lead-a")).not.toBeInTheDocument();
  const reloaded = screen.getByText("hermes").closest("g") as unknown as HTMLElement;
  expect(within(reloaded).getByRole("button", { name: /展开/ })).toBeInTheDocument();
});

it("collapses a department's subtree like any other parent", () => {
  const departmentNodes: Agent[] = [
    ...nodes,
    { id: "admin", name: "项目", kind: "agent", protocol: "none",
      endpoint: null, parent_id: "hermes", status: "unknown",
      last_seen_at: null, active_tasks: 0 },
    { id: "lead-a", name: "项目负责人 A", kind: "agent", protocol: "a2a",
      endpoint: "http://127.0.0.1/lead-a", parent_id: "admin",
      status: "online", last_seen_at: null, active_tasks: 0 },
  ];
  const departmentEdges: Edge[] = [
    ...edges,
    { from_id: "hermes", to_id: "admin", label: "管理", variant: "solid" },
    { from_id: "admin", to_id: "lead-a", label: "下发", variant: "solid" },
  ];
  render(
    <OrgChart
      nodes={departmentNodes}
      edges={departmentEdges}
      activeTaskCounts={{}}
      departmentIds={["admin"]}
      onSelectAgent={() => {}}
    />,
  );
  const admin = screen.getByText("项目").closest("g") as unknown as HTMLElement;
  const toggle = within(admin).getByRole("button", { name: /折叠/ });
  fireEvent.click(toggle);
  expect(screen.queryByText("项目负责人 A")).not.toBeInTheDocument();
  expect(within(admin).getByText("+1")).toBeInTheDocument();
  // the static department still has no role=button of its own
  expect(admin).not.toHaveAttribute("role", "button");
});

function projectLayerOrg(): { nodes: Agent[]; edges: Edge[] } {
  const make = (
    id: string,
    name: string,
    parent_id: string | null,
    kind = "agent",
  ): Agent => ({
    id,
    name,
    kind,
    protocol: kind === "agent" ? "a2a" : "none",
    endpoint: kind === "agent" ? `http://127.0.0.1/${id}` : null,
    parent_id,
    status: kind === "agent" ? "online" : "unknown",
    last_seen_at: null,
    active_tasks: 0,
  });
  return {
    nodes: [
      make("boss", "老板", null, "human"),
      make("hermes", "Hermes", "boss"),
      make("admin", "项目", "hermes"),
      make("lead-a", "项目负责人 A", "admin"),
      make("lead-b", "项目负责人 B", "admin"),
      make("strategy", "战略咨询部", "hermes"),
      make("consultant-a", "咨询官 · 项目 A", "strategy"),
      make("qa", "质量保障部", "hermes"),
      make("verifier-a", "核验员 · 项目 A", "qa"),
      make("dsh", "DSH", "lead-a"),
    ],
    edges: [
      { from_id: "boss", to_id: "hermes", label: "派发", variant: "solid" },
      { from_id: "hermes", to_id: "admin", label: "管理", variant: "solid" },
      { from_id: "admin", to_id: "lead-a", label: "管理", variant: "solid" },
      { from_id: "admin", to_id: "lead-b", label: "管理", variant: "solid" },
      { from_id: "hermes", to_id: "strategy", label: "管理", variant: "solid" },
      { from_id: "hermes", to_id: "qa", label: "管理", variant: "solid" },
      { from_id: "lead-a", to_id: "dsh", label: "派单", variant: "solid" },
    ],
  };
}

function projectRow(letter: string): Project {
  return {
    id: `project-${letter}`,
    name: `项目 ${letter.toUpperCase()}`,
    lead_id: `lead-${letter}`,
    lead_name: `项目负责人 ${letter.toUpperCase()}`,
    status: "active",
    goal: "",
    reason: "",
    kpi: "",
    acceptance_criteria: "",
    mandated: false,
    members: [
      {
        id: `lead-${letter}`,
        name: `项目负责人 ${letter.toUpperCase()}`,
        role: "lead",
        dynamic: false,
        agent_id: "claude",
        agent_name: "Claude Code",
      },
      {
        id: `consultant-${letter}`,
        name: `咨询官 · 项目 ${letter.toUpperCase()}`,
        role: "consultant",
        dynamic: false,
        agent_id: "claude",
        agent_name: "Claude Code",
      },
      {
        id: `verifier-${letter}`,
        name: `核验员 · 项目 ${letter.toUpperCase()}`,
        role: "verifier",
        dynamic: false,
        agent_id: "claude",
        agent_name: "Claude Code",
      },
      {
        id: letter === "a" ? "dsh" : `dsh-${letter}`,
        name: `执行者 ${letter.toUpperCase()}`,
        role: "executor",
        dynamic: false,
        agent_id: "dsh",
        agent_name: "DeepSeek Harness",
      },
    ],
    executors: [],
    task_counts: { active: 0, paused: 0, terminal: 0, total: 0 },
  };
}

it("builds one project node per concrete project with its members beneath", () => {
  const { nodes: baseNodes, edges: baseEdges } = projectLayerOrg();
  const { nodes, edges } = buildProjectOrg(baseNodes, baseEdges, [projectRow("a")]);
  const projectNode = nodes.find((node) => node.id === "project:lead-a");
  expect(projectNode).toBeDefined();
  expect(projectNode?.name).toBe("项目 A");
  expect(projectNode?.kind).toBe("group");
  // The project node hangs under the 项目 department when one exists.
  expect(projectNode?.parent_id).toBe("admin");
  // Under the project: the lead, the letter-matched consultant and verifier,
  // and every executor beneath the lead.
  for (const id of ["lead-a", "consultant-a", "verifier-a", "dsh"]) {
    expect(nodes.find((node) => node.id === id)?.parent_id).toBe(
      "project:lead-a",
    );
  }
  // Leader B has no project row here; it keeps hanging under 项目.
  expect(nodes.find((node) => node.id === "lead-b")?.parent_id).toBe("admin");
  // Edges connect the project node to each member it reparented.
  const edgePairs = edges.map((edge) => `${edge.from_id}->${edge.to_id}`);
  expect(edgePairs).toContain("admin->project:lead-a");
  expect(edgePairs).toContain("project:lead-a->lead-a");
  expect(edgePairs).toContain("project:lead-a->consultant-a");
  expect(edgePairs).toContain("project:lead-a->verifier-a");
  expect(edgePairs).toContain("project:lead-a->dsh");
  // The old department edge to the lead is replaced, not duplicated.
  expect(edgePairs).not.toContain("admin->lead-a");
  // Non-member structure (departments) is untouched.
  expect(edgePairs).toContain("hermes->strategy");
});

it("uses the project node as the parent when there is no department", () => {
  const { nodes: baseNodes, edges: baseEdges } = projectLayerOrg();
  const withoutAdmin = baseNodes
    .filter((node) => node.id !== "admin")
    .map((node) =>
      node.id === "lead-a" || node.id === "lead-b"
        ? { ...node, parent_id: "hermes" as const }
        : node,
    );
  const { nodes } = buildProjectOrg(
    withoutAdmin,
    baseEdges.filter((edge) => edge.to_id !== "lead-a" && edge.to_id !== "lead-b"),
    [projectRow("a")],
  );
  expect(nodes.find((node) => node.id === "project:lead-a")?.parent_id).toBe(
    "hermes",
  );
});

it("draws project nodes as static containers labelled 项目", () => {
  const { nodes: baseNodes, edges: baseEdges } = projectLayerOrg();
  const { nodes, edges } = buildProjectOrg(baseNodes, baseEdges, [projectRow("a")]);
  const onSelectAgent = vi.fn();
  render(
    <OrgChart
      nodes={nodes}
      edges={edges}
      activeTaskCounts={{}}
      onSelectAgent={onSelectAgent}
    />,
  );
  const group = screen.getByText("项目 A").closest("g") as unknown as HTMLElement;
  expect(group).toHaveClass("org-node-static");
  expect(group).not.toHaveAttribute("role", "button");
  expect(within(group).getByText("项目")).toBeInTheDocument();
  fireEvent.click(screen.getByText("项目 A"));
  expect(onSelectAgent).not.toHaveBeenCalled();
  // The project row sits at the same depth as a department would.
  const { positions } = layoutOrg(nodes, edges);
  expect(positions["project:lead-a"].y).toBeGreaterThan(positions.admin.y);
  expect(positions["lead-a"].y).toBeGreaterThan(positions["project:lead-a"].y);
});

it("console org keeps only running projects and never draws departments", () => {
  const { nodes: baseNodes, edges: baseEdges } = projectLayerOrg();
  const busyA = projectRow("a");
  busyA.task_counts = { active: 2, paused: 0, terminal: 1, total: 3 };
  const idleB = projectRow("b");
  const { nodes, edges } = buildProjectOrg(baseNodes, baseEdges, [busyA, idleB]);
  const kept = filterConsoleOrg(
    nodes,
    edges,
    { "project:lead-a": 0, "lead-a": 2, "dsh": 1 },
    new Set(["admin", "strategy", "qa"]),
    [busyA, idleB],
  );
  const keptIds = kept.nodes.map((node) => node.id);
  // The running project is drawn, with the path up to the root.
  expect(keptIds).toContain("project:lead-a");
  expect(keptIds).toContain("lead-a");
  expect(keptIds).toContain("boss");
  expect(keptIds).toContain("hermes");
  // The idle project is not drawn.
  expect(keptIds).not.toContain("project:lead-b");
  expect(keptIds).not.toContain("lead-b");
  // Departments are never drawn on the console org.
  expect(keptIds).not.toContain("admin");
  expect(keptIds).not.toContain("strategy");
  expect(keptIds).not.toContain("qa");
  // The project node hangs under the CEO once its department is gone.
  expect(kept.nodes.find((node) => node.id === "project:lead-a")?.parent_id)
    .toBe("hermes");
});

it("console org hides a paused project even when it has tasks", () => {
  const { nodes: baseNodes, edges: baseEdges } = projectLayerOrg();
  const pausedA = projectRow("a");
  pausedA.status = "paused";
  pausedA.task_counts = { active: 1, paused: 1, terminal: 0, total: 2 };
  const { nodes, edges } = buildProjectOrg(baseNodes, baseEdges, [pausedA]);
  const kept = filterConsoleOrg(
    nodes,
    edges,
    { "lead-a": 1 },
    new Set(["admin", "strategy", "qa"]),
    [pausedA],
  );
  const keptIds = kept.nodes.map((node) => node.id);
  expect(keptIds).not.toContain("project:lead-a");
  expect(keptIds).not.toContain("lead-a");
  expect(keptIds).toContain("hermes");
});

it("console org is just the decision layer when nothing runs", () => {
  const { nodes: baseNodes, edges: baseEdges } = projectLayerOrg();
  const idleA = projectRow("a");
  const { nodes, edges } = buildProjectOrg(baseNodes, baseEdges, [idleA]);
  const kept = filterConsoleOrg(
    nodes,
    edges,
    {},
    new Set(["admin", "strategy", "qa"]),
    [idleA],
  );
  expect(kept.nodes.map((node) => node.id).sort()).toEqual(
    ["boss", "hermes"].sort(),
  );
});

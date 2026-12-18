import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ProjectsView } from "./ProjectsView";
import type { Agent, Project } from "../types";

const APPS: Agent[] = [
  {
    id: "claude",
    name: "Claude Code",
    kind: "agent",
    protocol: "a2a",
    endpoint: "http://127.0.0.1:9901/claude",
    parent_id: null,
    status: "online",
    last_seen_at: null,
    active_tasks: 0,
  },
  {
    id: "dsh",
    name: "DeepSeek Harness",
    kind: "agent",
    protocol: "a2a",
    endpoint: "http://127.0.0.1:9902/dsh",
    parent_id: "lead-a",
    status: "online",
    last_seen_at: null,
    active_tasks: 0,
  },
  {
    id: "codex",
    name: "Codex",
    kind: "agent",
    protocol: "a2a",
    endpoint: "http://127.0.0.1:9902/codex",
    parent_id: "lead-b",
    status: "online",
    last_seen_at: null,
    active_tasks: 0,
  },
];

function makeProject(overrides: Partial<Project> = {}): Project {
  return {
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
      {
        id: "lead-a",
        name: "项目负责人 A",
        role: "lead",
        dynamic: false,
        agent_id: "claude",
        agent_name: "Claude Code",
      },
      {
        id: "consultant-a",
        name: "咨询官 · 项目 A",
        role: "consultant",
        dynamic: false,
        agent_id: "claude",
        agent_name: "Claude Code",
      },
      {
        id: "verifier-a",
        name: "核验员 · 项目 A",
        role: "verifier",
        dynamic: false,
        agent_id: "claude",
        agent_name: "Claude Code",
      },
      {
        id: "executor-p8x",
        name: "资料员",
        role: "executor",
        dynamic: true,
        agent_id: "dsh",
        agent_name: "DeepSeek Harness",
      },
    ],
    executors: [
      {
        id: "executor-p8x",
        name: "资料员",
        role: "executor",
        dynamic: true,
        agent_id: "dsh",
        agent_name: "DeepSeek Harness",
      },
    ],
    task_counts: { active: 2, paused: 0, terminal: 5, total: 7 },
    ...overrides,
  };
}

function baseProps(projects: Project[]) {
  return {
    projects,
    agents: APPS,
    onPause: vi.fn(),
    onResume: vi.fn(),
    onCancel: vi.fn(),
    onRestart: vi.fn(),
    onOpenPosition: vi.fn(),
    onBindAgent: vi.fn(),
    onCreateExecutor: vi.fn(),
    busyId: null as string | null,
    savingPositionId: null as string | null,
    actionError: null as string | null,
    executorError: null as { projectId: string; message: string } | null,
    onSaveMandate: vi.fn(),
    mandateError: null as { projectId: string; message: string } | null,
  };
}

describe("ProjectsView", () => {
  it("lists projects as top-to-bottom cards with their team", () => {
    const props = baseProps([makeProject()]);
    render(<ProjectsView {...props} />);
    const card = screen.getByRole("article", { name: /项目 A/ });
    expect(within(card).getByText("项目负责人 A")).toBeInTheDocument();
    expect(within(card).getByText("咨询官 · 项目 A")).toBeInTheDocument();
    expect(within(card).getByText("核验员 · 项目 A")).toBeInTheDocument();
    expect(within(card).getByText("资料员")).toBeInTheDocument();
    expect(within(card).getByText(/进行中 2/)).toBeInTheDocument();
  });

  it("labels the lead's executor agents 执行 Agent", () => {
    const props = baseProps([makeProject()]);
    render(<ProjectsView {...props} />);
    const card = screen.getByRole("article", { name: /项目 A/ });
    expect(within(card).getByText("执行 Agent")).toBeInTheDocument();
    // The application pool is not a member: nothing is called 执行者.
    expect(within(card).queryByText("执行者")).toBeNull();
    expect(within(card).queryByText("DeepSeek Harness")).toBeNull();
  });

  it("opens the settings of a project when its card is clicked", () => {
    const props = baseProps([makeProject()]);
    render(<ProjectsView {...props} />);
    expect(screen.queryByLabelText("项目 A 设置")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "展开 项目 A" }));
    expect(screen.getByLabelText("项目 A 设置")).toBeInTheDocument();
    // Clicking again collapses it.
    fireEvent.click(screen.getByRole("button", { name: "收起 项目 A" }));
    expect(screen.queryByLabelText("项目 A 设置")).toBeNull();
  });

  it("shows an application-card picker with a 默认 option for every role", () => {
    const props = baseProps([makeProject()]);
    render(<ProjectsView {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "展开 项目 A" }));
    const panel = screen.getByLabelText("项目 A 设置");
    for (const label of ["负责人", "咨询官", "核验员", "执行 Agent"]) {
      expect(within(panel).getByText(label)).toBeInTheDocument();
    }
    // One 默认 card per position: lead, consultant, verifier, executor.
    expect(within(panel).getAllByRole("button", { name: /默认/ })).toHaveLength(
      4,
    );
    // Every bindable application appears as a card in each picker, so the
    // lead picker alone offers all three apps.
    const leadPicker = within(panel).getByLabelText("负责人 应用");
    expect(within(leadPicker).getByRole("button", { name: "Claude Code" }))
      .toBeInTheDocument();
    expect(within(leadPicker).getByRole("button", { name: "DeepSeek Harness" }))
      .toBeInTheDocument();
    expect(within(leadPicker).getByRole("button", { name: "Codex" }))
      .toBeInTheDocument();
  });

  it("marks the bound application as the current choice", () => {
    const props = baseProps([makeProject()]);
    render(<ProjectsView {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "展开 项目 A" }));
    const panel = screen.getByLabelText("项目 A 设置");
    const leadPicker = within(panel).getByLabelText("负责人 应用");
    expect(
      within(leadPicker).getByRole("button", { name: "Claude Code" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(
      within(leadPicker).getByRole("button", { name: "Codex" }),
    ).toHaveAttribute("aria-pressed", "false");
    const executorPicker = within(panel).getByLabelText("执行 Agent 应用");
    expect(
      within(executorPicker).getByRole("button", { name: "DeepSeek Harness" }),
    ).toHaveAttribute("aria-pressed", "true");
  });

  it("binds an explicit application through onBindAgent", () => {
    const props = baseProps([makeProject()]);
    render(<ProjectsView {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "展开 项目 A" }));
    const panel = screen.getByLabelText("项目 A 设置");
    const leadPicker = within(panel).getByLabelText("负责人 应用");
    fireEvent.click(
      within(leadPicker).getByRole("button", { name: "DeepSeek Harness" }),
    );
    expect(props.onBindAgent).toHaveBeenCalledWith("lead-a", "dsh");
  });

  it("returns a position to its configured default through onBindAgent", () => {
    const props = baseProps([makeProject()]);
    render(<ProjectsView {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "展开 项目 A" }));
    const panel = screen.getByLabelText("项目 A 设置");
    const verifierPicker = within(panel).getByLabelText("核验员 应用");
    fireEvent.click(within(verifierPicker).getByRole("button", { name: /默认/ }));
    expect(props.onBindAgent).toHaveBeenCalledWith("verifier-a", null);
  });

  it("offers a way to add an executor when the project has none", () => {
    const props = baseProps([
      makeProject({ members: makeProject().members.slice(0, 3), executors: [] }),
    ]);
    render(<ProjectsView {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "展开 项目 A" }));
    const panel = screen.getByLabelText("项目 A 设置");
    expect(within(panel).getByText(/还没有执行 Agent/)).toBeInTheDocument();
    expect(
      within(panel).getByRole("button", { name: "新建执行 Agent" }),
    ).toBeInTheDocument();
  });

  it("creates an executor from the name and purpose fields", () => {
    const props = baseProps([makeProject()]);
    render(<ProjectsView {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "展开 项目 A" }));
    const panel = screen.getByLabelText("项目 A 设置");
    fireEvent.change(within(panel).getByLabelText("执行 Agent 名称"), {
      target: { value: "资料员" },
    });
    fireEvent.change(within(panel).getByLabelText("执行 Agent 职责"), {
      target: { value: "找资料" },
    });
    fireEvent.click(within(panel).getByRole("button", { name: "新建执行 Agent" }));
    expect(props.onCreateExecutor).toHaveBeenCalledWith(
      "project-a",
      "资料员",
      "找资料",
    );
  });

  it("keeps 新建执行 Agent disabled until a name is typed", () => {
    const props = baseProps([makeProject()]);
    render(<ProjectsView {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "展开 项目 A" }));
    const panel = screen.getByLabelText("项目 A 设置");
    expect(
      within(panel).getByRole("button", { name: "新建执行 Agent" }),
    ).toBeDisabled();
  });

  it("reports a failed executor creation in the panel", () => {
    const props = baseProps([makeProject()]);
    props.executorError = {
      projectId: "project-a",
      message: "同名执行 Agent 已存在。",
    };
    render(<ProjectsView {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "展开 项目 A" }));
    const panel = screen.getByLabelText("项目 A 设置");
    expect(within(panel).getByRole("alert")).toHaveTextContent(
      "同名执行 Agent 已存在",
    );
  });

  it("shows 进行 for an active project and offers 暂停 and 取消", () => {
    const props = baseProps([makeProject()]);
    render(<ProjectsView {...props} />);
    const card = screen.getByRole("article", { name: /项目 A/ });
    expect(within(card).getByText("进行")).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: "暂停" }));
    expect(props.onPause).toHaveBeenCalledWith("project-a");
    fireEvent.click(within(card).getByRole("button", { name: "取消" }));
    expect(props.onCancel).toHaveBeenCalledWith("project-a");
  });

  it("shows 停止 and offers 继续 and 取消 for a paused project", () => {
    const props = baseProps([makeProject({ status: "paused" })]);
    render(<ProjectsView {...props} />);
    const card = screen.getByRole("article", { name: /项目 A/ });
    expect(within(card).getByText("停止")).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: "继续" }));
    expect(props.onResume).toHaveBeenCalledWith("project-a");
    expect(
      within(card).getByRole("button", { name: "取消" }),
    ).toBeInTheDocument();
  });

  it("offers 重新开始 for a canceled project", () => {
    const props = baseProps([makeProject({ status: "canceled" })]);
    render(<ProjectsView {...props} />);
    const card = screen.getByRole("article", { name: /项目 A/ });
    expect(within(card).getByText("停止")).toBeInTheDocument();
    expect(
      within(card).queryByRole("button", { name: "暂停" }),
    ).toBeNull();
    fireEvent.click(within(card).getByRole("button", { name: "重新开始" }));
    expect(props.onRestart).toHaveBeenCalledWith("project-a");
  });

  it("disables the actions of the project being acted on", () => {
    const props = baseProps([makeProject()]);
    props.busyId = "project-a";
    render(<ProjectsView {...props} />);
    const card = screen.getByRole("article", { name: /项目 A/ });
    expect(within(card).getByRole("button", { name: "暂停" })).toBeDisabled();
    expect(within(card).getByRole("button", { name: "取消" })).toBeDisabled();
  });

  it("disables the application cards of a binding being saved", () => {
    const props = baseProps([makeProject()]);
    props.savingPositionId = "lead-a";
    render(<ProjectsView {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "展开 项目 A" }));
    const panel = screen.getByLabelText("项目 A 设置");
    const leadPicker = within(panel).getByLabelText("负责人 应用");
    expect(
      within(leadPicker).getByRole("button", { name: "Codex" }),
    ).toBeDisabled();
    // Other positions stay usable while this one saves.
    const verifierPicker = within(panel).getByLabelText("核验员 应用");
    expect(
      within(verifierPicker).getByRole("button", { name: "Codex" }),
    ).not.toBeDisabled();
  });

  it("reports an action error above the cards", () => {
    const props = baseProps([makeProject()]);
    props.actionError = "项目当前是 canceled，不能这样操作。";
    render(<ProjectsView {...props} />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "项目当前是 canceled",
    );
  });

  it("opens a member's position conversation when its name is clicked", () => {
    const props = baseProps([makeProject()]);
    render(<ProjectsView {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "项目负责人 A" }));
    expect(props.onOpenPosition).toHaveBeenCalledWith("lead-a");
    fireEvent.click(screen.getByRole("button", { name: "资料员" }));
    expect(props.onOpenPosition).toHaveBeenCalledWith("executor-p8x");
  });

  it("states when there are no projects", () => {
    render(<ProjectsView {...baseProps([])} />);
    expect(screen.getByText("暂无项目。")).toBeInTheDocument();
  });

  it("marks a project without a 立项书 as 待立项", () => {
    const props = baseProps([makeProject({ mandated: false })]);
    render(<ProjectsView {...props} />);
    const card = screen.getByRole("article", { name: /项目 A/ });
    expect(within(card).getByText("待立项")).toBeInTheDocument();
  });

  it("does not mark a mandated project as 待立项", () => {
    const props = baseProps([
      makeProject({
        mandated: true,
        goal: "整理资料",
        reason: "老板要看",
        kpi: "三份报告",
        acceptance_criteria: "齐全",
      }),
    ]);
    render(<ProjectsView {...props} />);
    const card = screen.getByRole("article", { name: /项目 A/ });
    expect(within(card).queryByText("待立项")).toBeNull();
  });

  it("prefills the mandate form and saves the four parts", () => {
    const props = baseProps([
      makeProject({
        mandated: true,
        goal: "整理资料",
        reason: "老板要看",
        kpi: "三份报告",
        acceptance_criteria: "齐全",
      }),
    ]);
    render(<ProjectsView {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "展开 项目 A" }));
    const panel = screen.getByLabelText("项目 A 设置");
    const form = within(panel).getByLabelText("项目 A 立项书");
    expect(
      (within(form).getByLabelText("目标") as HTMLInputElement).value,
    ).toBe("整理资料");
    fireEvent.change(within(form).getByLabelText("KPI"), {
      target: { value: "四份报告" },
    });
    fireEvent.click(within(form).getByRole("button", { name: "保存立项书" }));
    expect(props.onSaveMandate).toHaveBeenCalledWith("project-a", {
      goal: "整理资料",
      reason: "老板要看",
      kpi: "四份报告",
      acceptance_criteria: "齐全",
    });
  });

  it("keeps 保存立项书 disabled until all four parts are filled", () => {
    const props = baseProps([makeProject({ mandated: false })]);
    render(<ProjectsView {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "展开 项目 A" }));
    const form = within(screen.getByLabelText("项目 A 设置")).getByLabelText(
      "项目 A 立项书",
    );
    expect(within(form).getByRole("button", { name: "保存立项书" })).toBeDisabled();
  });

  it("reports a failed mandate save in the panel", () => {
    const props = baseProps([makeProject()]);
    props.mandateError = {
      projectId: "project-a",
      message: "立项书四项都要填：目标、原因、KPI、验收标准。",
    };
    render(<ProjectsView {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "展开 项目 A" }));
    const form = within(screen.getByLabelText("项目 A 设置")).getByLabelText(
      "项目 A 立项书",
    );
    expect(within(form).getByRole("alert")).toHaveTextContent("四项都要填");
  });
});

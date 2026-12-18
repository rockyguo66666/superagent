import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { fetchJSON, patchJSON, postJSON, subscribeEvents } from "./api";
import type { SseStatus } from "./api";
import { AgentConnections } from "./components/AgentConnections";
import { ConsoleView } from "./components/ConsoleView";
import type { ConsoleFocus } from "./components/ConsoleView";
import { NewTaskForm, isEligibleAssignee } from "./components/NewTaskForm";
import type { NewTaskInput } from "./components/NewTaskForm";
import { PositionChat } from "./components/PositionChat";
import { ProjectsView } from "./components/ProjectsView";
import { TaskBoard } from "./components/TaskBoard";
import { TaskDetail } from "./components/TaskDetail";
import type { SubtaskInput } from "./components/TaskDetail";
import type {
  Agent,
  OrgResponse,
  Permission,
  PlanSubtasksResult,
  Position,
  PositionTree,
  Project,
  ProjectMandateValues,
  ProjectMember,
  SystemInfo,
  Task,
  TaskDetail as TaskDetailData,
  TaskState,
} from "./types";

const PEER_STATUS_LABELS: Record<string, string> = {
  online: "在线",
  offline: "离线",
  degraded: "异常",
  unknown: "未知",
};

const SSE_STATUS_LABELS: Record<SseStatus, string> = {
  connecting: "连接中",
  online: "在线",
  reconnecting: "重连中",
};

// Whole-page zoom: ctrl/cmd + wheel, or the topbar − / % / + buttons.
const PAGE_ZOOM_KEY = "superagent.page.zoom";
const PAGE_ZOOM_MIN = 0.5;
const PAGE_ZOOM_MAX = 2;
const PAGE_ZOOM_STEP = 0.1;

function clampPageZoom(value: number): number {
  const clamped = Math.min(PAGE_ZOOM_MAX, Math.max(PAGE_ZOOM_MIN, value));
  // One decimal keeps 1 + 0.1 from drifting to 1.1000000000000001.
  return Math.round(clamped * 10) / 10;
}

function loadPageZoom(): number {
  try {
    const raw = window.localStorage.getItem(PAGE_ZOOM_KEY);
    if (raw === null) {
      return 1;
    }
    const parsed = Number(raw);
    return Number.isFinite(parsed) ? clampPageZoom(parsed) : 1;
  } catch {
    return 1;
  }
}

function errorMessage(cause: unknown): string {
  return cause instanceof Error ? cause.message : String(cause);
}

function taskListPath(assigneeId: string | null): string {
  return assigneeId === null
    ? "/api/tasks"
    : `/api/tasks?assignee_id=${encodeURIComponent(assigneeId)}`;
}

export default function App() {
  const [view, setView] = useState<
    | "console"
    | "approvals"
    | "projects"
    | "tasks"
    | "position"
    | "connections"
  >("console");
  const [org, setOrg] = useState<OrgResponse | null>(null);
  const [tree, setTree] = useState<PositionTree | null>(null);
  const [pageZoom, setPageZoom] = useState<number>(loadPageZoom);
  const [positionAgents, setPositionAgents] = useState<Agent[]>([]);
  const [savingPositionId, setSavingPositionId] = useState<string | null>(null);
  // The dispatch pool: real executors a task can be assigned to. Positions
  // and departments are org structure, not assignees.
  const [assignableAgents, setAssignableAgents] = useState<Agent[]>([]);
  const [positionAgentsError, setPositionAgentsError] = useState<string | null>(
    null,
  );
  const [positionsError, setPositionsError] = useState<string | null>(null);
  const [selectedPositionId, setSelectedPositionId] = useState<string | null>(
    null,
  );
  const [positionEventToken, setPositionEventToken] = useState(0);
  const [permissions, setPermissions] = useState<Permission[]>([]);
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectsError, setProjectsError] = useState<string | null>(null);
  const [busyProjectId, setBusyProjectId] = useState<string | null>(null);
  const [projectActionError, setProjectActionError] = useState<string | null>(
    null,
  );
  const [executorError, setExecutorError] = useState<{
    projectId: string;
    message: string;
  } | null>(null);
  const [mandateError, setMandateError] = useState<{
    projectId: string;
    message: string;
  } | null>(null);
  const [orgError, setOrgError] = useState<string | null>(null);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [tasksLoading, setTasksLoading] = useState(true);
  const [tasksError, setTasksError] = useState<string | null>(null);
  const [assigneeFilter, setAssigneeFilter] = useState<string | null>(null);
  const [stateFilter, setStateFilter] = useState<TaskState | "all">("all");
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [detail, setDetail] = useState<TaskDetailData | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [discovering, setDiscovering] = useState(false);
  const [discoverError, setDiscoverError] = useState<string | null>(null);
  const [system, setSystem] = useState<SystemInfo | null>(null);
  const [sseStatus, setSseStatus] = useState<SseStatus>("connecting");
  const [consoleDetails, setConsoleDetails] = useState<
    Record<string, TaskDetailData>
  >({});
  const [busyTaskId, setBusyTaskId] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const assigneeFilterRef = useRef<string | null>(null);
  const selectedTaskIdRef = useRef<string | null>(null);
  const selectedPositionIdRef = useRef<string | null>(null);
  const tasksRequestSeq = useRef(0);
  const detailRequestSeq = useRef(0);
  const systemRequestSeq = useRef(0);
  const consoleDetailRequests = useRef<Set<string>>(new Set());

  const loadOrg = useCallback(async (): Promise<void> => {
    try {
      const response = await fetchJSON<OrgResponse>("/api/org");
      setOrg(response);
      setOrgError(null);
    } catch (cause) {
      setOrgError(errorMessage(cause));
    }
  }, []);

  useEffect(() => {
    void loadOrg();
  }, [loadOrg]);

  const loadTree = useCallback(async (): Promise<void> => {
    try {
      const response = await fetchJSON<PositionTree>("/api/position-tree");
      setTree(response);
      setPositionsError(null);
    } catch (cause) {
      setPositionsError(errorMessage(cause));
    }
  }, []);

  const loadPositionAgents = useCallback(async (): Promise<void> => {
    try {
      const response = await fetchJSON<Agent[]>("/api/position-agents");
      setPositionAgents(response);
      setPositionAgentsError(null);
    } catch (cause) {
      // The position selector falls back to the current binding; the
      // connections view reports why the application pool is missing.
      setPositionAgentsError(errorMessage(cause));
    }
  }, []);

  const loadAssignableAgents = useCallback(async (): Promise<void> => {
    try {
      const response = await fetchJSON<Agent[]>("/api/assignable-agents");
      setAssignableAgents(response);
    } catch {
      // The task form reports an empty pool itself; the org chart and the
      // top-bar peer list keep working from /api/org.
      setAssignableAgents([]);
    }
  }, []);

  const loadPermissions = useCallback(async (): Promise<void> => {
    try {
      const response = await fetchJSON<Permission[]>("/api/permissions");
      setPermissions(response);
    } catch {
      // The L2 section is best-effort: the next event retries it.
    }
  }, []);

  const loadProjects = useCallback(async (): Promise<void> => {
    try {
      const response = await fetchJSON<Project[]>("/api/projects");
      setProjects(response);
      setProjectsError(null);
    } catch (cause) {
      setProjectsError(errorMessage(cause));
    }
  }, []);

  useEffect(() => {
    void loadTree();
    void loadPositionAgents();
    void loadPermissions();
    void loadAssignableAgents();
    void loadProjects();
  }, [
    loadTree,
    loadPositionAgents,
    loadPermissions,
    loadAssignableAgents,
    loadProjects,
  ]);

  const loadSystem = useCallback(async (): Promise<void> => {
    // Operational stats are best-effort; a failure keeps the last snapshot.
    // The sequence guard stops a slow older response from overwriting a
    // newer snapshot.
    const requestId = ++systemRequestSeq.current;
    try {
      const response = await fetchJSON<SystemInfo>("/api/system");
      if (requestId !== systemRequestSeq.current) {
        return;
      }
      setSystem(response);
    } catch {
      // Silent by design: the dashboard must not block on this call.
    }
  }, []);

  useEffect(() => {
    void loadSystem();
    const timer = window.setInterval(() => void loadSystem(), 30_000);
    return () => window.clearInterval(timer);
  }, [loadSystem]);

  useEffect(() => {
    let active = true;
    const filter = assigneeFilter;
    const requestId = ++tasksRequestSeq.current;
    setTasksLoading(true);
    fetchJSON<Task[]>(taskListPath(filter))
      .then((response) => {
        if (
          !active ||
          requestId !== tasksRequestSeq.current ||
          assigneeFilterRef.current !== filter
        ) {
          return;
        }
        setTasks(response);
        setTasksError(null);
      })
      .catch((cause: unknown) => {
        if (
          !active ||
          requestId !== tasksRequestSeq.current ||
          assigneeFilterRef.current !== filter
        ) {
          return;
        }
        setTasksError(errorMessage(cause));
      })
      .finally(() => {
        if (!active || requestId !== tasksRequestSeq.current) {
          return;
        }
        setTasksLoading(false);
      });
    return () => {
      active = false;
    };
  }, [assigneeFilter]);

  const loadTasks = useCallback(async (): Promise<void> => {
    const filter = assigneeFilterRef.current;
    const requestId = ++tasksRequestSeq.current;
    try {
      const response = await fetchJSON<Task[]>(taskListPath(filter));
      if (
        requestId !== tasksRequestSeq.current ||
        assigneeFilterRef.current !== filter
      ) {
        return;
      }
      setTasks(response);
      setTasksError(null);
    } catch (cause) {
      if (
        requestId !== tasksRequestSeq.current ||
        assigneeFilterRef.current !== filter
      ) {
        return;
      }
      setTasksError(errorMessage(cause));
    } finally {
      if (
        requestId === tasksRequestSeq.current &&
        assigneeFilterRef.current === filter
      ) {
        setTasksLoading(false);
      }
    }
  }, []);

  const loadDetail = useCallback(async (taskId: string): Promise<void> => {
    // A refresh for a task that is no longer selected must not clear the
    // newer selection's state or supersede its in-flight request.
    if (selectedTaskIdRef.current !== taskId) {
      return;
    }
    const requestId = ++detailRequestSeq.current;
    setDetailError(null);
    try {
      const response = await fetchJSON<TaskDetailData>(
        `/api/tasks/${encodeURIComponent(taskId)}`,
      );
      if (
        requestId !== detailRequestSeq.current ||
        selectedTaskIdRef.current !== taskId
      ) {
        return;
      }
      setDetail(response);
    } catch (cause) {
      if (
        requestId !== detailRequestSeq.current ||
        selectedTaskIdRef.current !== taskId
      ) {
        return;
      }
      setDetailError(errorMessage(cause));
    }
  }, []);

  useEffect(() => {
    if (selectedTaskId === null) {
      detailRequestSeq.current += 1;
      setDetail(null);
      setDetailError(null);
      return;
    }
    void loadDetail(selectedTaskId);
  }, [selectedTaskId, loadDetail]);

  useEffect(() => {
    // The console needs the latest agent message for every pending approval.
    // Fetch at most five at a time and never retry a failed task until the
    // task list changes; failures stay silent by design.
    const candidates = tasks
      .filter(
        (task) =>
          task.state === "input_required" &&
          consoleDetails[task.id] === undefined &&
          !consoleDetailRequests.current.has(task.id),
      )
      .slice(0, 5);
    if (candidates.length === 0) {
      return;
    }
    for (const task of candidates) {
      consoleDetailRequests.current.add(task.id);
    }
    void Promise.allSettled(
      candidates.map(async (task) => {
        try {
          const response = await fetchJSON<TaskDetailData>(
            `/api/tasks/${encodeURIComponent(task.id)}`,
          );
          setConsoleDetails((previous) =>
            previous[task.id] === undefined
              ? { ...previous, [task.id]: response }
              : previous,
          );
        } catch {
          // Silent: the card falls back to a placeholder question.
        } finally {
          consoleDetailRequests.current.delete(task.id);
        }
      }),
    );
  }, [tasks, consoleDetails]);

  useEffect(() => {
    return subscribeEvents(
      (event) => {
        if (event.type === "task.updated") {
          void loadTasks();
          void loadSystem();
          const openTaskId = selectedTaskIdRef.current;
          if (openTaskId !== null) {
            void loadDetail(openTaskId);
          }
        } else if (event.type === "agent.updated") {
          void loadOrg();
          void loadPositionAgents();
          void loadAssignableAgents();
        } else if (event.type === "position.updated") {
          void loadTree();
          // A turn may have just raised a permission request.
          void loadPermissions();
          const data = event.data as { position_id?: unknown } | undefined;
          if (
            typeof data?.position_id === "string" &&
            data.position_id === selectedPositionIdRef.current
          ) {
            setPositionEventToken((value) => value + 1);
          }
        } else if (event.type === "permission.updated") {
          void loadPermissions();
          setPositionEventToken((value) => value + 1);
        } else if (event.type === "project.updated") {
          // A project action or a lead-created executor changed the cards.
          void loadProjects();
          void loadOrg();
          void loadPositionAgents();
        }
      },
      setSseStatus,
    );
  }, [
    loadOrg,
    loadTree,
    loadPositionAgents,
    loadAssignableAgents,
    loadPermissions,
    loadProjects,
    loadTasks,
    loadDetail,
    loadSystem,
  ]);

  // Ctrl/Cmd + wheel (and trackpad pinch, which browsers report as a
  // ctrl+wheel) zooms the whole page. A plain wheel is left alone so normal
  // scrolling keeps working.
  useEffect(() => {
    function onWheel(event: WheelEvent): void {
      if (!event.ctrlKey && !event.metaKey) {
        return;
      }
      event.preventDefault();
      const direction = event.deltaY < 0 ? 1 : event.deltaY > 0 ? -1 : 0;
      if (direction === 0) {
        return;
      }
      setPageZoom((previous) =>
        clampPageZoom(previous + direction * PAGE_ZOOM_STEP),
      );
    }
    window.addEventListener("wheel", onWheel, { passive: false });
    return () => window.removeEventListener("wheel", onWheel);
  }, []);

  useEffect(() => {
    try {
      window.localStorage.setItem(PAGE_ZOOM_KEY, String(pageZoom));
    } catch {
      // Storage can be unavailable; zoom still works for this page load.
    }
  }, [pageZoom]);

  function selectTask(taskId: string | null): void {
    selectedTaskIdRef.current = taskId;
    setSelectedTaskId(taskId);
    setDetail(null);
    setDetailError(null);
  }

  function selectAssignee(filter: string | null): void {
    assigneeFilterRef.current = filter;
    setAssigneeFilter(filter);
    selectTask(null);
  }

  function handleSelectAgent(agentId: string): void {
    selectAssignee(agentId);
    setView("tasks");
  }

  function handleSelectPosition(positionId: string): void {
    selectedPositionIdRef.current = positionId;
    setSelectedPositionId(positionId);
    setView("position");
  }

  /** Replace one position's live status wherever it sits in the tree. */
  function updatePosition(updated: Position): void {
    setTree((previous) => {
      if (previous === null) {
        return previous;
      }
      const replace = (position: Position): Position =>
        position.id === updated.id ? updated : position;
      return {
        standalone: previous.standalone.map(replace),
        departments: previous.departments.map((department) => ({
          ...department,
          positions: department.positions.map(replace),
        })),
      };
    });
  }

  function clearAssigneeFilter(): void {
    selectAssignee(null);
  }

  function handleSelectTask(taskId: string): void {
    setView("tasks");
    if (taskId === selectedTaskIdRef.current) {
      return;
    }
    selectTask(taskId);
  }

  async function handleTaskAction(
    taskId: string,
    action: "pause" | "resume" | "abandon",
  ): Promise<void> {
    setBusyTaskId(taskId);
    setActionError(null);
    try {
      await postJSON<Task>(
        `/api/tasks/${encodeURIComponent(taskId)}/${action}`,
        {},
      );
      await loadTasks();
      setConsoleDetails((previous) => {
        if (previous[taskId] === undefined) {
          return previous;
        }
        const next = { ...previous };
        delete next[taskId];
        return next;
      });
      void loadSystem();
      if (selectedTaskIdRef.current === taskId) {
        await loadDetail(taskId);
      }
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyTaskId(null);
    }
  }

  async function handleProjectAction(
    projectId: string,
    action: "pause" | "resume" | "cancel" | "restart",
  ): Promise<void> {
    setBusyProjectId(projectId);
    setProjectActionError(null);
    try {
      await postJSON<Project>(
        `/api/projects/${encodeURIComponent(projectId)}/${action}`,
        {},
      );
      await loadProjects();
      // The action also moved this project's tasks; refresh every task view.
      await loadTasks();
      void loadSystem();
    } catch (cause) {
      setProjectActionError(errorMessage(cause));
    } finally {
      setBusyProjectId(null);
    }
  }

  async function handleCreateExecutor(
    projectId: string,
    name: string,
    purpose: string,
  ): Promise<void> {
    setExecutorError(null);
    try {
      await postJSON<ProjectMember>(
        `/api/projects/${encodeURIComponent(projectId)}/executors`,
        { name, purpose },
      );
      await loadProjects();
      await loadOrg();
    } catch (cause) {
      setExecutorError({ projectId, message: errorMessage(cause) });
    }
  }

  async function handleSaveMandate(
    projectId: string,
    values: ProjectMandateValues,
  ): Promise<void> {
    setMandateError(null);
    try {
      await patchJSON<Project>(
        `/api/projects/${encodeURIComponent(projectId)}/mandate`,
        values,
      );
      await loadProjects();
    } catch (cause) {
      setMandateError({ projectId, message: errorMessage(cause) });
    }
  }

  async function handleBindAgent(
    positionId: string,
    agentId: string | null,
  ): Promise<void> {
    setSavingPositionId(positionId);
    setProjectActionError(null);
    try {
      await patchJSON<Position>(
        `/api/positions/${encodeURIComponent(positionId)}/agent`,
        agentId === null ? { use_default: true } : { agent_id: agentId },
      );
      await loadProjects();
      await loadOrg();
    } catch (cause) {
      setProjectActionError(errorMessage(cause));
    } finally {
      setSavingPositionId(null);
    }
  }

  async function handleApprove(taskId: string, text: string): Promise<void> {
    setBusyTaskId(taskId);
    setActionError(null);
    try {
      await postJSON<{ ok: boolean }>(
        `/api/tasks/${encodeURIComponent(taskId)}/messages`,
        { text },
      );
      await loadTasks();
      setConsoleDetails((previous) => {
        if (previous[taskId] === undefined) {
          return previous;
        }
        const next = { ...previous };
        delete next[taskId];
        return next;
      });
      void loadSystem();
      if (selectedTaskIdRef.current === taskId) {
        await loadDetail(taskId);
      }
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyTaskId(null);
    }
  }

  async function handleDecidePermission(
    permissionId: string,
    approve: boolean,
    note?: string,
  ): Promise<void> {
    setActionError(null);
    try {
      const body: { approve: boolean; note?: string } = { approve };
      if (note !== undefined && note !== "") {
        body.note = note;
      }
      await postJSON<Permission>(
        `/api/permissions/${encodeURIComponent(permissionId)}/decision`,
        body,
      );
      await loadPermissions();
    } catch (cause) {
      setActionError(errorMessage(cause));
    }
  }

  async function handleResendPermission(
    permissionId: string,
  ): Promise<void> {
    setActionError(null);
    try {
      await postJSON<Permission>(
        `/api/permissions/${encodeURIComponent(permissionId)}/decision`,
        { approve: true, resend: true },
      );
      await loadPermissions();
    } catch (cause) {
      setActionError(errorMessage(cause));
    }
  }

  async function handleCreate(input: NewTaskInput): Promise<void> {
    const created = await postJSON<Task>("/api/tasks", input);
    await loadTasks();
    selectTask(created.id);
  }

  async function handleFollowup(text: string): Promise<void> {
    if (detail === null) {
      return;
    }
    const taskId = detail.task.id;
    await postJSON<{ ok: boolean }>(
      `/api/tasks/${encodeURIComponent(taskId)}/messages`,
      { text },
    );
    await Promise.all([loadTasks(), loadDetail(taskId)]);
  }

  async function handleCancel(): Promise<void> {
    if (detail === null) {
      return;
    }
    const taskId = detail.task.id;
    // The cancel endpoint rejects paused tasks; abandoning is the terminal
    // action for a paused task, and it releases any lingering peer task.
    const action = detail.task.state === "paused" ? "abandon" : "cancel";
    await postJSON<unknown>(
      `/api/tasks/${encodeURIComponent(taskId)}/${action}`,
      {},
    );
    await Promise.all([loadTasks(), loadDetail(taskId)]);
  }

  async function handleCreateSubtask(
    parentId: string,
    input: SubtaskInput,
  ): Promise<void> {
    await postJSON<Task>(
      `/api/tasks/${encodeURIComponent(parentId)}/subtasks`,
      input,
    );
    await Promise.all([loadTasks(), loadDetail(parentId)]);
  }

  async function handlePlanSubtasks(
    parentId: string,
  ): Promise<PlanSubtasksResult> {
    const result = await postJSON<PlanSubtasksResult>(
      `/api/tasks/${encodeURIComponent(parentId)}/plan-subtasks`,
      {},
    );
    await Promise.all([loadTasks(), loadDetail(parentId)]);
    return result;
  }

  function handleDownloadArtifact(): void {
    // The same-origin anchor navigates to the backend download route, which
    // sets Content-Disposition and authenticates via the session cookie.
  }

  async function handleDiscover(): Promise<void> {
    if (org === null || discovering) {
      return;
    }
    const targets = assignableAgents.filter(isEligibleAssignee);
    setDiscovering(true);
    setDiscoverError(null);
    const results = await Promise.allSettled(
      targets.map((agent) =>
        postJSON<Record<string, unknown>>(
          `/api/agents/${encodeURIComponent(agent.id)}/discover`,
          {},
        ),
      ),
    );
    const failures = results.flatMap((result, index) =>
      result.status === "rejected"
        ? [`${targets[index].name}：${errorMessage(result.reason)}`]
        : [],
    );
    await Promise.all([loadOrg(), loadTasks()]);
    if (failures.length > 0) {
      setDiscoverError(`刷新发现失败：${failures.join("；")}`);
    }
    setDiscovering(false);
  }

  const activeTaskCounts: Record<string, number> = {};
  if (org) {
    for (const node of org.nodes) {
      activeTaskCounts[node.id] = node.active_tasks;
    }
  }
  // /api/system is refreshed on task events, so it is the fresher source for
  // deciding which branches belong in the task-driven org chart.
  for (const stat of system?.agents ?? []) {
    activeTaskCounts[stat.id] = stat.active_tasks ?? 0;
  }

  // Departments are structure, not activity: the chart keeps them (and the
  // positions under them) visible even when nothing is running.
  const departmentIds = new Set(
    (tree?.departments ?? []).map((department) => department.id),
  );
  const pendingInputCount = tasks.filter(
    (task) => task.state === "input_required",
  ).length;
  // The L2 entry covers both kinds of waiting: task questions and the
  // permission requests the conversations raise.
  const pendingPermissionCount = permissions.filter(
    (permission) =>
      permission.status === "pending" ||
      permission.continuation_state === "failed",
  ).length;
  const pendingApprovalCount = pendingInputCount + pendingPermissionCount;
  // 部门是职位但不可对话，AgentConnections 的「职位绑定」表要的是全部职位。
  const allPositions: Position[] =
    tree === null
      ? []
      : [
          ...tree.standalone,
          ...tree.departments.flatMap((department) => department.positions),
        ];
  const peers = assignableAgents.filter(isEligibleAssignee);
  const assigneeName =
    org?.nodes.find((node) => node.id === assigneeFilter)?.name ??
    assigneeFilter;
  const backendStatus =
    orgError !== null
      ? "后端：异常"
      : org === null
        ? "后端：连接中…"
        : "后端：正常";

  let detailContent: ReactNode;
  if (selectedTaskId === null) {
    detailContent = <p className="status-muted">请选择任务查看详情。</p>;
  } else if (detailError !== null) {
    detailContent = (
      <div className="error-bar" role="alert">
        加载任务详情失败：{detailError}
      </div>
    );
  } else if (detail === null) {
    detailContent = <p className="status-muted">正在加载任务详情…</p>;
  } else {
    detailContent = (
      <TaskDetail
        key={detail.task.id}
        detail={detail}
        agents={assignableAgents}
        edges={org?.edges ?? []}
        onFollowup={handleFollowup}
        onCancel={handleCancel}
        onDownloadArtifact={handleDownloadArtifact}
        onSelectTask={handleSelectTask}
        onCreateSubtask={handleCreateSubtask}
        onPlanSubtasks={handlePlanSubtasks}
      />
    );
  }

  const consoleFocus: ConsoleFocus | null =
    view === "console"
      ? "all"
      : view === "approvals"
        ? "approvals"
        : null;

  const renderConsole = (focus: ConsoleFocus): ReactNode => {
    if (org === null) {
      return orgError === null ? (
        <p className="status-muted">正在加载组织图…</p>
      ) : null;
    }
    return (
      <ConsoleView
        focus={focus}
        agents={org.nodes}
        edges={org.edges}
        tasks={tasks}
        system={system}
        details={consoleDetails}
        activeTaskCounts={activeTaskCounts}
        departmentIds={[...departmentIds]}
        projects={projects}
        permissions={permissions}
        busyTaskId={busyTaskId}
        actionError={actionError}
        onPause={(taskId) => {
          void handleTaskAction(taskId, "pause");
        }}
        onResume={(taskId) => {
          void handleTaskAction(taskId, "resume");
        }}
        onAbandon={(taskId) => {
          void handleTaskAction(taskId, "abandon");
        }}
        onApprove={(taskId, text) => {
          void handleApprove(taskId, text);
        }}
        onDecidePermission={(permissionId, approve, note) => {
          void handleDecidePermission(permissionId, approve, note);
        }}
        onResendPermission={(permissionId) => {
          void handleResendPermission(permissionId);
        }}
        onSelectTask={handleSelectTask}
        onSelectAgent={handleSelectAgent}
        onOpenTasks={() => setView("tasks")}
      />
    );
  };

  return (
    <div
      className="app"
      style={{
        zoom: pageZoom,
        // CSS zoom scales the computed layout size too, so compensate the
        // root box: at any zoom the page still fills the viewport.
        width: `${Math.round((100 / pageZoom) * 1000) / 1000}%`,
        height: `${Math.round((100 / pageZoom) * 1000) / 1000}%`,
      }}
    >
      <header className="topbar">
        <h1>SuperAgent</h1>
        <span
          className={
            orgError !== null ? "backend-status is-error" : "backend-status"
          }
        >
          {backendStatus}
        </span>
        <span className="system-stats">
          队列 {system?.queue_depth ?? "—"} · 执行中 {system?.in_flight ?? "—"}
        </span>
        <span
          className={`sse-status sse-status-${sseStatus}`}
          role="status"
          title="实时连接状态"
        >
          {SSE_STATUS_LABELS[sseStatus]}
        </span>
        <span className="peer-statuses">
          {peers.length === 0 ? (
            <span className="peer-status-muted">无 A2A 执行 Agent</span>
          ) : (
            peers.map((peer) => (
              <span
                key={peer.id}
                className={`peer-status peer-status-${peer.status}`}
              >
                {peer.name}：{PEER_STATUS_LABELS[peer.status] ?? "未知"}
              </span>
            ))
          )}
        </span>
        <button
          type="button"
          className="discover-button"
          disabled={org === null || discovering}
          onClick={() => void handleDiscover()}
        >
          {discovering ? "刷新中…" : "刷新发现"}
        </button>
        <div className="zoom-controls" role="group" aria-label="页面缩放">
          <button
            type="button"
            className="zoom-button"
            aria-label="缩小页面"
            disabled={pageZoom <= PAGE_ZOOM_MIN}
            onClick={() =>
              setPageZoom((previous) => clampPageZoom(previous - PAGE_ZOOM_STEP))
            }
          >
            −
          </button>
          <button
            type="button"
            className="zoom-button zoom-value"
            aria-label={`当前 ${Math.round(pageZoom * 100)}%，点击重置`}
            title="重置为 100%"
            onClick={() => setPageZoom(1)}
          >
            {Math.round(pageZoom * 100)}%
          </button>
          <button
            type="button"
            className="zoom-button"
            aria-label="放大页面"
            disabled={pageZoom >= PAGE_ZOOM_MAX}
            onClick={() =>
              setPageZoom((previous) => clampPageZoom(previous + PAGE_ZOOM_STEP))
            }
          >
            +
          </button>
        </div>
      </header>

      {orgError !== null && (
        <div className="error-bar" role="alert">
          加载组织图失败：{orgError}
        </div>
      )}
      {tasksError !== null && (
        <div className="error-bar" role="alert">
          加载任务失败：{tasksError}
        </div>
      )}
      {positionsError !== null && (
        <div className="error-bar" role="alert">
          加载职位失败：{positionsError}
        </div>
      )}
      {discoverError !== null && (
        <div className="error-bar" role="alert">
          {discoverError}
        </div>
      )}

      <div className="app-body">
        <nav className="sidebar" aria-label="主导航">
          <button
            type="button"
            className={
              view === "console" ? "nav-button active" : "nav-button"
            }
            onClick={() => setView("console")}
          >
            指挥台
          </button>
          <button
            type="button"
            className={
              view === "projects" ? "nav-button active" : "nav-button"
            }
            onClick={() => setView("projects")}
          >
            项目
            <span className="nav-count">{projects.length}</span>
          </button>
          <button
            type="button"
            className={
              view === "approvals" ? "nav-button active" : "nav-button"
            }
            onClick={() => setView("approvals")}
          >
            权限批复
            <span
              className={
                pendingApprovalCount > 0 ? "console-badge" : "nav-count"
              }
            >
              {pendingApprovalCount}
            </span>
          </button>
          <button
            type="button"
            className={
              view === "connections" ? "nav-button active" : "nav-button"
            }
            onClick={() => setView("connections")}
          >
            智能体应用连接
            <span className="nav-count">{positionAgents.length}</span>
          </button>
        </nav>
        <main className="main">
          {consoleFocus !== null ? (
            renderConsole(consoleFocus)
          ) : view === "projects" ? (
            projectsError !== null ? (
              <div className="error-bar" role="alert">
                加载项目失败：{projectsError}
              </div>
            ) : (
              <ProjectsView
                projects={projects}
                agents={positionAgents}
                busyId={busyProjectId}
                savingPositionId={savingPositionId}
                actionError={projectActionError}
                onPause={(projectId) => {
                  void handleProjectAction(projectId, "pause");
                }}
                onResume={(projectId) => {
                  void handleProjectAction(projectId, "resume");
                }}
                onCancel={(projectId) => {
                  void handleProjectAction(projectId, "cancel");
                }}
                onRestart={(projectId) => {
                  void handleProjectAction(projectId, "restart");
                }}
                onOpenPosition={handleSelectPosition}
                onBindAgent={(positionId, agentId) => {
                  void handleBindAgent(positionId, agentId);
                }}
                onCreateExecutor={(projectId, name, purpose) => {
                  void handleCreateExecutor(projectId, name, purpose);
                }}
                executorError={executorError}
                onSaveMandate={(projectId, values) => {
                  void handleSaveMandate(projectId, values);
                }}
                mandateError={mandateError}
              />
            )
          ) : view === "connections" ? (
            <AgentConnections
              agents={positionAgents}
              positions={allPositions}
              agentsError={positionAgentsError}
            />
          ) : view === "position" ? (
            selectedPositionId === null ? (
              <p className="status-muted">
                请从项目卡片点击成员名字，打开对应职位的对话。
              </p>
            ) : (
              <PositionChat
                key={selectedPositionId}
                positionId={selectedPositionId}
                agents={positionAgents}
                orgAgents={org?.nodes ?? []}
                refreshToken={positionEventToken}
                onPositionUpdated={updatePosition}
                onBackToProjects={() => setView("projects")}
              />
            )
          ) : (
            <div className="tasks-layout">
              <div className="tasks-column">
                <NewTaskForm
                  agents={assignableAgents}
                  origins={(tree?.departments ?? []).map((department) => ({
                    id: department.id,
                    name: department.name,
                  }))}
                  edges={org?.edges ?? []}
                  onCreate={handleCreate}
                />
                {assigneeFilter !== null && (
                  <div className="filter-chip">
                    <span>指派筛选：{assigneeName}</span>
                    <button
                      type="button"
                      className="filter-button"
                      onClick={clearAssigneeFilter}
                    >
                      清除筛选
                    </button>
                  </div>
                )}
                {tasksLoading ? (
                  <p className="status-muted">正在加载任务…</p>
                ) : tasksError !== null && tasks.length === 0 ? (
                  <p className="status-muted">任务列表加载失败。</p>
                ) : (
                  <TaskBoard
                    tasks={tasks}
                    filter={stateFilter}
                    onFilterChange={setStateFilter}
                    onSelect={handleSelectTask}
                  />
                )}
              </div>
              <aside className="detail-column">{detailContent}</aside>
            </div>
          )}
        </main>
      </div>
    </div>
  );
}

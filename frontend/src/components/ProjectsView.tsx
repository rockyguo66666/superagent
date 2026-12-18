import { useId, useState } from "react";
import type {
  Agent,
  Project,
  ProjectMandateValues,
  ProjectMember,
  ProjectStatus,
} from "../types";
import { isEligibleAssignee } from "./NewTaskForm";

interface ProjectsViewProps {
  projects: Project[];
  /** Applications a position may bind its conversation to. */
  agents: Agent[];
  /** Id of the project whose action is in flight; its buttons are disabled. */
  busyId?: string | null;
  /** Id of the position whose binding is being saved. */
  savingPositionId?: string | null;
  actionError?: string | null;
  onPause: (projectId: string) => void;
  onResume: (projectId: string) => void;
  onCancel: (projectId: string) => void;
  onRestart: (projectId: string) => void;
  /** Open the conversation of a member position. */
  onOpenPosition?: (positionId: string) => void;
  /**
   * Bind a position's conversation to an explicit application, or pass
   * ``null`` to return it to its configured default.
   */
  onBindAgent: (positionId: string, agentId: string | null) => void;
  /** Create an executor agent under the project's lead. */
  onCreateExecutor: (
    projectId: string,
    name: string,
    purpose: string,
  ) => void;
  /** Error from the last executor creation, shown inside that project's panel. */
  executorError?: { projectId: string; message: string } | null;
  /** Save the project's 立项书 (the four parts, all required). */
  onSaveMandate: (projectId: string, values: ProjectMandateValues) => void;
  /** Error from the last mandate save, shown inside that project's panel. */
  mandateError?: { projectId: string; message: string } | null;
}

const STATUS_BADGES: Record<
  ProjectStatus,
  { label: string; className: string }
> = {
  active: { label: "进行", className: "project-badge-active" },
  paused: { label: "停止", className: "project-badge-stopped" },
  canceled: { label: "停止", className: "project-badge-stopped" },
};

const ROLE_LABELS: Record<ProjectMember["role"], string> = {
  lead: "负责人",
  consultant: "咨询官",
  verifier: "核验员",
  executor: "执行 Agent",
};

/** The roles whose conversation application a project card lets you set. */
const BINDABLE_ROLES: ProjectMember["role"][] = [
  "lead",
  "consultant",
  "verifier",
  "executor",
];

function memberRow(
  member: ProjectMember,
  onOpenPosition?: (id: string) => void,
) {
  return (
    <li key={member.id} className="project-member">
      <span className="project-member-role">{ROLE_LABELS[member.role]}</span>
      <button
        type="button"
        className="task-title-button"
        onClick={() => onOpenPosition?.(member.id)}
        disabled={!onOpenPosition}
      >
        {member.name}
      </button>
      {member.agent_name !== null && (
        <span className="project-member-app"> · {member.agent_name}</span>
      )}
    </li>
  );
}

/**
 * One application-card picker for a position.
 *
 * The first card is 默认: the position follows the default application
 * configured for it.  The rest are the bindable applications, each a card
 * the user can select.
 */
function AppPicker({
  label,
  member,
  agents,
  saving,
  onBind,
}: {
  label: string;
  member: ProjectMember;
  agents: Agent[];
  saving: boolean;
  onBind: (positionId: string, agentId: string | null) => void;
}) {
  const apps = agents.filter(isEligibleAssignee);
  return (
    <div className="app-picker" aria-label={`${label} 应用`}>
      <p className="app-picker-label">{label}</p>
      <div className="app-picker-cards">
        <button
          type="button"
          className="app-card app-card-default"
          aria-pressed={false}
          aria-label="默认"
          disabled={saving}
          onClick={() => onBind(member.id, null)}
          title={`${member.name} 回到配置的默认智能体应用`}
        >
          <span className="app-card-name">默认</span>
          <span className="app-card-detail">配置的默认应用</span>
        </button>
        {apps.map((agent) => {
          const current = member.agent_id === agent.id;
          return (
            <button
              key={agent.id}
              type="button"
              className="app-card"
              aria-pressed={current}
              aria-label={agent.name}
              disabled={saving || current}
              onClick={() => onBind(member.id, agent.id)}
              title={`让 ${member.name} 的对话使用 ${agent.name}`}
            >
              <span className="app-card-name">{agent.name}</span>
              <span className="app-card-detail">{agent.id}</span>
            </button>
          );
        })}
      </div>
    </div>
  );
}

/** The executor-creation form of one project.
 *
 * The lead may still create executors from its conversation (executor_request);
 * this form is the direct way to add one.
 */
function MandateForm({
  project,
  onSave,
  error,
}: {
  project: Project;
  onSave: (projectId: string, values: ProjectMandateValues) => void;
  error: string | null;
}) {
  const [values, setValues] = useState<ProjectMandateValues>({
    goal: project.goal,
    reason: project.reason,
    kpi: project.kpi,
    acceptance_criteria: project.acceptance_criteria,
  });
  const canSave = Object.values(values).every((value) => value.trim() !== "");
  const fields: Array<{
    key: keyof ProjectMandateValues;
    label: string;
    placeholder: string;
  }> = [
    { key: "goal", label: "目标", placeholder: "这个项目要做什么、交付什么" },
    { key: "reason", label: "原因", placeholder: "为什么要做它" },
    { key: "kpi", label: "KPI", placeholder: "用哪些数字衡量成功" },
    {
      key: "acceptance_criteria",
      label: "验收标准",
      placeholder: "达到什么才算完成",
    },
  ];
  return (
    <div className="mandate-form" aria-label={`${project.name} 立项书`}>
      {project.mandated ? null : (
        <p className="form-hint">
          还没有立项书：项目的任务会停在等待立项，填完保存后放行。
        </p>
      )}
      {fields.map(({ key, label, placeholder }) => (
        <MandateField
          key={key}
          label={label}
          placeholder={placeholder}
          value={values[key]}
          onChange={(text) =>
            setValues((current) => ({ ...current, [key]: text }))
          }
        />
      ))}
      <button
        type="button"
        className="filter-button"
        disabled={!canSave}
        onClick={() => onSave(project.id, values)}
      >
        保存立项书
      </button>
      {error !== null && (
        <div className="error-bar" role="alert">
          {error}
        </div>
      )}
    </div>
  );
}

function MandateField({
  label,
  placeholder,
  value,
  onChange,
}: {
  label: string;
  placeholder: string;
  value: string;
  onChange: (value: string) => void;
}) {
  const id = useId();
  return (
    <>
      <label htmlFor={id}>{label}</label>
      <input
        id={id}
        value={value}
        maxLength={2000}
        placeholder={placeholder}
        onChange={(event) => onChange(event.target.value)}
      />
    </>
  );
}

function ExecutorForm({
  projectId,
  hasExecutors,
  onCreate,
  error,
}: {
  projectId: string;
  hasExecutors: boolean;
  onCreate: (projectId: string, name: string, purpose: string) => void;
  error: string | null;
}) {
  const nameId = useId();
  const purposeId = useId();
  const [name, setName] = useState("");
  const [purpose, setPurpose] = useState("");
  const canCreate = name.trim() !== "";
  return (
    <div className="executor-form" aria-label={`${projectId} 新建执行 Agent`}>
      {!hasExecutors && (
        <p className="form-hint">
          本项目还没有执行 Agent；在下面新建一个，或让负责人在对话里提出
          executor_request。
        </p>
      )}
      <label htmlFor={nameId}>执行 Agent 名称</label>
      <input
        id={nameId}
        value={name}
        maxLength={40}
        onChange={(event) => setName(event.target.value)}
      />
      <label htmlFor={purposeId}>执行 Agent 职责</label>
      <input
        id={purposeId}
        value={purpose}
        onChange={(event) => setPurpose(event.target.value)}
      />
      <button
        type="button"
        className="filter-button"
        disabled={!canCreate}
        onClick={() => onCreate(projectId, name.trim(), purpose.trim())}
      >
        新建执行 Agent
      </button>
      {error !== null && (
        <div className="error-bar" role="alert">
          {error}
        </div>
      )}
    </div>
  );
}

/** The expandable settings panel of one project: one picker per position. */
function ProjectSettings({
  project,
  agents,
  savingPositionId,
  onBindAgent,
  onCreateExecutor,
  executorError,
  onSaveMandate,
  mandateError,
}: {
  project: Project;
  agents: Agent[];
  savingPositionId: string | null;
  onBindAgent: (positionId: string, agentId: string | null) => void;
  onCreateExecutor: (
    projectId: string,
    name: string,
    purpose: string,
  ) => void;
  executorError: string | null;
  onSaveMandate: (projectId: string, values: ProjectMandateValues) => void;
  mandateError: string | null;
}) {
  const members = project.members.filter((member) =>
    BINDABLE_ROLES.includes(member.role),
  );
  return (
    <div className="project-settings" aria-label={`${project.name} 设置`}>
      <MandateForm
        project={project}
        onSave={onSaveMandate}
        error={mandateError}
      />
      {members.map((member) => (
        <AppPicker
          key={member.id}
          label={ROLE_LABELS[member.role]}
          member={member}
          agents={agents}
          saving={savingPositionId === member.id}
          onBind={onBindAgent}
        />
      ))}
      <ExecutorForm
        projectId={project.id}
        hasExecutors={project.executors.length > 0}
        onCreate={onCreateExecutor}
        error={executorError}
      />
    </div>
  );
}

function ProjectCard({
  project,
  agents,
  busy,
  savingPositionId,
  onPause,
  onResume,
  onCancel,
  onRestart,
  onOpenPosition,
  onBindAgent,
  onCreateExecutor,
  executorError,
  onSaveMandate,
  mandateError,
}: {
  project: Project;
  agents: Agent[];
  busy: boolean;
  savingPositionId: string | null;
  onPause: (id: string) => void;
  onResume: (id: string) => void;
  onCancel: (id: string) => void;
  onRestart: (id: string) => void;
  onOpenPosition?: (id: string) => void;
  onBindAgent: (positionId: string, agentId: string | null) => void;
  onCreateExecutor: (
    projectId: string,
    name: string,
    purpose: string,
  ) => void;
  executorError: string | null;
  onSaveMandate: (projectId: string, values: ProjectMandateValues) => void;
  mandateError: string | null;
}) {
  const [expanded, setExpanded] = useState(false);
  const panelId = useId();
  const badge = STATUS_BADGES[project.status];
  const counts = project.task_counts;
  return (
    <article className="project-card" aria-label={project.name}>
      <div className="project-card-head">
        <h2>{project.name}</h2>
        <span className={`project-badge ${badge.className}`}>{badge.label}</span>
        {!project.mandated && (
          <span className="project-badge project-badge-mandate">待立项</span>
        )}
        <button
          type="button"
          className="filter-button project-toggle"
          aria-expanded={expanded}
          aria-controls={panelId}
          onClick={() => setExpanded((value) => !value)}
        >
          {expanded ? "收起" : "展开"} {project.name}
        </button>
      </div>
      {project.mandated && (
        <p className="console-subtitle">
          目标 {project.goal} · KPI {project.kpi}
        </p>
      )}
      <p className="console-subtitle">
        进行中 {counts.active} · 暂停 {counts.paused} · 已结束{" "}
        {counts.terminal} · 共 {counts.total} 个任务
      </p>
      <ul className="project-team">
        {project.members.map((member) => memberRow(member, onOpenPosition))}
      </ul>
      {expanded && (
        <div id={panelId}>
          <ProjectSettings
            project={project}
            agents={agents}
            savingPositionId={savingPositionId}
            onBindAgent={onBindAgent}
            onCreateExecutor={onCreateExecutor}
            executorError={executorError}
            onSaveMandate={onSaveMandate}
            mandateError={mandateError}
          />
        </div>
      )}
      <div className="project-actions">
        {project.status === "active" && (
          <button
            type="button"
            className="filter-button"
            onClick={() => onPause(project.id)}
            disabled={busy}
          >
            暂停
          </button>
        )}
        {project.status === "paused" && (
          <button
            type="button"
            className="filter-button"
            onClick={() => onResume(project.id)}
            disabled={busy}
          >
            继续
          </button>
        )}
        {project.status === "canceled" && (
          <button
            type="button"
            className="filter-button"
            onClick={() => onRestart(project.id)}
            disabled={busy}
          >
            重新开始
          </button>
        )}
        {project.status !== "canceled" && (
          <button
            type="button"
            className="danger-button"
            onClick={() => onCancel(project.id)}
            disabled={busy}
          >
            取消
          </button>
        )}
      </div>
    </article>
  );
}

/** The 项目 view: concrete project cards with actions and settings. */
export function ProjectsView({
  projects,
  agents,
  busyId = null,
  savingPositionId = null,
  actionError = null,
  onPause,
  onResume,
  onCancel,
  onRestart,
  onOpenPosition,
  onBindAgent,
  onCreateExecutor,
  executorError = null,
  onSaveMandate,
  mandateError = null,
}: ProjectsViewProps) {
  return (
    <section className="projects-view" aria-label="项目">
      {actionError !== null && (
        <div className="error-bar" role="alert">
          {actionError}
        </div>
      )}
      {projects.length === 0 ? (
        <p className="status-muted">暂无项目。</p>
      ) : (
        <div className="project-list">
          {projects.map((project) => (
            <ProjectCard
              key={project.id}
              project={project}
              agents={agents}
              busy={busyId === project.id}
              savingPositionId={savingPositionId}
              onPause={onPause}
              onResume={onResume}
              onCancel={onCancel}
              onRestart={onRestart}
              onOpenPosition={onOpenPosition}
              onBindAgent={onBindAgent}
              onCreateExecutor={onCreateExecutor}
              executorError={
                executorError !== null && executorError.projectId === project.id
                  ? executorError.message
                  : null
              }
              onSaveMandate={onSaveMandate}
              mandateError={
                mandateError !== null && mandateError.projectId === project.id
                  ? mandateError.message
                  : null
              }
            />
          ))}
        </div>
      )}
    </section>
  );
}

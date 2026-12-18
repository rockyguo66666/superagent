import { useEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { StatusBadge } from "./StatusBadge";
import {
  ExecutionPolicyFields,
  ModelSelect,
  agentModels,
  effectiveModel,
  filterDelegatableAgents,
  parseBudgetCredits,
} from "./NewTaskForm";
import type {
  Agent,
  Edge,
  NetworkMode,
  PlanSubtasksResult,
  TaskArtifact,
  TaskDetail as TaskDetailData,
} from "../types";

export interface SubtaskInput {
  title: string;
  description: string;
  assignee_id: string;
  network?: NetworkMode;
  budget_credits?: number | null;
  verify_command?: string | null;
  model?: string;
}

export interface TaskDetailProps {
  detail: TaskDetailData;
  agents: Agent[];
  edges: Edge[];
  onFollowup: (text: string) => Promise<void>;
  onCancel: () => Promise<void>;
  onDownloadArtifact: (artifactId: string) => void;
  onSelectTask: (taskId: string) => void;
  onCreateSubtask: (parentId: string, input: SubtaskInput) => Promise<void>;
  onPlanSubtasks: (parentId: string) => Promise<PlanSubtasksResult>;
}

const NETWORK_LABELS: Record<NetworkMode, string> = {
  loopback: "loopback（仅 Magpie）",
  open: "open（允许出网）",
};

const NO_TASK_MODEL_LABEL = "未指定（用执行 Agent 默认）";

/** What a task ran on; a missing field (older API) counts as unspecified. */
function taskModelLabel(model: string | null | undefined): string {
  return model === null || model === undefined || model === ""
    ? NO_TASK_MODEL_LABEL
    : model;
}

const KNOWN_JSON_ARTIFACTS = new Set([
  "usage.json",
  "verification.json",
  "workspace-diff.json",
]);

const SKIP_REASON_LABELS: Record<string, string> = {
  unassigned: "未指派",
  unknown_assignee: "未知执行 Agent",
  not_assignable: "执行 Agent 不可指派",
  unauthorized_edge: "无派发边",
  invalid_entry: "条目无效",
  invalid_network: "网络无效",
  invalid_budget: "预算无效",
  invalid_verify_command: "验收命令无效",
};

function errorMessage(cause: unknown): string {
  return cause instanceof Error ? cause.message : String(cause);
}

function formatDateTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return date.toLocaleString("zh-CN", { hour12: false });
}

function formatSize(size: number): string {
  if (!Number.isFinite(size) || size <= 0) {
    return "0 B";
  }
  if (size < 1024) {
    return `${size} B`;
  }
  if (size < 1024 * 1024) {
    return `${(size / 1024).toFixed(1)} KB`;
  }
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

function messageTexts(partsJson: string): string[] {
  try {
    const parts: unknown = JSON.parse(partsJson);
    if (Array.isArray(parts)) {
      return parts
        .map((part) =>
          typeof (part as { text?: unknown })?.text === "string"
            ? (part as { text: string }).text
            : "",
        )
        .filter((text) => text !== "");
    }
  } catch {
    // Fall back to the raw payload when it is not valid JSON.
  }
  return [partsJson];
}

function messageText(partsJson: string): string {
  const texts = messageTexts(partsJson);
  return texts.length > 0 ? texts.join("\n") : "（无可显示内容）";
}

function summaryValue(value: unknown): string {
  if (value === null || value === undefined || value === "") {
    return "—";
  }
  return String(value);
}

function truncateCommand(command: unknown): string {
  if (typeof command !== "string") {
    return "—";
  }
  return command.length > 80 ? `${command.slice(0, 79)}…` : command;
}

function countEntries(value: unknown): number {
  if (Array.isArray(value)) {
    return value.length;
  }
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

/** Compact summary for the known JSON artifacts the bridge produces. */
function ArtifactSummary({
  name,
  preview,
}: {
  name: string | null;
  preview: string;
}): ReactNode {
  let data: unknown;
  try {
    data = JSON.parse(preview);
  } catch {
    return null;
  }
  if (typeof data !== "object" || data === null || Array.isArray(data)) {
    return null;
  }
  const record = data as Record<string, unknown>;
  if (name === "usage.json") {
    return (
      <dl className="artifact-summary" aria-label="用量摘要">
        {(["requests", "credits", "in", "out"] as const).map((key) => (
          <div key={key}>
            <dt>{key}</dt>
            <dd>{summaryValue(record[key])}</dd>
          </div>
        ))}
      </dl>
    );
  }
  if (name === "verification.json") {
    return (
      <dl className="artifact-summary" aria-label="验收摘要">
        <div>
          <dt>exitCode</dt>
          <dd>{summaryValue(record.exitCode)}</dd>
        </div>
        <div>
          <dt>timedOut</dt>
          <dd>
            {record.timedOut === true
              ? "是"
              : record.timedOut === false
                ? "否"
                : "—"}
          </dd>
        </div>
        <div>
          <dt>命令</dt>
          <dd>
            <code>{truncateCommand(record.command)}</code>
          </dd>
        </div>
      </dl>
    );
  }
  if (name === "workspace-diff.json") {
    return (
      <dl className="artifact-summary" aria-label="工作区差异摘要">
        <div>
          <dt>新增</dt>
          <dd>{countEntries(record.added)}</dd>
        </div>
        <div>
          <dt>修改</dt>
          <dd>{countEntries(record.modified)}</dd>
        </div>
        <div>
          <dt>删除</dt>
          <dd>{countEntries(record.deleted)}</dd>
        </div>
        <div>
          <dt>截断</dt>
          <dd>{record.truncated === true ? "是" : "否"}</dd>
        </div>
      </dl>
    );
  }
  return null;
}

interface ArtifactItemProps {
  taskId: string;
  artifact: TaskArtifact;
  agentMessageTexts: ReadonlySet<string>;
  onDownloadArtifact: (artifactId: string) => void;
}

function ArtifactItem({
  taskId,
  artifact,
  agentMessageTexts,
  onDownloadArtifact,
}: ArtifactItemProps) {
  const isLocal = artifact.path !== null;
  // Known bridge artifacts are JSON but still worth previewing so the
  // compact summary can be derived from them.
  const isText =
    isLocal &&
    ((artifact.media_type?.startsWith("text/") ?? false) ||
      KNOWN_JSON_ARTIFACTS.has(artifact.name ?? ""));
  const [preview, setPreview] = useState<string | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const href = `/api/tasks/${encodeURIComponent(taskId)}/artifacts/${encodeURIComponent(artifact.id)}`;
  // Spec §10.5/§21.5: the backend aggregates artifact text into the agent
  // message, so an artifact preview identical to a message body is shown
  // once. Keep the metadata and replace the body with a short notice.
  const duplicateOfMessage =
    preview !== null && agentMessageTexts.has(preview);

  useEffect(() => {
    if (!isText) {
      return;
    }
    let active = true;
    const controller = new AbortController();
    fetch(href, {
      credentials: "same-origin",
      signal: controller.signal,
    })
      .then((response) => {
        if (!response.ok) {
          throw new Error(`HTTP ${response.status}`);
        }
        return response.text();
      })
      .then((text) => {
        if (active) {
          setPreview(text);
        }
      })
      .catch((cause: unknown) => {
        if (!active || controller.signal.aborted) {
          return;
        }
        setPreviewError(
          cause instanceof Error ? cause.message : String(cause),
        );
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [href, isText]);

  return (
    <li className="artifact-item">
      <div className="artifact-head">
        <span className="artifact-name">{artifact.name ?? artifact.id}</span>
        <span className="artifact-meta">
          {artifact.media_type ?? "未知类型"} · {formatSize(artifact.size)}
        </span>
      </div>
      {isText && preview !== null && (
        <ArtifactSummary name={artifact.name} preview={preview} />
      )}
      {isText && preview !== null && !duplicateOfMessage && (
        <pre className="artifact-preview">{preview}</pre>
      )}
      {isText && duplicateOfMessage && (
        <p className="status-muted">正文与上方消息相同，已省略。</p>
      )}
      {isText && previewError !== null && (
        <p className="form-error">预览失败：{previewError}</p>
      )}
      {isText && preview === null && previewError === null && (
        <p className="status-muted">正在加载预览…</p>
      )}
      {isLocal && !isText && (
        <a
          className="artifact-link"
          href={href}
          onClick={() => onDownloadArtifact(artifact.id)}
        >
          下载
        </a>
      )}
      {!isLocal && artifact.url !== null && (
        <a
          className="artifact-link"
          href={artifact.url}
          target="_blank"
          rel="noopener noreferrer"
        >
          {artifact.url}
        </a>
      )}
      {!isLocal && artifact.url === null && (
        <span className="status-muted">产物不可用。</span>
      )}
    </li>
  );
}

export function TaskDetail({
  detail,
  agents,
  edges,
  onFollowup,
  onCancel,
  onDownloadArtifact,
  onSelectTask,
  onCreateSubtask,
  onPlanSubtasks,
}: TaskDetailProps) {
  const { task, events, messages, artifacts, children } = detail;
  const parentTaskId = task.parent_task_id;
  const canCancel =
    task.state === "queued" ||
    task.state === "working" ||
    task.state === "input_required" ||
    task.state === "canceling" ||
    task.state === "paused";
  const agentMessageTexts = new Set(
    messages
      .filter((message) => message.role === "agent")
      .flatMap((message) => messageTexts(message.parts_json))
      .filter((text) => text !== ""),
  );
  const latestAgentMessage =
    [...messages].reverse().find((message) => message.role === "agent") ??
    null;
  const latestAgentText =
    latestAgentMessage === null
      ? null
      : messageText(latestAgentMessage.parts_json);
  const subtaskAssignees = filterDelegatableAgents(
    agents,
    edges,
    task.assignee_id,
  );
  const canDelegate = subtaskAssignees.length > 0;
  const [followupText, setFollowupText] = useState("");
  const [followupError, setFollowupError] = useState<string | null>(null);
  const [followupBusy, setFollowupBusy] = useState(false);
  const [cancelError, setCancelError] = useState<string | null>(null);
  const [cancelBusy, setCancelBusy] = useState(false);
  const [subtaskTitle, setSubtaskTitle] = useState("");
  const [subtaskDescription, setSubtaskDescription] = useState("");
  const [subtaskAssignee, setSubtaskAssignee] = useState("");
  const [subtaskModel, setSubtaskModel] = useState("");
  const [subtaskNetwork, setSubtaskNetwork] = useState<NetworkMode>(
    task.network,
  );
  const [subtaskBudgetText, setSubtaskBudgetText] = useState(
    task.budget_credits === null ? "" : String(task.budget_credits),
  );
  const [subtaskVerifyCommand, setSubtaskVerifyCommand] = useState(
    task.verify_command ?? "",
  );
  const [subtaskBusy, setSubtaskBusy] = useState(false);
  const subtaskModels = agentModels(
    subtaskAssignees.find((agent) => agent.id === subtaskAssignee) ?? null,
  );
  const subtaskChosenModel = effectiveModel(subtaskModel, subtaskModels);
  const [subtaskError, setSubtaskError] = useState<string | null>(null);
  const [planBusy, setPlanBusy] = useState(false);
  const [planResult, setPlanResult] = useState<string | null>(null);
  const [planError, setPlanError] = useState<string | null>(null);
  const subtaskDetailsRef = useRef<HTMLDetailsElement>(null);

  async function handleFollowup(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const text = followupText.trim();
    if (text === "") {
      setFollowupError("请填写补充说明。");
      return;
    }
    setFollowupBusy(true);
    setFollowupError(null);
    try {
      await onFollowup(text);
      setFollowupText("");
    } catch (cause) {
      setFollowupError(errorMessage(cause));
    } finally {
      setFollowupBusy(false);
    }
  }

  async function handleCancel() {
    setCancelBusy(true);
    setCancelError(null);
    try {
      await onCancel();
    } catch (cause) {
      setCancelError(errorMessage(cause));
    } finally {
      setCancelBusy(false);
    }
  }

  async function handleCreateSubtask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const title = subtaskTitle.trim();
    if (title === "") {
      setSubtaskError("标题不能为空。");
      return;
    }
    if (subtaskAssignee === "") {
      setSubtaskError("请选择指派人。");
      return;
    }
    const budget = parseBudgetCredits(subtaskBudgetText);
    if (!budget.ok) {
      setSubtaskError(budget.error);
      return;
    }
    const input: SubtaskInput = {
      title,
      description: subtaskDescription,
      assignee_id: subtaskAssignee,
      network: subtaskNetwork,
    };
    if (budget.value !== null) {
      input.budget_credits = budget.value;
    }
    const trimmedVerify = subtaskVerifyCommand.trim();
    if (trimmedVerify !== "") {
      input.verify_command = trimmedVerify;
    }
    if (subtaskChosenModel !== "") {
      input.model = subtaskChosenModel;
    }
    setSubtaskBusy(true);
    setSubtaskError(null);
    try {
      await onCreateSubtask(task.id, input);
      setSubtaskTitle("");
      setSubtaskDescription("");
      if (subtaskDetailsRef.current !== null) {
        subtaskDetailsRef.current.open = false;
      }
    } catch (cause) {
      setSubtaskError(errorMessage(cause));
    } finally {
      setSubtaskBusy(false);
    }
  }

  async function handlePlanSubtasks() {
    setPlanBusy(true);
    setPlanError(null);
    setPlanResult(null);
    try {
      const result = await onPlanSubtasks(task.id);
      const reasons = result.skipped.map(
        (item) =>
          `${item.title ?? "未命名"}（${SKIP_REASON_LABELS[item.reason] ?? item.reason}）`,
      );
      const base = `已创建 ${result.created.length} 个；跳过 ${result.skipped.length} 个`;
      setPlanResult(reasons.length > 0 ? `${base}：${reasons.join("；")}` : base);
    } catch (cause) {
      setPlanError(errorMessage(cause));
    } finally {
      setPlanBusy(false);
    }
  }

  return (
    <section className="task-detail" aria-label="任务详情">
      <header className="detail-header">
        <div className="detail-title-row">
          <h2>{task.title}</h2>
          <StatusBadge state={task.state} />
        </div>
        <dl className="detail-meta">
          <div>
            <dt>指派</dt>
            <dd>{task.assignee_id}</dd>
          </div>
          <div>
            <dt>创建者</dt>
            <dd>{task.created_by}</dd>
          </div>
          {parentTaskId !== null && (
            <div>
              <dt>父任务</dt>
              <dd>
                <button
                  type="button"
                  className="task-title-button"
                  onClick={() => onSelectTask(parentTaskId)}
                >
                  {parentTaskId}
                </button>
              </dd>
            </div>
          )}
          <div>
            <dt>网络</dt>
            <dd>{NETWORK_LABELS[task.network] ?? task.network}</dd>
          </div>
          <div>
            <dt>模型</dt>
            <dd>{taskModelLabel(task.model)}</dd>
          </div>
          {task.budget_credits !== null && (
            <div>
              <dt>预算</dt>
              <dd>{task.budget_credits} credits</dd>
            </div>
          )}
          {task.verify_command !== null && (
            <div>
              <dt>验收</dt>
              <dd>
                <code>{task.verify_command}</code>
              </dd>
            </div>
          )}
          <div>
            <dt>创建</dt>
            <dd>{formatDateTime(task.created_at)}</dd>
          </div>
          <div>
            <dt>更新</dt>
            <dd>{formatDateTime(task.updated_at)}</dd>
          </div>
          {task.completed_at !== null && (
            <div>
              <dt>完成</dt>
              <dd>{formatDateTime(task.completed_at)}</dd>
            </div>
          )}
        </dl>
        {task.description !== "" && (
          <p className="detail-description">{task.description}</p>
        )}
        {task.error !== null && (
          <p className="form-error">错误：{task.error}</p>
        )}
      </header>

      {canCancel && (
        <div className="detail-actions">
          <button
            type="button"
            className="danger-button"
            disabled={cancelBusy || task.state === "canceling"}
            onClick={() => void handleCancel()}
          >
            {task.state === "canceling"
              ? "取消中"
              : cancelBusy
                ? "取消中…"
                : task.state === "paused"
                  ? "放弃任务"
                  : "取消任务"}
          </button>
          {cancelError !== null && (
            <p className="form-error" role="alert">
              {cancelError}
            </p>
          )}
        </div>
      )}

      {task.state === "input_required" && latestAgentText !== null && (
        <div className="question-callout">
          <strong>待补充问题</strong>
          <p>{latestAgentText}</p>
        </div>
      )}

      {task.state === "input_required" && (
        <form className="followup-form" onSubmit={handleFollowup}>
          <label htmlFor="followup-text">补充说明</label>
          <textarea
            id="followup-text"
            rows={3}
            value={followupText}
            disabled={followupBusy}
            onChange={(event) => setFollowupText(event.target.value)}
          />
          <button
            type="submit"
            className="submit-button"
            disabled={followupBusy || followupText.trim() === ""}
          >
            {followupBusy ? "发送中…" : "发送补充"}
          </button>
          {followupError !== null && (
            <p className="form-error" role="alert">
              {followupError}
            </p>
          )}
        </form>
      )}

      <section className="detail-section">
        <h3>子任务</h3>
        {children.length === 0 ? (
          <p className="status-muted">暂无子任务。</p>
        ) : (
          <ul className="artifact-list">
            {children.map((child) => (
              <li key={child.id} className="artifact-item">
                <div className="artifact-head">
                  <button
                    type="button"
                    className="task-title-button"
                    onClick={() => onSelectTask(child.id)}
                  >
                    {child.title}
                  </button>
                  <span className="artifact-meta">{child.assignee_id}</span>
                  <span className="artifact-meta">
                    {taskModelLabel(child.model)}
                  </span>
                  <StatusBadge state={child.state} />
                </div>
              </li>
            ))}
          </ul>
        )}
        <div className="detail-actions">
          <button
            type="button"
            className="filter-button"
            disabled={planBusy || !canDelegate}
            onClick={() => void handlePlanSubtasks()}
          >
            {planBusy ? "创建中…" : "从 plan.json 创建子任务"}
          </button>
        </div>
        {!canDelegate && (
          <p className="form-hint">
            父任务执行 Agent 没有可派发的组织边（请在 org
            配置中补充 agent→agent 边）。
          </p>
        )}
        {planResult !== null && (
          <p className="form-hint" role="status">
            {planResult}
          </p>
        )}
        {planError !== null && (
          <p className="form-error" role="alert">
            创建子任务失败：{planError}
          </p>
        )}
        <details className="subtask-form" ref={subtaskDetailsRef}>
          <summary
            aria-disabled={!canDelegate || undefined}
            onClick={(event) => {
              if (!canDelegate) {
                event.preventDefault();
              }
            }}
          >
            新建子任务
          </summary>
          <form onSubmit={handleCreateSubtask}>
            <div className="form-field">
              <label htmlFor="subtask-title">标题</label>
              <input
                id="subtask-title"
                value={subtaskTitle}
                disabled={subtaskBusy}
                onChange={(event) => setSubtaskTitle(event.target.value)}
              />
            </div>
            <div className="form-field">
              <label htmlFor="subtask-description">描述</label>
              <textarea
                id="subtask-description"
                rows={3}
                value={subtaskDescription}
                disabled={subtaskBusy}
                onChange={(event) => setSubtaskDescription(event.target.value)}
              />
            </div>
            <div className="form-field">
              <label htmlFor="subtask-assignee">指派人</label>
              <select
                id="subtask-assignee"
                value={subtaskAssignee}
                disabled={subtaskBusy || subtaskAssignees.length === 0}
                onChange={(event) => setSubtaskAssignee(event.target.value)}
              >
                <option value="">请选择指派人</option>
                {subtaskAssignees.map((agent) => (
                  <option key={agent.id} value={agent.id}>
                    {agent.name}
                  </option>
                ))}
              </select>
            </div>
            {subtaskAssignees.length === 0 && (
              <p className="form-hint">暂无可指派的执行 Agent。</p>
            )}
            <div className="form-field">
              <label htmlFor="subtask-model">模型</label>
              <ModelSelect
                id="subtask-model"
                models={subtaskModels}
                value={subtaskModel}
                disabled={subtaskBusy || subtaskAssignee === ""}
                onChange={setSubtaskModel}
              />
            </div>
            <ExecutionPolicyFields
              idPrefix="subtask"
              network={subtaskNetwork}
              budgetText={subtaskBudgetText}
              verifyCommand={subtaskVerifyCommand}
              disabled={subtaskBusy}
              budgetHint="留空继承父任务"
              verifyHint="留空继承父任务"
              onNetworkChange={setSubtaskNetwork}
              onBudgetTextChange={setSubtaskBudgetText}
              onVerifyCommandChange={setSubtaskVerifyCommand}
            />
            {subtaskError !== null && (
              <p className="form-error" role="alert">
                {subtaskError}
              </p>
            )}
            <button
              type="submit"
              className="submit-button"
              disabled={
                subtaskBusy ||
                subtaskTitle.trim() === "" ||
                subtaskAssignee === ""
              }
            >
              {subtaskBusy ? "创建中…" : "创建子任务"}
            </button>
          </form>
        </details>
      </section>

      <section className="detail-section">
        <h3>事件时间线</h3>
        {events.length === 0 ? (
          <p className="status-muted">暂无事件。</p>
        ) : (
          <ol className="timeline">
            {events.map((event) => (
              <li key={event.id} className="timeline-item">
                <div className="timeline-head">
                  <span className="timeline-type">{event.type}</span>
                  <time className="timeline-time">
                    {formatDateTime(event.created_at)}
                  </time>
                </div>
                <pre className="timeline-payload">{event.payload_json}</pre>
              </li>
            ))}
          </ol>
        )}
      </section>

      <section className="detail-section">
        <h3>消息</h3>
        {messages.length === 0 ? (
          <p className="status-muted">暂无消息。</p>
        ) : (
          <ul className="message-list">
            {messages.map((message) => (
              <li
                key={message.id}
                className={`message-bubble message-${message.role}`}
              >
                <div className="message-meta">
                  <span>{message.role === "user" ? "用户" : "执行 Agent"}</span>
                  <time>{formatDateTime(message.created_at)}</time>
                </div>
                <p className="message-text">
                  {messageText(message.parts_json)}
                </p>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="detail-section">
        <h3>产物</h3>
        {artifacts.length === 0 ? (
          <p className="status-muted">暂无产物。</p>
        ) : (
          <ul className="artifact-list">
            {artifacts.map((artifact) => (
              <ArtifactItem
                key={artifact.id}
                taskId={task.id}
                artifact={artifact}
                agentMessageTexts={agentMessageTexts}
                onDownloadArtifact={onDownloadArtifact}
              />
            ))}
          </ul>
        )}
      </section>
    </section>
  );
}

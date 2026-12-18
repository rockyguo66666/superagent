import { useState } from "react";
import type { FormEvent } from "react";
import type { Agent, Edge, NetworkMode } from "../types";

export interface NewTaskInput {
  title: string;
  description: string;
  assignee_id: string;
  /** Who dispatches the task; defaults to the boss on the backend. */
  created_by?: string;
  network?: NetworkMode;
  budget_credits?: number | null;
  verify_command?: string | null;
  model?: string;
}

export interface NewTaskFormProps {
  agents: Agent[];
  edges: Edge[];
  /** Optional dispatch origins beyond the boss (the departments). */
  origins?: Array<{ id: string; name: string }>;
  onCreate: (input: NewTaskInput) => Promise<void>;
}

/** Only peers that can actually receive a task are valid assignees. */
export function isEligibleAssignee(agent: Agent): boolean {
  return (
    agent.kind === "agent" &&
    agent.protocol === "a2a" &&
    Boolean(agent.endpoint)
  );
}

/**
 * Directed dispatch graph: explicit org edges plus group membership.
 *
 * A group node (``kind === "group"``) is a container such as
 * ``项目负责人 ×N``.  Its ``parent_id`` children can move up to the group and
 * the group can move down to them, so a caller can reach a real member
 * through the department without a direct edge to every member.  The backend
 * applies the same rule.
 */
export function dispatchAdjacency(
  agents: Agent[],
  edges: Edge[],
): Map<string, Set<string>> {
  const adjacency = new Map<string, Set<string>>();
  const add = (source: string, target: string) => {
    const targets = adjacency.get(source) ?? new Set<string>();
    targets.add(target);
    adjacency.set(source, targets);
  };
  for (const edge of edges) {
    add(edge.from_id, edge.to_id);
  }
  const byId = new Map(agents.map((agent) => [agent.id, agent]));
  for (const agent of agents) {
    const parent =
      agent.parent_id === null ? undefined : byId.get(agent.parent_id);
    if (parent?.kind === "group") {
      add(parent.id, agent.id);
      add(agent.id, parent.id);
    }
  }
  return adjacency;
}

/** All node ids reachable from ``fromId`` in the dispatch graph. */
export function reachableAgentIds(
  agents: Agent[],
  edges: Edge[],
  fromId: string,
): Set<string> {
  const adjacency = dispatchAdjacency(agents, edges);
  const seen = new Set<string>();
  const queue = [fromId];
  while (queue.length > 0) {
    const current = queue.pop() as string;
    for (const target of adjacency.get(current) ?? []) {
      if (target === fromId || seen.has(target)) {
        continue;
      }
      seen.add(target);
      queue.push(target);
    }
  }
  return seen;
}

/**
 * Eligible agents reachable from ``fromId`` in the org graph.
 *
 * An empty graph (or a node without outgoing edges) falls back to every
 * eligible agent so an empty org keeps the old behaviour.
 */
export function filterAssignableAgents(
  agents: Agent[],
  edges: Edge[],
  fromId: string,
): Agent[] {
  const eligible = agents.filter(isEligibleAssignee);
  const adjacency = dispatchAdjacency(agents, edges);
  if ((adjacency.get(fromId)?.size ?? 0) === 0) {
    return eligible;
  }
  const reachable = reachableAgentIds(agents, edges, fromId);
  return eligible.filter((agent) => reachable.has(agent.id));
}

/**
 * Eligible agents reachable from ``fromId`` in the dispatch graph.
 *
 * Unlike :func:`filterAssignableAgents` there is no fallback: the backend
 * rejects a subtask without a dispatch path from the parent assignee, so an
 * empty list must block the subtask UI instead of offering every agent.
 */
export function filterDelegatableAgents(
  agents: Agent[],
  edges: Edge[],
  fromId: string,
): Agent[] {
  const reachable = reachableAgentIds(agents, edges, fromId);
  return agents.filter(
    (agent) => reachable.has(agent.id) && isEligibleAssignee(agent),
  );
}

export const NO_MODEL_LABEL = "不指定（用智能体默认）";
export const FIXED_MODEL_LABEL = "模型固定";

/**
 * Model ids an agent offers, or an empty list when its model is fixed.
 *
 * Absent ``models`` (an older API response) is treated as fixed.
 */
export function agentModels(agent: Agent | null | undefined): string[] {
  return agent?.models ?? [];
}

/**
 * The model a form should actually submit.
 *
 * A model picked for one agent must never ride along to another, so a choice
 * the currently selected agent does not offer is dropped.
 */
export function effectiveModel(
  model: string,
  models: string[],
): string {
  return models.includes(model) ? model : "";
}

/** Model selector shared by the task form and the position chat. */
export function ModelSelect({
  id,
  models,
  value,
  disabled = false,
  onChange,
}: {
  id: string;
  models: string[];
  value: string;
  disabled?: boolean;
  onChange: (model: string) => void;
}) {
  const fixed = models.length === 0;
  return (
    <select
      id={id}
      value={fixed ? "" : effectiveModel(value, models)}
      disabled={disabled || fixed}
      onChange={(event) => onChange(event.target.value)}
    >
      {fixed ? (
        <option value="">{FIXED_MODEL_LABEL}</option>
      ) : (
        <>
          <option value="">{NO_MODEL_LABEL}</option>
          {models.map((model) => (
            <option key={model} value={model}>
              {model}
            </option>
          ))}
        </>
      )}
    </select>
  );
}

export type BudgetParseResult =
  | { ok: true; value: number | null }
  | { ok: false; error: string };

/**
 * Parse the optional budget input. An empty string means "unlimited";
 * anything that is not a positive finite number is rejected.
 */
export function parseBudgetCredits(raw: string): BudgetParseResult {
  const text = raw.trim();
  if (text === "") {
    return { ok: true, value: null };
  }
  const value = Number(text);
  if (!Number.isFinite(value) || value <= 0) {
    return { ok: false, error: "预算必须为大于 0 的数字。" };
  }
  return { ok: true, value };
}

export interface ExecutionPolicyFieldsProps {
  idPrefix: string;
  network: NetworkMode;
  budgetText: string;
  verifyCommand: string;
  disabled?: boolean;
  budgetHint?: string;
  verifyHint?: string;
  onNetworkChange: (network: NetworkMode) => void;
  onBudgetTextChange: (text: string) => void;
  onVerifyCommandChange: (text: string) => void;
}

/** Collapsed execution-policy block shared by task and subtask forms. */
export function ExecutionPolicyFields({
  idPrefix,
  network,
  budgetText,
  verifyCommand,
  disabled = false,
  budgetHint = "留空表示不限",
  verifyHint = "留空表示不验收",
  onNetworkChange,
  onBudgetTextChange,
  onVerifyCommandChange,
}: ExecutionPolicyFieldsProps) {
  return (
    <details>
      <summary>执行策略</summary>
      <div className="form-field">
        <label htmlFor={`${idPrefix}-network`}>网络</label>
        <select
          id={`${idPrefix}-network`}
          value={network}
          disabled={disabled}
          onChange={(event) =>
            onNetworkChange(event.target.value === "open" ? "open" : "loopback")
          }
        >
          <option value="loopback">loopback（仅 Magpie）</option>
          <option value="open">open（允许出网）</option>
        </select>
      </div>
      <div className="form-field">
        <label htmlFor={`${idPrefix}-budget`}>预算</label>
        <input
          id={`${idPrefix}-budget`}
          type="number"
          min="0"
          step="any"
          value={budgetText}
          disabled={disabled}
          placeholder={budgetHint}
          onChange={(event) => onBudgetTextChange(event.target.value)}
        />
      </div>
      <div className="form-field">
        <label htmlFor={`${idPrefix}-verify`}>验收命令</label>
        <input
          id={`${idPrefix}-verify`}
          type="text"
          value={verifyCommand}
          disabled={disabled}
          placeholder={verifyHint}
          onChange={(event) => onVerifyCommandChange(event.target.value)}
        />
      </div>
    </details>
  );
}

export function NewTaskForm({
  agents,
  edges,
  origins = [],
  onCreate,
}: NewTaskFormProps) {
  const [originId, setOriginId] = useState("boss");
  const assignable = filterAssignableAgents(agents, edges, originId);
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [assigneeId, setAssigneeId] = useState("");
  const [model, setModel] = useState("");
  const [network, setNetwork] = useState<NetworkMode>("loopback");
  const [budgetText, setBudgetText] = useState("");
  const [verifyCommand, setVerifyCommand] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const selectedAgent =
    assignable.find((agent) => agent.id === assigneeId) ?? null;
  const models = agentModels(selectedAgent);
  const chosenModel = effectiveModel(model, models);
  const canSubmit =
    !submitting && title.trim().length > 0 && assigneeId !== "";

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (title.trim() === "") {
      setError("标题不能为空。");
      return;
    }
    if (assigneeId === "") {
      setError("请选择执行 Agent。");
      return;
    }
    const budget = parseBudgetCredits(budgetText);
    if (!budget.ok) {
      setError(budget.error);
      return;
    }
    const input: NewTaskInput = {
      title: title.trim(),
      description,
      assignee_id: assigneeId,
      network,
    };
    if (originId !== "boss") {
      input.created_by = originId;
    }
    if (budget.value !== null) {
      input.budget_credits = budget.value;
    }
    const trimmedVerify = verifyCommand.trim();
    if (trimmedVerify !== "") {
      input.verify_command = trimmedVerify;
    }
    if (chosenModel !== "") {
      input.model = chosenModel;
    }
    setSubmitting(true);
    setError(null);
    try {
      await onCreate(input);
      setTitle("");
      setDescription("");
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section className="new-task-form" aria-label="新建任务">
      <h2>新建任务</h2>
      <form onSubmit={handleSubmit}>
        <div className="form-field">
          <label htmlFor="new-task-title">标题</label>
          <input
            id="new-task-title"
            value={title}
            disabled={submitting}
            onChange={(event) => setTitle(event.target.value)}
          />
        </div>
        <div className="form-field">
          <label htmlFor="new-task-description">描述</label>
          <textarea
            id="new-task-description"
            rows={3}
            value={description}
            disabled={submitting}
            onChange={(event) => setDescription(event.target.value)}
          />
        </div>
        {origins.length > 0 && (
          <div className="form-field">
            <label htmlFor="new-task-origin">发起方</label>
            <select
              id="new-task-origin"
              value={originId}
              disabled={submitting}
              onChange={(event) => {
                setOriginId(event.target.value);
                setAssigneeId("");
              }}
            >
              <option value="boss">老板</option>
              {origins.map((origin) => (
                <option key={origin.id} value={origin.id}>
                  {origin.name}
                </option>
              ))}
            </select>
          </div>
        )}
        <div className="form-field">
          <label htmlFor="new-task-assignee">指派给</label>
          <select
            id="new-task-assignee"
            value={assigneeId}
            disabled={submitting || assignable.length === 0}
            onChange={(event) => setAssigneeId(event.target.value)}
          >
            <option value="">请选择执行 Agent</option>
            {assignable.map((agent) => (
              <option key={agent.id} value={agent.id}>
                {agent.name}
              </option>
            ))}
          </select>
        </div>
        <div className="form-field">
          <label htmlFor="new-task-model">模型</label>
          <ModelSelect
            id="new-task-model"
            models={models}
            value={model}
            disabled={submitting || selectedAgent === null}
            onChange={setModel}
          />
        </div>
        {assignable.length === 0 && (
          <p className="form-hint">
            暂无可指派的执行 Agent（需要已配置 A2A 端点的执行 Agent）。
          </p>
        )}
        {selectedAgent !== null && selectedAgent.status !== "online" && (
          <p className="form-hint">
            执行 Agent 当前不在线，任务会排队等待其恢复。
          </p>
        )}
        <ExecutionPolicyFields
          idPrefix="new-task"
          network={network}
          budgetText={budgetText}
          verifyCommand={verifyCommand}
          disabled={submitting}
          onNetworkChange={setNetwork}
          onBudgetTextChange={setBudgetText}
          onVerifyCommandChange={setVerifyCommand}
        />
        {error !== null && (
          <p className="form-error" role="alert">
            {error}
          </p>
        )}
        <button type="submit" className="submit-button" disabled={!canSubmit}>
          {submitting ? "创建中…" : "创建"}
        </button>
      </form>
    </section>
  );
}

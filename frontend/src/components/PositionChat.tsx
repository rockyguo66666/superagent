import { useCallback, useEffect, useRef, useState } from "react";
import type { ChangeEvent } from "react";
import { fetchJSON, patchJSON, postJSON } from "../api";
import type {
  Agent,
  Permission,
  Position,
  PositionChat as PositionChatData,
  PositionThread,
  PositionTurn,
} from "../types";
import {
  ModelSelect,
  agentModels,
  effectiveModel,
  isEligibleAssignee,
} from "./NewTaskForm";

export interface PositionChatProps {
  positionId: string;
  /** Real agents offered by the "负责智能体" selector. */
  agents: Agent[];
  /** Org nodes, used only to resolve historical agent names. */
  orgAgents?: Agent[];
  /** Incremented by App when an SSE update for this position arrives. */
  refreshToken?: number;
  /** Lets the sidebar reflect a binding change without a reload. */
  onPositionUpdated?: (position: Position) => void;
  /** Go back to the projects view this conversation was opened from. */
  onBackToProjects?: () => void;
}

interface SendResponse {
  turn: { id: string };
}

const POLL_MS = 1500;

const NO_TURN_MODEL_LABEL = "未指定（用智能体默认）";

/**
 * Which model the latest turn ran on, or ``null`` when there is no turn.
 * A missing field (an older API response) counts as unspecified.
 */
function turnModelLabel(turn: PositionTurn | null): string | null {
  if (turn === null) {
    return null;
  }
  const model = turn.model;
  return `最近一轮的模型：${
    model === null || model === undefined || model === ""
      ? NO_TURN_MODEL_LABEL
      : model
  }`;
}

function errorMessage(cause: unknown): string {
  return cause instanceof Error ? cause.message : String(cause);
}

function messageText(partsJson: string): string {
  try {
    const parts = JSON.parse(partsJson) as Array<{ text?: unknown }>;
    const text = parts
      .map((part) => (typeof part.text === "string" ? part.text : ""))
      .join("\n")
      .trim();
    return text || "（空消息）";
  } catch {
    return partsJson;
  }
}

function formatTime(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return date.toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
  });
}

/**
 * One persistent conversation per org position.
 *
 * History and context live on the backend, keyed by position, so this page
 * only renders ``GET /api/positions/{id}`` and posts new turns.  The bound
 * agent can be swapped for every position except the fixed CEO.
 *
 * A department position (one with ``threads``) keeps a separate conversation
 * per project lead.  The tabs switch between them; nothing typed for one
 * lead carries over to another.
 */
export function PositionChat({
  positionId,
  agents,
  orgAgents = [],
  refreshToken = 0,
  onPositionUpdated,
  onBackToProjects,
}: PositionChatProps) {
  const [chat, setChat] = useState<PositionChatData | null>(null);
  const [threads, setThreads] = useState<PositionThread[]>([]);
  const [selectedLeadId, setSelectedLeadId] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [text, setText] = useState("");
  const [model, setModel] = useState("");
  const [sending, setSending] = useState(false);
  const [savingAgent, setSavingAgent] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  // A pending permission locks the composer: the conversation is waiting on
  // the boss's decision, so another message would only race the answer.
  const [pendingPermission, setPendingPermission] =
    useState<Permission | null>(null);
  const requestSeq = useRef(0);
  const endRef = useRef<HTMLLIElement | null>(null);
  // Read by the SSE refresh effect, which must not re-run just because a
  // load filled in the lead the backend picked.
  const selectedLeadRef = useRef<string | null>(null);

  const load = useCallback(
    async (leadId: string | null): Promise<void> => {
      const requestId = ++requestSeq.current;
      const query =
        leadId === null ? "" : `?lead_id=${encodeURIComponent(leadId)}`;
      try {
        const response = await fetchJSON<PositionChatData>(
          `/api/positions/${encodeURIComponent(positionId)}${query}`,
        );
        if (requestId !== requestSeq.current) {
          return;
        }
        setChat(response);
        setThreads(response.position.threads ?? []);
        // The backend picks the first lead when none is named.
        if (response.lead_id != null) {
          selectedLeadRef.current = response.lead_id;
          setSelectedLeadId(response.lead_id);
        }
        setLoadError(null);
      } catch (cause) {
        if (requestId !== requestSeq.current) {
          return;
        }
        setLoadError(errorMessage(cause));
      } finally {
        if (requestId === requestSeq.current) {
          setLoading(false);
        }
      }
    },
    [positionId],
  );

  const loadPermissions = useCallback(async (): Promise<void> => {
    try {
      const response = await fetchJSON<Permission[]>(
        `/api/permissions?status=pending&position_id=${encodeURIComponent(
          positionId,
        )}`,
      );
      setPendingPermission(response[0] ?? null);
    } catch {
      // The lock is advisory: a failed lookup leaves the composer open
      // rather than blocking the conversation on a transient error.
      setPendingPermission(null);
    }
  }, [positionId]);

  useEffect(() => {
    setChat(null);
    setThreads([]);
    setSelectedLeadId(null);
    selectedLeadRef.current = null;
    setLoading(true);
    setLoadError(null);
    setText("");
    setActionError(null);
    setPendingPermission(null);
    void load(null);
    void loadPermissions();
    return () => {
      requestSeq.current += 1;
    };
  }, [load, loadPermissions]);

  useEffect(() => {
    if (refreshToken > 0) {
      void load(selectedLeadRef.current);
      void loadPermissions();
    }
  }, [refreshToken, load, loadPermissions]);

  // While a request is pending the boss may decide at any moment; re-check so
  // the composer unlocks without a manual refresh.
  useEffect(() => {
    if (pendingPermission === null) {
      return;
    }
    const timer = window.setInterval(
      () => void loadPermissions(),
      POLL_MS,
    );
    return () => window.clearInterval(timer);
  }, [pendingPermission, loadPermissions]);

  const turn = chat?.turn ?? null;
  const working = turn?.state === "working";

  useEffect(() => {
    if (!working) {
      return;
    }
    const timer = window.setInterval(() => void load(selectedLeadId), POLL_MS);
    return () => window.clearInterval(timer);
  }, [working, load, selectedLeadId]);

  useEffect(() => {
    endRef.current?.scrollIntoView?.({ block: "nearest" });
  }, [chat?.messages.length, working]);

  function handleSelectLead(leadId: string): void {
    if (leadId === selectedLeadId) {
      return;
    }
    // Never carry a draft or a pending turn across leads.
    selectedLeadRef.current = leadId;
    setSelectedLeadId(leadId);
    setText("");
    setActionError(null);
    setLoading(true);
    setChat((previous) =>
      previous === null
        ? previous
        : { ...previous, messages: [], turn: null },
    );
    void load(leadId);
  }

  async function handleSend(): Promise<void> {
    const value = text.trim();
    if (!value || sending || working || pendingPermission !== null) {
      return;
    }
    const leadId = selectedLeadId ?? chat?.lead_id ?? null;
    const body: { text: string; lead_id?: string; model?: string } = {
      text: value,
    };
    if (leadId !== null) {
      body.lead_id = leadId;
    }
    if (chosenModel !== "") {
      body.model = chosenModel;
    }
    setSending(true);
    setActionError(null);
    try {
      await postJSON<SendResponse>(
        `/api/positions/${encodeURIComponent(positionId)}/messages`,
        body,
      );
      setText("");
      // The choice applied to that one message only; the next one starts
      // from "不指定" unless the user picks again. A failed send keeps it.
      setModel("");
      await load(leadId);
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setSending(false);
    }
  }

  async function handleAgentChange(
    event: ChangeEvent<HTMLSelectElement>,
  ): Promise<void> {
    const agentId = event.target.value;
    if (chat === null || agentId === chat.position.agent_id || savingAgent) {
      return;
    }
    setSavingAgent(true);
    setActionError(null);
    try {
      const updated = await patchJSON<Position>(
        `/api/positions/${encodeURIComponent(positionId)}/agent`,
        { agent_id: agentId },
      );
      setChat((previous) =>
        previous === null ? previous : { ...previous, position: updated },
      );
      onPositionUpdated?.(updated);
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setSavingAgent(false);
    }
  }

  const position = chat?.position ?? null;
  const eligible = agents.filter(isEligibleAssignee);
  const nameAgents = [...agents];
  for (const agent of orgAgents) {
    if (!nameAgents.some((candidate) => candidate.id === agent.id)) {
      nameAgents.push(agent);
    }
  }
  const agentName = (agentId: string | null): string => {
    if (agentId === null) {
      return "系统";
    }
    return (
      nameAgents.find((agent) => agent.id === agentId)?.name ??
      (position?.agent_id === agentId ? position.agent_name : null) ??
      agentId
    );
  };
  const boundName = position?.agent_name ?? agentName(position?.agent_id ?? null);
  const boundAgent =
    position === null
      ? null
      : (nameAgents.find((agent) => agent.id === position.agent_id) ?? null);
  const models = agentModels(boundAgent);
  const chosenModel = effectiveModel(model, models);
  const hasBindingOption =
    position !== null &&
    eligible.some((agent) => agent.id === position.agent_id);
  const scoped = threads.length > 0;
  const currentLeadId = selectedLeadId ?? chat?.lead_id ?? null;
  const currentLead = threads.find((thread) => thread.lead_id === currentLeadId);
  const currentLeadName = currentLead?.lead_name ?? currentLeadId;

  return (
    <section
      className="position-chat"
      aria-label={`职位对话：${position?.name ?? positionId}`}
    >
      <header className="chat-head">
        <div>
          <h2>{position?.name ?? positionId}</h2>
          <p className="chat-subtitle">
            {scoped ? "按项目负责人拆分" : "独立对话"}
            {chat !== null ? ` · ${chat.messages.length} 条消息` : ""}
            {scoped && currentLeadName ? ` · 对接 ${currentLeadName}` : ""}
            {position?.fixed ? " · CEO 智能体固定" : ""}
          </p>
        </div>
        {onBackToProjects !== undefined && (
          <button
            type="button"
            className="filter-button"
            onClick={onBackToProjects}
          >
            返回项目
          </button>
        )}
      </header>

      {scoped && (
        <div className="chat-lead-tabs" role="tablist" aria-label="项目负责人">
          {threads.map((thread) => (
            <button
              key={thread.lead_id}
              type="button"
              role="tab"
              id={`position-lead-${positionId}-${thread.lead_id}`}
              aria-selected={thread.lead_id === currentLeadId}
              className={`filter-button chat-lead-tab${
                thread.lead_id === currentLeadId ? " active" : ""
              }`}
              onClick={() => handleSelectLead(thread.lead_id)}
            >
              {thread.lead_name ?? thread.lead_id}
            </button>
          ))}
        </div>
      )}

      {loadError !== null && (
        <div className="error-bar chat-error" role="alert">
          加载职位对话失败：{loadError}
          <button
            type="button"
            className="filter-button"
            onClick={() => {
              setLoading(true);
              void load(selectedLeadId);
            }}
          >
            重新加载
          </button>
        </div>
      )}

      {loadError !== null && chat === null ? null : loading &&
        chat === null ? (
        <p className="status-muted">正在加载职位对话…</p>
      ) : (
        <>
          {pendingPermission !== null && (
            <div className="permission-lock-bar" role="status">
              <span>
                有一条权限申请等待批复：{pendingPermission.permission}
              </span>
              <span className="form-hint">去侧栏「权限批复」批复后自动继续</span>
            </div>
          )}
          <div className="chat-binding">
            <label htmlFor={`position-agent-${positionId}`}>负责智能体</label>
            <select
              id={`position-agent-${positionId}`}
              value={position?.agent_id ?? ""}
              disabled={
                position === null || position.fixed || savingAgent
              }
              onChange={(event) => void handleAgentChange(event)}
            >
              {!hasBindingOption && position !== null && (
                <option value={position.agent_id}>
                  {position.agent_name ?? position.agent_id}
                </option>
              )}
              {eligible.map((agent) => (
                <option key={agent.id} value={agent.id}>
                  {agent.name}
                </option>
              ))}
            </select>
            <p className="form-hint">
              {position?.fixed
                ? `${position.name} 固定由 ${boundName} 担任，不能更换智能体。`
                : "更换智能体不会清空这个职位的对话记录。"}
            </p>
          </div>

          <div className="chat-binding">
            <label htmlFor={`position-model-${positionId}`}>模型</label>
            <ModelSelect
              id={`position-model-${positionId}`}
              models={models}
              value={model}
              disabled={position === null || sending || working}
              onChange={setModel}
            />
            <p className="form-hint">
              {models.length === 0
                ? `${boundName} 的模型固定，不能指定。`
                : "只对下一条消息生效；不指定就用智能体当前默认模型。"}
            </p>
            {turn !== null && (
              <p className="form-hint">{turnModelLabel(turn)}</p>
            )}
          </div>

          {actionError !== null && (
            <div className="error-bar chat-error" role="alert">
              {actionError}
            </div>
          )}
          {turn?.state === "failed" && turn.error !== null && (
            <div className="error-bar chat-error" role="alert">
              回复失败：{turn.error}
            </div>
          )}

          <ol className="chat-messages" aria-live="polite">
            {loading && chat !== null && (
              <li className="status-muted">正在加载职位对话…</li>
            )}
            {chat !== null &&
              chat.messages.length === 0 &&
              !working &&
              !loading && (
                <li className="chat-empty">
                  还没有消息。这里是与「{position?.name ?? positionId}」
                  {scoped && currentLeadName ? `（${currentLeadName}）` : ""}
                  的独立对话。
                </li>
              )}
            {chat?.messages.map((message) => (
              <li
                key={message.id}
                className={`message-bubble message-${message.role}`}
              >
                <div className="message-meta">
                  <span>
                    {message.role === "user"
                      ? "老板"
                      : agentName(message.agent_id)}
                  </span>
                  <time dateTime={message.created_at}>
                    {formatTime(message.created_at)}
                  </time>
                </div>
                <p className="message-text">{messageText(message.parts_json)}</p>
              </li>
            ))}
            {working && (
              <li className="message-bubble message-agent chat-pending">
                {boundName} 正在回复…
              </li>
            )}
            <li ref={endRef} className="chat-end" aria-hidden="true" />
          </ol>

          <form
            className="chat-composer"
            onSubmit={(event) => {
              event.preventDefault();
              void handleSend();
            }}
          >
            <label className="chat-composer-label" htmlFor={`position-input-${positionId}`}>
              消息
            </label>
            <textarea
              id={`position-input-${positionId}`}
              rows={3}
              value={text}
              disabled={
                working || sending || loading || pendingPermission !== null
              }
              placeholder={`给「${position?.name ?? positionId}」发消息…`}
              onChange={(event) => setText(event.target.value)}
              onKeyDown={(event) => {
                if (
                  event.key === "Enter" &&
                  (event.metaKey || event.ctrlKey)
                ) {
                  event.preventDefault();
                  void handleSend();
                }
              }}
            />
            <div className="chat-composer-actions">
              <span className="form-hint">
                {working
                  ? "等待上一条回复完成…"
                  : pendingPermission !== null
                    ? "等待老板批复权限…"
                    : "⌘/Ctrl + Enter 发送"}
              </span>
              <button
                type="submit"
                className="submit-button"
                disabled={
                  working ||
                  sending ||
                  loading ||
                  pendingPermission !== null ||
                  text.trim() === ""
                }
              >
                {sending ? "发送中…" : "发送"}
              </button>
            </div>
          </form>
        </>
      )}
    </section>
  );
}

import type { Agent, Position } from "../types";

const STATUS_LABELS: Record<string, string> = {
  online: "在线",
  offline: "离线",
  degraded: "异常",
  unknown: "未知",
};

/**
 * An agent application SuperAgent can actually talk to: a real agent node that
 * speaks a protocol (not ``none``) and has an endpoint to reach it at.
 * Positions, humans and group containers are not applications.
 */
export function isConnectedAgent(agent: Agent): boolean {
  return (
    agent.kind === "agent" &&
    agent.protocol !== "none" &&
    Boolean(agent.endpoint)
  );
}

function formatLastSeen(iso: string | null): string {
  if (iso === null || iso === "") {
    return "从未";
  }
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return date.toLocaleString("zh-CN", { hour12: false });
}

export interface AgentConnectionsProps {
  /** The application pool: agents a position can be bound to. */
  agents: Agent[];
  positions: Position[];
  /** Why the pool could not be loaded; ``null`` when it loaded. */
  agentsError: string | null;
}

/**
 * The agent applications a position may be bound to, kept apart from the
 * positions themselves. A position is an org slot; the application bound to
 * it can be swapped, so the two are shown as separate tables.
 */
export function AgentConnections({
  agents,
  positions,
  agentsError,
}: AgentConnectionsProps) {
  return (
    <section
      className="console-section agent-connections"
      aria-label="智能体应用连接"
    >
      <div className="console-section-head">
        <h2>智能体应用连接</h2>
        <span className="console-subtitle">
          {agentsError === null
            ? `${agents.length} 个可选的智能体应用`
            : "应用列表加载失败"}
        </span>
      </div>
      {agentsError !== null ? (
        <div className="error-bar" role="alert">
          加载智能体应用失败：{agentsError}
        </div>
      ) : agents.length === 0 ? (
        <p className="status-muted">暂无已建立连接协议的智能体应用。</p>
      ) : (
        <table
          className="task-table agent-connections-table"
          aria-label="智能体应用连接列表"
        >
          <thead>
            <tr>
              <th>名称</th>
              <th>ID</th>
              <th>协议</th>
              <th>端点</th>
              <th>状态</th>
              <th>最近发现</th>
            </tr>
          </thead>
          <tbody>
            {agents.map((agent) => (
              <tr key={agent.id}>
                <td>{agent.name}</td>
                <td className="task-assignee">{agent.id}</td>
                <td>{agent.protocol.toUpperCase()}</td>
                <td className="agent-connections-endpoint">{agent.endpoint}</td>
                <td>
                  <span className="agent-connections-status">
                    <span className={`status-dot status-${agent.status}`} />
                    {STATUS_LABELS[agent.status] ?? "未知"}
                  </span>
                </td>
                <td className="task-updated">
                  {formatLastSeen(agent.last_seen_at)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <div className="console-section-head agent-connections-subhead">
        <h3>职位绑定</h3>
        <span className="console-subtitle">
          职位可更换所绑定的智能体应用（CEO 固定）
        </span>
      </div>
      {positions.length === 0 ? (
        <p className="status-muted">暂无职位数据。</p>
      ) : (
        <table
          className="task-table agent-connections-table"
          aria-label="职位绑定列表"
        >
          <thead>
            <tr>
              <th>职位</th>
              <th>ID</th>
              <th>当前智能体应用</th>
              <th>应用状态</th>
              <th>绑定</th>
            </tr>
          </thead>
          <tbody>
            {positions.map((position) => (
              <tr key={position.id}>
                <td>{position.name}</td>
                <td className="task-assignee">{position.id}</td>
                <td>{position.agent_name ?? position.agent_id}</td>
                <td>
                  <span className="agent-connections-status">
                    <span
                      className={`status-dot status-${position.agent_status}`}
                    />
                    {STATUS_LABELS[position.agent_status] ?? "未知"}
                  </span>
                </td>
                <td>{position.fixed ? "固定" : "可更换"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

import { useState } from "react";
import type { Agent, Edge, Project } from "../types";

const NODE_WIDTH = 180;
const NODE_HEIGHT = 64;
const X_GAP = 220;
const Y_GAP = 140;
const MARGIN = 100;
const TOP_MARGIN = 80;
const SAME_LAYER_LIFT = 52;

const ORG_COLLAPSE_KEY = "superagent.orgchart.collapsed";

function loadCollapsedNodes(): Set<string> {
  try {
    const raw = window.localStorage.getItem(ORG_COLLAPSE_KEY);
    if (raw === null) {
      return new Set();
    }
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) {
      return new Set();
    }
    return new Set(
      parsed.filter((item): item is string => typeof item === "string"),
    );
  } catch {
    return new Set();
  }
}

const DEPTH_LABELS = [
  "决策层",
  "职能层",
  "部门层",
  "项目层",
  "执行层",
  "数据层",
];

export interface OrgLayout {
  positions: Record<string, { x: number; y: number }>;
  width: number;
  height: number;
}

interface OrgHierarchy {
  children: Map<string, string[]>;
  roots: string[];
}

/**
 * Resolve the visual parent/child tree the chart is drawn from. ``parent_id``
 * wins when present; otherwise an incoming organization edge is used to infer
 * the parent: non-human callers are preferred, then the deepest/most connected
 * source, then config order. Parent cycles are broken by treating the node as
 * a root. Edges remain the authorization truth; they do not create children
 * by themselves.
 */
function resolveHierarchy(nodes: Agent[], edges: Edge[]): OrgHierarchy {
  const known = new Set(nodes.map((node) => node.id));
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const index = new Map(nodes.map((node, i) => [node.id, i]));

  const incoming = new Map<string, string[]>();
  const outgoing = new Map<string, string[]>();
  const outgoingCount = new Map<string, number>();
  for (const edge of edges) {
    if (
      edge.from_id === edge.to_id ||
      !known.has(edge.from_id) ||
      !known.has(edge.to_id)
    ) {
      continue;
    }
    const targets = outgoing.get(edge.from_id) ?? [];
    if (!targets.includes(edge.to_id)) {
      targets.push(edge.to_id);
    }
    outgoing.set(edge.from_id, targets);
    outgoingCount.set(
      edge.from_id,
      (outgoingCount.get(edge.from_id) ?? 0) + 1,
    );
    const sources = incoming.get(edge.to_id) ?? [];
    if (!sources.includes(edge.from_id)) {
      sources.push(edge.from_id);
    }
    incoming.set(edge.to_id, sources);
  }

  // Rank = shortest distance from a source node, used only to pick a parent
  // when the config does not pin one.
  const rank = new Map<string, number>();
  const queue: string[] = [];
  for (const node of nodes) {
    if (!incoming.has(node.id)) {
      rank.set(node.id, 0);
      queue.push(node.id);
    }
  }
  if (queue.length === 0 && nodes.length > 0) {
    rank.set(nodes[0].id, 0);
    queue.push(nodes[0].id);
  }
  while (queue.length > 0) {
    const id = queue.shift() as string;
    const nextRank = (rank.get(id) ?? 0) + 1;
    for (const target of outgoing.get(id) ?? []) {
      if (!rank.has(target)) {
        rank.set(target, nextRank);
        queue.push(target);
      }
    }
  }

  const parentOf = new Map<string, string>();
  for (const node of nodes) {
    if (
      node.parent_id !== null &&
      node.parent_id !== node.id &&
      known.has(node.parent_id)
    ) {
      parentOf.set(node.id, node.parent_id);
    }
  }
  for (const node of nodes) {
    if (parentOf.has(node.id) || !incoming.has(node.id)) {
      continue;
    }
    const sources = incoming.get(node.id) as string[];
    const nonHuman = sources.filter(
      (id) => byId.get(id)?.kind !== "human",
    );
    const candidates = nonHuman.length > 0 ? nonHuman : sources;
    candidates.sort((a, b) => {
      const rankDiff = (rank.get(b) ?? 0) - (rank.get(a) ?? 0);
      if (rankDiff !== 0) {
        return rankDiff;
      }
      const outDiff =
        (outgoingCount.get(b) ?? 0) - (outgoingCount.get(a) ?? 0);
      if (outDiff !== 0) {
        return outDiff;
      }
      return (index.get(a) ?? 0) - (index.get(b) ?? 0);
    });
    parentOf.set(node.id, candidates[0]);
  }

  const children = new Map<string, string[]>();
  const roots: string[] = [];
  for (const node of nodes) {
    const parent = parentOf.get(node.id);
    if (parent === undefined) {
      roots.push(node.id);
      continue;
    }
    // Break parent cycles: if walking up reaches this node, treat it as a
    // root instead of recursing forever.
    let cursor: string | undefined = parent;
    const seen = new Set<string>();
    let cycle = false;
    while (cursor !== undefined) {
      if (cursor === node.id) {
        cycle = true;
        break;
      }
      if (seen.has(cursor)) {
        break;
      }
      seen.add(cursor);
      cursor = parentOf.get(cursor);
    }
    if (cycle) {
      roots.push(node.id);
      continue;
    }
    const siblings = children.get(parent) ?? [];
    siblings.push(node.id);
    children.set(parent, siblings);
  }
  return { children, roots };
}

/** Every node below ``id`` (children, grandchildren, …), cycle-safe. */
function descendantsOf(
  children: Map<string, string[]>,
  id: string,
): string[] {
  const result: string[] = [];
  const seen = new Set<string>([id]);
  const stack = [...(children.get(id) ?? [])];
  while (stack.length > 0) {
    const next = stack.pop() as string;
    if (seen.has(next)) {
      continue;
    }
    seen.add(next);
    result.push(next);
    for (const kid of children.get(next) ?? []) {
      stack.push(kid);
    }
  }
  return result;
}

/**
 * Deterministic layered layout.
 *
 * The visual tree comes from ``parent_id`` when the org config provides it,
 * otherwise it is inferred from edges (see ``resolveHierarchy``).
 */
export function layoutOrg(nodes: Agent[], edges: Edge[]): OrgLayout {
  const { children, roots } = resolveHierarchy(nodes, edges);

  const positions: Record<string, { x: number; y: number }> = {};
  const visited = new Set<string>();
  let leafIndex = 0;

  const place = (id: string, depth: number): number => {
    visited.add(id);
    const kids = (children.get(id) ?? []).filter((kid) => !visited.has(kid));
    let centerX: number;
    if (kids.length === 0) {
      centerX = leafIndex * X_GAP + MARGIN + NODE_WIDTH / 2;
      leafIndex += 1;
    } else {
      const childCenters = kids.map((kid) => place(kid, depth + 1));
      centerX =
        (Math.min(...childCenters) + Math.max(...childCenters)) / 2;
    }
    positions[id] = {
      x: centerX - NODE_WIDTH / 2,
      y: depth * Y_GAP + TOP_MARGIN,
    };
    return centerX;
  };

  for (const root of roots) {
    if (!visited.has(root)) {
      place(root, 0);
    }
  }
  // Nodes trapped in a parent cycle have no root; place them deterministically.
  for (const node of nodes) {
    if (!visited.has(node.id)) {
      place(node.id, 0);
    }
  }

  const placed = Object.values(positions);
  if (placed.length === 0) {
    return { positions, width: 0, height: 0 };
  }
  const maxX = Math.max(...placed.map((position) => position.x));
  const maxY = Math.max(...placed.map((position) => position.y));
  return {
    positions,
    width: maxX + NODE_WIDTH + MARGIN,
    height: maxY + NODE_HEIGHT + MARGIN,
  };
}

export interface OrgChartProps {
  nodes: Agent[];
  edges: Edge[];
  activeTaskCounts: Record<string, number>;
  /** Department position ids: static headings, not clickable posts. */
  departmentIds?: string[];
  onSelectAgent: (id: string) => void;
}

/**
 * The console org: only what is running, no structure.
 *
 * Departments never appear — they are sidebar headings, not posts.  A
 * concrete project appears only while it is active with work in flight,
 * together with its members and the path up to the root; idle, paused and
 * canceled projects (and every other idle post) drop out, leaving just the
 * standing decision core (humans and their direct agent reports).
 *
 * When a running project's structural parent was a department that is now
 * removed, the project hangs under the removed parent's own parent, so the
 * chart stays connected without drawing headings.
 */
export function filterConsoleOrg(
  nodes: Agent[],
  edges: Edge[],
  activeTaskCounts: Record<string, number>,
  departmentIds: Set<string> = new Set(),
  projects: Project[] = [],
): { nodes: Agent[]; edges: Edge[] } {
  if (nodes.length === 0) {
    return { nodes, edges };
  }
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const keep = new Set<string>();
  for (const node of nodes) {
    const isRoot = node.parent_id === null || !byId.has(node.parent_id);
    if (node.kind === "human" || isRoot) {
      keep.add(node.id);
      continue;
    }
    if (node.kind === "agent" && node.parent_id !== null) {
      const parent = byId.get(node.parent_id);
      if (parent?.kind === "human") {
        keep.add(node.id);
      }
    }
  }
  // Only live projects: an active project with work in flight.
  const liveProjects = projects.filter(
    (project) =>
      project.status === "active" && project.task_counts.active > 0,
  );
  const liveProjectNodes = new Set(
    liveProjects.map((project) => `project:${project.lead_id}`),
  );
  for (const project of liveProjects) {
    const projectNodeId = `project:${project.lead_id}`;
    if (!byId.has(projectNodeId)) {
      continue;
    }
    keep.add(projectNodeId);
    for (const member of project.members) {
      if (byId.has(member.id)) {
        keep.add(member.id);
      }
    }
    // The path up to the root, skipping departments.
    let cursor: string | null = projectNodeId;
    const seen = new Set<string>();
    while (cursor !== null && !seen.has(cursor)) {
      seen.add(cursor);
      if (!departmentIds.has(cursor)) {
        keep.add(cursor);
      }
      cursor = byId.get(cursor)?.parent_id ?? null;
    }
  }
  // Any other agent that currently owns work keeps its own path — except an
  // agent inside a project: a non-live project's tasks are held, so its
  // members never count as running on their own.
  const memberProject = new Map<string, Project>();
  for (const project of projects) {
    for (const member of project.members) {
      memberProject.set(member.id, project);
    }
  }
  for (const node of nodes) {
    if (node.kind !== "agent" || departmentIds.has(node.id)) {
      continue;
    }
    const project = memberProject.get(node.id);
    if (project !== undefined && !liveProjects.includes(project)) {
      continue;
    }
    const active = activeTaskCounts[node.id] ?? node.active_tasks ?? 0;
    if (active <= 0) {
      continue;
    }
    let cursor: string | null = node.id;
    const seen = new Set<string>();
    while (cursor !== null && !seen.has(cursor)) {
      seen.add(cursor);
      if (!departmentIds.has(cursor)) {
        keep.add(cursor);
      }
      cursor = byId.get(cursor)?.parent_id ?? null;
    }
  }
  // Departments are structure: never drawn on the console org.
  for (const id of departmentIds) {
    keep.delete(id);
  }
  // A kept child whose parent was a department hangs under the nearest kept
  // ancestor instead, so the chart stays connected.
  const nextNodes = nodes
    .filter((node) => keep.has(node.id))
    .map((node) => {
      if (node.parent_id === null || keep.has(node.parent_id)) {
        return node;
      }
      let cursor: string | null = byId.get(node.parent_id)?.parent_id ?? null;
      const seen = new Set<string>();
      while (cursor !== null && !keep.has(cursor) && !seen.has(cursor)) {
        seen.add(cursor);
        cursor = byId.get(cursor)?.parent_id ?? null;
      }
      return cursor === null ? node : { ...node, parent_id: cursor };
    });
  const keptIds = new Set(nextNodes.map((node) => node.id));
  const nextEdges = edges.filter(
    (edge) => keptIds.has(edge.from_id) && keptIds.has(edge.to_id),
  );
  // Keep every live project node reachable even when its config edge went
  // through a removed department.
  const linked = new Set(nextEdges.map((edge) => edge.to_id));
  for (const node of nextNodes) {
    if (!liveProjectNodes.has(node.id) || node.parent_id === null) {
      continue;
    }
    if (linked.has(node.id)) {
      continue;
    }
    nextEdges.push({
      from_id: node.parent_id,
      to_id: node.id,
      label: "管理",
      variant: "solid",
    });
  }
  return { nodes: nextNodes, edges: nextEdges };
}

/**
 * Insert one concrete-project node per project, reparenting its members under
 * it.  Project A becomes ``project:lead-a`` (「项目 A」) hanging under the
 * 「项目」 department; the lead, the letter-matched consultant and verifier,
 * and every executor under the lead move to it.  This keeps the 项目层 row
 * showing concrete projects instead of leads.
 *
 * Returns new arrays; the input org is not mutated.
 */
export function buildProjectOrg(
  nodes: Agent[],
  edges: Edge[],
  projects: Project[],
): { nodes: Agent[]; edges: Edge[] } {
  if (projects.length === 0) {
    return { nodes, edges };
  }
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const projectNodeId = (leadId: string): string => `project:${leadId}`;
  const created: Agent[] = [];
  const parentOf = new Map<string, string>();
  const memberOf = new Set<string>();
  for (const project of projects) {
    if (!byId.has(project.lead_id)) {
      continue;
    }
    // The project node takes the lead's place: it hangs where the lead did,
    // so an org without departments still nests projects under the CEO.
    const leadParent = byId.get(project.lead_id)?.parent_id ?? null;
    created.push({
      id: projectNodeId(project.lead_id),
      name: project.name,
      kind: "group",
      protocol: "none",
      endpoint: null,
      parent_id: leadParent,
      status: "unknown",
      last_seen_at: null,
      active_tasks: 0,
    });
    for (const member of project.members) {
      if (!byId.has(member.id)) {
        continue;
      }
      // Only reparent the lead and its direct reports; a consultant or
      // verifier that hangs elsewhere in the org is drawn under the project
      // anyway, but its structural parent stays for other views.
      parentOf.set(member.id, projectNodeId(project.lead_id));
      memberOf.add(member.id);
    }
  }
  if (created.length === 0) {
    return { nodes, edges };
  }
  const projectNodes = new Set(created.map((node) => node.id));
  const nextNodes = [
    ...nodes.map((node) =>
      parentOf.has(node.id)
        ? { ...node, parent_id: parentOf.get(node.id) as string }
        : node,
    ),
    ...created,
  ];
  // Replace incoming edges of each reparented member with one from its
  // project node; add the project node's own edge to its new parent.
  const kept = edges.filter((edge) => !memberOf.has(edge.to_id));
  const added: Edge[] = [];
  for (const project of projects) {
    const nodeId = projectNodeId(project.lead_id);
    if (!projectNodes.has(nodeId)) {
      continue;
    }
    const parent = projectNodes.has(nodeId)
      ? nextNodes.find((node) => node.id === nodeId)?.parent_id ?? null
      : null;
    if (parent !== null) {
      added.push({
        from_id: parent,
        to_id: nodeId,
        label: "管理",
        variant: "solid",
      });
    }
    for (const member of project.members) {
      if (!byId.has(member.id)) {
        continue;
      }
      added.push({
        from_id: nodeId,
        to_id: member.id,
        label: "成员",
        variant: "solid",
      });
    }
  }
  return { nodes: nextNodes, edges: [...kept, ...added] };
}

interface EdgeGeometry {
  path: string;
  labelX: number;
  labelY: number;
  long: boolean;
}

function edgeGeometry(
  from: { x: number; y: number },
  to: { x: number; y: number },
): EdgeGeometry {
  const x1 = from.x + NODE_WIDTH / 2;
  const y1 = from.y + NODE_HEIGHT;
  const x2 = to.x + NODE_WIDTH / 2;
  const y2 = to.y;
  const sameLayer = Math.abs(y2 - from.y) < 1;

  if (sameLayer) {
    // Lateral authorization edge (e.g. coordinator → reviewer): arc above
    // the row so the line does not cut through sibling cards.
    const lift = SAME_LAYER_LIFT;
    return {
      path: `M ${x1} ${from.y} C ${x1} ${from.y - lift}, ${x2} ${to.y - lift}, ${x2} ${to.y}`,
      labelX: (x1 + x2) / 2,
      labelY: from.y - lift - 6,
      long: false,
    };
  }

  const verticalSpan = y2 - y1;
  const horizontalSpan = Math.abs(x2 - x1);
  const long =
    Math.abs(verticalSpan) > Y_GAP + 20 || horizontalSpan > X_GAP * 2.5;
  const midY = (y1 + y2) / 2;
  return {
    path: `M ${x1} ${y1} C ${x1} ${midY}, ${x2} ${midY}, ${x2} ${y2}`,
    // Long edges pass over an intermediate row; label near the target so it
    // does not sit on top of unrelated cards.
    labelX: long ? x2 : (x1 + x2) / 2,
    labelY: long ? y2 - 10 : midY - 8,
    long,
  };
}

export function OrgChart({
  nodes,
  edges,
  activeTaskCounts,
  departmentIds = [],
  onSelectAgent,
}: OrgChartProps) {
  const departments = new Set(departmentIds);
  const [collapsed, setCollapsed] = useState<Set<string>>(loadCollapsedNodes);

  function toggleNode(nodeId: string): void {
    setCollapsed((previous) => {
      const next = new Set(previous);
      if (next.has(nodeId)) {
        next.delete(nodeId);
      } else {
        next.add(nodeId);
      }
      try {
        window.localStorage.setItem(
          ORG_COLLAPSE_KEY,
          JSON.stringify([...next]),
        );
      } catch {
        // Storage can be unavailable; the toggle still works for this render.
      }
      return next;
    });
  }

  const { children } = resolveHierarchy(nodes, edges);
  // Collapsing a node hides its whole subtree; the collapsed node itself
  // stays drawn and shows "+N" for the descendants it is hiding.
  const hidden = new Set<string>();
  for (const id of collapsed) {
    for (const descendant of descendantsOf(children, id)) {
      hidden.add(descendant);
    }
  }
  const visibleNodes = nodes.filter((node) => !hidden.has(node.id));
  const visibleNodeIds = new Set(visibleNodes.map((node) => node.id));
  const visibleEdges = edges.filter(
    (edge) => visibleNodeIds.has(edge.from_id) && visibleNodeIds.has(edge.to_id),
  );
  const { positions, width, height } = layoutOrg(visibleNodes, visibleEdges);

  const depths = [...new Set(Object.values(positions).map((p) => p.y))]
    .sort((a, b) => a - b);
  const depthLabel = (y: number): string | null => {
    const depth = Math.round((y - TOP_MARGIN) / Y_GAP);
    if (depth < 0) {
      return null;
    }
    // The minimal org (boss → CEO → leads → executors) has four layers and
    // should read as decision/function/project/execution.  The full v9 shape
    // adds department and data layers; use the longer taxonomy there.
    const labels =
      depths.length <= 4
        ? ["决策层", "职能层", "项目层", "执行层"]
        : DEPTH_LABELS;
    return labels[depth] ?? null;
  };
  // Long edges from several callers can target the same node; stack their
  // labels upward instead of drawing them on top of each other.
  const longLabelsByTarget = new Map<string, number>();

  return (
    <div className="org-chart-scroll">
      <svg
        className="org-chart"
        width={Math.max(width, 1)}
        height={Math.max(height, 1)}
        viewBox={`0 0 ${Math.max(width, 1)} ${Math.max(height, 1)}`}
        role="img"
        aria-label="组织图"
      >
        <g className="org-depths">
          {depths.map((y) => {
            const label = depthLabel(y);
            if (label === null) {
              return null;
            }
            return (
              <text
                key={y}
                className="org-depth-label"
                x={12}
                y={y + NODE_HEIGHT / 2}
                dominantBaseline="middle"
              >
                {label}
              </text>
            );
          })}
        </g>
        <g className="org-edges">
          {visibleEdges.map((edge, index) => {
            const from = positions[edge.from_id];
            const to = positions[edge.to_id];
            if (!from || !to) {
              return null;
            }
            const geometry = edgeGeometry(from, to);
            let labelY = geometry.labelY;
            if (geometry.long) {
              const prior = longLabelsByTarget.get(edge.to_id) ?? 0;
              longLabelsByTarget.set(edge.to_id, prior + 1);
              labelY -= prior * 16;
            }
            return (
              <g
                key={`${edge.from_id}-${edge.to_id}-${index}`}
                data-from={edge.from_id}
                data-to={edge.to_id}
                className={`org-edge org-edge-${edge.variant}${
                  geometry.long ? " org-edge-long" : ""
                }`}
              >
                <title>{`${edge.from_id} → ${edge.to_id}: ${edge.label}`}</title>
                <path className="org-edge-path" d={geometry.path} />
                <text
                  className="org-edge-label"
                  x={geometry.labelX}
                  y={labelY}
                  textAnchor="middle"
                >
                  {edge.label}
                </text>
              </g>
            );
          })}
        </g>
        <g className="org-nodes">
          {visibleNodes.map((node) => {
            const position = positions[node.id];
            if (!position) {
              return null;
            }
            const taskCount = activeTaskCounts[node.id] ?? 0;
            const isGroup = node.kind === "group";
            // A department is a heading in the org, not a post that takes
            // work: it renders like a container node and cannot be selected.
            const isDepartment = departments.has(node.id);
            // A concrete project is a container too, and is labelled so.
            const isProject =
              node.id.startsWith("project:") ||
              node.id.startsWith("project-");
            const isStatic = isGroup || isDepartment;
            const kindLabel = isDepartment
              ? "部门"
              : isProject
                ? "项目"
                : node.kind === "agent"
                  ? "智能体"
                  : node.kind === "human"
                    ? "人类"
                    : "组件";
            const meta =
              isDepartment || node.protocol === "none"
                ? kindLabel
                : `${kindLabel} · ${node.protocol.toUpperCase()}`;
            const hasChildren = (children.get(node.id)?.length ?? 0) > 0;
            const isCollapsed = collapsed.has(node.id);
            const hiddenCount = isCollapsed
              ? descendantsOf(children, node.id).length
              : 0;
            return (
              <g
                key={node.id}
                className={`org-node org-node-${node.kind}${
                  isStatic ? " org-node-static" : ""
                }`}
                transform={`translate(${position.x}, ${position.y})`}
                role={isStatic ? undefined : "button"}
                tabIndex={isStatic ? undefined : 0}
                aria-label={node.name}
                onClick={isStatic ? undefined : () => onSelectAgent(node.id)}
                onKeyDown={
                  isStatic
                    ? undefined
                    : (event) => {
                        if (event.key === "Enter" || event.key === " ") {
                          event.preventDefault();
                          onSelectAgent(node.id);
                        }
                      }
                }
              >
                <rect
                  className="org-node-box"
                  width={NODE_WIDTH}
                  height={NODE_HEIGHT}
                  rx={10}
                />
                {!isStatic && (
                  <circle
                    className={`status-dot status-${node.status}`}
                    cx={NODE_WIDTH - 16}
                    cy={16}
                    r={5}
                  />
                )}
                <text className="org-node-name" x={16} y={26}>
                  {node.name}
                </text>
                <text className="org-node-meta" x={16} y={48}>
                  {meta}
                </text>
                {!isStatic && taskCount > 0 && (
                  <text
                    className="org-node-count"
                    x={NODE_WIDTH - 16}
                    y={50}
                    textAnchor="end"
                  >
                    {taskCount} 个任务
                  </text>
                )}
                {hasChildren && (
                  <g
                    className={`org-node-toggle${
                      isCollapsed ? " org-node-toggle-collapsed" : ""
                    }`}
                    role="button"
                    tabIndex={0}
                    aria-expanded={!isCollapsed}
                    aria-label={
                      isCollapsed
                        ? `展开 ${node.name} 的下属`
                        : `折叠 ${node.name} 的下属`
                    }
                    onClick={(event) => {
                      event.stopPropagation();
                      toggleNode(node.id);
                    }}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") {
                        event.preventDefault();
                        event.stopPropagation();
                        toggleNode(node.id);
                      }
                    }}
                  >
                    <rect
                      className="org-toggle-box"
                      x={NODE_WIDTH / 2 - 20}
                      y={NODE_HEIGHT - 10}
                      width={40}
                      height={20}
                      rx={10}
                    />
                    <text
                      className="org-toggle-icon"
                      x={NODE_WIDTH / 2 - (hiddenCount > 0 ? 12 : 0)}
                      y={NODE_HEIGHT}
                      dominantBaseline="central"
                      textAnchor="middle"
                    >
                      {isCollapsed ? "▸" : "▾"}
                    </text>
                    {hiddenCount > 0 && (
                      <text
                        className="org-toggle-count"
                        x={NODE_WIDTH / 2 + 8}
                        y={NODE_HEIGHT}
                        dominantBaseline="central"
                        textAnchor="middle"
                      >
                        +{hiddenCount}
                      </text>
                    )}
                  </g>
                )}
              </g>
            );
          })}
        </g>
      </svg>
    </div>
  );
}

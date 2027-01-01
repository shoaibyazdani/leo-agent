/**
 * Subagent tree rollups (T6).
 *
 * `agent_runs` rows carry a task id, and the owning task's metadata carries
 * `parent_task_id`. Folding those links gives the tree the transcript wants:
 * depth for indentation, descendant count, and how many runs in the subtree
 * are still running. A missing parent or a cycle is treated as a root rather
 * than dropping the row.
 */

import { oneLine } from "./protocol";
import { GRAPHEME_SEGMENTER } from "./width";

export interface AgentNode {
  id: string;
  task_id?: string;
  parent_task_id?: string;
  agent_id: string;
  label?: string;
  status: string;
  task_status?: string;
  started_at?: string;
  finished_at?: string;
  run_count?: number;
}

export interface AgentRollup extends AgentNode {
  depth: number;
  descendants: number;
  running: number;
}

export function buildAgentTree(nodes: AgentNode[]): AgentRollup[] {
  // A task can have several runs (retries). Fold them into the newest run so
  // children attach to one node per task and the tree is not inflated.
  const folded: AgentNode[] = [];
  const byTask = new Map<string, AgentNode>();
  for (const node of nodes) {
    if (!node.task_id) {
      folded.push({ ...node, run_count: node.run_count || 1 });
      continue;
    }
    const existing = byTask.get(node.task_id);
    if (existing) {
      existing.run_count = (existing.run_count || 1) + 1;
      continue;
    }
    const copy = { ...node, run_count: node.run_count || 1 };
    byTask.set(node.task_id, copy);
    folded.push(copy);
  }

  const byId = new Map(folded.map((node) => [node.id, node]));
  const taskOwner = new Map<string, string>();
  for (const node of folded) {
    if (node.task_id && !taskOwner.has(node.task_id)) taskOwner.set(node.task_id, node.id);
  }

  const children = new Map<string, string[]>();
  const roots: string[] = [];
  for (const node of folded) {
    const parent = node.parent_task_id
      ? taskOwner.get(node.parent_task_id)
      : undefined;
    if (parent && parent !== node.id && byId.has(parent)) {
      const list = children.get(parent) || [];
      list.push(node.id);
      children.set(parent, list);
    } else {
      roots.push(node.id);
    }
  }

  const newestFirst = (ids: string[]) =>
    ids.sort((left, right) => {
      const a = byId.get(left)?.started_at || "";
      const b = byId.get(right)?.started_at || "";
      return b.localeCompare(a) || left.localeCompare(right);
    });
  newestFirst(roots);
  for (const ids of children.values()) newestFirst(ids);

  const rollups = new Map<string, { descendants: number; running: number }>();
  const rollup = (
    id: string,
    path: Set<string>,
  ): { descendants: number; running: number } => {
    const cached = rollups.get(id);
    if (cached) return cached;
    if (path.has(id)) return { descendants: 0, running: 0 };
    const next = new Set(path);
    next.add(id);
    let descendants = 0;
    let running = byId.get(id)?.status === "running" ? 1 : 0;
    for (const child of children.get(id) || []) {
      const sub = rollup(child, next);
      descendants += 1 + sub.descendants;
      running += sub.running;
    }
    const value = { descendants, running };
    rollups.set(id, value);
    return value;
  };

  const out: AgentRollup[] = [];
  const walk = (id: string, depth: number, seen: Set<string>) => {
    if (seen.has(id)) return;
    const node = byId.get(id);
    if (!node) return;
    const next = new Set(seen);
    next.add(id);
    const value = rollup(id, new Set());
    out.push({
      ...node,
      depth,
      // Corrupt cycles can make a cached rollup count an ancestor; a node can
      // never have more descendants than the tree has other rows.
      descendants: Math.min(value.descendants, Math.max(0, folded.length - 1)),
      running: value.running,
    });
    for (const child of children.get(id) || []) walk(child, depth + 1, next);
  };
  for (const root of roots) walk(root, 0, new Set());
  // A cycle has no root; still show every row once.
  for (const node of folded) {
    if (!out.some((item) => item.id === node.id)) walk(node.id, 0, new Set());
  }
  return out;
}

export function filterAgents(rows: AgentRollup[], query: string): AgentRollup[] {
  const needle = String(query || "").trim().toLowerCase();
  if (!needle) return rows;
  return rows.filter((row) =>
    `${row.agent_id} ${row.label || ""} ${row.status} ${row.task_status || ""}`
      .toLowerCase()
      .includes(needle),
  );
}

function agentLabel(value?: string): string {
  // Sanitize objective text before measuring: it is arbitrary task input,
  // not a single-line identifier. oneLine removes CSI and C0 controls.
  const text = oneLine(value?.replace(/[\u0080-\u009f]/g, " "), Infinity);
  let prefix = "";
  let count = 0;
  for (const { segment } of GRAPHEME_SEGMENTER.segment(text)) {
    if (count++ === 40) return `${prefix}…`;
    prefix += segment;
  }
  return prefix;
}

export function agentLine(row: AgentRollup): string {
  const indent = "  ".repeat(Math.max(0, row.depth));
  const objective = agentLabel(row.label);
  const label = objective ? ` · ${objective}` : "";
  const runs = (row.run_count || 1) > 1 ? ` · ×${row.run_count}` : "";
  const rollup = row.descendants > 0 ? ` · ⧉${row.descendants}` : "";
  const running = row.running > 0 ? ` · ${row.running} running` : "";
  return `${indent}${row.agent_id || "agent"} [${row.status}]${label}${runs}${rollup}${running}`;
}

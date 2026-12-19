/**
 * Transcript trail grouping (T6).
 *
 * Thinking and tool rows arrive one event at a time. Rendering every one of
 * them buries the answer, so adjacent rows of the same kind become one
 * collapsible trail with a count. The screen owns the collapsed booleans; this
 * module is pure so the grouping rules are tested without a terminal.
 */

export type RowKind = "user" | "assistant" | "thinking" | "tool" | "system";

export interface Row {
  id: string;
  kind: RowKind;
  text: string;
  done?: boolean;
}

export type TrailKind = "thinking" | "tool";

export interface TrailState {
  thinking: boolean;
  tool: boolean;
}

export type DisplayRow =
  | { type: "row"; row: Row }
  | {
      type: "trail";
      id: string;
      kind: TrailKind;
      rows: Row[];
      count: number;
      collapsed: boolean;
    };

/** Thinking starts folded; tool rows stay visible until folded by hand. */
export const DEFAULT_TRAILS: TrailState = { thinking: true, tool: false };

function isTrailKind(kind: RowKind): kind is TrailKind {
  return kind === "thinking" || kind === "tool";
}

/**
 * Collapse each run of adjacent same-kind rows into one trail.
 *
 * A single row is not a trail: it renders exactly as before, so a one-shot
 * tool call never hides behind a disclosure. A run is broken only by a row of
 * another kind, which keeps the transcript's real order.
 */
export function buildTrails(rows: Row[], state: TrailState): DisplayRow[] {
  const out: DisplayRow[] = [];
  let position = 0;
  while (position < rows.length) {
    const row = rows[position];
    if (!isTrailKind(row.kind)) {
      out.push({ type: "row", row });
      position += 1;
      continue;
    }
    let end = position;
    while (end < rows.length && rows[end].kind === row.kind) end += 1;
    const group = rows.slice(position, end);
    if (group.length === 1) {
      out.push({ type: "row", row: group[0] });
    } else {
      out.push({
        type: "trail",
        id: group[0].id,
        kind: row.kind,
        rows: group,
        count: group.length,
        collapsed: state[row.kind],
      });
    }
    position = end;
  }
  return out;
}

export function toggleTrails(state: TrailState, kind: TrailKind): TrailState {
  return { ...state, [kind]: !state[kind] };
}

export function trailSummary(entry: {
  kind: TrailKind;
  count: number;
  collapsed: boolean;
}): string {
  const marker = entry.collapsed ? "▸" : "▾";
  const label =
    entry.kind === "thinking"
      ? "thinking"
      : entry.count === 1
        ? "tool call"
        : "tool calls";
  return `${marker} ${label} · ${entry.count}`;
}

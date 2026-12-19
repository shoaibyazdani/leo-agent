/**
 * Transcript trail grouping (T6).
 *
 * Thinking and tool rows arrive one event at a time. Rendering every one of
 * them buries the answer, so adjacent rows of the same kind become one
 * collapsible trail with a count. The screen owns the collapsed booleans; this
 * module is pure so the grouping rules are tested without a terminal.
 */

import { parseMarkdown, type MarkdownBlock } from "./markdown";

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
  | { type: "separator"; id: string }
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
 * Thinking is special: a finished single thinking row is still a trail (the
 * live flow streams a whole block into one row), while a live row stays plain
 * so the operator sees it arrive. Tool rows keep the singleton passthrough --
 * one call already renders as one row. A run is broken only by a row of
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
    const foldableThinking =
      row.kind === "thinking" && Boolean(group[0].done);
    if (group.length === 1 && !foldableThinking) {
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

/** Rendered lines for one entry (a row or separator is one line). */
export function displayHeight(entry: DisplayRow): number {
  if (entry.type === "row" || entry.type === "separator") return 1;
  return 1 + (entry.collapsed ? 0 : entry.rows.length);
}

/**
 * Insert a separator before every user turn after the first.
 *
 * Making it a display entry (rather than a line drawn during rendering) means
 * the tail budget counts it: the transcript box can no longer clip the newest
 * rows to make room for rules it did not budget.
 */
export function withTurnSeparators(entries: DisplayRow[]): DisplayRow[] {
  const out: DisplayRow[] = [];
  let seenUser = false;
  for (const entry of entries) {
    if (entry.type === "row" && entry.row.kind === "user") {
      if (seenUser) out.push({ type: "separator", id: `sep-${entry.row.id}` });
      seenUser = true;
    }
    out.push(entry);
  }
  return out;
}

/**
 * Tail the display by rendered lines, not entries.
 *
 * An expanded trail is many lines but one entry. Tailing entries alone lets a
 * long expanded tool run overflow the transcript box and clip the newest rows
 * after it. When an expanded trail cannot fit in the remaining budget, keep
 * its header and only its newest rows: the tail is what must stay visible.
 */
export function tailDisplay(entries: DisplayRow[], limit: number): DisplayRow[] {
  if (limit <= 0) return [];
  const kept: DisplayRow[] = [];
  let used = 0;
  for (let index = entries.length - 1; index >= 0; index -= 1) {
    const entry = entries[index];
    const height = displayHeight(entry);
    if (used + height <= limit) {
      kept.push(entry);
      used += height;
      continue;
    }
    if (entry.type === "trail" && !entry.collapsed) {
      const room = limit - used - 1;
      if (room > 0) {
        kept.push({ ...entry, rows: entry.rows.slice(-room) });
        used = limit;
      }
    }
    break;
  }
  return kept.reverse();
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

/**
 * The newest user message, for the sticky prompt above the composer.
 *
 * It is the turn's anchor while tools and thinking scroll past, so the screen
 * keeps showing what the operator actually asked.
 */
export function lastUserPrompt(rows: Row[]): string {
  for (let index = rows.length - 1; index >= 0; index -= 1) {
    if (rows[index].kind === "user") return rows[index].text;
  }
  return "";
}

export type FlatLine =
  | { type: "text"; id: string; row: Row; text: string; height: number }
  | { type: "separator"; id: string; height: number }
  | {
      type: "trailHeader";
      id: string;
      trail: Extract<DisplayRow, { type: "trail" }>;
      height: number;
    }
  | {
      type: "markdown";
      id: string;
      row: Row;
      block: MarkdownBlock;
      text: string;
      first: boolean;
      last: boolean;
      height: number;
    };

/**
 * Approximate the wrapped height of one logical line.
 *
 * Ink wraps by terminal cells; this greedy word walk counts code points, which
 * is exact for ASCII and close enough for wide characters. Over-estimating is
 * safe (the tail keeps a line too many); under-estimating is not, so long
 * unbroken words are split by the limit.
 */
export function wrappedHeight(text: string, width: number): number {
  const limit = Math.max(1, Math.trunc(width) || 1);
  if (!text) return 1;
  let total = 0;
  for (const paragraph of String(text).split("\n")) {
    if (!paragraph) {
      total += 1;
      continue;
    }
    let used = 0;
    let lines = 1;
    for (const token of paragraph.split(/(\s+)/)) {
      if (!token) continue;
      const length = [...token].length;
      if (used + length <= limit) {
        used += length;
        continue;
      }
      if (length > limit) {
        lines += Math.ceil(length / limit) - 1;
        used = length % limit || limit;
      } else {
        lines += 1;
        used = length;
      }
    }
    total += lines;
  }
  return Math.max(1, total);
}

/**
 * Expand display entries into the exact lines the screen paints.
 *
 * Every logical line becomes its own entry with a width-aware height, so a
 * long reply is many scrollable lines rather than one un-scrollable row.
 * Scrolling and the scrollbar work on the summed height.
 */
export function flattenDisplay(
  entries: DisplayRow[],
  width = 80,
): FlatLine[] {
  const out: FlatLine[] = [];
  const pushTextLines = (
    baseId: string,
    rowKind: RowKind,
    row: Row,
    text: string,
    transform: (line: string, index: number) => string = (line) => line,
  ) => {
    const lines = String(text ?? "").split("\n");
    for (const [index, raw] of lines.entries()) {
      const line = transform(raw, index);
      out.push({
        type: "text",
        id: `${baseId}-${index}`,
        row,
        text: line,
        height: wrappedHeight(`${rowKind === "user" ? "● " : ""}${line}`, width),
      });
    }
  };

  for (const entry of entries) {
    if (entry.type === "row") {
      const row = entry.row;
      if (row.kind === "assistant") {
        for (const block of parseMarkdown(row.text, { live: !row.done })) {
          const lines = String(block.text ?? "").split("\n");
          for (const [index, line] of lines.entries()) {
            const prefix =
              block.kind === "code"
                ? "  "
                : block.kind === "quote"
                  ? "│ "
                  : block.kind === "heading" && index === 0
                    ? `${"#".repeat(block.level ?? 1)} `
                    : "";
            out.push({
              type: "markdown",
              id: `${row.id}-${block.id}-${index}`,
              row,
              block,
              text: line,
              first: index === 0,
              last: index === lines.length - 1,
              height: wrappedHeight(prefix + line, width),
            });
          }
        }
      } else {
        pushTextLines(row.id, row.kind, row, row.text);
      }
    } else if (entry.type === "separator") {
      out.push({ type: "separator", id: entry.id, height: 1 });
    } else {
      out.push({
        type: "trailHeader",
        id: `trail-${entry.id}`,
        trail: entry,
        height: 1,
      });
      if (!entry.collapsed) {
        for (const row of entry.rows) {
          pushTextLines(`${entry.id}-${row.id}`, row.kind, row, row.text);
        }
      }
    }
  }
  return out;
}

export function totalHeight(lines: Array<{ height: number }>): number {
  return lines.reduce((total, line) => total + Math.max(1, line.height || 1), 0);
}

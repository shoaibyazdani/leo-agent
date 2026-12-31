/**
 * Transcript trail grouping (T6).
 *
 * Thinking and tool rows arrive one event at a time. Rendering every one of
 * them buries the answer, so adjacent rows of the same kind become one
 * collapsible trail with a count. The screen owns the collapsed booleans; this
 * module is pure so the grouping rules are tested without a terminal.
 */

import { parseMarkdownMemo, type MarkdownBlock } from "./markdown";
import { GRAPHEME_SEGMENTER, displayWidth, graphemeWidth } from "./width";

export type RowKind =
  | "user"
  | "assistant"
  | "thinking"
  | "tool"
  | "system"
  | "error";

export type RoleLabels = Record<RowKind, string>;

export const DEFAULT_ROLE_LABELS: RoleLabels = {
  user: "You: ",
  assistant: "LEO: ",
  thinking: "Thinking: ",
  tool: "Tool: ",
  system: "System: ",
  error: "Error: ",
};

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
  | { type: "text"; id: string; row: Row; text: string; height: 1 }
  | { type: "separator"; id: string; height: 1 }
  | { type: "blank"; id: string; height: 1 }
  | {
      type: "trailHeader";
      id: string;
      trail: Extract<DisplayRow, { type: "trail" }>;
      height: 1;
    }
  | {
      type: "markdown";
      id: string;
      row: Row;
      block: MarkdownBlock;
      text: string;
      last: boolean;
      height: 1;
    };

export function rowPrefix(
  kind: RowKind,
  labels: Partial<RoleLabels> = DEFAULT_ROLE_LABELS,
): string {
  return labels[kind] ?? DEFAULT_ROLE_LABELS[kind];
}

function splitAtWidth(text: string, limit: number): [string, string] {
  let head = "";
  let used = 0;
  let offset = 0;
  for (const { segment } of GRAPHEME_SEGMENTER.segment(text)) {
    const width = graphemeWidth(segment);
    // Always advance by at least one grapheme so a wide glyph at width 1 terminates.
    if (head && used + width > limit) break;
    head += segment;
    used += width;
    offset += segment.length;
  }
  return [head, text.slice(offset)];
}

/**
 * Greedy word wrap into terminal-width segments.
 *
 * Every returned segment is one painted line, which is what makes scrolling
 * and the scrollbar share the renderer's coordinate space: a 30-line wrapped
 * paragraph is 30 entries, not one un-sliceable row. Width is measured in
 * terminal cells and over-long tokens split on grapheme cluster boundaries.
 */
export function wrapSegments(text: string, width: number): string[] {
  const limit = Math.max(1, Math.trunc(width) || 1);
  const source = String(text ?? "");
  if (!source) return [""];
  const out: string[] = [];
  for (const paragraph of source.split("\n")) {
    if (!paragraph) {
      out.push("");
      continue;
    }
    let current = "";
    let currentWidth = 0;
    for (const token of paragraph.split(/(\s+)/)) {
      if (!token) continue;
      let rest = token;
      let restWidth = displayWidth(rest);
      while (restWidth > limit) {
        if (current) {
          out.push(current);
          current = "";
          currentWidth = 0;
        }
        const [head, tail] = splitAtWidth(rest, limit);
        out.push(head);
        rest = tail;
        restWidth = displayWidth(rest);
      }
      if (!rest) continue;
      if (!current) {
        current = rest;
        currentWidth = restWidth;
      } else if (currentWidth + restWidth <= limit) {
        current += rest;
        currentWidth += restWidth;
      } else {
        out.push(current);
        current = rest.replace(/^\s+/, "");
        currentWidth = displayWidth(current);
      }
    }
    if (current) out.push(current);
  }
  return out.length ? out : [""];
}

/**
 * Expand display entries into the exact painted lines.
 *
 * Each entry is one wrapped segment (`height: 1`), with the row prefix baked
 * into the first segment. A blank entry separates Markdown blocks so the
 * transcript keeps the spacing the old whole-row renderer had.
 */
export function flattenDisplay(
  entries: DisplayRow[],
  width = 80,
  labels: Partial<RoleLabels> = DEFAULT_ROLE_LABELS,
): FlatLine[] {
  const out: FlatLine[] = [];
  let seq = 0;

  const pushText = (base: string, row: Row, text: string) => {
    const lines = String(text ?? "").split("\n");
    lines.forEach((line, lineIndex) => {
      const full = (lineIndex === 0 ? rowPrefix(row.kind, labels) : "") + line;
      for (const segment of wrapSegments(full, width)) {
        out.push({
          type: "text",
          id: `${base}-${seq++}`,
          row,
          text: segment,
          height: 1,
        });
      }
    });
  };

  for (const entry of entries) {
    if (entry.type === "row") {
      if (entry.row.kind !== "assistant") {
        pushText(entry.row.id, entry.row, entry.row.text);
        continue;
      }
      const blocks = parseMarkdownMemo(entry.row.text, {
        live: !entry.row.done,
      });
      let firstLine = true;
      blocks.forEach((block, blockIndex) => {
        if (blockIndex > 0) {
          out.push({
            type: "blank",
            id: `${entry.row.id}-gap-${blockIndex}`,
            height: 1,
          });
        }
        const lines = String(block.text ?? "").split("\n");
        lines.forEach((line, lineIndex) => {
          const blockPrefix =
            block.kind === "code"
              ? "  "
              : block.kind === "quote"
                ? "│ "
                : block.kind === "heading" && lineIndex === 0
                  ? `${"#".repeat(block.level ?? 1)} `
                  : "";
          const prefix =
            (firstLine ? rowPrefix(entry.row.kind, labels) : "") + blockPrefix;
          firstLine = false;
          const segments = wrapSegments(prefix + line, width);
          segments.forEach((segment, segmentIndex) => {
            out.push({
              type: "markdown",
              id: `${entry.row.id}-${block.id}-${lineIndex}-${segmentIndex}`,
              row: entry.row,
              block,
              text: segment,
              last:
                lineIndex === lines.length - 1 &&
                segmentIndex === segments.length - 1,
              height: 1,
            });
          });
        });
      });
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
        entry.rows.forEach((row, index) =>
          pushText(`${entry.id}-${row.id}-${index}`, row, row.text),
        );
      }
    }
  }
  return out;
}

export function markdownLineText(
  line: Extract<FlatLine, { type: "markdown" }>,
  width: number,
): string {
  if (line.block.kind !== "rule") return line.text;
  const fill = Math.max(0, width - displayWidth(line.text));
  return `${line.text}${"─".repeat(fill)}`;
}

export function totalHeight(lines: Array<{ height: number }>): number {
  return lines.reduce((total, line) => total + Math.max(1, line.height || 1), 0);
}

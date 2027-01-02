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

/** One run of text on a painted line that shares a style. */
export interface InlineSpan {
  text: string;
  bold?: boolean;
  italic?: boolean;
  code?: boolean;
  strike?: boolean;
  /** A link: the run paints underlined, and the address follows it in parentheses. */
  link?: boolean;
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
      /** Styled runs of `text`, when the line carries inline emphasis. */
      spans?: InlineSpan[];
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

/** The column a tab advances to: the next multiple of this many cells. Eight is the default of most terminals. */
const TAB_STOP = 8;

/**
 * Replace each tab with the spaces it paints, counted from `column`.
 *
 * A tab has no width of its own. It advances to the next tab stop from the column where it starts,
 * so its cost depends on the text in front of it. Only whitespace runs are expanded here, where
 * every character is one cell wide.
 */
function expandTabs(text: string, column: number): string {
  let out = "";
  let col = column;
  for (const ch of text) {
    if (ch === "\t") {
      const spaces = TAB_STOP - (col % TAB_STOP);
      out += " ".repeat(spaces);
      col += spaces;
    } else {
      out += ch;
      col += 1;
    }
  }
  return out;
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
    for (const raw of paragraph.split(/(\s+)/)) {
      if (!raw) continue;
      // A tab paints up to the next tab stop, so price it from the column it starts at.
      const token = raw.includes("\t") ? expandTabs(raw, current ? currentWidth : 0) : raw;
      let rest = token;
      let restWidth = displayWidth(rest);
      while (restWidth > limit) {
        if (current && !current.trim() && rest.trim()) {
          // Keep the indent with the text it indents instead of leaving it on a line of its own.
          rest = current + rest;
          restWidth = currentWidth + restWidth;
          current = "";
          currentWidth = 0;
        } else if (current) {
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
      } else if (!current.trim()) {
        // Keep the indent with the text it indents instead of leaving it on a line of its own.
        const [head, tail] = splitAtWidth(current + rest, limit);
        out.push(head);
        current = tail.replace(/^\s+/, "");
        currentWidth = displayWidth(current);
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

const LIST_ITEM = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;

/**
 * The text a list item paints.
 *
 * A `-`, `*` or `+` marker becomes a bullet glyph, so the transcript does not show the Markdown
 * marker. An ordered item keeps the number the author wrote, because the number is content.
 * The indentation stays, so a nested item is still nested after the line wraps.
 */
function listLineText(line: string): string {
  const match = line.match(LIST_ITEM);
  if (!match) return line;
  const [, indent, marker, body] = match;
  const bullet = /^\d/.test(marker) ? marker : "•";
  return `${indent}${bullet} ${body}`;
}

const BOLD = 1;
const ITALIC = 2;
const CODE = 4;
const STRIKE = 8;
const LINK = 16;

/** A word character for the boundary rule: a letter, a digit or an underscore. */
const WORD_CHAR = /[\p{L}\p{N}_]/u;

/** 0 for plain text, or a mix of BOLD, ITALIC and CODE. */
type InlineStyle = number;

interface InlineRule {
  pattern: RegExp;
  style: number;
  /** True when the marker is emphasis only at a word boundary, as an underscore is. */
  wordStart: boolean;
}

const INLINE_RULES: InlineRule[] = [
  { pattern: /^`([^`]+)`/, style: CODE, wordStart: false },
  // An autolink paints its address alone. A bracketed link is read by matchLink, because its
  // address can hold balanced parentheses.
  {
    pattern: /^<((?:https?:\/\/|mailto:)[^>\s]+|[^<>\s@]+@[^<>\s@]+\.[^<>\s@]+)>/,
    style: LINK,
    wordStart: false,
  },
  { pattern: /^~~(?=\S)([\s\S]*?\S)~~/, style: STRIKE, wordStart: false },
  { pattern: /^\*\*\*(?=\S)([\s\S]*?\S)\*\*\*/, style: BOLD | ITALIC, wordStart: false },
  { pattern: /^\*\*(?=\S)([\s\S]*?\S)\*\*/, style: BOLD, wordStart: false },
  { pattern: /^__(?=\S)([\s\S]*?\S)__(?!\w)/, style: BOLD, wordStart: true },
  { pattern: /^\*(?=\S)([\s\S]*?\S)\*/, style: ITALIC, wordStart: false },
  { pattern: /^_(?=\S)([\s\S]*?\S)_(?!\w)/, style: ITALIC, wordStart: true },
];

interface LinkMatch {
  label: string;
  address: string;
  /** Characters consumed from the start of the line. */
  length: number;
}

/**
 * Read a Markdown link at the start of the text: a label in brackets, then an address in
 * parentheses.
 *
 * The address may hold balanced parentheses, as a Wikipedia address does, and may be followed by a
 * title in quotes. A terminal cannot show a title, so it is dropped and the address is kept.
 */
function matchLink(text: string): LinkMatch | null {
  if (!text.startsWith("[")) return null;
  const labelEnd = text.indexOf("]");
  if (labelEnd < 1 || text[labelEnd + 1] !== "(") return null;
  const label = text.slice(1, labelEnd);
  let depth = 0;
  let index = labelEnd + 1;
  for (; index < text.length; index += 1) {
    const ch = text[index];
    if (ch === "(") depth += 1;
    else if (ch === ")") {
      depth -= 1;
      if (depth === 0) break;
    }
  }
  if (depth !== 0) return null;
  const inside = text.slice(labelEnd + 2, index).trim();
  const address = inside.split(/\s+/)[0] ?? "";
  if (!address) return null;
  return { label, address, length: index + 1 };
}

/**
 * Split a line into the text a person reads and the style of each character.
 *
 * The markers leave the text, so wrapping measures what is painted. An unclosed marker stays as
 * literal text, which keeps a half-streamed `**` from swallowing the rest of the message. An
 * underscore opens emphasis only at a word boundary, so a snake_case name, a Windows path and a
 * URL keep their underscores.
 */
function parseInline(line: string, base = 0): { plain: string; styles: InlineStyle[] } {
  let plain = "";
  const styles: InlineStyle[] = [];
  const push = (text: string, style: InlineStyle) => {
    plain += text;
    for (let position = 0; position < text.length; position += 1) styles.push(style);
  };
  let index = 0;
  while (index < line.length) {
    const rest = line.slice(index);
    const atWordStart = index === 0 || !WORD_CHAR.test(line[index - 1]);
    const link = matchLink(rest);
    if (link) {
      const inner = parseInline(link.label, base | LINK);
      plain += inner.plain;
      styles.push(...inner.styles);
      // The address stays visible unless the label already is the address.
      if (link.address !== link.label) push(` (${link.address})`, base | LINK);
      index += link.length;
      continue;
    }
    let matched = false;
    for (const rule of INLINE_RULES) {
      if (rule.wordStart && !atWordStart) continue;
      const hit = rest.match(rule.pattern);
      if (!hit) continue;
      if (rule.style === CODE) {
        push(hit[1], base | CODE);
      } else if (rule.style === LINK) {
        push(hit[1], base | LINK);
      } else {
        // Nested emphasis keeps both styles, as in **bold *italic* end**.
        const inner = parseInline(hit[1], base | rule.style);
        plain += inner.plain;
        styles.push(...inner.styles);
      }
      index += hit[0].length;
      matched = true;
      break;
    }
    if (matched) continue;
    push(line[index], base);
    index += 1;
  }
  return { plain, styles };
}

/**
 * The styled runs of one wrapped segment, given the style of every character of the full line and
 * the offset where the segment starts.
 */
function segmentSpans(
  text: string,
  styles: InlineStyle[],
  start: number,
): InlineSpan[] | undefined {
  const runs: Array<{ style: InlineStyle; text: string }> = [];
  for (let position = 0; position < text.length; position += 1) {
    const style = styles[start + position] ?? 0;
    const last = runs[runs.length - 1];
    if (last && last.style === style) last.text += text[position];
    else runs.push({ style, text: text[position] });
  }
  if (runs.every((run) => run.style === 0)) return undefined;
  return runs.map((run) => ({
    text: run.text,
    ...(run.style & BOLD ? { bold: true } : {}),
    ...(run.style & ITALIC ? { italic: true } : {}),
    ...(run.style & CODE ? { code: true } : {}),
    ...(run.style & STRIKE ? { strike: true } : {}),
    ...(run.style & LINK ? { link: true } : {}),
  }));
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
          // A heading paints bold and in its own colour, so it carries no `#` marker.
          const marked = block.kind === "list" ? listLineText(line) : line;
          // A code block keeps its markers: what is inside a fence is the code itself.
          const { plain, styles } =
            block.kind === "code"
              ? { plain: marked, styles: [] as InlineStyle[] }
              : parseInline(marked);
          const blockPrefix =
            block.kind === "code" ? "  " : block.kind === "quote" ? "│ " : "";
          const prefix =
            (firstLine ? rowPrefix(entry.row.kind, labels) : "") + blockPrefix;
          firstLine = false;
          const full = prefix + plain;
          const lineStyles: InlineStyle[] = [
            ...new Array<InlineStyle>(prefix.length).fill(0),
            ...styles,
          ];
          const segments = wrapSegments(full, width);
          let cursor = 0;
          segments.forEach((segment, segmentIndex) => {
            const found = full.indexOf(segment, cursor);
            const start = found >= 0 ? found : cursor;
            cursor = start + segment.length;
            out.push({
              type: "markdown",
              id: `${entry.row.id}-${block.id}-${lineIndex}-${segmentIndex}`,
              row: entry.row,
              block,
              text: segment,
              spans: segmentSpans(segment, lineStyles, start),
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

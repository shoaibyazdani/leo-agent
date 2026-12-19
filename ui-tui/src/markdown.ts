/**
 * Incremental Markdown blocks for the streaming transcript (T6).
 *
 * Assistant text arrives token by token. Rendering the raw string makes a
 * half-written fence or heading flicker; grouping into blocks lets the screen
 * style completed blocks once and keep the last, still-growing block live.
 * Block ids are positional, so appending never renumbers an earlier block.
 */

export type MarkdownKind =
  | "paragraph"
  | "heading"
  | "code"
  | "list"
  | "quote"
  | "rule";

export interface MarkdownBlock {
  id: string;
  kind: MarkdownKind;
  text: string;
  level?: number;
  language?: string;
  live: boolean;
}

const FENCE = /^\s*(`{3,}|~{3,})\s*([\w.+-]*)(?:\s+.*)?$/;
const HEADING = /^(#{1,6})\s+(.*)$/;
const LIST = /^\s*(?:[-*+]|\d+[.)])\s+/;
const QUOTE = /^\s*>\s?/;
const RULE = /^\s*([-*_])(?:\s*\1){2,}\s*$/;

function isFence(line: string): boolean {
  return FENCE.test(line);
}

function startsBlock(line: string): boolean {
  return (
    isFence(line) ||
    HEADING.test(line) ||
    LIST.test(line) ||
    QUOTE.test(line) ||
    RULE.test(line)
  );
}

function fenceClose(line: string, marker: string): boolean {
  const char = marker[0] === "`" ? "`" : "~";
  const pattern = new RegExp(`^\\s*${char}{${marker.length},}\\s*$`);
  return pattern.test(line);
}

/**
 * Parse the whole buffer into blocks. The last block is ``live`` while
 * streaming (or when the caller says the message is still open).
 */
export function parseMarkdown(
  source: string,
  { live = true }: { live?: boolean } = {},
): MarkdownBlock[] {  const lines = String(source ?? "").replace(/\r\n/g, "\n").split("\n");
  const blocks: Omit<MarkdownBlock, "id">[] = [];
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) {
      index += 1;
      continue;
    }

    const fence = line.match(FENCE);
    if (fence) {
      const marker = fence[1];
      const language = fence[2] || "";
      const body: string[] = [];
      index += 1;
      let closed = false;
      while (index < lines.length) {
        if (fenceClose(lines[index], marker)) {
          closed = true;
          index += 1;
          break;
        }
        body.push(lines[index]);
        index += 1;
      }
      blocks.push({
        kind: "code",
        text: body.join("\n"),
        language,
        live: !closed,
      });
      continue;
    }

    const heading = line.match(HEADING);
    if (heading) {
      blocks.push({
        kind: "heading",
        text: heading[2],
        level: heading[1].length,
        live: false,
      });
      index += 1;
      continue;
    }

    if (RULE.test(line)) {
      blocks.push({ kind: "rule", text: "", live: false });
      index += 1;
      continue;
    }

    if (QUOTE.test(line)) {
      const body: string[] = [];
      while (index < lines.length && QUOTE.test(lines[index])) {
        body.push(lines[index].replace(QUOTE, ""));
        index += 1;
      }
      blocks.push({ kind: "quote", text: body.join("\n"), live: false });
      continue;
    }

    if (LIST.test(line)) {
      const body: string[] = [];
      while (index < lines.length) {
        if (lines[index].trim() && (LIST.test(lines[index]) || /^\s+/.test(lines[index]))) {
          body.push(lines[index]);
          index += 1;
          continue;
        }
        // A loose list keeps one blank line between items in the same block.
        if (
          !lines[index].trim() &&
          index + 1 < lines.length &&
          LIST.test(lines[index + 1])
        ) {
          body.push("");
          index += 1;
          continue;
        }
        break;
      }
      blocks.push({ kind: "list", text: body.join("\n"), live: false });
      continue;
    }

    const paragraph: string[] = [];
    while (
      index < lines.length &&
      lines[index].trim() &&
      (paragraph.length === 0 || !startsBlock(lines[index]))
    ) {
      paragraph.push(lines[index]);
      index += 1;
    }
    blocks.push({ kind: "paragraph", text: paragraph.join("\n"), live: false });
  }

  const last = blocks.length - 1;
  return blocks.map((block, position) => ({
    ...block,
    // One contract for both modes: only the final block can be live, and a
    // completed message has none -- an unclosed fence in frozen text is not
    // still growing just because its fence never closed.
    live: Boolean(live) && position === last,
    id: `b${position}`,
  }));
}

const CACHE = new Map<string, MarkdownBlock[]>();
const CACHE_LIMIT = 200;

/**
 * Bounded memo of :func:`parseMarkdown`.
 *
 * Streaming text changes every delta (a miss), but unrelated re-renders and
 * scroll pages reuse the same text and hit. The cache is FIFO-bounded so a
 * long session cannot grow it without limit.
 */
export function parseMarkdownMemo(
  source: string,
  options: { live?: boolean } = {},
): MarkdownBlock[] {
  const key = `${options.live === false ? "0" : "1"}:${source}`;
  const hit = CACHE.get(key);
  if (hit) return hit;
  const blocks = parseMarkdown(source, options);
  CACHE.set(key, blocks);
  if (CACHE.size > CACHE_LIMIT) {
    const oldest = CACHE.keys().next().value;
    if (oldest !== undefined) CACHE.delete(oldest);
  }
  return blocks;
}

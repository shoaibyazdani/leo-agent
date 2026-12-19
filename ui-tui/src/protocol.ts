/**
 * Tier-2 TUI gateway protocol, client side.
 *
 * This file is deliberately pure: parsing and formatting only, no I/O, so the
 * transport in client.ts and the screen in app.tsx cannot grow their own
 * incompatible copy of the envelope.
 */

export const PROTOCOL_VERSION = "1";

export interface TuiError {
  code: string;
  message: string;
  detail?: Record<string, unknown>;
}

export interface TuiReply<T = Record<string, unknown>> {
  protocol: string;
  id: string;
  ok: boolean;
  result: T;
  error?: TuiError | null;
}

export interface TuiEvent {
  protocol: string;
  seq: number;
  op: string;
  run_id?: string | null;
  conversation_id?: string | null;
  data: Record<string, unknown>;
}

export interface SessionRow {
  id: string;
  channel?: string;
  subject?: string;
  updated_at?: string;
  messages?: number;
  preview?: string;
}

export interface CommandEntry {
  name: string;
  help: string;
}

export interface Bootstrap {
  protocol: string;
  connection_id: string;
  model: string;
  provider: string;
  cwd: string;
  principal: string;
  conversation_id: string | null;
  commands: CommandEntry[];
  sessions: SessionRow[];
  approvals: {
    approvals: Array<Record<string, unknown> & { id: string; kind?: string; action?: string }>;
    cards: CardView[];
  };
  theme?: {
    name: string;
    dark: boolean;
    styles: Record<string, string>;
  };
  i18n?: {
    language: string;
    fallback: string;
    languages: string[];
    strings: Record<string, string>;
  };
}

export interface CardChoice {
  value: string;
  label: string;
}

export interface CardView {
  approval_id: string;
  kind: string;
  title: string;
  body: string;
  choices: CardChoice[];
  deny_only?: boolean;
  proposal_digest?: string | null;
  jobs?: Array<Record<string, unknown>>;
  deadline?: string | null;
  expires_at?: string | null;
}

export interface CompletionItem {
  name: string;
  description: string;
  insert: string;
  group?: string;
}

export interface FeedMessage {
  id: number;
  role: string;
  content: string;
  created_at?: string;
  metadata?: Record<string, unknown>;
}

export interface CheckpointRow {
  id: number;
  conversation_id: string;
  upto_message_id: number;
  label: string;
  created_at: string;
}

export interface ConversationFeed {
  conversation_id: string;
  channel?: string | null;
  subject?: string | null;
  created_at?: string;
  updated_at?: string;
  latest_id?: number;
  messages: FeedMessage[];
}

/**
 * Split complete SSE blocks off a growing buffer.
 *
 * Returns the events and the unterminated remainder, so the caller can keep
 * decoding chunk by chunk without losing a frame that straddles two reads.
 */
export function parseSseBlocks(buffer: string): {
  events: TuiEvent[];
  rest: string;
} {
  const events: TuiEvent[] = [];
  let rest = buffer;
  let boundary = rest.indexOf("\n\n");
  while (boundary !== -1) {
    const block = rest.slice(0, boundary);
    rest = rest.slice(boundary + 2);
    const data = block
      .split("\n")
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.slice(5).trimStart())
      .join("\n");
    if (data) {
      try {
        events.push(JSON.parse(data) as TuiEvent);
      } catch {
        // A malformed frame is dropped, not fatal: the sequence number in the
        // next event still tells the screen that something was missed.
      }
    }
    boundary = rest.indexOf("\n\n");
  }
  return { events, rest };
}

export function formatElapsed(milliseconds: number): string {
  const total = Math.max(0, Math.floor(milliseconds / 1000));
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return minutes > 0 ? `${minutes}m ${String(seconds).padStart(2, "0")}s` : `${seconds}s`;
}

export function oneLine(value: unknown, limit = 200): string {
  const text = String(value ?? "")
    .replace(/\u001b\[[0-9;?]*[ -/]*[@-~]/g, "")
    .replace(/[\u0000-\u0008\u000b-\u001f\u007f]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  return text.length > limit ? `${text.slice(0, limit)}…` : text;
}

/** Keep the newest rows that fit, so a long turn never pushes the composer off. */
export function tailRows<T>(rows: T[], limit: number): T[] {
  if (limit <= 0) return [];
  return rows.length <= limit ? rows : rows.slice(rows.length - limit);
}

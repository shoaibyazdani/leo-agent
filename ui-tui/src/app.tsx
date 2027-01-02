/**
 * Tier-2 full-screen frontend: transcript, composer, status rule and the
 * approval overlay, all driven by the gateway protocol.
 *
 * Rendering is deliberately plain Ink. The screen owns no session state:
 * every turn fact arrives as a TuiEvent, and every action leaves as an RPC.
 */

import React, {
  useCallback,
  useEffect,
  useMemo,
  useReducer,
  useRef,
  useState,
} from "react";
import { Box, Text, useApp, useInput, useStdin, useStdout } from "ink";

import { TuiClient } from "./client";
import { classifySubmit, isSubmitBlocked } from "./submission";
import {
  allIncluded,
  canConfirmSelection,
  isPendingJob,
  jobNumbers as batchNumbers,
  needsJobSelection,
  pendingJobNumbers,
  toggleIncluded,
} from "./approval";
import { markdownColor, paletteFrom, roleColor } from "./theme";
import { describeApproval, describeToolCall } from "./activity";
import { makeTranslator } from "./i18n";
import { checkpointLine, pickCheckpoint } from "./checkpoints";
import { clarifyPanel, clarifyReserve } from "./clarify";
import {
  createTerminalBackspaceTracker,
  editComposerHistory,
  removeLastGrapheme,
  type TerminalBackspaceTracker,
} from "./editing";
import {
  filterSkills,
  isSelectableSkill,
  skillInsertText,
  skillLine,
  skillState,
  type SkillRow,
} from "./skills";
import {
  filterPlugins,
  pluginDetail,
  pluginLine,
  type PluginRow,
} from "./plugins";
import {
  agentLine,
  buildAgentTree,
  filterAgents,
  type AgentNode,
  type AgentRollup,
} from "./agents";
import { todoLines, todoSummary, type TodoTask } from "./todo";
import { buildWelcomeLines, shouldShowWelcome } from "./welcome";
import { displayWidth } from "./width";
import { moveSelection, pickAt, windowAround, clampIndex } from "./picker";
import {
  backFrom,
  defaultEffortIndex,
  endpointRows,
  enterProvider,
  effortOptions,
  isProviderConfigured,
  isRowConfigured,
  providerRows,
  type ModelCatalog,
  type ModelPickerState,
  type ModelRow,
} from "./modelPicker";
import {
  DEFAULT_ROLE_LABELS,
  DEFAULT_TRAILS,
  buildTrails,
  flattenDisplay,
  lastUserPrompt,
  markdownLineText,
  toggleTrails,
  totalHeight,
  trailSummary,
  withTurnSeparators,
  type RoleLabels,
  type Row,
  type RowKind,
  type TrailState,
} from "./transcript";
import {
  enterAltScreenWithMouse,
  isMouseInput,
  scrollBy,
  scrollbar,
  sliceLines,
  viewport,
  wheelDelta,
} from "./scroll";
import {
  formatElapsed,
  oneLine,
  type Bootstrap,
  type CardView,
  type CheckpointRow,
  type CompletionItem,
  type ConversationFeed,
  type SessionRow,
  type TuiEvent,
} from "./protocol";

interface RawApproval {
  id: string;
  kind?: string;
  action?: string;
  risk?: string;
  resource?: string;
  reason?: string;
  metadata?: string | Record<string, unknown>;
}

interface PendingApproval {
  approvalId: string;
  card?: CardView;
  row?: RawApproval;
  action?: string;
  kind?: string;
  selected: number;
  note?: string;
  stage?: "choice" | "jobs" | "tell";
  batchNumbers?: number[];
  included?: number[];
  jobCursor?: number;
  tellText?: string;
  sending?: boolean;
}

const FACES = ["◐", "◓", "◑", "◒"];
const VERBS = ["thinking", "composing", "working", "checking"];

/** Friendly one-line label for a tool call: "Run pytest -q", "Read a.txt". */
function toolLabel(name: unknown, args: unknown): string {
  const activity = describeToolCall(name, args);
  return activity.detail ? `${activity.label} ${activity.detail}` : activity.label;
}

type ToolCallInfo = { name?: string; arguments?: unknown };

function approvalInfo(row?: RawApproval) {
  if (!row) return null;
  return describeApproval({
    action: row.action,
    risk: row.risk,
    reason: row.reason,
    resource: row.resource,
    metadata: row.metadata,
  });
}

function approvalLabel(row?: RawApproval): string {
  const info = approvalInfo(row);
  if (!info) return "";
  return info.sentence.replace(/^LEO wants to /, "").replace(/\.$/, "");
}

/** One text body for the approval overlay: the frozen card, or plain facts.
 *
 * The command and each fact are bounded on their own, never by clipping the
 * joined line: a long command must not push the preview label, facts or risk
 * off the end and out of sight.
 */
function approvalBody(pending: PendingApproval): string {
  if (pending.card?.body) return oneLine(pending.card.body, 1000);
  const info = approvalInfo(pending.row);
  if (!info) return "";
  const parts = [oneLine(info.sentence, 300)];
  if (info.command) parts.push(`Command: ${oneLine(info.command, 500)}`);
  if (info.commandPreview) parts.push("(stored preview; the full command is not kept)");
  for (const fact of info.facts || []) parts.push(oneLine(fact, 200));
  if (info.why) parts.push(`Why: ${oneLine(info.why, 300)}`);
  if (info.risk) parts.push(`${info.risk} risk · ${info.toolLabel}`);
  return parts.join(" · ");
}

function toolRowText(
  content: string,
  metadata?: Record<string, unknown>,
  callInfo?: ToolCallInfo,
): string {
  try {
    const parsed = JSON.parse(content) as Record<string, unknown>;
    const rawToolCall = metadata?.tool_call;
    const storedCall =
      rawToolCall && typeof rawToolCall === "object"
        ? (rawToolCall as Record<string, unknown>)
        : {};
    const name = String(
      metadata?.name || parsed.name || parsed.tool || storedCall.name || callInfo?.name || "tool",
    );
    const args =
      metadata?.arguments ??
      storedCall.arguments ??
      parsed.arguments ??
      callInfo?.arguments;
    const mark = parsed.success === false || parsed.error ? "✗" : "✓";
    return `${mark} ${toolLabel(name, args)}`;
  } catch {
    return oneLine(content, 200);
  }
}

/** Hydrate transcript rows from the protocol feed (resume / paging). */
function feedRows(feed?: ConversationFeed | null): Row[] {
  if (!feed?.messages?.length) return [];
  const rows: Row[] = [];
  const calls = new Map<string, ToolCallInfo>();
  for (const [index, message] of feed.messages.entries()) {
    const id = `feed-${message.id}-${index}`;
    const content = String(message.content ?? "");
    if (message.role === "user") {
      rows.push({ id, kind: "user", text: content });
    } else if (message.role === "assistant") {
      const toolCalls = Array.isArray(message.metadata?.tool_calls)
        ? (message.metadata?.tool_calls as Array<Record<string, unknown>>)
        : [];
      for (const call of toolCalls) {
        const callId = String(call?.id || call?.tool_call_id || "");
        if (!callId) continue;
        const fn =
          call?.function && typeof call.function === "object"
            ? (call.function as Record<string, unknown>)
            : {};
        calls.set(callId, {
          name: String(call?.name || fn.name || ""),
          arguments: call?.arguments ?? fn.arguments,
        });
      }
      rows.push({ id, kind: "assistant", text: content, done: true });
    } else if (message.role === "tool") {
      const callId = String(message.metadata?.tool_call_id || "");
      rows.push({
        id,
        kind: "tool",
        text: toolRowText(content, message.metadata, calls.get(callId)),
      });
    }
  }
  return rows;
}

export function App({
  client,
  bootstrap,
  initialFeed,
}: {
  client: TuiClient;
  bootstrap: Bootstrap;
  initialFeed?: ConversationFeed | null;
}): React.ReactElement {
  const { exit } = useApp();
  const { stdout } = useStdout();
  const [size, setSize] = useState({
    columns: stdout.columns || 100,
    rows: stdout.rows || 30,
  });
  const width = size.columns;
  const [rows, setRows] = useState<Row[]>(() => feedRows(initialFeed));
  const [{ text: input, cursor }, edit] = useReducer(editComposerHistory, {
    text: "", cursor: 0, historyIndex: -1, draft: "",
  });
  // Ink 6 reports both terminal Backspace (DEL) and forward Delete (CSI 3~)
  // as key.delete. Feature-detect Ink's private input emitter so a future Ink
  // upgrade that removes it degrades gracefully to backspace instead of
  // crashing or inverting Backspace into forward Delete.
  const stdinContext = useStdin() as { internal_eventEmitter?: unknown };
  const backspaceTracker = useRef<TerminalBackspaceTracker | null>(null);
  useEffect(() => {
    const tracker = createTerminalBackspaceTracker(stdinContext?.internal_eventEmitter);
    backspaceTracker.current = tracker;
    return () => {
      tracker.dispose();
      if (backspaceTracker.current === tracker) {
        backspaceTracker.current = null;
      }
    };
  }, [stdinContext?.internal_eventEmitter]);
  const [busy, setBusyState] = useState(false);
  const busyRef = useRef(false);
  const [streamDisconnected, setStreamDisconnected] = useState(false);
  const streamDisconnectedRef = useRef(false);
  const submitOwner = useRef<symbol | null>(null);
  const runId = useRef<string | null>(null);
  // The ref closes the gap before React renders the optimistic busy state.
  const setBusy = useCallback((value: boolean) => {
    busyRef.current = value;
    if (!value) {
      submitOwner.current = null;
      runId.current = null;
    }
    setBusyState(value);
  }, []);
  const [startedAt, setStartedAt] = useState(0);
  const [now, setNow] = useState(Date.now());
  const [status, setStatus] = useState("");
  const [model, setModel] = useState(bootstrap.model);
  const [conversationId, setConversationId] = useState<string | null>(
    initialFeed?.conversation_id ?? bootstrap.conversation_id,
  );
  const [sessions, setSessions] = useState<SessionRow[]>(bootstrap.sessions);
  const [completions, setCompletions] = useState<CompletionItem[]>([]);
  const [completionIndex, setCompletionIndex] = useState(0);
  const [completionMode, setCompletionMode] = useState<"slash" | "path" | null>(
    null,
  );
  const [pending, setPending] = useState<PendingApproval | null>(null);
  const approvalSendingRef = useRef<string | null>(null);
  const clarifySendingRef = useRef<string | null>(null);
  const [clarify, setClarify] = useState<{
    requestId: string;
    question: string;
    options: string[];
    text: string;
    selected: number;
    secret?: boolean;
    sending?: boolean;
    note?: string;
  } | null>(null);
  const [sessionPicker, setSessionPicker] = useState<{ index: number } | null>(
    null,
  );
  const [modelPicker, setModelPicker] = useState<ModelPickerState | null>(null);
  const [modelCatalog, setModelCatalog] = useState<ModelCatalog | null>(null);
  const [skillsHub, setSkillsHub] = useState<{
    index: number;
    filter: string;
    rows: SkillRow[];
  } | null>(null);
  const [pluginsHub, setPluginsHub] = useState<{
    index: number;
    filter: string;
    rows: PluginRow[];
    problems: string[];
    warnings: string[];
    enabled: boolean;
  } | null>(null);
  const [agentsHub, setAgentsHub] = useState<{
    index: number;
    filter: string;
    rows: AgentRollup[];
  } | null>(null);
  const [scrollOffset, setScrollOffset] = useState(0);
  const [pinnedToBottom, setPinnedToBottom] = useState(true);
  const [todoTask, setTodoTask] = useState<TodoTask | null>(null);
  const [trails, setTrails] = useState<TrailState>(DEFAULT_TRAILS);

  const streamRow = useRef<string | null>(null);
  const toolRows = useRef(new Map<string, string>());
  const toolLabels = useRef(new Map<string, string>());
  const conversationRef = useRef(conversationId);
  conversationRef.current = conversationId;
  const history = useRef<string[]>([]);
  const lastCtrlC = useRef(0);
  const rowSeq = useRef(0);
  const tr = useMemo(() => makeTranslator(bootstrap.i18n), [bootstrap.i18n]);
  const roleLabels = useMemo<RoleLabels>(() => {
    const pick = (value: string, key: string, kind: RowKind): string =>
      value === key ? DEFAULT_ROLE_LABELS[kind] : value;
    return {
      user: pick(tr("ink.role.user"), "ink.role.user", "user"),
      assistant: pick(tr("ink.role.assistant"), "ink.role.assistant", "assistant"),
      thinking: pick(tr("ink.role.thinking"), "ink.role.thinking", "thinking"),
      tool: pick(tr("ink.role.tool"), "ink.role.tool", "tool"),
      system: pick(tr("ink.role.system"), "ink.role.system", "system"),
      error: pick(tr("ink.role.error"), "ink.role.error", "error"),
    };
  }, [tr]);

  const nextRowId = useCallback((prefix: string) => {
    rowSeq.current += 1;
    return `${prefix}-${rowSeq.current}`;
  }, []);

  const pushRow = useCallback((kind: RowKind, text: string) => {
    setRows((previous) => [
      ...previous,
      { id: nextRowId(kind), kind, text },
    ]);
  }, [nextRowId]);

  const refreshTodo = useCallback(async () => {
    const requested = conversationId;
    if (!requested) {
      setTodoTask(null);
      return;
    }
    try {
      const result = await client.rpc<{ task: TodoTask | null }>(
        "tasks.plan",
        { conversation_id: requested },
      );
      // A slow reply for a conversation the operator already left must not
      // overwrite the new one's panel.
      if (conversationRef.current !== requested) return;
      setTodoTask(result.task);
    } catch {
      // The panel is advisory; a failed read must not break the turn.
    }
  }, [client, conversationId]);

  const appendStream = useCallback(
    (kind: "assistant" | "thinking", delta: string) => {
      if (!delta) return;
      setRows((previous) => {
        const id = streamRow.current;
        const index = id
          ? previous.findIndex((row) => row.id === id)
          : -1;
        if (index >= 0 && previous[index].kind === kind) {
          const next = [...previous];
          next[index] = { ...next[index], text: next[index].text + delta };
          return next;
        }
        // A different kind starts a new block: close the old row first so a
        // later thinking delta can never append back into an earlier position.
        const next = index >= 0 ? [...previous] : previous;
        if (index >= 0) next[index] = { ...next[index], done: true };
        const fresh = nextRowId(kind);
        streamRow.current = fresh;
        return [...next, { id: fresh, kind, text: delta }];
      });
    },
    [nextRowId],
  );

  const finishStream = useCallback(() => {
    const id = streamRow.current;
    streamRow.current = null;
    if (!id) return;
    setRows((previous) =>
      previous.map((row) => (row.id === id ? { ...row, done: true } : row)),
    );
  }, []);

  const openApproval = useCallback(
    async (approvalId: string) => {
      setPending({ approvalId, selected: 0 });
      try {
        const listed = await client.rpc<{
          cards: CardView[];
          approvals: RawApproval[];
        }>("approval.list");
        const card = listed.cards.find(
          (item) => item.approval_id === approvalId,
        );
        const row = listed.approvals.find(
          (item) => String(item.id) === approvalId,
        );
        setPending((current) =>
          current && current.approvalId === approvalId
            ? {
                ...current,
                card,
                row,
                action: row?.action,
                kind: row?.kind,
                selected: 0,
                stage: "choice",
                batchNumbers: batchNumbers(card?.jobs),
                included: [],
                jobCursor: 0,
              }
            : current,
        );
      } catch (error) {
        setPending((current) =>
          current && current.approvalId === approvalId
            ? { ...current, note: String(error) }
            : current,
        );
      }
    },
    [client],
  );

  const handleEvent = useCallback(
    (event: TuiEvent) => {
      const data = event.data || {};
      switch (event.op) {
        case "run.started":
          setBusy(true);
          if (event.run_id) runId.current = event.run_id;
          setStartedAt((value) => value || Date.now());
          break;
        case "message.delta":
          appendStream("assistant", String(data.delta ?? ""));
          break;
        case "thinking.delta":
          appendStream("thinking", String(data.delta ?? ""));
          break;
        case "tool.start": {
          finishStream();
          const label = oneLine(toolLabel(data.name ?? "tool", data.arguments), 120);
          const callId = String(data.tool_call_id ?? "");
          const id = nextRowId("tool");
          if (callId) {
            toolRows.current.set(callId, id);
            toolLabels.current.set(callId, label);
          }
          setRows((previous) => [
            ...previous,
            { id, kind: "tool", text: tr("ink.tool.running", { name: label }) },
          ]);
          break;
        }
        case "tool.complete": {
          finishStream();
          const callId = String(data.tool_call_id ?? "");
          const stored = toolLabels.current.get(callId);
          const label = oneLine(
            stored ?? (data.arguments !== undefined
              ? toolLabel(data.name ?? "tool", data.arguments)
              : String(data.name ?? "tool")),
            120,
          );
          const mark = data.success === false || data.is_error ? "✗" : "✓";
          const rowId = callId ? toolRows.current.get(callId) : undefined;
          if (rowId) {
            toolRows.current.delete(callId);
            toolLabels.current.delete(callId);
            setRows((previous) =>
              previous.map((row) =>
                row.id === rowId
                  ? { ...row, text: tr("ink.tool.done", { mark, name: label }), done: true }
                  : row,
              ),
            );
          } else {
            pushRow("tool", tr("ink.tool.done", { mark, name: label }));
          }
          break;
        }
        case "approval.request":
          if (data.approval_id) void openApproval(String(data.approval_id));
          break;
        case "clarify.request":
          setClarify({
            requestId: String(data.request_id ?? ""),
            question: String(data.question ?? ""),
            options: Array.isArray(data.options)
              ? data.options.map((item) => String(item))
              : [],
            secret: Boolean(data.secret),
            text: "",
            selected: 0,
          });
          break;
        case "clarify.cancelled":
          setClarify((current) =>
            current && current.requestId === String(data.request_id)
              ? null
              : current,
          );
          pushRow(
            "system",
            tr("ink.clarify.cancelled", {
              reason: oneLine(data.reason ?? "cancelled", 80),
            }),
          );
          break;
        case "message.complete":
          finishStream();
          break;
        case "run.finished":
          finishStream();
          setBusy(false);
          setStatus((current) => current === tr("ink.picker.busy") ? "" : current);
          setClarify(null);
          void refreshTodo();
          break;
        case "error":
          pushRow(
            "error",
            oneLine(data.message ?? data.code ?? "turn failed", 300),
          );
          // The gateway emits run.finished after a run-scoped error.
          // Keep that run owned/cancellable until its terminal event.
          if (!event.run_id) setBusy(false);
          void refreshTodo();
          break;
        case "status":
          setStatus(oneLine(data.message ?? data.status ?? "", 120));
          break;
        case "command.progress":
        case "compaction.progress":
          setStatus(oneLine(data.message ?? data.content ?? "", 200));
          break;
        case "compaction.notice": {
          const text = oneLine(data.message ?? data.content ?? "", 300);
          if (text) pushRow("system", text);
          break;
        }
        case "event": {
          const kind = String(data.type ?? "");
          if (kind === "message.finished") finishStream();
          if (kind === "schedule.approval_required" && data.approval_id) {
            void openApproval(String(data.approval_id));
          }
          break;
        }
        default:
          break;
      }
      if (event.conversation_id) setConversationId(event.conversation_id);
    },
    [appendStream, finishStream, nextRowId, openApproval, pushRow, refreshTodo, setBusy, tr],
  );

  // Full-screen alternate buffer + SGR mouse reporting: Ink keeps drawing as
  // usual into the alternate screen, wheel events scroll the transcript, and
  // both mouse reporting and the operator's scrollback are restored on exit,
  // SIGTERM, and SIGHUP (SSH/tmux disconnect).
  useEffect(() => enterAltScreenWithMouse(stdout), [stdout]);

  useEffect(() => {
    const onResize = () =>
      setSize({ columns: stdout.columns || 100, rows: stdout.rows || 30 });
    stdout.on("resize", onResize);
    return () => {
      stdout.off("resize", onResize);
    };
  }, [stdout]);

  useEffect(() => {
    const controller = new AbortController();
    const disconnect = (message: string) => {
      if (controller.signal.aborted) return;
      streamDisconnectedRef.current = true;
      setStreamDisconnected(true);
      setBusy(false);
      setStatus("");
      pushRow("error", message);
    };
    void (async () => {
      try {
        for await (const event of client.stream(controller.signal)) {
          if (controller.signal.aborted) return;
          // If the effect was replaced, an event from its new stream is
          // evidence that the screen can receive responses again.
          if (streamDisconnectedRef.current) {
            streamDisconnectedRef.current = false;
            setStreamDisconnected(false);
          }
          handleEvent(event);
        }
        disconnect(tr("ink.error.stream_eof"));
      } catch (error) {
        disconnect(tr("ink.error.stream", { error: String(error) }));
      }
    })();
    return () => controller.abort();
  }, [client, handleEvent, pushRow, setBusy, tr]);

  useEffect(() => {
    if (!busy) return;
    const timer = setInterval(() => setNow(Date.now()), 250);
    return () => clearInterval(timer);
  }, [busy]);

  // A replaced transcript starts at its newest line: a stale offset from the
  // previous conversation must not leave the new one scrolled mid-history.
  useEffect(() => {
    setPinnedToBottom(true);
    setScrollOffset(0);
  }, [conversationId]);

  useEffect(() => {
    void refreshTodo();
  }, [refreshTodo]);

  // Slash completion is server-ranked; path completion covers shell mode and
  // any token that looks like a filesystem path.
  useEffect(() => {
    if (pending || !input.trim()) {
      setCompletions([]);
      setCompletionMode(null);
      return;
    }
    const wantSlash = input.startsWith("/") && !input.includes(" ");
    const lastToken = input.split(/\s+/).pop() || "";
    const wantPath =
      !wantSlash &&
      (lastToken.startsWith("~") ||
        lastToken.startsWith("/") ||
        lastToken.startsWith("./") ||
        lastToken.startsWith("../"));
    if (!wantSlash && !wantPath) {
      setCompletions([]);
      setCompletionMode(null);
      return;
    }
    const timer = setTimeout(() => {
      const op = wantSlash ? "complete.slash" : "complete.path";
      client
        .rpc<{ items: Array<CompletionItem & { path?: string; kind?: string }> }>(
          op,
          { query: wantSlash ? input : lastToken },
        )
        .then((result) => {
          const items = (result.items || []).map((item) =>
            wantSlash
              ? item
              : {
                  name: item.name,
                  description: item.kind || "path",
                  insert: item.path || item.name,
                  group: "path",
                },
          );
          setCompletions(items);
          setCompletionIndex(0);
          setCompletionMode(wantSlash ? "slash" : "path");
        })
        .catch(() => {
          setCompletions([]);
          setCompletionMode(null);
        });
    }, 120);
    return () => clearTimeout(timer);
  }, [client, input, pending]);

  const acceptCompletion = useCallback(() => {
    const item = completions[completionIndex];
    if (!item) return;
    if (completionMode === "path") {
      const lastToken = input.split(/\s+/).pop() || "";
      const cut = input.lastIndexOf(lastToken);
      edit({ replace: input.slice(0, cut) + (item.insert || item.name) });
    } else {
      edit({ replace: item.insert || `/${item.name} ` });
    }
    setCompletions([]);
    setCompletionMode(null);
  }, [completionIndex, completions, completionMode, input]);

  const resumeSession = useCallback(
    async (id: string) => {
      const resumed = await client.rpc<{
        conversation: { id: string };
        feed: ConversationFeed | null;
      }>("session.resume", { conversation_id: id });
      setConversationId(id);
      setRows(feedRows(resumed.feed));
      setPinnedToBottom(true);
      setScrollOffset(0);
      setSessions((current) => {
        const target = current.find((item) => item.id === id);
        return target
          ? [target, ...current.filter((item) => item.id !== id)]
          : current;
      });
      setStatus(tr("ink.status.resumed", { id: id.slice(0, 12) }));
    },
    [client, tr],
  );

  const openSessionPicker = useCallback(async () => {
    setSessionPicker({ index: 0 });
    try {
      const listed = await client.rpc<{ sessions: SessionRow[] }>(
        "session.list",
        { limit: 20 },
      );
      const refreshed = listed.sessions || [];
      setSessions(refreshed);
      // The user may have moved while the request was in flight; never leave
      // an index pointing past a now-shorter list.
      setSessionPicker((current) =>
        current ? { index: clampIndex(current.index, refreshed.length) } : current,
      );
    } catch (error) {
      setStatus(tr("ink.picker.sessions.stale"));
      pushRow("error", String(error));
    }
  }, [client, pushRow, tr]);

  const openModelPicker = useCallback(async () => {
    try {
      const catalog = await client.rpc<ModelCatalog>("models.catalog", {
        conversation_id: conversationId,
      });
      setModelCatalog(catalog);
      const current = providerRows(catalog).findIndex((row) =>
        row.members.includes(catalog.current),
      );
      setModelPicker({ stage: "provider", index: Math.max(0, current) });
    } catch (error) {
      pushRow("error", String(error));
    }
  }, [client, conversationId, pushRow]);

  const openSkillsHub = useCallback(async () => {
    try {
      const listed = await client.rpc<{ skills: SkillRow[] }>("skills.list");
      setSkillsHub({ index: 0, filter: "", rows: listed.skills || [] });
    } catch (error) {
      pushRow("error", String(error));
    }
  }, [client, pushRow]);

  const openPluginsHub = useCallback(async () => {
    try {
      const listed = await client.rpc<{
        plugins: PluginRow[];
        problems: string[];
        warnings: string[];
        enabled: boolean;
      }>("plugins.list");
      setPluginsHub({
        index: 0,
        filter: "",
        rows: listed.plugins || [],
        problems: listed.problems || [],
        warnings: listed.warnings || [],
        enabled: Boolean(listed.enabled),
      });
    } catch (error) {
      pushRow("error", String(error));
    }
  }, [client, pushRow]);

  const openAgentsHub = useCallback(async () => {
    try {
      const tree = await client.rpc<{ nodes: AgentNode[] }>("agents.tree", {
        limit: 100,
      });
      setAgentsHub({
        index: 0,
        filter: "",
        rows: buildAgentTree(tree.nodes || []),
      });
    } catch (error) {
      pushRow("error", String(error));
    }
  }, [client, pushRow]);

  const submit = useCallback(async () => {
    const text = input.trim();
    const command = classifySubmit(text);
    if (command.kind === "empty") return;
    if (command.kind === "prompt" && streamDisconnectedRef.current) {
      setStatus(tr("ink.error.stream_submit"));
      return;
    }
    if (isSubmitBlocked(command, busyRef.current)) {
      setStatus(tr("ink.picker.busy"));
      return;
    }
    history.current = [...history.current, text].slice(-100);
    edit({ replace: "" });
    setCompletions([]);
    setCompletionMode(null);

    if (command.kind === "quit") {
      exit();
      return;
    }
    if (command.kind === "clear") {
      setRows([]);
      setPinnedToBottom(true);
      setScrollOffset(0);
      return;
    }
    if (command.kind === "new") {
      setConversationId(null);
      setRows([]);
      setPinnedToBottom(true);
      setScrollOffset(0);
      setStatus(tr("ink.status.new_conversation"));
      return;
    }
    if (command.kind === "resume") {
      if (!command.argument) {
        const lines = sessions
          .slice(0, 10)
          .map((item, index) => `${index + 1}. ${item.preview || item.id}`)
          .join("   ");
        pushRow("system", lines || tr("ink.resume.none"));
        return;
      }
      const target = sessions[Number(command.argument) - 1];
      if (!target) {
        pushRow("system", tr("ink.resume.unknown", { index: command.argument }));
        return;
      }
      try {
        await resumeSession(target.id);
      } catch (error) {
        pushRow("error", String(error));
      }
      return;
    }

    // No checkpoint cache: the list is re-read for every command, so a save,
    // a resume or a new conversation can never leave a stale 1-based target.
    const fetchCheckpoints = async (): Promise<CheckpointRow[]> => {
      if (!conversationId) {
        pushRow("system", tr("ink.checkpoint.no_conversation"));
        return [];
      }
      const listed = await client.rpc<{ checkpoints: CheckpointRow[] }>(
        "checkpoint.list",
        { conversation_id: conversationId, limit: 10 },
      );
      return listed.checkpoints || [];
    };

    const showCheckpoints = (found: CheckpointRow[]) => {
      const lines = found.map(checkpointLine).join("   ");
      pushRow("system", lines || tr("ink.checkpoint.none"));
    };

    if (command.kind === "checkpoints") {
      try {
        showCheckpoints(await fetchCheckpoints());
      } catch (error) {
        pushRow("error", String(error));
      }
      return;
    }

    if (command.kind === "checkpoint") {
      if (!conversationId) {
        pushRow("system", tr("ink.checkpoint.no_conversation"));
        return;
      }
      try {
        const saved = await client.rpc<{ checkpoint: CheckpointRow }>(
          "checkpoint.save",
          {
            conversation_id: conversationId,
            label: command.argument || "",
          },
        );
        pushRow(
          "system",
          tr("ink.checkpoint.saved", {
            label: saved.checkpoint.label || saved.checkpoint.id,
          }),
        );
      } catch (error) {
        pushRow("error", String(error));
      }
      return;
    }

    if (command.kind === "rewind") {
      try {
        const found = await fetchCheckpoints();
        if (!command.argument) {
          showCheckpoints(found);
          return;
        }
        const target = pickCheckpoint(found, command.argument);
        if (!target) {
          pushRow("system", tr("ink.checkpoint.list_first"));
          return;
        }
        const rewound = await client.rpc<{ conversation_id: string }>(
          "checkpoint.rewind",
          {
            conversation_id: conversationId,
            checkpoint_id: target.id,
          },
        );
        const resumed = await client.rpc<{
          conversation: { id: string };
          feed: ConversationFeed | null;
        }>("session.resume", {
          conversation_id: rewound.conversation_id,
        });
        setConversationId(rewound.conversation_id);
        setRows(feedRows(resumed.feed));
        setPinnedToBottom(true);
        setScrollOffset(0);
        setStatus(
          tr("ink.checkpoint.rewound", {
            label: target.label || target.id,
          }),
        );
      } catch (error) {
        pushRow("error", String(error));
      }
      return;
    }

    if (command.kind === "skills") {
      await openSkillsHub();
      return;
    }

    if (command.kind === "plugins") {
      await openPluginsHub();
      return;
    }

    if (command.kind === "agents") {
      await openAgentsHub();
      return;
    }

    const owner = Symbol("submit");
    submitOwner.current = owner;
    setBusy(true);
    setPinnedToBottom(true);
    setScrollOffset(0);
    pushRow("user", text);
    setStartedAt(Date.now());
    setStatus("");
    try {
      const result = await client.rpc<{
        run_id: string;
        conversation_id?: string | null;
      }>("prompt.submit", {
        message: text,
        conversation_id: conversationId,
      });
      // A terminal event can arrive before the HTTP response. Do not let
      // that response replace the ID or clear state owned by a later submit.
      if (submitOwner.current !== owner) return;
      runId.current = result.run_id;
      if (result.conversation_id) setConversationId(result.conversation_id);
    } catch (error) {
      if (submitOwner.current !== owner) return;
      pushRow("error", String(error));
      // If run.started already arrived, the gateway accepted this run even
      // when the HTTP reply was lost. Keep its ID until run.finished.
      if (!runId.current) setBusy(false);
    }
  }, [client, conversationId, exit, input, openAgentsHub, openPluginsHub, openSkillsHub, pushRow, resumeSession, sessions, setBusy, tr]);

  const cancel = useCallback(async () => {
    const id = runId.current;
    if (!id) return;
    setStatus(tr("ink.status.cancelling"));
    try {
      await client.rpc("prompt.cancel", { run_id: id });
    } catch (error) {
      setStatus(String(error));
    }
  }, [client, tr]);

  const handleCtrlC = useCallback(() => {
    if (busyRef.current) {
      void cancel();
      lastCtrlC.current = Date.now();
      return;
    }
    if (Date.now() - lastCtrlC.current < 2000) {
      exit();
      return;
    }
    lastCtrlC.current = Date.now();
    setStatus(tr("ink.status.press_again"));
  }, [cancel, exit, tr]);

  const answerClarify = useCallback(
    async (value: string) => {
      const current = clarify;
      if (!current || current.sending || clarifySendingRef.current === current.requestId) return;
      const id = current.requestId;
      clarifySendingRef.current = id;
      setClarify((active) => (active?.requestId === id ? { ...active, sending: true, note: undefined } : active));
      try {
        await client.rpc("clarify.respond", {
          request_id: id,
          answer: value,
        });
        setClarify((active) => (active?.requestId === id ? null : active));
      } catch (error) {
        // A failed answer is normally a stale request (turn gone, request
        // cancelled); keeping the overlay open would leave no way out.
        setClarify((active) => (active?.requestId === id ? null : active));
        pushRow("error", String(error));
      } finally {
        if (clarifySendingRef.current === id) clarifySendingRef.current = null;
      }
    },
    [clarify, client, pushRow],
  );

  const resolveApproval = useCallback(
    async (
      decision: { approved?: boolean; choice?: string },
      card?: CardView,
      action?: string,
      include?: number[],
    ) => {
      if (!pending || pending.sending || approvalSendingRef.current === pending.approvalId) return;
      const id = pending.approvalId;
      const params: Record<string, unknown> = {
        approval_id: id,
      };
      if (card?.proposal_digest && decision.choice) {
        params.choice = decision.choice;
        params.confirm_proposal_digest = card.proposal_digest;
        if (include !== undefined) params.include = include;
      } else {
        params.approved = Boolean(decision.approved);
        params.confirm_action = action;
      }
      approvalSendingRef.current = id;
      setPending((active) => (active?.approvalId === id ? { ...active, sending: true, note: undefined } : active));
      try {
        await client.rpc("approval.resolve", params);
        setPending((active) => (active?.approvalId === id ? null : active));
      } catch (error) {
        setPending((active) =>
          active?.approvalId === id
            ? { ...active, sending: false, note: String(error) }
            : active,
        );
      } finally {
        if (approvalSendingRef.current === id) approvalSendingRef.current = null;
      }
    },
    [client, pending],
  );

  const handleApprovalKey = useCallback(
    (
      chunk: string,
      key: {
        escape?: boolean;
        return?: boolean;
        upArrow?: boolean;
        downArrow?: boolean;
        backspace?: boolean;
        delete?: boolean;
        ctrl?: boolean;
        meta?: boolean;
      },
    ) => {
      if (!pending) return;
      const card = pending.card;
      if (key.escape) {
        if (pending.stage === "jobs" || pending.stage === "tell") {
          setPending({ ...pending, stage: "choice", note: undefined });
        } else {
          setPending(null);
        }
        return;
      }

      if (pending.stage === "tell") {
        if (pending.sending || approvalSendingRef.current === pending.approvalId) return;
        if (key.backspace || key.delete) {
          setPending({
            ...pending,
            tellText: removeLastGrapheme(pending.tellText || ""),
          });
          return;
        }
        if (key.return) {
          const instruction = (pending.tellText || "").trim();
          if (!instruction) {
            setPending({ ...pending, note: tr("ink.approval.tell.empty") });
            return;
          }
          const id = pending.approvalId;
          approvalSendingRef.current = id;
          void (async () => {
            setPending((current) =>
              current?.approvalId === id ? { ...current, sending: true, note: undefined } : current,
            );
            try {
              await client.rpc("approval.tell", {
                approval_id: id,
                instruction,
                conversation_id: conversationId,
                confirm_action: pending.action,
                confirm_proposal_digest: card?.proposal_digest,
              });
              setPending((current) => (current?.approvalId === id ? null : current));
              setStatus(tr("ink.approval.tell.sent"));
            } catch (error) {
              setPending((current) =>
                current?.approvalId === id
                  ? { ...current, sending: false, note: String(error) }
                  : current,
              );
            } finally {
              if (approvalSendingRef.current === id) approvalSendingRef.current = null;
            }
          })();
          return;
        }
        if (chunk && !key.ctrl && !key.meta) {
          setPending({
            ...pending,
            tellText: (pending.tellText || "") + chunk,
          });
        }
        return;
      }

      if (pending.stage === "jobs") {
        const numbers = pending.batchNumbers || [];
        const cursor = pending.jobCursor || 0;
        if (key.upArrow) {
          setPending({ ...pending, jobCursor: Math.max(0, cursor - 1) });
          return;
        }
        if (key.downArrow) {
          setPending({
            ...pending,
            jobCursor: Math.min(numbers.length - 1, cursor + 1),
          });
          return;
        }
        if (chunk === " ") {
          const value = numbers[cursor];
          const job = card?.jobs?.[cursor];
          if (value !== undefined && job && isPendingJob(job)) {
            setPending({
              ...pending,
              included: toggleIncluded(pending.included || [], value),
              note: undefined,
            });
          }
          return;
        }
        if (chunk.toLowerCase() === "a") {
          setPending({
            ...pending,
            included: allIncluded(pendingJobNumbers(card?.jobs), true),
          });
          return;
        }
        if (chunk.toLowerCase() === "n") {
          setPending({ ...pending, included: allIncluded(numbers, false) });
          return;
        }
        if (key.return) {
          const included = pending.included || [];
          if (!canConfirmSelection(included)) {
            setPending({ ...pending, note: tr("ink.approval.jobs.none") });
            return;
          }
          const choice = card?.choices[pending.selected]?.value;
          if (choice) {
            void resolveApproval({ choice }, card, pending.action, included);
          }
        }
        return;
      }

      if (chunk === "t") {
        setPending({ ...pending, stage: "tell", tellText: "" });
        return;
      }
      const digit = Number.parseInt(chunk, 10);
      if (card && Number.isInteger(digit) && digit >= 1 && digit <= card.choices.length) {
        setPending({ ...pending, selected: digit - 1, note: undefined });
        return;
      }
      if (card?.proposal_digest) {
        if (key.return && card.choices[pending.selected]) {
          const choice = card.choices[pending.selected].value;
          if (needsJobSelection(card.jobs, choice)) {
            setPending({
              ...pending,
              stage: "jobs",
              batchNumbers: batchNumbers(card.jobs),
              included: pendingJobNumbers(card.jobs),
              jobCursor: 0,
            });
            return;
          }
          void resolveApproval({ choice }, card, pending.action);
        }
        return;
      }
      if (chunk === "y" || chunk === "Y") {
        void resolveApproval({ approved: true }, card, pending.action);
      } else if (chunk === "n" || chunk === "N") {
        void resolveApproval({ approved: false }, card, pending.action);
      }
    },
    [pending, resolveApproval, tr],
  );

  const modelPickerRows = useMemo((): ModelRow[] => {
    if (!modelPicker || !modelCatalog) return [];
    if (modelPicker.stage === "provider") return providerRows(modelCatalog);
    if (modelPicker.stage === "endpoint") {
      return endpointRows(modelCatalog, modelPicker.group || "");
    }
    return effortOptions(modelCatalog, modelPicker.provider || "").map(
      (value) => ({
        key: value,
        label: value === "default" ? tr("ink.model.effort.default") : value,
        description: "",
        members: [] as string[],
      }),
    );
  }, [modelPicker, modelCatalog, tr]);
  const modelWindow = modelPicker
    ? windowAround(
        modelPickerRows,
        modelPicker.index,
        Math.min(8, Math.max(3, size.rows - 18)),
      )
    : { rows: [] as ModelRow[], offset: 0 };
  const modelStageLabel = modelPicker
    ? modelPicker.stage === "provider"
      ? tr("ink.model.stage.provider")
      : modelPicker.stage === "endpoint"
        ? tr("ink.model.stage.endpoint")
        : tr("ink.model.stage.effort")
    : "";
  const panel = clarify ? clarifyPanel(clarify, tr) : null;
  const clarifyHeight = clarifyReserve(panel, width);
  const skillRows = useMemo(
    () => (skillsHub ? filterSkills(skillsHub.rows, skillsHub.filter) : []),
    [skillsHub],
  );
  const skillWindow = skillsHub
    ? windowAround(
        skillRows,
        skillsHub.index,
        Math.min(8, Math.max(3, size.rows - 18)),
      )
    : { rows: [] as SkillRow[], offset: 0 };
  const pluginRows = useMemo(
    () =>
      pluginsHub ? filterPlugins(pluginsHub.rows, pluginsHub.filter) : [],
    [pluginsHub],
  );
  const pluginWindow = pluginsHub
    ? windowAround(
        pluginRows,
        pluginsHub.index,
        Math.min(8, Math.max(3, size.rows - 18)),
      )
    : { rows: [] as PluginRow[], offset: 0 };
  const agentRows = useMemo(
    () => (agentsHub ? filterAgents(agentsHub.rows, agentsHub.filter) : []),
    [agentsHub],
  );
  const agentWindow = agentsHub
    ? windowAround(
        agentRows,
        agentsHub.index,
        Math.min(8, Math.max(3, size.rows - 18)),
      )
    : { rows: [] as AgentRollup[], offset: 0 };
  const overlayWindowHeight = Math.min(8, Math.max(3, size.rows - 18));
  const completionWindow = windowAround(
    completions,
    completionIndex,
    overlayWindowHeight,
  );
  const approvalChoiceWindow = windowAround(
    pending?.card?.choices ?? [],
    pending?.selected ?? 0,
    overlayWindowHeight,
  );
  const approvalJobWindow = windowAround(
    pending?.batchNumbers ?? [],
    pending?.jobCursor ?? 0,
    overlayWindowHeight,
  );

  const lastPrompt = lastUserPrompt(rows);
  const todo = useMemo(() => todoLines(todoTask, 5), [todoTask]);
  const reserved =
    8 +
    (completions.length
      ? Math.min(overlayWindowHeight, completions.length)
      : 0) +
    (pending ? Math.max(10, overlayWindowHeight + 4) : 0) +
    (sessionPicker ? 12 : 0) +
    (modelPicker ? 12 : 0) +
    (skillsHub ? 12 : 0) +
    (pluginsHub ? 12 : 0) +
    (agentsHub ? 12 : 0) +
    clarifyHeight +
    (todo.length ? todo.length + 1 : 0) +
    (busy && lastPrompt ? 1 : 0);
  const viewHeight = Math.max(3, size.rows - reserved);
  const { flatLines, totalLines } = useMemo(() => {
    const entries = withTurnSeparators(buildTrails(rows, trails));
    let lines = flattenDisplay(entries, width, roleLabels);
    let total = totalHeight(lines);
    if (total > viewHeight) {
      // The scrollbar takes one column; re-wrap so a line near the edge does
      // not paint one terminal line more than its budgeted height.
      lines = flattenDisplay(entries, Math.max(1, width - 1), roleLabels);
      total = totalHeight(lines);
    }
    return { flatLines: lines, totalLines: total };
  }, [rows, trails, width, viewHeight, roleLabels]);
  const view = viewport(totalLines, viewHeight, scrollOffset);
  const effectiveOffset = pinnedToBottom ? view.maxOffset : view.offset;
  const visibleLines = sliceLines(flatLines, effectiveOffset, viewHeight);
  const bar = scrollbar(totalLines, viewHeight, effectiveOffset);
  const showWelcome = shouldShowWelcome({
    rowCount: rows.length,
    busy,
    conversationId,
  });
  const welcomeLines = useMemo(
    () => (showWelcome ? buildWelcomeLines(tr, width, viewHeight) : []),
    [showWelcome, tr, width, viewHeight],
  );

  useInput((chunk, key) => {
    // Route SGR mouse-wheel ticks (and swallow clicks/drags) before overlays
    // and text insertion so wheel ticks scroll even while an overlay is open
    // and mouse escape sequences never leak into inputs.
    const wheel = wheelDelta(chunk);
    if (wheel !== null) {
      if (wheel !== 0) {
        const next = scrollBy(totalLines, viewHeight, effectiveOffset, wheel);
        setScrollOffset(next);
        setPinnedToBottom(next >= view.maxOffset);
      }
      return;
    }
    if (isMouseInput(chunk)) {
      return;
    }
    // Approval owns input while a gate is open: it is the decision the turn
    // is actually blocked on, and a clarify must not make it unreachable.
    if (pending) {
      handleApprovalKey(chunk, key);
      return;
    }
    if (clarify) {
      if (key.ctrl && chunk.toLowerCase() === "c") {
        handleCtrlC();
        return;
      }
      if (clarify.sending) return;
      if (key.escape) {
        void answerClarify("");
        return;
      }
      if (clarify.options.length) {
        if (key.upArrow) {
          setClarify({
            ...clarify,
            selected: moveSelection(clarify.selected, -1, clarify.options.length),
          });
          return;
        }
        if (key.downArrow) {
          setClarify({
            ...clarify,
            selected: moveSelection(clarify.selected, 1, clarify.options.length),
          });
          return;
        }
        if (key.return) {
          void answerClarify(clarify.options[clarify.selected] ?? "");
          return;
        }
        return;
      }
      if (key.return) {
        void answerClarify(clarify.text);
        return;
      }
      if (key.backspace || key.delete) {
        setClarify({ ...clarify, text: removeLastGrapheme(clarify.text) });
        return;
      }
      if (chunk && !key.ctrl && !key.meta && !key.tab) {
        setClarify({ ...clarify, text: clarify.text + chunk });
      }
      return;
    }
    if (key.ctrl && chunk.toLowerCase() === "c") {
      handleCtrlC();
      return;
    }
    if (key.ctrl && chunk.toLowerCase() === "x") {
      if (modelPicker || skillsHub || pluginsHub || agentsHub) return;
      if (sessionPicker) setSessionPicker(null);
      else if (busy) setStatus(tr("ink.picker.busy"));
      else void openSessionPicker();
      return;
    }
    if (sessionPicker) {
      if (key.escape) {
        setSessionPicker(null);
        return;
      }
      if (key.upArrow || chunk === "k") {
        setSessionPicker({
          index: moveSelection(sessionPicker.index, -1, sessions.length),
        });
        return;
      }
      if (key.downArrow || chunk === "j") {
        setSessionPicker({
          index: moveSelection(sessionPicker.index, 1, sessions.length),
        });
        return;
      }
      if (key.return) {
        const target = pickAt(sessions, sessionPicker.index);
        setSessionPicker(null);
        if (target) {
          resumeSession(target.id).catch((error) =>
            pushRow("error", String(error)),
          );
        }
        return;
      }
      if (chunk === "n") {
        setSessionPicker(null);
        setConversationId(null);
        setRows([]);
        setStatus(tr("ink.status.new_conversation"));
        return;
      }
      if (chunk === "d") {
        setStatus(tr("ink.picker.sessions.delete"));
        return;
      }
      return;
    }
    if (key.ctrl && chunk.toLowerCase() === "o") {
      if (sessionPicker || skillsHub || pluginsHub || agentsHub) return;
      if (busy) {
        setStatus(tr("ink.picker.busy"));
        return;
      }
      if (modelPicker) setModelPicker(null);
      else void openModelPicker();
      return;
    }
    if (modelPicker) {
      if (key.escape) {
        setModelPicker(modelCatalog ? backFrom(modelPicker, modelCatalog) : null);
        return;
      }
      if (key.upArrow || chunk === "k") {
        setModelPicker({
          ...modelPicker,
          index: moveSelection(modelPicker.index, -1, modelPickerRows.length),
        });
        return;
      }
      if (key.downArrow || chunk === "j") {
        setModelPicker({
          ...modelPicker,
          index: moveSelection(modelPicker.index, 1, modelPickerRows.length),
        });
        return;
      }
      if (key.return) {
        const row = modelPickerRows[modelPicker.index];
        if (!row || !modelCatalog) return;
        if (modelPicker.stage === "provider") {
          if (!isRowConfigured(modelCatalog, row as ModelRow)) {
            setStatus(tr("ink.model.setup_hint", { provider: row.label }));
            return;
          }
          setModelPicker(enterProvider(modelCatalog, row as ModelRow));
          return;
        }
        if (modelPicker.stage === "endpoint") {
          if (!isProviderConfigured(modelCatalog, row.key)) {
            setStatus(tr("ink.model.setup_hint", { provider: row.label }));
            return;
          }
          setModelPicker({
            stage: "effort",
            index: defaultEffortIndex(modelCatalog, row.key),
            provider: row.key,
          });
          return;
        }
        const provider = modelPicker.provider;
        if (!provider) return;
        const effort = row.key;
        void (async () => {
          try {
            const selected = await client.rpc<{
              default_provider: string;
              model: string;
              warning?: string | null;
              reasoning?: {
                effort?: string | null;
                effort_source?: string;
              } | null;
            }>("models.select", {
              provider,
              reasoning_effort: effort,
              conversation_id: conversationId,
            });
            setModel(selected.model);
            setModelPicker(null);
            const effortValue = selected.reasoning?.effort;
            setStatus(
              selected.warning
                ? tr("ink.model.warning", {
                    provider: selected.default_provider,
                    model: selected.model,
                    warning: selected.warning,
                  })
                : effortValue
                  ? tr("ink.model.selected_effort", {
                      provider: selected.default_provider,
                      model: selected.model,
                      effort: effortValue,
                      source: selected.reasoning?.effort_source || "unset",
                    })
                  : tr("ink.model.selected", {
                      provider: selected.default_provider,
                      model: selected.model,
                    }),
            );
          } catch (error) {
            pushRow("error", String(error));
          }
        })();
        return;
      }
      return;
    }
    if (skillsHub) {
      if (key.escape) {
        setSkillsHub(null);
        return;
      }
      if (key.upArrow) {
        setSkillsHub({
          ...skillsHub,
          index: moveSelection(skillsHub.index, -1, skillRows.length),
        });
        return;
      }
      if (key.downArrow) {
        setSkillsHub({
          ...skillsHub,
          index: moveSelection(skillsHub.index, 1, skillRows.length),
        });
        return;
      }
      if (key.backspace || key.delete) {
        setSkillsHub({
          ...skillsHub,
          filter: removeLastGrapheme(skillsHub.filter),
          index: 0,
        });
        return;
      }
      if (key.return) {
        const target = pickAt(skillRows, skillsHub.index);
        if (!target) return;
        if (!isSelectableSkill(target)) {
          setStatus(tr("ink.skills.unavailable", { name: target.name }));
          return;
        }
        setSkillsHub(null);
        edit({ replace: skillInsertText(target) });
        return;
      }
      if (chunk && !key.ctrl && !key.meta && !key.tab) {
        setSkillsHub({
          ...skillsHub,
          filter: skillsHub.filter + chunk,
          index: 0,
        });
      }
      return;
    }
    if (pluginsHub) {
      if (key.escape) {
        setPluginsHub(null);
        return;
      }
      if (key.upArrow) {
        setPluginsHub({
          ...pluginsHub,
          index: moveSelection(pluginsHub.index, -1, pluginRows.length),
        });
        return;
      }
      if (key.downArrow) {
        setPluginsHub({
          ...pluginsHub,
          index: moveSelection(pluginsHub.index, 1, pluginRows.length),
        });
        return;
      }
      if (key.backspace || key.delete) {
        setPluginsHub({
          ...pluginsHub,
          filter: removeLastGrapheme(pluginsHub.filter),
          index: 0,
        });
        return;
      }
      if (key.return) return; // read-only: Enter is not filter text
      if (chunk && !key.ctrl && !key.meta && !key.tab) {
        setPluginsHub({
          ...pluginsHub,
          filter: pluginsHub.filter + chunk,
          index: 0,
        });
      }
      return;
    }
    if (agentsHub) {
      if (key.escape) {
        setAgentsHub(null);
        return;
      }
      if (key.upArrow) {
        setAgentsHub({
          ...agentsHub,
          index: moveSelection(agentsHub.index, -1, agentRows.length),
        });
        return;
      }
      if (key.downArrow) {
        setAgentsHub({
          ...agentsHub,
          index: moveSelection(agentsHub.index, 1, agentRows.length),
        });
        return;
      }
      if (key.backspace || key.delete) {
        setAgentsHub({
          ...agentsHub,
          filter: removeLastGrapheme(agentsHub.filter),
          index: 0,
        });
        return;
      }
      if (key.return) return; // read-only
      if (chunk && !key.ctrl && !key.meta && !key.tab) {
        setAgentsHub({
          ...agentsHub,
          filter: agentsHub.filter + chunk,
          index: 0,
        });
      }
      return;
    }
    if (key.pageUp) {
      const next = scrollBy(
        totalLines,
        viewHeight,
        effectiveOffset,
        -viewHeight,
      );
      setScrollOffset(next);
      setPinnedToBottom(next >= view.maxOffset);
      return;
    }
    if (key.pageDown) {
      const next = scrollBy(
        totalLines,
        viewHeight,
        effectiveOffset,
        viewHeight,
      );
      setScrollOffset(next);
      setPinnedToBottom(next >= view.maxOffset);
      return;
    }
    if (key.home) {
      setScrollOffset(0);
      setPinnedToBottom(view.maxOffset === 0);
      return;
    }
    if (key.end) {
      setPinnedToBottom(true);
      return;
    }
    if (key.ctrl && chunk.toLowerCase() === "y") {
      setTrails((state) => toggleTrails(state, "thinking"));
      return;
    }
    if (key.ctrl && chunk.toLowerCase() === "t") {
      setTrails((state) => toggleTrails(state, "tool"));
      return;
    }
    if (key.return) {
      if (key.shift) {
        edit({ insert: "\n" });
        return;
      }
      void submit();
      return;
    }
    if (key.tab) {
      acceptCompletion();
      return;
    }
    if (key.escape) {
      setCompletions([]);
      setCompletionMode(null);
      return;
    }
    if (key.upArrow) {
      if (completions.length) {
        setCompletionIndex((index) => Math.max(0, index - 1));
      } else {
        edit({ history: history.current, direction: "up" });
      }
      return;
    }
    if (key.downArrow) {
      if (completions.length) {
        setCompletionIndex((index) =>
          Math.min(completions.length - 1, index + 1),
        );
      } else {
        edit({ history: history.current, direction: "down" });
      }
      return;
    }
    if (key.leftArrow || key.rightArrow) {
      edit(key.leftArrow ? "left" : "right");
      return;
    }
    if (key.backspace || key.delete) {
      edit(backspaceTracker.current?.resolveDeleteAction(key) ?? "backspace");
      return;
    }
    if (key.ctrl && chunk.toLowerCase() === "a") {
      edit("home");
      return;
    }
    if (key.ctrl && chunk.toLowerCase() === "e") {
      edit("end");
      return;
    }
    if (key.ctrl && chunk.toLowerCase() === "u") {
      edit("killToStart");
      return;
    }
    if (key.ctrl && chunk.toLowerCase() === "k") {
      edit("killToEnd");
      return;
    }
    if (key.ctrl && chunk.toLowerCase() === "w") {
      edit("deleteWord");
      return;
    }
    if (chunk && !key.ctrl && !key.meta) {
      edit({ insert: chunk });
    }
  });

  const palette = useMemo(
    () => paletteFrom(bootstrap.theme?.styles, bootstrap.theme?.dark),
    [bootstrap.theme],
  );
  const elapsed = busy && startedAt ? formatElapsed(now - startedAt) : "";
  const face = FACES[Math.floor(now / 120) % FACES.length];
  const verb = busy
    ? VERBS[Math.floor((now - startedAt) / 4000) % VERBS.length]
    : "ready";
  const busyText = streamDisconnected
    ? tr("ink.status.disconnected")
    : busy ? `${face} ${verb} ${elapsed}` : tr("ink.status.ready");
  const shortId = conversationId ? conversationId.replace(/^conv_/, "").slice(0, 8) : "new";

  const statusSegments = useMemo(() => {
    const all = [
      busyText,
      model || "model",
      `conv ${shortId}`,
      status || tr("ink.status.hint"),
    ];
    // Prefer the actionable hint over model/session details if the full
    // status line would not fit. The busy composer indicator stays visible.
    if (
      status === tr("ink.picker.busy") &&
      (width < 100 || all.reduce((sum, value) => sum + displayWidth(value), 9) > width)
    ) {
      return displayWidth(busyText) + 3 + displayWidth(status) <= width
        ? [busyText, status]
        : [status];
    }
    if (width >= 100) return all;
    if (width >= 72) return [all[0], all[1], all[2]];
    if (width >= 48) return [all[0], all[1]];
    return [all[0]];
  }, [busyText, model, shortId, status, tr, width]);

  const sessionWindow = sessionPicker
    ? windowAround(
        sessions,
        sessionPicker.index,
        Math.min(8, Math.max(3, size.rows - 16)),
      )
    : { rows: [] as SessionRow[], offset: 0 };
  const selectedPlugin = pluginsHub
    ? pluginWindow.rows.find(
        (_row, offset) => pluginWindow.offset + offset === pluginsHub.index,
      )
    : undefined;

  return (
    <Box flexDirection="column" height={size.rows} width={size.columns}>
      <Box justifyContent="space-between">
        <Text color={palette.primary} bold>
          LEO
        </Text>
        <Text color={palette.muted}>
          {bootstrap.principal} · {bootstrap.cwd}
        </Text>
      </Box>
      <Text color={palette.muted}>{"─".repeat(Math.max(0, width))}</Text>

      <Box flexDirection="row" flexGrow={1} overflow="hidden">
        <Box flexDirection="column" flexGrow={1}>
          {showWelcome
            ? welcomeLines.map((line) => (
                <Text
                  key={line.id}
                  color={
                    line.kind === "intro"
                      ? palette.primary
                      : line.kind === "label" || line.kind === "hints"
                        ? palette.muted
                        : undefined
                  }
                  bold={line.kind === "intro"}
                  wrap={line.truncate ? "truncate-end" : "wrap"}
                >
                  {line.text}
                </Text>
              ))
            : visibleLines.map((line) => {
            if (line.type === "separator") {
              return (
                <Text key={line.id} color={palette.muted}>
                  {"─".repeat(Math.max(0, width - (bar ? 1 : 0)))}
                </Text>
              );
            }
            if (line.type === "trailHeader") {
              return (
                <Text
                  key={line.id}
                  color={
                    line.trail.kind === "thinking"
                      ? palette.thinking
                      : palette.tool
                  }
                  dimColor
                >
                  {trailSummary(line.trail)}
                </Text>
              );
            }
            if (line.type === "markdown") {
              const block = line.block;
              const color = markdownColor(block.kind, palette);
              const body = markdownLineText(line, width - (bar ? 1 : 0));
              return (
                <Text
                  key={line.id}
                  color={color}
                  bold={block.kind === "heading"}
                  italic={block.kind === "quote"}
                  wrap="wrap"
                >
                  {line.spans
                    ? line.spans.map((span, spanIndex) => (
                        <Text
                          key={`${line.id}-s${spanIndex}`}
                          bold={span.bold}
                          italic={span.italic}
                          underline={span.link}
                          strikethrough={span.strike}
                          color={
                            span.code || span.link ? palette.accent : undefined
                          }
                        >
                          {span.text}
                        </Text>
                      ))
                    : body}
                  {block.live && line.last ? (
                    <Text color={palette.accent}>▌</Text>
                  ) : null}
                </Text>
              );
            }
            if (line.type === "blank") {
              return <Text key={line.id}> </Text>;
            }
            return (
              <Text
                key={line.id}
                color={roleColor(line.row.kind, palette)}
                wrap="wrap"
              >
                {line.text}
              </Text>
            );
          })}
        </Box>
        {bar ? (
          <Box flexDirection="column" width={1}>
            {Array.from({ length: bar.track }).map((_, index) => (
              <Text key={index} color={palette.muted}>
                {index >= bar.thumbStart &&
                index < bar.thumbStart + bar.thumbSize
                  ? "█"
                  : "│"}
              </Text>
            ))}
          </Box>
        ) : null}
      </Box>

      {panel && clarify ? (
        <Box
          borderStyle="round"
          borderColor={palette.warn}
          flexDirection="column"
          paddingX={1}
        >
          <Text color={palette.warn} bold>{panel.title}</Text>
          <Text wrap="wrap">{panel.question}</Text>
          {panel.options.length ? (
            panel.options.map(({ index, label }) => (
              <Text
                key={index}
                inverse={index === clarify.selected}
                color={index === clarify.selected ? palette.primary : undefined}
              >
                {label}
              </Text>
            ))
          ) : (
            <Text>
              {panel.answer}
              <Text color={palette.accent}>▌</Text>
            </Text>
          )}
          {panel.note ? <Text color={palette.error}>{panel.note}</Text> : null}
          <Text color={palette.muted}>{panel.hint}</Text>
        </Box>
      ) : null}

      {agentsHub ? (
        <Box
          borderStyle="round"
          borderColor={palette.border}
          flexDirection="column"
          paddingX={1}
        >
          <Text color={palette.primary} bold wrap="truncate-end">
            {tr("ink.agents.title")}
            {agentsHub.filter ? ` · ${agentsHub.filter}` : ""}
          </Text>
          {agentWindow.rows.length ? (
            agentWindow.rows.map((row, offset) => {
              const index = agentWindow.offset + offset;
              const selected = index === agentsHub.index;
              return (
                <Text
                  key={row.id}
                  wrap="truncate-end"
                  inverse={selected}
                  color={selected ? palette.primary : undefined}
                >
                  {agentLine(row)}
                </Text>
              );
            })
          ) : (
            <Text color={palette.muted}>
              {agentsHub.filter
                ? tr("ink.agents.no_matches")
                : tr("ink.agents.empty")}
            </Text>
          )}
          <Text color={palette.muted} wrap="truncate-end">{tr("ink.agents.hint")}</Text>
        </Box>
      ) : null}

      {pluginsHub ? (
        <Box
          borderStyle="round"
          borderColor={palette.border}
          flexDirection="column"
          paddingX={1}
        >
          <Text color={palette.primary} bold>
            {tr("ink.plugins.title")}
            {pluginsHub.filter ? ` · ${pluginsHub.filter}` : ""}
          </Text>
          {!pluginsHub.enabled ? (
            <Text color={palette.muted}>{tr("ink.plugins.disabled")}</Text>
          ) : pluginWindow.rows.length ? (
            pluginWindow.rows.map((row, offset) => {
              const index = pluginWindow.offset + offset;
              const selected = index === pluginsHub.index;
              return (
                <Text
                  key={row.name}
                  inverse={selected}
                  color={selected ? palette.primary : undefined}
                >
                  {pluginLine(row)}
                </Text>
              );
            })
          ) : (
            <Text color={palette.muted}>
              {pluginsHub.filter
                ? tr("ink.plugins.no_matches")
                : tr("ink.plugins.empty")}
            </Text>
          )}
          {selectedPlugin ? (
            <Text color={palette.muted} wrap="wrap">
              {oneLine(pluginDetail(selectedPlugin), 300)}
            </Text>
          ) : null}
          {pluginsHub.warnings.length ? (
            <Text color={palette.warn}>
              {tr("ink.plugins.warnings", {
                count: pluginsHub.warnings.length,
              })}
            </Text>
          ) : null}
          {pluginsHub.problems.length ? (
            <Text color={palette.error}>
              {tr("ink.plugins.problems", {
                count: pluginsHub.problems.length,
              })}
            </Text>
          ) : null}
          <Text color={palette.muted}>{tr("ink.plugins.hint")}</Text>
        </Box>
      ) : null}

      {skillsHub ? (
        <Box
          borderStyle="round"
          borderColor={palette.border}
          flexDirection="column"
          paddingX={1}
        >
          <Text color={palette.primary} bold>
            {tr("ink.skills.title")}
            {skillsHub.filter ? ` · ${skillsHub.filter}` : ""}
          </Text>
          {skillWindow.rows.length ? (
            skillWindow.rows.map((row, offset) => {
              const index = skillWindow.offset + offset;
              const selected = index === skillsHub.index;
              const state = skillState(row);
              return (
                <Text
                  key={row.name}
                  inverse={selected}
                  color={selected ? palette.primary : undefined}
                >
                  {skillLine(row)}
                  {state ? (
                    <Text color={palette.warn}>
                      {" · "}
                      {state === "archived"
                        ? tr("ink.skills.archived")
                        : tr("ink.skills.disabled")}
                    </Text>
                  ) : null}
                  {row.description ? (
                    <Text color={palette.muted}>
                      {" "}
                      {oneLine(row.description, 50)}
                    </Text>
                  ) : null}
                </Text>
              );
            })
          ) : (
            <Text color={palette.muted}>{tr("ink.skills.empty")}</Text>
          )}
          <Text color={palette.muted}>{tr("ink.skills.hint")}</Text>
        </Box>
      ) : null}

      {modelPicker ? (
        <Box
          borderStyle="round"
          borderColor={palette.border}
          flexDirection="column"
          paddingX={1}
        >
          <Text color={palette.primary} bold>
            {tr("ink.model.title", { stage: modelStageLabel })}
          </Text>
          {modelWindow.rows.map((item, offset) => {
            const index = modelWindow.offset + offset;
            const selected = index === modelPicker.index;
            return (
              <Text
                key={`${item.key}-${index}`}
                inverse={selected}
                color={selected ? palette.primary : undefined}
              >
                {item.label}
                {item.configured === false ? (
                  <Text color={palette.muted}>
                    {" "}
                    [{tr("ink.model.unconfigured")}]
                  </Text>
                ) : null}
                {item.description ? (
                  <Text color={palette.muted}>
                    {" "}
                    {oneLine(item.description, 50)}
                  </Text>
                ) : null}
              </Text>
            );
          })}
          <Text color={palette.muted}>{tr("ink.model.hint")}</Text>
        </Box>
      ) : null}

      {sessionPicker ? (
        <Box
          borderStyle="round"
          borderColor={palette.border}
          flexDirection="column"
          paddingX={1}
        >
          <Text color={palette.primary} bold>
            {tr("ink.picker.sessions.title")}
          </Text>
          {sessionWindow.rows.length ? (
            sessionWindow.rows.map((item, offset) => {
              const index = sessionWindow.offset + offset;
              const selected = index === sessionPicker.index;
              return (
                <Text
                  key={item.id}
                  inverse={selected}
                  color={selected ? palette.primary : undefined}
                >
                  {oneLine(item.preview || item.id, 70)}
                  <Text color={palette.muted}> {item.updated_at || ""}</Text>
                </Text>
              );
            })
          ) : (
            <Text color={palette.muted}>
              {tr("ink.picker.sessions.empty")}
            </Text>
          )}
          <Text color={palette.muted}>{tr("ink.picker.sessions.hint")}</Text>
        </Box>
      ) : null}

      {pending ? (
        <Box
          borderStyle="double"
          borderColor={palette.warn}
          flexDirection="column"
          paddingX={1}
        >
          <Text color={palette.warn} bold>
            {tr("ink.approval.title", {
              title: pending.card?.title || approvalLabel(pending.row) || pending.approvalId,
            })}
          </Text>
          {approvalBody(pending) ? (
            <Text wrap="wrap">{approvalBody(pending)}</Text>
          ) : null}
          {pending.stage === "tell" ? (
            <>
              <Text color={palette.muted}>
                {tr("ink.approval.tell.prompt")}
              </Text>
              <Text>
                {pending.tellText || ""}
                <Text color={palette.accent}>▌</Text>
              </Text>
              <Text color={palette.muted}>{tr("ink.approval.tell.hint")}</Text>
            </>
          ) : pending.stage === "jobs" ? (
            <>
              <Text color={palette.muted}>
                {tr("ink.approval.jobs.hint")}
              </Text>
              {approvalJobWindow.rows.map((number, windowOffset) => {
                const position = approvalJobWindow.offset + windowOffset;
                const job = pending.card?.jobs?.[position] || {};
                const checked = (pending.included || []).includes(number);
                const pendingJob = isPendingJob(job);
                const cursor = position === (pending.jobCursor || 0);
                const status = String(job.status ?? "");
                return (
                  <Text
                    key={`${number}-${position}`}
                    inverse={cursor}
                    color={cursor ? (pendingJob ? palette.primary : palette.muted) : undefined}
                    dimColor={!pendingJob}
                  >
                    [{checked ? "x" : " "}] {number}.{" "}
                    {oneLine(job.name || "job", 60)}
                    {status ? ` (${oneLine(status, 20)})` : ""}
                    {pendingJob ? "" : tr("ink.approval.jobs.fixed")}
                  </Text>
                );
              })}
              <Text color={palette.muted}>
                {tr("ink.approval.jobs.selected", {
                  selected: (pending.included || []).length,
                  total: (pending.batchNumbers || []).length,
                })}
              </Text>
            </>
          ) : pending.card?.choices?.length ? (
            approvalChoiceWindow.rows.map((choice, windowOffset) => {
              const index = approvalChoiceWindow.offset + windowOffset;
              return (
                <Text
                  key={choice.value}
                  color={index === pending.selected ? palette.primary : undefined}
                  inverse={index === pending.selected}
                >
                  {index + 1}. {choice.label || choice.value}
                </Text>
              );
            })
          ) : (
            <Text>
              {tr("ink.approval.hint.command")}
            </Text>
          )}
          {pending.card?.proposal_digest && pending.stage !== "jobs" ? (
            <Text color={palette.muted}>
              {tr("ink.approval.hint.card")}
            </Text>
          ) : null}
          {pending.note ? <Text color={palette.error}>{pending.note}</Text> : null}
        </Box>
      ) : null}

      {completions.length ? (
        <Box flexDirection="column">
          {completionWindow.rows.map((item, windowOffset) => {
            const index = completionWindow.offset + windowOffset;
            return (
              <Text
                key={`${item.name}-${index}`}
                color={index === completionIndex ? palette.primary : undefined}
                inverse={index === completionIndex}
              >
                {completionMode === "slash" ? `/${item.name}` : item.name}{" "}
                <Text color={palette.muted}>{oneLine(item.description, 80)}</Text>
              </Text>
            );
          })}
        </Box>
      ) : null}

      {todo.length ? (
        <Box flexDirection="column">
          <Text color={palette.muted}>{oneLine(todoSummary(todoTask), width)}</Text>
          {todo.map((item) => (
            <Text
              key={item.index}
              color={item.mark === "▸" ? palette.primary : palette.muted}
            >
              {item.mark} {oneLine(item.text, Math.max(8, width - 4))}
            </Text>
          ))}
        </Box>
      ) : null}
      <Text color={palette.muted}>{"─".repeat(Math.max(0, width))}</Text>
      {busy && lastPrompt && width > 8 ? (
        <Text color={palette.muted}>
          ↳ {oneLine(lastPrompt, width - 4)}
        </Text>
      ) : null}
      <Box>
        <Text color={palette.primary}>{busy ? "… " : "› "}</Text>
        <Text wrap="wrap">
          {input.slice(0, cursor)}
          <Text color={palette.accent}>▌</Text>
          {input.slice(cursor)}
        </Text>
        {!input ? (
          <Text color={palette.muted}> {tr("ink.composer.placeholder")}</Text>
        ) : null}
      </Box>
      <Text wrap={status === tr("ink.picker.busy") ? "truncate-end" : "wrap"}>
        {statusSegments.map((segment, index) => (
          <Text
            key={`${segment}-${index}`}
            color={index === 0 ? palette.primary : palette.muted}
          >
            {index > 0 ? " │ " : ""}
            {segment}
          </Text>
        ))}
      </Text>
    </Box>
  );
}

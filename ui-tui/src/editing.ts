/** Pure text-editing helpers for the TUI inputs. */
const graphemes = new Intl.Segmenter(undefined, { granularity: "grapheme" });

function previousBoundary(text: string, cursor: number): number {
  if (cursor === 0) return 0;
  return graphemes.segment(text).containing(cursor - 1)!.index;
}

function nextBoundary(text: string, cursor: number): number {
  if (cursor === text.length) return cursor;
  const cluster = graphemes.segment(text).containing(cursor)!;
  return cluster.index + cluster.segment.length;
}

// A raw paste can carry "\r" or "\r\n", so both count as line breaks here.
function lineStart(text: string, cursor: number): number {
  const before = text.slice(0, cursor);
  return Math.max(before.lastIndexOf("\n"), before.lastIndexOf("\r")) + 1;
}

function lineEnd(text: string, cursor: number): number {
  const offset = text.slice(cursor).search(/[\r\n]/);
  return offset < 0 ? text.length : cursor + offset;
}

function graphemeOffsets(text: string): number[] {
  const offsets = [...graphemes.segment(text)].map((s) => s.index);
  offsets.push(text.length);
  return offsets;
}

/** Move cursor one line up or down by grapheme column, or return null on an edge line. */
export function moveVertical({ text, cursor }: Composer, direction: "up" | "down"): number | null {
  const start = lineStart(text, cursor);
  const end = lineEnd(text, cursor);
  const col = [...graphemes.segment(text.slice(start, cursor))].length;
  if (direction === "up") {
    if (start === 0) return null;
    const prevEnd = start >= 2 && text[start - 2] === "\r" && text[start - 1] === "\n" ? start - 2 : start - 1;
    const prevStart = lineStart(text, prevEnd);
    const offsets = graphemeOffsets(text.slice(prevStart, prevEnd));
    return prevStart + offsets[Math.min(col, offsets.length - 1)]!;
  }
  if (end === text.length) return null;
  const nextStart = text[end] === "\r" && text[end + 1] === "\n" ? end + 2 : end + 1;
  const nextEnd = lineEnd(text, nextStart);
  const offsets = graphemeOffsets(text.slice(nextStart, nextEnd));
  return nextStart + offsets[Math.min(col, offsets.length - 1)]!;
}

export function removeLastGrapheme(text: string): string {
  return text.slice(0, previousBoundary(text, text.length));
}

interface Composer {
  text: string;
  /** UTF-16 offset, always at a grapheme boundary. */
  cursor: number;
}

type Edit =
  | "left"
  | "right"
  | "home"
  | "end"
  | "backspace"
  | "delete"
  | "deleteWord"
  | "killToStart"
  | "killToEnd"
  | { insert: string }
  | { replace: string };

function spliceComposer(text: string, start: number, end: number, insert = ""): Composer {
  const result = text.slice(0, start) + insert + text.slice(end);
  let cursor = start + insert.length;
  // An edit can join the prefix and suffix into one cluster (for example, a flag).
  if (cursor > 0 && cursor < result.length) cursor = nextBoundary(result, cursor - 1);
  return { text: result, cursor };
}

export function editComposer({ text, cursor }: Composer, edit: Edit): Composer {
  if (typeof edit === "object" && "replace" in edit) {
    return { text: edit.replace, cursor: edit.replace.length };
  }

  if (typeof edit === "object") return spliceComposer(text, cursor, cursor, edit.insert);

  switch (edit) {
    case "left":
      return { text, cursor: previousBoundary(text, cursor) };
    case "right":
      return { text, cursor: nextBoundary(text, cursor) };
    case "home":
      return { text, cursor: lineStart(text, cursor) };
    case "end":
      return { text, cursor: lineEnd(text, cursor) };
    case "backspace":
      return spliceComposer(text, previousBoundary(text, cursor), cursor);
    case "delete":
      return spliceComposer(text, cursor, nextBoundary(text, cursor));
    case "deleteWord": {
      // No word before the cursor: only spaces are left to delete.
      const start = text.slice(0, cursor).search(/\s*\S+\s*$/);
      if (start < 0) return spliceComposer(text, 0, cursor);
      return spliceComposer(text, graphemes.segment(text).containing(start)!.index, cursor);
    }
    case "killToStart":
      return spliceComposer(text, lineStart(text, cursor), cursor);
    case "killToEnd":
      return spliceComposer(text, cursor, lineEnd(text, cursor));
  }
}

export interface HistoryNavigationState {
  historyIndex: number;
  draft: string;
  text: string;
}

/**
 * Step one position up or down through prompt history, preserving any
 * in-progress draft when entering history browsing and restoring it when
 * navigating back past the newest entry.
 */
export function stepHistory(
  state: HistoryNavigationState,
  history: readonly string[],
  direction: "up" | "down",
): HistoryNavigationState {
  if (direction === "up") {
    if (!history.length) return state;
    if (state.historyIndex < 0) {
      const next = history.length - 1;
      return {
        historyIndex: next,
        draft: state.text,
        text: history[next]!,
      };
    }
    const next = Math.max(0, state.historyIndex - 1);
    return {
      historyIndex: next,
      draft: state.draft,
      text: history[next]!,
    };
  }

  if (state.historyIndex < 0) return state;
  const next = state.historyIndex + 1;
  if (next >= history.length) {
    return {
      historyIndex: -1,
      draft: "",
      text: state.draft,
    };
  }
  return {
    historyIndex: next,
    draft: state.draft,
    text: history[next]!,
  };
}

interface HistoryComposer extends Composer, HistoryNavigationState {}

type ComposerAction = Edit | { history: readonly string[]; direction: "up" | "down" };

/** Editing a recalled prompt makes it the current draft; cursor movement does not. */
export function editComposerHistory(state: HistoryComposer, action: ComposerAction): HistoryComposer {
  if (typeof action === "object" && "history" in action) {
    const moved = moveVertical(state, action.direction);
    if (moved !== null) return { ...state, cursor: moved };
    const next = stepHistory(state, action.history, action.direction);
    return next === state ? state : { ...next, cursor: next.text.length };
  }
  const edited = editComposer(state, action);
  if (edited.text === state.text) return { ...state, ...edited };
  return { ...edited, historyIndex: -1, draft: "" };
}

export interface InkInputEmitter {
  prependListener(event: "input", listener: (raw: string) => void): unknown;
  off?(event: "input", listener: (raw: string) => void): unknown;
  removeListener?(event: "input", listener: (raw: string) => void): unknown;
}

export interface TerminalBackspaceTracker {
  /** True when Ink's private input emitter is available and attached. */
  readonly supported: boolean;
  /** Resolve an Ink backspace/delete key event to backward or forward deletion. */
  resolveDeleteAction(key: { backspace?: boolean; delete?: boolean }): "backspace" | "delete";
  /** Detach any listener installed on the emitter. */
  dispose(): void;
}

export function hasInkInputEmitter(value: unknown): value is InkInputEmitter {
  if (typeof value !== "object" || value === null) return false;
  const candidate = value as Partial<InkInputEmitter>;
  return (
    typeof candidate.prependListener === "function" &&
    (typeof candidate.off === "function" || typeof candidate.removeListener === "function")
  );
}

/**
 * Feature-detect Ink's private `internal_eventEmitter` so the composer can
 * tell terminal Backspace (DEL, `\x7f`) apart from forward Delete (CSI 3~)
 * without crashing if a future Ink release changes or removes that API.
 *
 * When the private emitter is unavailable, degrades gracefully by treating
 * both `key.backspace` and `key.delete` as `"backspace"`, preserving ordinary
 * backspacing rather than silently turning Backspace into forward Delete.
 */
export function createTerminalBackspaceTracker(
  emitter: unknown,
): TerminalBackspaceTracker {
  if (!hasInkInputEmitter(emitter)) {
    return {
      supported: false,
      resolveDeleteAction: () => "backspace",
      dispose: () => {},
    };
  }
  let lastWasTerminalBackspace = false;
  const remember = (raw: string) => {
    lastWasTerminalBackspace = raw === "\x7f";
  };
  emitter.prependListener("input", remember);
  return {
    supported: true,
    resolveDeleteAction: (key) =>
      key.backspace || lastWasTerminalBackspace ? "backspace" : "delete",
    dispose: () => {
      if (typeof emitter.off === "function") {
        emitter.off("input", remember);
      } else {
        emitter.removeListener?.("input", remember);
      }
    },
  };
}

/**
 * Transcript scrolling math (T3).
 *
 * The transcript is a list of rendered lines inside a fixed-height box. These
 * helpers clamp an offset to the real range, decide whether the view is
 * pinned to the newest line, and place the scrollbar thumb. All pure, so the
 * edge cases (empty transcript, one line, page at the bottom) are tested
 * without a terminal.
 */

export interface Viewport {
  offset: number;
  maxOffset: number;
  height: number;
  total: number;
}

export interface Scrollbar {
  track: number;
  thumbStart: number;
  thumbSize: number;
}

function clampInt(value: number, low: number, high: number): number {
  const number = Number.isFinite(value) ? Math.trunc(value) : low;
  return Math.max(low, Math.min(number, high));
}

export function viewport(total: number, height: number, offset: number): Viewport {
  const lines = Math.max(0, Math.trunc(total) || 0);
  const visible = Math.max(1, Math.trunc(height) || 1);
  const maxOffset = Math.max(0, lines - visible);
  return {
    total: lines,
    height: visible,
    maxOffset,
    offset: clampInt(offset, 0, maxOffset),
  };
}

/** The offset after one page key, clamped to the real range. */
export function scrollBy(
  total: number,
  height: number,
  offset: number,
  delta: number,
): number {
  const view = viewport(total, height, offset);
  return clampInt(view.offset + (Number.isFinite(delta) ? Math.trunc(delta) : 0), 0, view.maxOffset);
}

export function bottomOffset(total: number, height: number): number {
  return viewport(total, height, Number.MAX_SAFE_INTEGER).offset;
}

export function isPinned(total: number, height: number, offset: number): boolean {
  const view = viewport(total, height, offset);
  return view.offset >= view.maxOffset;
}

/**
 * Thumb geometry in line coordinates, or null when everything fits.
 *
 * The thumb is at least one cell (a huge transcript must still show a grip)
 * and travels over the space the track leaves for it.
 */
export function scrollbar(
  total: number,
  height: number,
  offset: number,
): Scrollbar | null {
  const view = viewport(total, height, offset);
  if (view.total <= view.height) return null;
  const track = view.height;
  const thumbSize = Math.max(1, Math.round((view.height / view.total) * track));
  const travel = Math.max(0, track - thumbSize);
  const thumbStart =
    view.maxOffset === 0 ? 0 : Math.round((view.offset / view.maxOffset) * travel);
  return { track, thumbStart, thumbSize };
}

/**
 * The entries intersecting a line window.
 *
 * Heights are per entry (a wrapped logical line can be several terminal
 * lines), so slicing by array index would show the wrong window. An entry
 * that straddles an edge is included whole: its height is small and the
 * alternative is cutting text mid-word.
 */
export function sliceLines<T extends { height: number }>(
  lines: T[],
  offset: number,
  height: number,
): T[] {
  const start = Math.max(0, Math.trunc(offset) || 0);
  const end = start + Math.max(1, Math.trunc(height) || 1);
  const out: T[] = [];
  let cursor = 0;
  for (const line of lines) {
    const span = Math.max(1, Math.trunc(line.height) || 1);
    const next = cursor + span;
    if (next > start && cursor < end) out.push(line);
    cursor = next;
    if (cursor >= end) break;
  }
  return out;
}

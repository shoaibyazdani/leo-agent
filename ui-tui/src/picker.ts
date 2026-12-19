/**
 * Pure selection model for Ink overlays (sessions first, more later).
 *
 * Keeping index math here means the keyboard handler and the renderer cannot
 * disagree about what "the third visible row" means, and the windowing rules
 * are tested without a terminal.
 */

export interface Windowed<T> {
  rows: T[];
  offset: number;
}

export function clampIndex(index: number, length: number): number {
  if (length <= 0) return 0;
  const value = Number.isFinite(index) ? Math.trunc(index) : 0;
  return Math.max(0, Math.min(value, length - 1));
}

/** Move by ``delta`` with wraparound, so Up at the top lands on the last row. */
export function moveSelection(
  index: number,
  delta: number,
  length: number,
): number {
  if (length <= 0) return 0;
  const step = Number.isFinite(delta) ? Math.trunc(delta) : 0;
  return (clampIndex(index, length) + step + length) % length;
}

/** A height-sized slice keeping the selection visible and roughly centered. */
export function windowAround<T>(
  items: T[],
  selected: number,
  height: number,
): Windowed<T> {
  const size = Math.max(1, Math.trunc(height) || 1);
  if (!items.length) return { rows: [], offset: 0 };
  const index = clampIndex(selected, items.length);
  const offset = Math.max(
    0,
    Math.min(index - Math.floor(size / 2), items.length - size),
  );
  return { rows: items.slice(offset, offset + size), offset };
}

export function pickAt<T>(items: T[], index: number): T | undefined {
  if (!items.length) return undefined;
  return items[clampIndex(index, items.length)];
}

/**
 * Height accounting for the clarify overlay.
 *
 * The transcript box is fixed-height and `overflow="hidden"`, so an
 * under-reserved overlay clips the newest transcript rows. Count the wrapped
 * rows the box will actually paint (borders, title, question, the windowed
 * options or the typed answer, hint and note) at the current width.
 */

import { wrapSegments } from "./transcript";

export interface ClarifyReserveInput {
  question: string;
  options: string[];
  text: string;
  note?: string;
}

/** What a protected answer shows: one bullet per code point, never the text. */
export function maskSecret(text: string): string {
  return "•".repeat(Array.from(text).length);
}

export function clarifyReserve(
  state: ClarifyReserveInput | null,
  width: number,
): number {
  if (!state) return 0;
  const inner = Math.max(4, (Math.trunc(width) || 4) - 4);
  // Two borders + title + hint.
  let rows = 4;
  rows += wrapSegments(state.question, inner).length;
  if (state.options.length) {
    rows += state.options.reduce(
      (total, option) => total + wrapSegments(option, inner).length,
      0,
    );
  } else {
    rows += wrapSegments(state.text || " ", inner).length;
  }
  if (state.note) rows += wrapSegments(state.note, inner).length;
  return rows;
}

/**
 * Height accounting for the clarify overlay.
 *
 * The transcript box is fixed-height and `overflow="hidden"`, so an
 * under-reserved overlay clips the newest transcript rows. Count the wrapped
 * rows the box will actually paint (borders, title, question, the windowed
 * options or the typed answer, hint and note) at the current width.
 */

import widestLine from "widest-line";
import wrapAnsi from "wrap-ansi";

import type { Translate } from "./i18n";
import { windowAround } from "./picker";
import { oneLine } from "./protocol";

interface ClarifyInput {
  question: string;
  options: string[];
  text: string;
  selected: number;
  secret?: boolean;
  note?: string;
}

/** What a protected answer shows: one bullet per code point, never the text. */
export function maskSecret(text: string): string {
  return "•".repeat(Array.from(text).length);
}

/** Produce the same display strings for the renderer and its height budget. */
export function clarifyPanel(state: ClarifyInput, tr: Translate) {
  const { rows, offset } = windowAround(state.options, state.selected, 8);
  return {
    title: state.secret ? tr("ink.clarify.secret_title") : tr("ink.clarify.title"),
    question: oneLine(state.question, 1000),
    options: rows.map((option, position) => {
      const index = offset + position;
      return { index, label: `${index + 1}. ${oneLine(option, 80)}` };
    }),
    answer: state.secret ? maskSecret(state.text) : state.text,
    note: state.note,
    hint: state.secret
      ? tr("ink.clarify.secret_hint")
      : rows.length
        ? tr("ink.clarify.options_hint")
        : tr("ink.clarify.hint"),
  };
}

export function clarifyReserve(
  panel: ReturnType<typeof clarifyPanel> | null,
  width: number,
): number {
  if (!panel) return 0;
  const inner = Math.max(1, Math.trunc(width) - 4); // two borders and paddingX
  const lines = [
    panel.title,
    panel.question,
    ...(panel.options.length
      ? panel.options.map((option) => option.label)
      : [`${panel.answer}▌`]),
    panel.note,
    panel.hint,
  ];
  // Ink measures a Text node first; it only wraps when the widest line overflows.
  return lines.reduce((rows, line) => {
    if (!line) return rows;
    const painted = widestLine(line) > inner
      ? wrapAnsi(line, inner, { trim: false, hard: true })
      : line;
    return rows + painted.split("\n").length;
  }, 2); // top and bottom borders
}

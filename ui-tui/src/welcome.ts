/**
 * Pure empty-state welcome helpers for the Ink frontend.
 *
 * Kept free of Ink/React imports so `node --test` can verify show/hide rules
 * and narrow/short layout budgeting directly.
 */

import type { Translate } from "./i18n";
import { GRAPHEME_SEGMENTER, displayWidth, graphemeWidth } from "./width";

export { displayWidth };

export interface WelcomeState {
  rowCount: number;
  busy: boolean;
  conversationId: string | null;
}

export type WelcomeLineKind = "intro" | "label" | "example" | "hints" | "blank";

export interface WelcomeLine {
  id: string;
  kind: WelcomeLineKind;
  text: string;
  truncate?: boolean;
}

/**
 * Show the welcome block only on an idle, empty screen with no active or
 * resumed conversation.
 */
export function shouldShowWelcome(state: WelcomeState): boolean {
  return !state.busy && state.rowCount === 0 && !state.conversationId;
}

/** Visual rows occupied by one text line when word-wrapped at `width` cells. */
export function wrappedRows(text: string, width: number): number {
  const safeWidth = Math.max(1, width);
  if (!text) return 1;
  const normalized = text.normalize().replaceAll("\r\n", "\n");
  if (normalized.includes("\n")) {
    return normalized
      .split("\n")
      .reduce((sum, line) => sum + wrappedRows(line, safeWidth), 0);
  }
  // Mirror Ink's `wrapText(..., "wrap")` (`wrap-ansi` with `trim: false, hard: true`).
  const words = normalized.split(" ");
  let rows = 1;
  let rowLength = 0;
  for (let index = 0; index < words.length; index += 1) {
    const word = words[index];
    const wordWidth = displayWidth(word);
    if (index !== 0) {
      if (rowLength >= safeWidth) {
        rows += 1;
        rowLength = 0;
      }
      rowLength += 1;
    }
    if (wordWidth > safeWidth) {
      const remaining = safeWidth - rowLength;
      const breaksHere = 1 + Math.floor((wordWidth - remaining - 1) / safeWidth);
      const breaksNext = Math.floor((wordWidth - 1) / safeWidth);
      if (breaksNext < breaksHere) {
        rows += 1;
        rowLength = 0;
      }
      const segments = Array.from(
        GRAPHEME_SEGMENTER.segment(word),
        (entry) => entry.segment,
      );
      for (let i = 0; i < segments.length; i += 1) {
        const w = graphemeWidth(segments[i]);
        if (rowLength + w <= safeWidth) {
          rowLength += w;
        } else {
          rows += 1;
          rowLength = w;
        }
        if (rowLength === safeWidth && i < segments.length - 1) {
          rows += 1;
          rowLength = 0;
        }
      }
      continue;
    }
    if (rowLength + wordWidth > safeWidth && rowLength > 0 && wordWidth > 0) {
      rows += 1;
      rowLength = 0;
    }
    rowLength += wordWidth;
  }
  return rows;
}

function truncateToWidth(text: string, width: number): string {
  if (width <= 0) return "";
  if (displayWidth(text) <= width) return text;
  if (width === 1) return "…";
  const budget = width - 1;
  let out = "";
  let used = 0;
  for (const { segment } of GRAPHEME_SEGMENTER.segment(text)) {
    const w = graphemeWidth(segment);
    if (used + w > budget) break;
    out += segment;
    used += w;
  }
  return `${out}…`;
}

/**
 * Build a compact, width- and height-aware list of welcome lines.
 *
 * Guarantees the total rendered rows fit within `maxHeight` so the empty state
 * never overflows or pushes the composer off-screen on narrow/short terminals.
 */
export function buildWelcomeLines(
  tr: Translate,
  width: number,
  maxHeight: number,
): WelcomeLine[] {
  if (width <= 0 || maxHeight <= 0) return [];

  const introText = tr("ink.welcome.intro");
  const tryText = tr("ink.welcome.try");
  const exampleTexts = [
    tr("ink.welcome.example.1"),
    tr("ink.welcome.example.2"),
    tr("ink.welcome.example.3"),
  ];
  const hintsText = tr("ink.welcome.hints");

  const introRows = wrappedRows(introText, width);
  const hintsRows = wrappedRows(hintsText, width);

  // Extreme narrow/short fallback: clamp to single-line truncated rows so the
  // intro and `/help` / `Ctrl+O` pointer still fit within `maxHeight`.
  if (introRows + hintsRows > maxHeight) {
    if (maxHeight === 1) {
      return [
        {
          id: "welcome-hints",
          kind: "hints",
          text: truncateToWidth(hintsText, width),
          truncate: true,
        },
      ];
    }
    return [
      {
        id: "welcome-intro",
        kind: "intro",
        text: truncateToWidth(introText, width),
        truncate: true,
      },
      {
        id: "welcome-hints",
        kind: "hints",
        text: truncateToWidth(hintsText, width),
        truncate: true,
      },
    ];
  }

  let remaining = maxHeight - introRows - hintsRows;
  const labelRows = wrappedRows(tryText, width);
  const chosenExamples: WelcomeLine[] = [];

  if (remaining > labelRows) {
    let exampleBudget = remaining - labelRows;
    for (let i = 0; i < exampleTexts.length; i += 1) {
      const text = exampleTexts[i];
      const cost = wrappedRows(text, width);
      if (cost <= exampleBudget) {
        chosenExamples.push({
          id: `welcome-example-${i + 1}`,
          kind: "example",
          text,
        });
        exampleBudget -= cost;
      }
    }
    if (chosenExamples.length > 0) {
      remaining = exampleBudget;
    }
  }

  const lines: WelcomeLine[] = [
    { id: "welcome-intro", kind: "intro", text: introText },
  ];

  if (chosenExamples.length > 0) {
    if (remaining >= 1) {
      lines.push({ id: "welcome-gap-1", kind: "blank", text: " " });
      remaining -= 1;
    }
    lines.push({ id: "welcome-try", kind: "label", text: tryText });
    lines.push(...chosenExamples);
  }

  if (remaining >= 1) {
    lines.push({ id: "welcome-gap-2", kind: "blank", text: " " });
  }
  lines.push({ id: "welcome-hints", kind: "hints", text: hintsText });

  return lines;
}

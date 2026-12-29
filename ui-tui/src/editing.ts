/**
 * Pure text-editing helpers for the TUI inputs, tested without Ink.
 *
 * JavaScript strings are UTF-16, so `slice(0, -1)` removes one code unit,
 * not one character: backspacing an emoji (a surrogate pair) would leave
 * half of it behind as a lone surrogate. Removing the last code point
 * keeps backspace behaving the way the person typing expects.
 */

/** The text with its last Unicode code point removed ("" stays ""). */
export function removeLastCodePoint(text: string): string {
  const points = Array.from(text);
  points.pop();
  return points.join("");
}

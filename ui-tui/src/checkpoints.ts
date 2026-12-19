/**
 * Pure checkpoint-list helpers for the Ink rewind command.
 *
 * The screen keeps no checkpoint cache: it always asks the server for the
 * current list before resolving `/rewind N`. These helpers only turn that
 * fresh list into a 1-based target and a display line, so the numbering can be
 * tested without a terminal.
 */

export interface CheckpointLike {
  label?: string;
  created_at?: string;
  upto_message_id: number;
}

export function pickCheckpoint<T>(
  rows: T[],
  number: number | string,
): T | undefined {
  const index = Number.parseInt(String(number), 10);
  if (!Number.isInteger(index) || index < 1) return undefined;
  return rows[index - 1];
}

export function checkpointLine(row: CheckpointLike, position: number): string {
  const label = String(row.label || "").trim() || row.created_at || "checkpoint";
  return `${position + 1}. ${label} (#${row.upto_message_id})`;
}

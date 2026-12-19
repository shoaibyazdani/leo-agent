/**
 * Pure decision helpers for the approval overlay.
 *
 * The Ink screen owns layout; this module owns the rules that must be tested
 * without a terminal: which choice needs an explicit job list, how the
 * include set toggles, and when a batched approve may be confirmed. The
 * 1-based numbers are the protocol's `include` contract.
 */

export function jobNumbers(
  jobs: Array<Record<string, unknown>> = [],
): number[] {
  return jobs.map((job, position) => {
    const raw = job.index;
    return typeof raw === "number" && Number.isInteger(raw) && raw > 0
      ? raw
      : position + 1;
  });
}

/** A deny-like choice never needs an include list; everything else does. */
export function isAllowChoice(value: string): boolean {
  const choice = String(value || "").trim().toLowerCase();
  if (!choice) return false;
  return !/(deny|reject|cancel|^no\b)/.test(choice);
}

export function needsJobSelection(
  jobs: Array<Record<string, unknown>> | undefined,
  choiceValue: string,
): boolean {
  return (jobs?.length || 0) > 1 && isAllowChoice(choiceValue);
}

export function toggleIncluded(included: number[], value: number): number[] {
  const next = new Set(included);
  if (next.has(value)) next.delete(value);
  else next.add(value);
  return [...next].sort((a, b) => a - b);
}

export function allIncluded(numbers: number[], on: boolean): number[] {
  return on ? [...numbers].sort((a, b) => a - b) : [];
}

/** An approve with an empty include list would silently mean "no jobs". */
export function canConfirmSelection(included: number[]): boolean {
  return included.length > 0;
}

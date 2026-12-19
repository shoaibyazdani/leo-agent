/**
 * Pure decision helpers for the approval overlay.
 *
 * The Ink screen owns layout; this module owns the rules that must be tested
 * without a terminal: which choice needs an explicit job list, which jobs are
 * still selectable, how the include set toggles, and when a batched approve
 * may be confirmed. The 1-based numbers are the protocol's `include` contract.
 */

type Job = Record<string, unknown>;

function explicitIndex(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value > 0
    ? value
    : null;
}

/**
 * The 1-based number of every row, position for position.
 *
 * Server indices are trusted only when the whole list carries valid ones;
 * mixing them with positional fallbacks could make two rows share a number.
 * Duplicates are not removed here: callers pair this list with the job rows by
 * position, so the include set (see `pendingJobNumbers`) is where dedupe lives.
 */
export function jobNumbers(jobs: Job[] = []): number[] {
  const explicit = jobs.length > 0 && jobs.every((job) => explicitIndex(job.index) !== null);
  return jobs.map((job, position) =>
    explicit ? (explicitIndex(job.index) as number) : position + 1,
  );
}

/** A resolved proposal is shown but never toggled (the server refuses it). */
export function isPendingJob(job: Job): boolean {
  const status = String(job.status ?? "pending").trim().toLowerCase();
  return status === "pending";
}

/** The subset of rows an allow may actually keep, sorted. */
export function pendingJobNumbers(jobs: Job[] = []): number[] {
  const explicit = jobs.length > 0 && jobs.every((job) => explicitIndex(job.index) !== null);
  const seen = new Set<number>();
  const pending: number[] = [];
  jobs.forEach((job, position) => {
    const value = explicit ? (explicitIndex(job.index) as number) : position + 1;
    if (seen.has(value) || !isPendingJob(job)) return;
    seen.add(value);
    pending.push(value);
  });
  return pending.sort((a, b) => a - b);
}

/** A deny-like choice never needs an include list; everything else does. */
export function isAllowChoice(value: string): boolean {
  const choice = String(value || "").trim().toLowerCase();
  if (!choice) return false;
  return !/(deny|reject|cancel|^no\b)/.test(choice);
}

/** Any card with jobs needs an include on an allow, even a one-job card. */
export function needsJobSelection(jobs: Job[] | undefined, choiceValue: string): boolean {
  return (jobs?.length || 0) >= 1 && isAllowChoice(choiceValue);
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

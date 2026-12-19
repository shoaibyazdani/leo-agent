/**
 * Todo panel model (T6).
 *
 * A task plan is a flat list of step strings plus the index of the active step.
 * The panel shows a small window around that step with done/active/pending
 * marks, so a long plan never pushes the composer off screen.
 */

export interface TodoTask {
  id: string;
  objective?: string;
  status: string;
  plan: string[];
  current_step?: number;
  updated_at?: string;
}

export interface TodoLine {
  index: number;
  text: string;
  mark: "✓" | "▸" | "○" | "✗";
}

export function todoLines(
  task: TodoTask | null | undefined,
  limit = 5,
): TodoLine[] {
  if (!task || !Array.isArray(task.plan) || !task.plan.length) return [];
  const size = Math.max(1, Math.trunc(limit) || 1);
  const dead = task.status === "failed" || task.status === "cancelled";
  const completed = task.status === "completed";
  const current = completed
    ? task.plan.length
    : Math.max(
        0,
        Math.min(
          Math.trunc(task.current_step ?? 0) || 0,
          task.plan.length - 1,
        ),
      );
  const all: TodoLine[] = task.plan.map((text, index) => ({
    index,
    text: String(text ?? ""),
    mark: completed
      ? "✓"
      : index < current
        ? "✓"
        : index === current
          ? dead
            ? "✗"
            : "▸"
          : "○",
  }));
  if (all.length <= size) return all;
  const start = Math.max(
    0,
    Math.min(current - Math.floor(size / 2), all.length - size),
  );
  return all.slice(start, start + size);
}

export function todoSummary(task: TodoTask | null | undefined): string {
  if (!task || !task.plan?.length) return "";
  const done =
    task.status === "completed"
      ? task.plan.length
      : Math.max(0, Math.min(task.current_step ?? 0, task.plan.length));
  const objective = String(task.objective || "").trim();
  return `${objective ? `${objective} · ` : ""}${task.status || "task"} · ${done}/${task.plan.length}`;
}

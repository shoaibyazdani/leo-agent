/** Classify the exact locally handled slash commands, leaving other text for
 * prompt.submit. A rejected busy prompt must not change composer or history. */
type SubmitKind =
  | "empty"
  | "prompt"
  | "quit"
  | "clear"
  | "new"
  | "resume"
  | "checkpoints"
  | "checkpoint"
  | "rewind"
  | "skills"
  | "plugins"
  | "agents";

export interface SubmitCommand {
  kind: SubmitKind;
  argument?: string;
}

export function classifySubmit(text: string): SubmitCommand {
  text = text.trim();
  switch (text) {
    case "": return { kind: "empty" };
    case "/quit":
    case "/exit": return { kind: "quit" };
    case "/clear": return { kind: "clear" };
    case "/new": return { kind: "new" };
    case "/checkpoints": return { kind: "checkpoints" };
    case "/skills": return { kind: "skills" };
    case "/plugins": return { kind: "plugins" };
    case "/agents": return { kind: "agents" };
  }
  const resume = text.match(/^\/resume(?:\s+(\d+))?$/);
  if (resume) return { kind: "resume", argument: resume[1] };
  const checkpoint = text.match(/^\/checkpoint(?:\s+(.*))?$/);
  if (checkpoint) return { kind: "checkpoint", argument: checkpoint[1] };
  const rewind = text.match(/^\/(?:rewind|rollback)(?:\s+(\d+))?$/);
  if (rewind) return { kind: "rewind", argument: rewind[1] };
  return { kind: "prompt" };
}

export function isSubmitBlocked(command: SubmitCommand, busy: boolean): boolean {
  return busy && command.kind === "prompt";
}

/* Plain-English descriptions for tool calls and approval requests.
 *
 * Mirrors leo/activity.py (and activity.js in the web dashboard): a tool row
 * says what LEO is doing ("Run pytest -q"), an approval says what it wants to
 * do, where, and with which exact command. Keep the copies in step.
 *
 * Pure functions, no DOM: unit-testable with node.
 */

export type ToolActivity = {
  /** Short verb phrase: "Run", "Read", "Search". */
  label: string;
  /** The salient argument (command, path, query, URL), single-line and bounded. */
  detail?: string;
  /** True when the detail is shell/code text and belongs in a code chip. */
  code?: boolean;
};

export type ApprovalInfo = {
  /** One plain-English sentence: what LEO wants to do. */
  sentence: string;
  /** Short label for the kind of action: "Shell command", "File change". */
  toolLabel: string;
  /** The command behind a shell approval, when one was stored. */
  command?: string;
  /** True when `command` is the stored preview, not the exact command. */
  commandPreview?: boolean;
  /** Decision facts the sentence does not already carry (target, request…). */
  facts?: string[];
  /** The human risk explanation, when the row carries one. */
  why?: string;
  /** Normalised risk level ("high", "medium", "low"), when present. */
  risk?: string;
};

type ToolRule = {
  label: string;
  keys?: string[];
  separator?: string;
  /** Keys are one target split in parts (source → destination), not aliases. */
  pair?: boolean;
  /** The detail is shell/code text, rendered in a code chip. */
  code?: boolean;
};

const TOOL_RULES: Record<string, ToolRule> = {
  shell: { label: 'Run', keys: ['command'], code: true },
  terminal: { label: 'Run', keys: ['command'], code: true },
  read_file: { label: 'Read', keys: ['path'] },
  write_file: { label: 'Write', keys: ['path'] },
  patch: { label: 'Edit', keys: ['path'] },
  file_copy: { label: 'Copy', keys: ['source', 'destination'], separator: ' → ', pair: true },
  file_move: { label: 'Move', keys: ['source', 'destination'], separator: ' → ', pair: true },
  file_diff: { label: 'Compare', keys: ['left', 'right'], separator: ' ↔ ', pair: true },
  file_hash: { label: 'Hash', keys: ['path'] },
  list_files: { label: 'List files', keys: ['path'] },
  dir_tree: { label: 'Show folder tree', keys: ['path'] },
  search_files: { label: 'Search files for', keys: ['pattern'] },
  search_all: { label: 'Search for', keys: ['query'] },
  web_search: { label: 'Search the web for', keys: ['query'] },
  http_get: { label: 'Fetch', keys: ['url'] },
  http_json: { label: 'Fetch JSON from', keys: ['url'] },
  http_json_paths: { label: 'Fetch JSON from', keys: ['url'] },
  git_status: { label: 'Check git status' },
  git_diff: { label: 'Show git diff' },
  git_log: { label: 'Show git history' },
  git_show: { label: 'Show commit', keys: ['ref'] },
  memory_add: { label: 'Save a memory', keys: ['content'] },
  memory_search: { label: 'Search memory for', keys: ['query'] },
  memory_list: { label: 'List memories' },
  memory_forget: { label: 'Delete a memory', keys: ['id'] },
  browser_navigate: { label: 'Open page', keys: ['url'] },
  browser_click: { label: 'Click', keys: ['selector'] },
  browser_fill: { label: 'Fill in', keys: ['selector'] },
  browser_extract_text: { label: 'Read page text', keys: ['selector'] },
  browser_screenshot: { label: 'Screenshot page', keys: ['path'] },
  computer_screenshot: { label: 'Take a screenshot', keys: ['path'] },
  computer_notify: { label: 'Show a notification', keys: ['message'] },
  computer_clipboard_read: { label: 'Read the clipboard' },
  computer_clipboard_write: { label: 'Write to the clipboard', keys: ['text'] },
  process_start: { label: 'Start process', keys: ['command'], code: true },
  process_stop: { label: 'Stop process', keys: ['id'] },
  process_status: { label: 'Check process', keys: ['id'] },
  process_log: { label: 'Read process log', keys: ['id'] },
  ask_operator: { label: 'Ask you', keys: ['question'] },
  agent_delegate: { label: 'Delegate a task', keys: ['objective'] },
  agent_status: { label: 'Check a sub-agent', keys: ['agent_id'] },
  agent_result: { label: 'Read sub-agent result', keys: ['agent_id'] },
  agent_list: { label: 'List sub-agents' },
  channel_send: { label: 'Send a message to', keys: ['channel'] },
  send_message: { label: 'Send a message to', keys: ['channel'] },
  schedule_create: { label: 'Schedule a job', keys: ['name'] },
  schedule_update: { label: 'Change a schedule', keys: ['name'] },
  schedule_list: { label: 'List schedules' },
  task_create: { label: 'Create a task', keys: ['objective'] },
  task_list: { label: 'List tasks' },
  task_status: { label: 'Check a task', keys: ['task_id', 'id'] },
  task_result: { label: 'Read a task result', keys: ['task_id', 'id'] },
  task_cancel: { label: 'Cancel a task', keys: ['task_id', 'id'] },
  service_status: { label: 'Check service status' },
  service_restart: { label: 'Restart the service' },
  service_logs: { label: 'Read service logs' },
  skill_invoke: { label: 'Use skill', keys: ['name'] },
  skill_list: { label: 'List skills' },
  skill_search: { label: 'Search skills for', keys: ['query'] },
  vision_analyze: { label: 'Look at image', keys: ['path', 'attachment_id'] },
  artifact_save: { label: 'Save artifact', keys: ['path', 'filename'] },
  create_goal: { label: 'Set a goal', keys: ['text'] },
  update_goal: { label: 'Update a goal', keys: ['text'] },
  idea_add: { label: 'Save an idea', keys: ['title'] },
  idea_list: { label: 'List ideas' },
  webhook_verify: { label: 'Verify webhooks' },
  webhook_routes: { label: 'List webhook routes' },
  webhook_deliveries: { label: 'Read webhook deliveries' },
};

const FALLBACK_KEYS = [
  'command', 'path', 'url', 'query', 'pattern', 'objective',
  'question', 'text', 'message', 'name', 'selector',
];

type ActionRule = {
  phrase: string;
  label: string;
  target?: 'file' | 'workspace' | 'channel';
  verb?: string;
};

const ACTION_RULES: Record<string, ActionRule> = {
  'tool:shell': { phrase: 'run a shell command', label: 'Shell command', target: 'workspace' },
  'tool:terminal': { phrase: 'run a shell command', label: 'Shell command', target: 'workspace' },
  'shell.run': { phrase: 'run a shell command', label: 'Shell command', target: 'workspace' },
  'shell.execute': { phrase: 'run a shell command', label: 'Shell command', target: 'workspace' },
  'tool:read_file': { phrase: 'read a file', label: 'Read file', target: 'file', verb: 'read' },
  'tool:write_file': { phrase: 'change a file', label: 'File change', target: 'file', verb: 'change' },
  'tool:patch': { phrase: 'change a file', label: 'File change', target: 'file', verb: 'change' },
  'tool:file_move': { phrase: 'move a file', label: 'Move file', target: 'file', verb: 'move' },
  'tool:file_copy': { phrase: 'copy a file', label: 'Copy file', target: 'file', verb: 'copy' },
  'tool:file_diff': { phrase: 'compare files', label: 'Compare files', target: 'file', verb: 'compare' },
  'tool:memory_forget': { phrase: 'delete a stored memory', label: 'Memory' },
  'tool:skill_manage': { phrase: 'change a skill', label: 'Skill' },
  'tool:channel_send': { phrase: 'send a message', label: 'Message', target: 'channel' },
  'tool:gateway.send': { phrase: 'send a message', label: 'Message', target: 'channel' },
  'tool:send_message': { phrase: 'send a message', label: 'Message', target: 'channel' },
  'gateway.send': { phrase: 'send a message', label: 'Message', target: 'channel' },
  'learning.note': { phrase: 'save a durable memory note', label: 'Memory' },
  'tool:computer.exec': { phrase: 'control your computer', label: 'Computer' },
  'computer.exec': { phrase: 'control your computer', label: 'Computer' },
};

const GENERIC_REASONS = new Set([
  'high-risk action requires explicit approval',
  'approval required',
]);

/** Parse a tool's arguments whether they arrived as JSON text or an object. */
export function parseToolArgs(args: unknown): Record<string, unknown> {
  return parseObject(args);
}

/** Parse an approval row's metadata whether it arrived as JSON text or an object. */
export function parseMetadata(metadata: unknown): Record<string, unknown> {
  return parseObject(metadata);
}

function parseObject(value: unknown): Record<string, unknown> {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    return value as Record<string, unknown>;
  }
  if (typeof value !== 'string') return {};
  const text = value.trim();
  if (!text || text === '(no arguments)') return {};
  try {
    const parsed = JSON.parse(text);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

function argText(value: unknown): string {
  if (typeof value === 'string') return value.trim();
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  return '';
}

function collapse(text: string, max = 300): string {
  // C0/C1 control characters never ride a label into a renderer.
  const flat = String(text || '').replace(/[\u0000-\u001f\u007f-\u009f]/g, ' ').replace(/\s+/g, ' ').trim();
  if (flat.length <= max) return flat;
  return `${flat.slice(0, max - 1).trimEnd()}…`;
}

function humanize(name: string): string {
  const words = String(name || '').replace(/[._:]+/g, ' ').trim();
  return words || 'tool';
}

function title(text: string): string {
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : text;
}

function ruleDetail(rule: ToolRule, parsed: Record<string, unknown>): string {
  const values = (rule.keys || [])
    .map((key) => [key, argText(parsed[key])] as const)
    .filter(([, value]) => value);
  if (!values.length) return '';
  if (rule.pair && values.length === 2) {
    return collapse(values[0][1] + (rule.separator || ' ') + values[1][1]);
  }
  if (rule.pair && values.length === 1 && rule.keys && values[0][0] === rule.keys[1]) {
    const prefix = (rule.separator || '').trim() === '→' ? 'to ' : '';
    return collapse(prefix + values[0][1]);
  }
  return collapse(values[0][1]);
}

/** Turn a tool name + arguments into a one-line description for the thread. */
export function describeToolCall(name: unknown, args: unknown): ToolActivity {
  const toolName = String(name || '').trim();
  const rule = TOOL_RULES[toolName];
  const parsed = parseObject(args);
  if (rule) {
    const detail = ruleDetail(rule, parsed);
    if (detail) return { label: rule.label, detail, ...(rule.code ? { code: true } : {}) };
    // A bare verb ("Run") says less than the tool's own name.
    if (rule.keys && rule.keys.length) return { label: title(humanize(toolName)) };
    return { label: rule.label };
  }
  for (const key of FALLBACK_KEYS) {
    const value = argText(parsed[key]);
    if (value) return { label: title(humanize(toolName)), detail: collapse(value) };
  }
  return { label: title(humanize(toolName)) };
}

function actionRule(action: string): ActionRule {
  if (ACTION_RULES[action]) return ACTION_RULES[action];
  const bare = action.indexOf('tool:') === 0 ? action.slice(5) : action;
  if (ACTION_RULES['tool:' + bare]) return ACTION_RULES['tool:' + bare];
  if (bare.indexOf('computer_') === 0) return { phrase: 'control your computer', label: 'Computer' };
  if (bare.indexOf('browser_') === 0) return { phrase: 'use the browser', label: 'Browser' };
  if (bare.indexOf('schedule_') === 0) return { phrase: 'change a schedule', label: 'Schedule' };
  const human = humanize(bare);
  return { phrase: 'use ' + human, label: title(human) };
}

function normalizedAction(action: unknown, name: unknown): string {
  const rawAction = String(action || '').trim();
  if (rawAction) return rawAction;
  const rawName = String(name || '').trim();
  if (!rawName) return '';
  return /[:.]/.test(rawName) ? rawName : 'tool:' + rawName;
}

/**
 * Describe an approval request in plain English.
 *
 * Accepts either an approvals row (`action: "tool:shell"`) or a live stream
 * event (`name: "shell"`). The target is kept whole: an approval that hides
 * the real workspace or recipient cannot be judged.
 */
export function describeApproval(input: {
  action?: unknown;
  name?: unknown;
  risk?: unknown;
  reason?: unknown;
  resource?: unknown;
  metadata?: unknown;
  command?: unknown;
}): ApprovalInfo {
  const source = input && typeof input === 'object' ? input : {};
  const rule = actionRule(normalizedAction(source.action, source.name));
  const target = collapse(String(source.resource || '').trim());
  const meta = parseObject(source.metadata);

  let usedTarget = false;
  let sentence = `LEO wants to ${rule.phrase}.`;
  if (target && rule.target === 'file' && rule.verb) {
    sentence = `LEO wants to ${rule.verb} ${target}.`;
    usedTarget = true;
  } else if (target && rule.target === 'workspace') {
    sentence = `LEO wants to ${rule.phrase} in ${target}.`;
    usedTarget = true;
  } else if (target && rule.target === 'channel') {
    sentence = `LEO wants to ${rule.phrase} to ${target}.`;
    usedTarget = true;
  }

  const metaCommand = argText(meta.command);
  const metaPreview = argText(meta.command_preview);
  const passedCommand = argText(source.command);
  const command = metaCommand || metaPreview || passedCommand;
  const commandPreview = Boolean(command) && !metaCommand;

  const facts: string[] = [];
  if (target && !usedTarget) facts.push(`Target: ${target}`);
  for (const [key, label] of [
    ['action_class', 'Action'],
    ['title', 'Request'],
    ['content_preview', 'Content'],
  ] as const) {
    const value = argText(meta[key]);
    if (value) facts.push(`${label}: ${collapse(value, 200)}`);
  }

  let why = '';
  for (const candidate of [meta.risk_reason, source.reason]) {
    const text = collapse(argText(candidate));
    if (text && !GENERIC_REASONS.has(text.toLowerCase())) { why = text; break; }
  }

  const risk = String(source.risk || '').trim().toLowerCase();
  return {
    sentence,
    toolLabel: rule.label,
    ...(command ? { command } : {}),
    ...(commandPreview ? { commandPreview } : {}),
    ...(facts.length ? { facts } : {}),
    ...(why ? { why } : {}),
    ...(risk ? { risk } : {}),
  };
}

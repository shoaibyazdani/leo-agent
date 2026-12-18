/* Computer view: run the desktop operator and watch what it does.
 *
 * Data flow:
 *   POST /desktop/operator/run/stream   SSE, body:
 *        { task, live, decider, read_screen, max_turns }
 *        Events: operator.event  { kind, command, detail, risk }
 *                operator.finished { status, summary, commands, turns, live }
 *                operator.error    { status, detail }
 *
 * The run is a dry run unless "Act on this computer" is on AND the deployment
 * enables live actions (the server decides; it reports `live` back). A live
 * run's risky steps become ordinary LEO approvals, shown in Approvals.
 *
 * Server-derived text (the task's own lines, element names) is rendered as
 * React text children, never HTML.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { streamSSE, isAbortError } from '@/lib/api';
import { useShell } from '@/shell/ViewContext';
import { EmptyState } from '@/shell/primitives';
import { Icon } from '@/lib/icons';
import { GlassButton } from '@/components/liquid-glass';

type OperatorEvent = { kind?: string; command?: string; detail?: string; risk?: number | null };

type Finish = {
  status?: string;
  summary?: string;
  commands?: number;
  turns?: number;
  live?: boolean;
};

type Row = {
  id: number;
  kind: string;
  command: string;
  detail: string;
  risk: number | null;
};

type Outcome =
  | { kind: 'idle' }
  | { kind: 'running' }
  | { kind: 'finished'; finish: Finish }
  | { kind: 'error'; detail: string };

const TONE: Record<string, string> = {
  command: 'text-emerald-500',
  confirmed: 'text-amber-500',
  denied: 'text-red-500',
  rejected: 'text-red-500',
  failed: 'text-red-500',
  done: 'text-sky-500',
  say: 'text-sky-500',
  note: 'text-neutral-400',
};

export default function ComputerView() {
  const [task, setTask] = useState('');
  const [live, setLive] = useState(false);
  const [decider, setDecider] = useState<'model' | 'local'>('model');
  const [maxTurns, setMaxTurns] = useState(24);
  const [rows, setRows] = useState<Row[]>([]);
  const [outcome, setOutcome] = useState<Outcome>({ kind: 'idle' });
  const abort = useRef<{ abort: () => void } | null>(null);
  const nextId = useRef(1);
  const logEnd = useRef<HTMLDivElement | null>(null);
  const shell = useShell();

  const push = useCallback((row: Omit<Row, 'id'>) => {
    setRows((current) => [...current, { id: nextId.current++, ...row }].slice(-200));
  }, []);

  useEffect(() => {
    logEnd.current?.scrollIntoView({ block: 'end' });
  }, [rows]);

  // Leaving the view (or the window) stops the stream; the server stops the run.
  useEffect(() => () => abort.current?.abort(), []);

  const start = useCallback(() => {
    const text = task.trim();
    if (!text || outcome.kind === 'running') return;
    setRows([]);
    setOutcome({ kind: 'running' });
    const handle = streamSSE(
      '/desktop/operator/run/stream',
      { task: text, live, decider, read_screen: true, max_turns: maxTurns },
      {
        onEvent: (event: unknown) => {
          const payload = (event || {}) as { type?: string } & Record<string, unknown>;
          if (payload.type === 'operator.event') {
            const e = payload as OperatorEvent;
            push({
              kind: String(e.kind || 'event'),
              command: String(e.command || ''),
              detail: String(e.detail || ''),
              risk: typeof e.risk === 'number' ? e.risk : null,
            });
          } else if (payload.type === 'operator.finished') {
            setOutcome({ kind: 'finished', finish: payload as Finish });
          } else if (payload.type === 'operator.error') {
            setOutcome({ kind: 'error', detail: String(payload.detail || 'The run failed.') });
          }
        },
        onError: (err) => {
          if (isAbortError(err)) return;
          setOutcome({ kind: 'error', detail: err.message });
        },
        onDone: () => {
          setOutcome((current) => (current.kind === 'running' ? { kind: 'error', detail: 'The stream ended without a result.' } : current));
        },
      },
    );
    abort.current = handle;
  }, [task, live, decider, maxTurns, outcome.kind, push]);

  const stop = useCallback(() => {
    abort.current?.abort();
    abort.current = null;
    setOutcome({ kind: 'idle' });
  }, []);

  const running = outcome.kind === 'running';
  const finish = outcome.kind === 'finished' ? outcome.finish : null;

  return (
    <div className="view">
      <section className="view-section" aria-label="Run the desktop operator">
        <header className="view-section__head">
          <div>
            <h2 className="view-section__title">Computer</h2>
            <p className="view-section__desc">
              Give LEO a task to do on this screen. It plans short command lines and runs them through the safety gate.
            </p>
          </div>
        </header>

        <div className="flex flex-col gap-3">
          <textarea
            className="min-h-24 w-full rounded-xl border border-black/10 bg-white/60 p-3 text-sm outline-none focus:border-black/25 dark:border-white/15 dark:bg-white/5"
            placeholder="e.g. Open the Downloads folder and find report.pdf"
            value={task}
            maxLength={4000}
            disabled={running}
            onChange={(e) => setTask(e.target.value)}
          />

          <div className="flex flex-wrap items-center gap-4 text-sm">
            <label className="flex items-center gap-2">
              <input type="checkbox" checked={live} disabled={running} onChange={(e) => setLive(e.target.checked)} />
              Act on this computer (live)
            </label>
            <label className="flex items-center gap-2">
              Risk decider
              <select
                className="rounded-lg border border-black/10 bg-transparent px-2 py-1 dark:border-white/15"
                value={decider}
                disabled={running}
                onChange={(e) => setDecider(e.target.value === 'local' ? 'local' : 'model')}
              >
                <option value="model">model</option>
                <option value="local">local (offline)</option>
              </select>
            </label>
            <label className="flex items-center gap-2">
              Max turns
              <input
                type="number"
                className="w-20 rounded-lg border border-black/10 bg-transparent px-2 py-1 dark:border-white/15"
                min={1}
                max={200}
                value={maxTurns}
                disabled={running}
                onChange={(e) => setMaxTurns(Math.max(1, Math.min(200, Number(e.target.value) || 1)))}
              />
            </label>
          </div>

          <div className="flex items-center gap-3">
            {running ? (
              <GlassButton onClick={stop} icon={<Icon name="stop" />}>
                Stop
              </GlassButton>
            ) : (
              <GlassButton onClick={start} icon={<Icon name="play" />} disabled={!task.trim()}>
                Run
              </GlassButton>
            )}
            {!running && live && (
              <span className="text-xs text-amber-600 dark:text-amber-400">
                Live: actions reach this computer. Risky steps still need approval.
              </span>
            )}
          </div>
        </div>
      </section>

      <section className="view-section" aria-label="Run log" aria-live="polite">
        <header className="view-section__head">
          <div>
            <h2 className="view-section__title">Run log</h2>
            {finish && (
              <p className="view-section__desc">
                {String(finish.status || 'finished')}
                {finish.summary ? `: ${finish.summary}` : ''}
                {typeof finish.commands === 'number' ? ` · ${finish.commands} command(s)` : ''}
                {typeof finish.turns === 'number' ? ` · ${finish.turns} turn(s)` : ''}
                {finish.live ? ' · live' : ' · dry run'}
              </p>
            )}
            {outcome.kind === 'error' && <p className="view-section__desc text-red-500">{outcome.detail}</p>}
          </div>
        </header>

        {rows.length === 0 && !running ? (
          <EmptyState
            icon="monitor"
            title="Nothing has run yet"
            hint="Start a task above. Every planned line appears here as it runs."
          />
        ) : (
          <ol className="flex flex-col gap-1 font-mono text-[12.5px]">
            {rows.map((row) => (
              <li key={row.id} className="flex gap-2 border-b border-black/5 py-1 dark:border-white/5">
                <span className={`w-20 shrink-0 ${TONE[row.kind] || 'text-neutral-400'}`}>{row.kind}</span>
                <span className="min-w-0 break-words">
                  {row.command}
                  {row.detail && <span className="text-neutral-400">  ({row.detail})</span>}
                  {row.risk !== null && <span className="text-neutral-400">  risk {row.risk.toFixed(2)}</span>}
                </span>
              </li>
            ))}
            <div ref={logEnd} />
          </ol>
        )}
      </section>
    </div>
  );
}

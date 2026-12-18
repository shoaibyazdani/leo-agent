/* Computer view: run the desktop operator and watch what it does.
 *
 * Data flow:
 *   POST /desktop/operator/run/stream   SSE, body:
 *        { task, live, decider, read_screen, max_turns }
 *        Events: operator.event    { kind, command, detail, risk }
 *                operator.finished { status, summary, commands, turns, live }
 *                operator.error    { status, detail }
 *
 * The run is a dry run unless "Act on this computer" is on AND the deployment
 * enables live actions (the server decides; it reports `live` back). A live
 * run's risky steps become ordinary LEO approvals, shown in Approvals.
 *
 * Every stream carries a run generation: Stop aborts it and starts a new
 * generation, so a late event from the aborted stream can never append to the
 * next run's log or change its outcome.
 *
 * Server-derived text (the task's own lines, element names) is rendered as
 * React text children, never HTML.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { streamSSE, isAbortError } from '@/lib/api';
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

export default function ComputerView() {
  const [task, setTask] = useState('');
  const [live, setLive] = useState(false);
  const [decider, setDecider] = useState<'model' | 'local'>('model');
  const [maxTurns, setMaxTurns] = useState('24');
  const [rows, setRows] = useState<Row[]>([]);
  const [outcome, setOutcome] = useState<Outcome>({ kind: 'idle' });
  const abort = useRef<{ abort: () => void } | null>(null);
  // The generation of the stream whose handlers may still write state.
  const generation = useRef(0);
  const nextId = useRef(1);
  const logEnd = useRef<HTMLDivElement | null>(null);

  const push = useCallback((row: Omit<Row, 'id'>) => {
    setRows((current) => [...current, { id: nextId.current++, ...row }].slice(-200));
  }, []);

  useEffect(() => {
    logEnd.current?.scrollIntoView({ block: 'end' });
  }, [rows]);

  // Leaving the view (or the window) aborts the stream; the server stops the run.
  useEffect(
    () => () => {
      generation.current += 1;
      abort.current?.abort();
    },
    [],
  );

  const stop = useCallback(() => {
    generation.current += 1;
    abort.current?.abort();
    abort.current = null;
    setOutcome({ kind: 'idle' });
  }, []);

  const start = useCallback(() => {
    const text = task.trim();
    // Cheap insurance against a double submit (which would orphan the first
    // stream server-side); the Run button also unmounts while running.
    if (!text || outcome.kind === 'running') return;
    const turns = Math.max(1, Math.min(200, Number(maxTurns) || 1));
    const mine = generation.current + 1;
    generation.current = mine;
    const current = () => generation.current === mine;
    setRows([]);
    setOutcome({ kind: 'running' });
    abort.current = streamSSE(
      '/desktop/operator/run/stream',
      { task: text, live, decider, read_screen: true, max_turns: turns },
      {
        onEvent: (event: unknown) => {
          if (!current()) return;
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
          if (!current() || isAbortError(err)) return;
          setOutcome({ kind: 'error', detail: err.message });
        },
        onDone: () => {
          if (!current()) return;
          setOutcome((now) =>
            now.kind === 'running' ? { kind: 'error', detail: 'The stream ended without a result.' } : now,
          );
        },
      },
    );
  }, [task, live, decider, maxTurns, push, outcome.kind]);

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

        <div className="cv-form">
          <textarea
            className="cv-task"
            placeholder="e.g. Open the Downloads folder and find report.pdf"
            aria-label="Desktop task"
            value={task}
            maxLength={4000}
            disabled={running}
            onChange={(e) => setTask(e.target.value)}
          />

          <div className="cv-options">
            <label>
              <input type="checkbox" checked={live} disabled={running} onChange={(e) => setLive(e.target.checked)} />
              Act on this computer (live)
            </label>
            <label>
              Risk decider
              <select
                className="cv-select"
                value={decider}
                disabled={running}
                onChange={(e) => setDecider(e.target.value === 'local' ? 'local' : 'model')}
              >
                <option value="model">model</option>
                <option value="local">local (offline)</option>
              </select>
            </label>
            <label>
              Max turns
              <input
                type="number"
                className="cv-turns"
                min={1}
                max={200}
                value={maxTurns}
                disabled={running}
                onChange={(e) => setMaxTurns(e.target.value)}
                onBlur={() => setMaxTurns((v) => String(Math.max(1, Math.min(200, Number(v) || 1))))}
              />
            </label>
          </div>

          <div className="cv-actions">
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
              <span className="cv-live-note">
                Live requested: actions reach this computer only if the deployment enables live actions.
                Risky steps still need approval.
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
            {outcome.kind === 'error' && <p className="view-section__desc">{outcome.detail}</p>}
          </div>
        </header>

        {rows.length === 0 && !running ? (
          <EmptyState
            icon="monitor"
            title="Nothing has run yet"
            hint="Start a task above. Every planned line appears here as it runs."
          />
        ) : (
          <ol className="cv-log">
            {rows.map((row) => (
              <li key={row.id} className="cv-log__row">
                <span className={`cv-log__kind cv-log__kind--${row.kind}`}>{row.kind}</span>
                <span className="cv-log__body">
                  {row.command}
                  {row.detail && <span className="cv-log__detail">  ({row.detail})</span>}
                  {row.risk !== null && <span className="cv-log__detail">  risk {row.risk.toFixed(2)}</span>}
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

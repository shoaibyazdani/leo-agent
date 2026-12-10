/* What the shell hands its views: a toast channel, and the view-header slot
 * (a view's actions render next to its title). Views never reach into the
 * shell's DOM; they use these. */

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';

export type ToastKind = 'info' | 'success' | 'warning' | 'danger';
export type ToastAction = { label: string; onClick: () => void };
export type Toast = { id: number; message: string; kind: ToastKind; action: ToastAction | null };

export type Shell = {
  toast: (message: string, options?: { kind?: ToastKind; action?: ToastAction | null }) => void;
  /** Render actions into the view header (cleared on unmount). */
  setHeaderActions: (node: ReactNode) => void;
  go: (view: string) => void;
};

const ShellContext = createContext<Shell | null>(null);

export function useShell(): Shell {
  const shell = useContext(ShellContext);
  if (!shell) throw new Error('useShell must be used inside the LEO shell');
  return shell;
}

const TOAST_MAX = 3;
const TOAST_TIMEOUT = 3000;

export function ShellProvider({ go, setHeaderActions, children }: { go: (view: string) => void; setHeaderActions: (node: ReactNode) => void; children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const next = useRef(0);
  const timers = useRef(new Map<number, ReturnType<typeof setTimeout>>());

  const dismiss = useCallback((id: number) => {
    const timer = timers.current.get(id);
    if (timer) clearTimeout(timer);
    timers.current.delete(id);
    setToasts((list) => list.filter((t) => t.id !== id));
  }, []);

  const toast = useCallback(
    (message: string, { kind = 'info', action = null }: { kind?: ToastKind; action?: ToastAction | null } = {}) => {
      const id = next.current++;
      // Cap the stack: drop the oldest first.
      setToasts((list) => [...list, { id, message: String(message ?? ''), kind, action }].slice(-TOAST_MAX));
      const timer = setTimeout(() => dismiss(id), TOAST_TIMEOUT);
      timers.current.set(id, timer);
    },
    [dismiss],
  );

  useEffect(() => {
    const pending = timers.current;
    return () => {
      for (const timer of pending.values()) clearTimeout(timer);
      pending.clear();
    };
  }, []);

  const value = useMemo<Shell>(() => ({ toast, setHeaderActions, go }), [toast, setHeaderActions, go]);

  return (
    <ShellContext.Provider value={value}>
      {children}
      <div className="toast-region" role="region" aria-label="Notifications">
        {toasts.map((t) => (
          <div key={t.id} className={`toast toast--${t.kind}`} role={t.kind === 'danger' ? 'alert' : 'status'}>
            <span className="toast__text">{t.message}</span>
            {t.action && (
              <button
                type="button"
                className="toast__action"
                onClick={() => {
                  try {
                    t.action?.onClick();
                  } finally {
                    dismiss(t.id);
                  }
                }}
              >
                {t.action.label}
              </button>
            )}
            <button type="button" className="toast__close" aria-label="Dismiss message" onClick={() => dismiss(t.id)}>
              ×
            </button>
          </div>
        ))}
      </div>
    </ShellContext.Provider>
  );
}

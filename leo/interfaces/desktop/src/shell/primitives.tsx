/* Shared view primitives: section headers, empty/error/loading states,
 * badges and status dots. Views compose these instead of styling ad hoc, so
 * every state looks and reads the same across the eleven views. */

import type { ReactNode } from 'react';
import { Icon, type IconName } from '@/lib/icons';
import type { Tone } from '@/lib/format';

export function ViewSection({ title, description, actions, children, className = '' }: { title: string; description?: string; actions?: ReactNode; children?: ReactNode; className?: string }) {
  return (
    <section className={`view-section ${className}`} aria-label={title}>
      <header className="view-section__head">
        <div>
          <h2 className="view-section__title">{title}</h2>
          {description && <p className="view-section__desc">{description}</p>}
        </div>
        {actions && <div className="view-section__actions">{actions}</div>}
      </header>
      {children}
    </section>
  );
}

export function EmptyState({ icon = 'info', title, hint, action }: { icon?: IconName; title: string; hint?: string; action?: ReactNode }) {
  return (
    <div className="empty">
      <span className="empty__icon">
        <Icon name={icon} />
      </span>
      <span className="empty__title">{title}</span>
      {hint && <span className="empty__hint">{hint}</span>}
      {action}
    </div>
  );
}

export function ErrorState({ title = 'This could not load', message, onRetry }: { title?: string; message: string; onRetry?: () => void }) {
  return (
    <div className="empty empty--error" role="alert">
      <span className="empty__icon">
        <Icon name="alert" />
      </span>
      <span className="empty__title">{title}</span>
      <span className="empty__hint">{message}</span>
      {onRetry && (
        <button type="button" className="btn btn--secondary" onClick={onRetry}>
          Retry
        </button>
      )}
    </div>
  );
}

export function SkeletonRows({ rows = 3, className = '' }: { rows?: number; className?: string }) {
  return (
    <div className={`skeleton-stack ${className}`} aria-hidden>
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} className="skeleton skeleton--row" />
      ))}
    </div>
  );
}

export function Badge({ tone = 'neutral', children, className = '' }: { tone?: Tone; children: ReactNode; className?: string }) {
  return <span className={`badge badge--${tone} ${className}`}>{children}</span>;
}

export function StatusDot({ tone = 'neutral', label, pulse = false }: { tone?: Tone; label: string; pulse?: boolean }) {
  return (
    <span className="status-dot" data-tone={tone} data-pulse={pulse || undefined}>
      <span className="status-dot__dot" aria-hidden />
      <span className="status-dot__label">{label}</span>
    </span>
  );
}

/** A labelled statistic for summary strips. */
export function Stat({ label, value, hint }: { label: string; value: ReactNode; hint?: string }) {
  return (
    <div className="stat">
      <span className="stat__value">{value}</span>
      <span className="stat__label">{label}</span>
      {hint && <span className="stat__hint">{hint}</span>}
    </div>
  );
}

/** Inline field with a visible label (forms). */
export function Field({ label, htmlFor, hint, error, children }: { label: string; htmlFor?: string; hint?: string; error?: string; children: ReactNode }) {
  return (
    <div className="form-field">
      <label className="form-field__label" htmlFor={htmlFor}>
        {label}
      </label>
      {children}
      {error ? (
        <span className="form-field__error" role="alert">
          {error}
        </span>
      ) : (
        hint && <span className="form-field__hint">{hint}</span>
      )}
    </div>
  );
}

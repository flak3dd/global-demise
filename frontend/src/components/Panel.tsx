import type { ReactNode } from "react";

export type PanelScope = "market" | "portfolio" | "geo";

interface PanelProps {
  id: string;
  title: string;
  /** Left-edge title bar semantic scope: market (--accent), portfolio (--info), or geo (--geo). */
  scope?: PanelScope;
  /** Right-aligned header slot (counts, chips, actions). */
  meta?: ReactNode;
  className?: string;
  children: ReactNode;
  stale?: boolean;
}

/** Unified 1px hairline instrument panel with a 2px × 12px scope-coded title bar. */
export function Panel({
  id,
  title,
  scope = "market",
  meta,
  className = "",
  children,
  stale = false,
}: PanelProps) {
  const headingId = `${id}-title`;
  return (
    <section
      className={`panel ${className}`.trim()}
      aria-labelledby={headingId}
      data-area={id}
      data-scope={scope}
      data-stale={stale || undefined}
    >
      <header className="panel-head">
        <h2 id={headingId} className="panel-title">
          {title}
        </h2>
        {meta ? <div className="panel-meta">{meta}</div> : null}
      </header>
      <div className="panel-body">{children}</div>
    </section>
  );
}

export function Skeleton({ lines = 3 }: { lines?: number }) {
  return (
    <div className="skeleton" aria-hidden="true">
      {Array.from({ length: lines }, (_, i) => (
        <span key={i} className="skeleton-line" style={{ width: `${88 - ((i * 17) % 40)}%` }} />
      ))}
    </div>
  );
}

export function EmptyState({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="empty">
      <p className="empty-title">{title}</p>
      {children ? <p className="empty-body">{children}</p> : null}
    </div>
  );
}

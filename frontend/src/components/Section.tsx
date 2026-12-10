import type { ReactNode } from "react";
import { sections, useSectionOpen } from "../state/sections";

interface SectionProps {
  id: string;
  title: string;
  /** One-line value shown in the header so a collapsed page can be scanned. */
  summary?: ReactNode;
  /** Status tone for the summary (ok / warn / bad / muted). */
  tone?: "ok" | "warn" | "bad" | "muted";
  defaultOpen?: boolean;
  /** Visually hide the inner panel's own title (the section header names it). Default true. */
  hideInnerTitle?: boolean;
  children: ReactNode;
}

/**
 * Expandable page section: a real `<button aria-expanded>` header (Enter/Space toggles) with a one-line summary.
 * The body is only mounted while open, so collapsed charts cost nothing; open state persists per id.
 */
export function Section({
  id,
  title,
  summary,
  tone,
  defaultOpen = false,
  hideInnerTitle = true,
  children,
}: SectionProps) {
  const [open, setOpen] = useSectionOpen(id, defaultOpen);
  const bodyId = `sec-${id}-body`;
  const headId = `sec-${id}-head`;
  return (
    <section
      className="xsec"
      data-open={open || undefined}
      data-inner-title={hideInnerTitle ? "hide" : "show"}
      data-section={id}
    >
      <h2 className="xsec-h">
        <button
          type="button"
          id={headId}
          className="xsec-btn"
          aria-expanded={open}
          aria-controls={bodyId}
          onClick={() => setOpen(!open)}
        >
          <span className="xsec-chev" aria-hidden="true">
            ▸
          </span>
          <span className="xsec-title">{title}</span>
          {summary !== undefined && summary !== null ? (
            <span
              className="xsec-sum num"
              data-tone={tone}
              title={typeof summary === "string" || typeof summary === "number" ? String(summary) : undefined}
            >
              {summary}
            </span>
          ) : null}
        </button>
      </h2>
      {open ? (
        <div id={bodyId} className="xsec-body" role="region" aria-labelledby={headId}>
          {children}
        </div>
      ) : null}
    </section>
  );
}

/** Page header: title, one-line description and Expand all / Collapse all for the page's sections. */
export function PageHead({
  title,
  desc,
  ids,
}: {
  title: string;
  desc: string;
  ids: readonly string[];
}) {
  return (
    <div className="page-head">
      <div className="page-head-copy">
        <h1 className="page-title">{title}</h1>
        <p className="page-desc muted">{desc}</p>
      </div>
      <div className="page-head-actions" role="group" aria-label="Sections">
        <button type="button" className="btn btn-ghost btn-sm" onClick={() => sections.setMany(ids, true)}>
          Expand all
        </button>
        <button type="button" className="btn btn-ghost btn-sm" onClick={() => sections.setMany(ids, false)}>
          Collapse all
        </button>
        <button
          type="button"
          className="btn btn-ghost btn-sm"
          title="Back to each section's default open/closed state"
          onClick={() => sections.reset(ids)}
        >
          Defaults
        </button>
      </div>
    </div>
  );
}

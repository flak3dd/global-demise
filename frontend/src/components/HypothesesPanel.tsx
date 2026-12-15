import { api } from "../api/client";
import type { HypothesisView } from "../api/types";
import { universeOrder } from "../lib/domain";
import { useActions } from "../state/actions";
import type { ConsoleView } from "../state/store";
import { Panel, Skeleton } from "./Panel";

function trackTag(h: HypothesisView): { label: string; cls: string } {
  if (h.research_only) return { label: "RESEARCH ONLY — DISABLED", cls: "badge-research" };
  const t = h.track.toLowerCase();
  if (t.includes("core")) return { label: "CORE", cls: "badge-core" };
  if (t.includes("overlay")) return { label: "OVERLAY", cls: "badge-overlay" };
  return { label: "TACTICAL", cls: "badge-tactical" };
}

function HypothesisRow({ h, offline }: { h: HypothesisView; offline: boolean }) {
  const { run, busy } = useActions();
  const key = `hyp:${h.id}`;
  const locked = h.research_only || !h.implemented;
  const tag = trackTag(h);
  const descId = `${key}-desc`;

  return (
    <li className="hyp" data-enabled={h.enabled || undefined} data-locked={locked || undefined}>
      <div className="hyp-main">
        <div className="hyp-title">
          <span className="hyp-id mono">{h.id}</span>
          <span className="hyp-name">{h.name}</span>
          <span className={`badge mono ${tag.cls}`}>{tag.label}</span>
        </div>
        <p id={descId} className="hyp-desc">
          {h.description}
        </p>
        <div className="hyp-meta">
          <span className="mono hyp-action">{h.action}</span>
          <span className="hyp-track">{h.track}</span>
        </div>
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={h.enabled}
        aria-label={`${h.id} ${h.name}`}
        aria-describedby={descId}
        className="switch"
        disabled={locked || offline || busy.has(key)}
        aria-busy={busy.has(key) || undefined}
        title={
          h.research_only
            ? "Research-locked in Spec v3.2 until it beats the Direction Book net of roll costs"
            : h.enabled
              ? "Disable hypothesis"
              : "Enable hypothesis"
        }
        onClick={() =>
          void run(key, `${h.id} ${h.enabled ? "disabled" : "enabled"}`, () => api.setHypothesis(h.id, !h.enabled))
        }
      >
        <span className="switch-track" aria-hidden="true">
          <span className="switch-thumb" />
        </span>
        <span className="switch-text">{locked ? "LOCK" : h.enabled ? "ON" : "OFF"}</span>
      </button>
    </li>
  );
}

export function HypothesesPanel({ view }: { view: ConsoleView }) {
  const hyps = view.snapshot?.hypotheses;
  const active = hyps?.filter((h) => h.enabled).length ?? 0;
  return (
    <Panel
      id="hypotheses"
      title="Trading Rules & Strategy Switches (H1–H6)"
      scope="portfolio"
      stale={view.conn !== "open"}
      meta={
        <div className="hyp-panel-meta">
          <span className="muted">
            {view.snapshot ? `Applies to all ${universeOrder(view.snapshot).length} markets` : "Applies to all markets"}
          </span>
          {hyps ? <span className="num text-strong">{active}/{hyps.length} active</span> : null}
        </div>
      }
    >
      {!hyps ? (
        <Skeleton lines={6} />
      ) : (
        <ul className="hyps">
          {hyps.map((h) => (
            <HypothesisRow key={h.id} h={h} offline={view.conn !== "open"} />
          ))}
        </ul>
      )}
    </Panel>
  );
}

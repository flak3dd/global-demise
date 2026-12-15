import type { CommoditySnapshot, SignalCheckView } from "../api/types";
import { universeOrder } from "../lib/domain";
import { humanLabel } from "../lib/metrics";
import type { ConsoleView } from "../state/store";

/** Plain-English names for the backend gate's signal keys (order = display order). */
export const SIGNAL_LABEL: Record<string, string> = {
  fear_iv30: "Implied vol (IV30)",
  fear_iv_surface: "Option skew & term",
  fear_fast: "Fast fear (vol burst, news shock)",
  fear_composite: "Fear composite F̃",
  greed_cot: "CFTC positioning (COT)",
  greed_composite: "Greed composite G̃",
  news_wires: "News wires",
  conflict_channel: "Conflict channel",
  regime: "Market regime",
  macro_vix_dxy: "Macro VIX / DXY (info)",
  inventory_z: "Inventories (info)",
};

function fmtAge(min: number | null): string {
  if (min === null || min === undefined) return "—";
  if (min < 90) return `${Math.round(min)} min`;
  if (min < 48 * 60) return `${(min / 60).toFixed(1)} h`;
  return `${(min / 1440).toFixed(1)} d`;
}

function fmtVal(v: SignalCheckView["value"]): string {
  if (v === null || v === undefined) return "—";
  if (typeof v === "number") return Math.abs(v) >= 100 ? v.toFixed(0) : v.toFixed(Math.abs(v) < 1 ? 3 : 2);
  // String values are internal ids from the gate (e.g. `rv_standin`) → human label ("RV stand-in").
  return humanLabel(v);
}

const STATUS_TEXT: Record<SignalCheckView["status"], string> = {
  ok: "Fresh",
  stale: "Stale",
  missing: "Missing",
  "n/a": "n/a",
};

/** Human label for a gate signal key (never shows raw snake_case ids). */
export const signalLabel = (k: string): string => SIGNAL_LABEL[k] ?? humanLabel(k);

/**
 * One-line gate summary for a set of commodities.
 * - Multiple roots: "CL ✓ · GC blocked".
 * - Single root (the Section title already names it, so the symbol is NOT repeated):
 *   "All inputs fresh ✓" / "Blocked: CFTC positioning (COT)".
 */
export function gateSummary(comms: readonly CommoditySnapshot[]): { text: string; tone: "ok" | "warn" | "muted" } {
  const withSig = comms.filter((c) => c.signals && Object.keys(c.signals).length);
  if (!withSig.length) return { text: "waiting for first check", tone: "muted" };
  const blocked = withSig.filter((c) => c.signals_ok === false);
  if (comms.length === 1 && withSig.length === 1) {
    const c = withSig[0]!;
    if (c.signals_ok === false) {
      const why = (c.signals_blocking ?? []).map(signalLabel).join(", ");
      return { text: why ? `Blocked: ${why}` : "Blocked", tone: "warn" };
    }
    return { text: "All inputs fresh ✓", tone: "ok" };
  }
  const text = withSig
    .map((c) => (c.signals_ok === false ? `${c.root} blocked` : `${c.root} ✓`))
    .join(" · ");
  return { text: blocked.length ? text : `${text} · all inputs fresh`, tone: blocked.length ? "warn" : "ok" };
}

function SignalTable({ c }: { c: CommoditySnapshot }) {
  const sig = c.signals ?? {};
  const keys = [
    ...Object.keys(SIGNAL_LABEL).filter((k) => k in sig),
    ...Object.keys(sig).filter((k) => !(k in SIGNAL_LABEL)),
  ];
  return (
    <div className="sig-card" data-ok={c.signals_ok !== false || undefined}>
      <div className="sig-card-head">
        <strong className="mono">{c.root}</strong>
        {c.name && c.name.trim().toUpperCase() !== c.root.toUpperCase() ? <span className="muted">{c.name}</span> : null}
        <span className={`sig-pill ${c.signals_ok === false ? "sig-pill-bad" : "sig-pill-ok"}`}>
          {c.signals_ok === false
            ? `New entries blocked: ${(c.signals_blocking ?? []).map(signalLabel).join(", ")}`
            : "New entries allowed"}
        </span>
      </div>
      <div className="table-scroll">
        <table className="table sig-table">
          <thead>
            <tr>
              <th scope="col">Input</th>
              <th scope="col">Status</th>
              <th scope="col" className="r">
                Value
              </th>
              <th scope="col" className="r">
                Age
              </th>
              <th scope="col" className="r">
                Limit
              </th>
            </tr>
          </thead>
          <tbody>
            {keys.map((k) => {
              const s = sig[k]!;
              return (
                <tr key={k} data-status={s.status}>
                  <th scope="row">
                    <span title={SIGNAL_LABEL[k] ? undefined : k}>{signalLabel(k)}</span>
                    {!s.required ? <span className="muted small"> · not gating</span> : null}
                  </th>
                  <td>
                    <span className={`sig-dot sig-${s.status.replace("/", "")}`} aria-hidden="true" />
                    {STATUS_TEXT[s.status] ?? s.status}
                  </td>
                  <td className="num r">{fmtVal(s.value)}</td>
                  <td className="num r">{fmtAge(s.age_min)}</td>
                  <td className="num r muted">{s.limit_min ? fmtAge(s.limit_min) : "—"}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

/**
 * Pre-trade sentiment gate status. `roots` defaults to the active trading markets. Every required input must be
 * fresh before the engine opens or adds to a position; exits and stops are never blocked.
 */
export function SignalsPanel({ view, roots }: { view: ConsoleView; roots?: readonly string[] }) {
  const snap = view.snapshot;
  if (!snap) return <p className="muted panel-pad">Waiting for the first engine snapshot…</p>;
  const list = (roots ?? universeOrder(snap).filter((r) => snap.commodities[r]?.active_trading))
    .map((r) => snap.commodities[r])
    .filter((c): c is CommoditySnapshot => Boolean(c));
  if (!list.length) return <p className="muted panel-pad">No active markets.</p>;
  if (!list.some((c) => c.signals && Object.keys(c.signals).length)) {
    return (
      <p className="muted panel-pad">
        This backend does not report per-input signal status yet (needs the sentiment-gate engine build).
      </p>
    );
  }
  return (
    <div className="sig-grid">
      <p className="muted small sig-note">
        Before opening or adding to a position, every gating input below must be present and fresh. Exits, stops,
        trims and rolls are never blocked. Profile: <b>{humanLabel(snap.engine.strategy_profile ?? "balanced")}</b>.
      </p>
      {list.map((c) => (
        <SignalTable key={c.root} c={c} />
      ))}
    </div>
  );
}

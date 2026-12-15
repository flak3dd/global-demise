import type { CommoditySnapshot, StateSnapshot } from "../api/types";
import {
  BREAKER_PLAIN,
  PANIC_KIND_META,
  REGIME_COLOR,
  universeOrder,
  marketFlag,
} from "../lib/domain";
import { consoleStore, type ConsoleView } from "../state/store";
import { uiPrefs, type WorkspaceTab } from "../state/uiPrefs";
import { Panel, Skeleton } from "./Panel";

type Level = "bad" | "warn" | "info";
interface Alert {
  key: string;
  level: Level;
  title: string;
  detail?: string;
  roots?: string[];
  more?: WorkspaceTab;
}

const RANK: Record<Level, number> = { bad: 0, warn: 1, info: 2 };

export function buildAlerts(snap: StateSnapshot): Alert[] {
  const out: Alert[] = [];
  const { engine, breaker } = snap;
  const list = universeOrder(snap).map((r) => snap.commodities[r]).filter(
    (c): c is CommoditySnapshot => Boolean(c),
  );

  if (engine.status === "killed") {
    out.push({
      key: "killed",
      level: "bad",
      title: "Kill switch engaged",
      detail: "All execution is halted until the circuit breaker is reset.",
      more: "risk",
    });
  } else if (engine.status === "paused" || engine.status === "stopped") {
    out.push({
      key: "paused",
      level: "warn",
      title: "Engine paused",
      detail: "No new bars are being processed. Press Start in the HUD to resume.",
    });
  }

  if (engine.data_fault) {
    out.push({
      key: "fault",
      level: "bad",
      title: "Data feed fault",
      detail: "A live provider wire is failing; new entries are frozen until recovery.",
    });
  } else {
    const bad = Object.entries(engine.provider_health).filter(
      ([, v]) => !v.toLowerCase().startsWith("ok"),
    );
    if (bad.length) {
      out.push({
        key: "feeds",
        level: "warn",
        title: `${bad.length} data wire${bad.length > 1 ? "s" : ""} degraded`,
        detail: bad.map(([k]) => k).join(", "),
      });
    }
  }

  if (breaker.state !== "normal") {
    out.push({
      key: "breaker",
      level: breaker.state === "halted" || breaker.state === "locked" ? "bad" : "warn",
      title: BREAKER_PLAIN[breaker.state],
      detail: "Inspect drawdown meters and guarded reset in Risk & Ledgers.",
      more: "risk",
    });
  }
  if (breaker.daily_stopped) {
    out.push({
      key: "daily",
      level: "warn",
      title: "Daily loss stop hit",
      detail: "No new risk for the remainder of the session.",
      more: "risk",
    });
  }

  for (const c of list.filter((x) => x.regime.state === "panic")) {
    const kind = PANIC_KIND_META[c.regime.panic_kind];
    out.push({
      key: `panic:${c.root}`,
      level: "bad",
      title: `${c.name} in Panic`,
      detail:
        c.regime.panic_kind === "unclassified"
          ? "Signature unclassified — awaiting unambiguous cross-signal."
          : `${kind.label} — ${kind.note}`,
      roots: [c.root],
      more: "market",
    });
  }

  const anx = list.filter((x) => x.regime.state === "anxiety");
  if (anx.length) {
    out.push({
      key: "anx",
      level: "warn",
      title: `Anxiety in ${anx.length} market${anx.length > 1 ? "s" : ""}`,
      detail: "Volatility elevated — position size scaled to 65%.",
      roots: anx.map((c) => c.root),
      more: "market",
    });
  }

  const euph = list.filter((x) => x.regime.state === "euphoria");
  if (euph.length) {
    out.push({
      key: "euph",
      level: "info",
      title: `Euphoria in ${euph.length} market${euph.length > 1 ? "s" : ""}`,
      detail: "Crowded positioning — active longs trimmed in 10% steps.",
      roots: euph.map((c) => c.root),
      more: "risk",
    });
  }

  const conf = list
    .filter((x) => x.conflict_df >= 0.05)
    .sort((a, b) => b.conflict_df - a.conflict_df);
  if (conf.length) {
    out.push({
      key: "conflict",
      level: conf.some((x) => x.active_trading) ? "warn" : "info",
      title: `Conflict ΔF active: ${conf.map((x) => `${x.root} +${x.conflict_df.toFixed(2)}`).join(", ")}`,
      detail: "CFR conflict pressure is adding capped ΔF ≤ 0.15 to fear.",
      roots: conf.map((c) => c.root),
      more: "world",
    });
  }

  const flagged = list
    .map((c) => ({ c, f: marketFlag(c) }))
    .filter((x) => x.f && x.f.tone !== "muted");
  for (const { c, f } of flagged) {
    if (!f) continue;
    out.push({
      key: `flag:${c.root}`,
      level: f.tone === "bad" ? "bad" : "info",
      title: `${c.root}: ${f.text}`,
      detail: f.tip,
      roots: [c.root],
    });
  }

  return out.sort((a, b) => RANK[a.level] - RANK[b.level]);
}

/** Prioritized operational alert register in unified terminal panel chrome. */
export function AttentionPanel({ view }: { view: ConsoleView }) {
  const snap = view.snapshot;
  const alerts = snap ? buildAlerts(snap) : [];

  return (
    <Panel
      id="attention"
      title="Operational Alerts"
      scope="portfolio"
      className="attn-panel"
      stale={view.conn !== "open"}
      meta={
        snap ? (
          <span className={`mono ${alerts.length ? "warn-txt" : "muted"}`}>
            {alerts.length ? `${alerts.length} ACTIVE` : "NOMINAL"}
          </span>
        ) : null
      }
    >
      {!snap ? (
        <div className="panel-pad">
          <Skeleton lines={3} />
        </div>
      ) : alerts.length === 0 ? (
        <div className="attn-clear">
          <span className="attn-ok" aria-hidden="true" />
          <span>All systems nominal — 8 curves calm, feeds healthy, circuit breaker armed.</span>
        </div>
      ) : (
        <ul className="attn-list">
          {alerts.map((a) => (
            <li key={a.key} className="attn-item" data-level={a.level}>
              <span className="attn-bar" aria-hidden="true" />
              <div className="attn-body">
                <div className="attn-head-row">
                  <p className="attn-title">{a.title}</p>
                  {a.more ? (
                    <button
                      type="button"
                      className="attn-more mono"
                      onClick={() => uiPrefs.open(a.more!)}
                    >
                      Inspect →
                    </button>
                  ) : null}
                </div>
                {a.detail ? <p className="attn-detail">{a.detail}</p> : null}
                {a.roots && a.roots.length ? (
                  <div className="attn-roots">
                    {a.roots.map((r) => {
                      const c = snap.commodities[r];
                      return (
                        <button
                          key={r}
                          type="button"
                          className="comm-pill mono"
                          data-selected={r === view.selectedRoot || undefined}
                          style={c ? { borderColor: REGIME_COLOR[c.regime.state] } : undefined}
                          onClick={() => void consoleStore.selectRoot(r)}
                          title={`Select ${c?.name ?? r}`}
                        >
                          {r}
                        </button>
                      );
                    })}
                  </div>
                ) : null}
              </div>
            </li>
          ))}
        </ul>
      )}
    </Panel>
  );
}

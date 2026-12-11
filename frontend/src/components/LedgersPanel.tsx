import { api } from "../api/client";
import type { LedgerView } from "../api/types";
import { fmtInt, fmtSignedPctDirect, fmtUsd, signClass } from "../lib/format";
import { drawdownClass, fmtDrawdown, fmtVsTbill, pnlClass, portfolioMetrics } from "../lib/metrics";
import { useActions } from "../state/actions";
import type { ConsoleView } from "../state/store";
import { Flash } from "./Flash";
import { Panel, Skeleton } from "./Panel";
import { ScrollX } from "./ScrollX";

type StrategyPreset = "balanced" | "active" | "patient";

const STRATEGY_PRESETS: readonly { id: StrategyPreset; label: string; hint: string }[] = [
  { id: "balanced", label: "Balanced", hint: "Default v3.2 sizing (×1.0), 40% margin cap, 3.0 ATR stop" },
  { id: "active", label: "Active", hint: "The Sprinter — ×1.75 size, 70% margin cap, 2.25 ATR stop, 6% band" },
  { id: "patient", label: "Patient", hint: "The Marathoner — ×0.5 size, 4.5 ATR stop, 30% band, |D| ≥ 0.12" },
];

const LEDGER_PRESET_MAP: Partial<Record<string, StrategyPreset>> = {
  profile_active: "active",
  profile_patient: "patient",
};

const LEDGER_BADGE: Record<string, { text: string; cls: string }> = {
  full_v32: { text: "Primary Account", cls: "lbadge-primary" },
  no_fear_twin: { text: "Ablation", cls: "lbadge-muted" },
  no_trim_twin: { text: "Ablation", cls: "lbadge-muted" },
  fractional_shadow: { text: "Shadow", cls: "lbadge-shadow" },
  passive_roll: { text: "Benchmark", cls: "lbadge-muted" },
  tbill_cash: { text: "Hurdle", cls: "lbadge-muted" },
  profile_active: { text: "Profile Shadow", cls: "lbadge-muted" },
  profile_patient: { text: "Profile Shadow", cls: "lbadge-muted" },
  cfd_realistic: { text: "CFD Reality Check", cls: "lbadge-shadow" },
  whole_contract_realistic: { text: "Reality Check", cls: "lbadge-shadow" },
};

const LEDGER_DESC: Record<string, string> = {
  full_v32: "Full v3.2 system — fear sizing + entry timing + 10% overlay trims, whole micro contracts",
  no_fear_twin: "Ablation twin — M_fear=1, w_iv=0, no timing gate: does fear sizing and timing help?",
  no_trim_twin: "Ablation twin — H2a/H2a-S/H4a trims off: do the 10% overlay trims add value?",
  fractional_shadow: "Continuous un-rounded strategy signal — isolates whole-lot quantization drag",
  passive_roll: "Equal-risk long-only roll on the same calendar (commodity beta)",
  tbill_cash: "100% cash earning the risk-free T-Bill yield",
  h1_only: "Panic rebound trades in isolation",
  profile_active: "Active profile shadow — ×1.75 size, band 0.06, k_stop 2.25, trims 15%/40%: bigger, faster, tighter",
  profile_patient: "Patient profile shadow — ×0.5 size, band 0.30, k_stop 4.5, |D|≥0.12: smaller, slower, wider",
  cfd_realistic:
    "Fractional undated CFD simulation — 0% T-bill cash yield, regime-widened OTC spreads, 3% p.a. overnight swap markup, 5× cap, 2× MCO buffer & 50% statutory stop-out",
  whole_contract_realistic:
    "Whole contracts only, ≥1 tick slippage per fill: could this account actually trade the strategy? (shadow; sits in cash if one lot is too big)",
};

export function LedgersPanel({ view }: { view: ConsoleView }) {
  const { run, busy } = useActions();
  const portfolio = view.snapshot?.portfolio;
  const engine = view.snapshot?.engine;
  const ledgers: readonly LedgerView[] | undefined = portfolio?.ledgers;

  if (!portfolio || !ledgers || ledgers.length === 0) {
    return (
      <Panel id="ledgers" title="Strategy Benchmarks & Validation Books" scope="portfolio">
        <div className="panel-pad">
          <Skeleton lines={6} />
        </div>
      </Panel>
    );
  }

  const offline = view.conn !== "open";
  const groupsV1 = engine?.profile_schema === "groups-v1";
  const activePresetRaw = (engine?.strategy_profile ?? "balanced").toLowerCase();
  const activePreset: StrategyPreset =
    activePresetRaw === "active" || activePresetRaw === "patient" ? activePresetRaw : "balanced";
  const switching = busy.has("profile:preset");
  const canSwitch = !offline && groupsV1 && !switching;
  const switchDisabledReason = offline
    ? "Stream offline — reconnect to change strategy"
    : !groupsV1
      ? "Requires backend with live strategy preset switching (groups-v1)"
      : undefined;

  const selectStrategy = (preset: StrategyPreset) => {
    if (!canSwitch || preset === activePreset) return;
    const label = preset.charAt(0).toUpperCase() + preset.slice(1);
    void run("profile:preset", `Strategy → ${label}`, () => api.setProfilePreset(preset));
  };

  const weights = groupsV1 ? engine?.profile_weights : undefined;
  const weightSummary =
    weights && typeof weights.margin === "number" && typeof weights.risk === "number" && typeof weights.tempo === "number"
      ? `Weights M ${weights.margin.toFixed(0)} · R ${weights.risk.toFixed(0)} · T ${weights.tempo.toFixed(0)}`
      : null;

  // Single source of truth: same start equity, T-bill twin and primary-vs-benchmark numbers as the header.
  const m = portfolioMetrics(portfolio);
  const startEq = m.startEq;
  const byId = Object.fromEntries(ledgers.map((l) => [l.id, l]));
  const tbill = byId.tbill_cash;
  const full = byId.full_v32;
  const frac = byId.fractional_shadow;
  const noFear = byId.no_fear_twin;
  const cfdReal = byId.cfd_realistic;

  /** $ difference and the same in bps of starting equity (the portfolioMetrics convention). */
  const diff = (a: number, b: number) => ({ usd: a - b, bps: ((a - b) / startEq) * 10_000 });
  /** Ledger vs the 100% T-bill cash twin; the primary book reuses portfolioMetrics so it matches the header. */
  const vsTbill = (id: string, equity: number): { usd: number; bps: number } | null => {
    if (!tbill) return null;
    if (id === "full_v32" && m.vsTbillUsd !== null && m.vsTbillBps !== null) return { usd: m.vsTbillUsd, bps: m.vsTbillBps };
    return diff(equity, tbill.equity);
  };

  const fracVsTbill = frac ? vsTbill(frac.id, frac.equity) : null;
  const quantDrag = full && frac ? diff(full.equity, frac.equity) : null;
  const fearAlpha = full && noFear ? diff(full.equity, noFear.equity) : null;
  const cfdDrag = cfdReal && full ? diff(cfdReal.equity, full.equity) : null;

  return (
    <Panel
      id="ledgers"
      title="Strategy Benchmarks & Validation Books"
      scope="portfolio"
      stale={offline}
      meta={
        <span className="muted">
          {ledgers.length} parallel books · identical fills · active:{" "}
          <strong className="ledger-meta-strat">{activePreset}</strong>
        </span>
      }
    >
      <div className="ledger-strat-bar">
        <div className="ledger-strat-left">
          <span className="kicker">Principal Book Strategy</span>
          <div className="prof-seg" role="group" aria-label="Change Principal Book strategy">
            {STRATEGY_PRESETS.map((p) => (
              <button
                key={p.id}
                type="button"
                className="prof-pill"
                aria-pressed={activePreset === p.id}
                disabled={!canSwitch}
                title={switchDisabledReason ?? p.hint}
                onClick={() => selectStrategy(p.id)}
              >
                {p.label}
              </button>
            ))}
          </div>
        </div>
        <div className="ledger-strat-right">
          {weightSummary ? <span className="mono small muted">{weightSummary}</span> : null}
          {!groupsV1 && !offline ? (
            <span className="small muted">Server predates live strategy switching</span>
          ) : (
            <span className="small muted">Applies live on next sizing cycle</span>
          )}
        </div>
      </div>

      <p className="ledger-sub">
        All {ledgers.length} comparison portfolios run side-by-side on the same {fmtUsd(startEq, 0)} starting capital so you can compare whole-lot
        paper execution against pure un-rounded signals, cash yield, and passive commodity holding.
      </p>

      <ScrollX className="table-scroll" label="Strategy benchmarks and validation books table">
        <table className="table ledger-table rt-cards">
          <thead>
            <tr>
              <th scope="col">Portfolio Book</th>
              <th scope="col" className="r">
                Account Value
              </th>
              <th scope="col" className="r">
                Return
              </th>
              <th scope="col" className="r">
                vs T-Bill Cash
              </th>
              <th scope="col" className="r">
                Max Drawdown
              </th>
              <th scope="col" className="r">
                Trades
              </th>
            </tr>
          </thead>
          <tbody>
            {ledgers.map((l) => {
              const vs = vsTbill(l.id, l.equity);
              const badge = LEDGER_BADGE[l.id];
              const desc = LEDGER_DESC[l.id];
              const rowPreset = LEDGER_PRESET_MAP[l.id];
              const isRunningThisRow = rowPreset !== undefined && activePreset === rowPreset;
              const highlight = l.id === "full_v32" || l.id === "fractional_shadow" || isRunningThisRow;
              return (
                <tr key={l.id} data-ledger={l.id} data-highlight={highlight || undefined}>
                  <th scope="row" className="ledger-name-cell rt-title" title={desc ? `${l.label} — ${desc}` : l.label}>
                    <div className="ledger-name-top">
                      <span className="ledger-title">{l.label}</span>
                      {l.id === "full_v32" ? (
                        <span className="lbadge lbadge-primary">
                          Primary · {activePreset.charAt(0).toUpperCase() + activePreset.slice(1)}
                        </span>
                      ) : badge ? (
                        <span className={`lbadge ${badge.cls}`}>{badge.text}</span>
                      ) : null}
                      {l.id === "full_v32" && activePreset !== "balanced" ? (
                        <button
                          type="button"
                          className="ledger-switch-btn"
                          disabled={!canSwitch}
                          title={switchDisabledReason ?? "Switch Principal Book back to Balanced strategy"}
                          onClick={() => selectStrategy("balanced")}
                        >
                          Use Balanced
                        </button>
                      ) : null}
                      {rowPreset ? (
                        isRunningThisRow ? (
                          <span className="lbadge lbadge-live">Running ✓</span>
                        ) : (
                          <button
                            type="button"
                            className="ledger-switch-btn"
                            disabled={!canSwitch}
                            title={
                              switchDisabledReason ??
                              `Switch Principal Book strategy to ${rowPreset.charAt(0).toUpperCase() + rowPreset.slice(1)}`
                            }
                            onClick={() => selectStrategy(rowPreset)}
                          >
                            Use {rowPreset.charAt(0).toUpperCase() + rowPreset.slice(1)}
                          </button>
                        )
                      ) : null}
                    </div>
                    {desc ? <span className="ledger-desc">{desc}</span> : null}
                    {l.id === "cfd_realistic" &&
                    ((l.swap_cost ?? 0) > 0 || (l.spread_cost ?? 0) > 0 || (l.mco_liquidations ?? 0) > 0) ? (
                      <span className="ledger-desc mono">
                        Swap {fmtUsd(l.swap_cost ?? 0, 2)} · Spread {fmtUsd(l.spread_cost ?? 0, 2)}
                        {(l.mco_liquidations ?? 0) > 0 ? ` · MCO stops: ${fmtInt(l.mco_liquidations ?? 0)}` : " · 0 MCO stops"}
                      </span>
                    ) : null}
                  </th>
                  <td className="num r ledger-eq rt-end" data-label="Account value">
                    <Flash value={l.equity} epsilon={0.005}>
                      {fmtUsd(l.equity, 2)}
                    </Flash>
                  </td>
                  <td className={`num r ${signClass(l.return_pct, 0.001)}`} data-label="Return">
                    <Flash value={l.return_pct} epsilon={0.0005}>
                      {fmtSignedPctDirect(l.return_pct, 3)}
                    </Flash>
                  </td>
                  <td
                    className={`num r ${l.id === "tbill_cash" || !vs ? "muted" : pnlClass(vs.usd)}`}
                    data-label="vs T-bill cash"
                    title="Account value minus the 100% T-bill cash twin; bps of starting equity"
                  >
                    {l.id === "tbill_cash" ? (
                      <span title="This book is the T-bill hurdle itself">Hurdle</span>
                    ) : vs ? (
                      <Flash value={vs.usd} epsilon={0.005}>
                        {fmtVsTbill(vs.usd, vs.bps)}
                      </Flash>
                    ) : (
                      "—"
                    )}
                  </td>
                  <td
                    className={`num r ${drawdownClass(l.max_dd_pct)}`}
                    data-label="Max drawdown"
                    title="Peak-to-trough decline of this book"
                  >
                    {fmtDrawdown(l.max_dd_pct)}
                  </td>
                  <td className="num r" data-label="Trades">
                    {fmtInt(l.trades)}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </ScrollX>

      {/* Attribution Callout Strip */}
      <div className="ledger-attr">
        <div className="attr-cell">
          <span className="kicker">Signal vs T-Bill (Shadow)</span>
          <span className={`num attr-val ${fracVsTbill ? pnlClass(fracVsTbill.usd) : "muted"}`}>
            {fracVsTbill ? (
              <Flash value={fracVsTbill.usd} epsilon={0.005}>
                {fmtVsTbill(fracVsTbill.usd, fracVsTbill.bps)}
              </Flash>
            ) : (
              "—"
            )}
          </span>
          <span className="muted attr-sub">Fractional shadow (un-rounded signal) minus T-bill cash</span>
        </div>

        <div className="attr-cell">
          <span className="kicker">Lot Quantization Δ</span>
          <span className={`num attr-val ${quantDrag ? pnlClass(quantDrag.usd) : "muted"}`}>
            {quantDrag ? (
              <Flash value={quantDrag.usd} epsilon={0.005}>
                {fmtVsTbill(quantDrag.usd, quantDrag.bps)}
              </Flash>
            ) : (
              "—"
            )}
          </span>
          <span className="muted attr-sub">Full v3.2 minus Fractional Shadow</span>
        </div>

        <div className="attr-cell">
          <span className="kicker">Active vs Passive Roll</span>
          <span className={`num attr-val ${m.vsPassiveUsd !== null ? pnlClass(m.vsPassiveUsd) : "muted"}`}>
            {m.vsPassiveUsd !== null ? (
              <Flash value={m.vsPassiveUsd} epsilon={0.005}>
                {fmtVsTbill(m.vsPassiveUsd, m.vsPassiveBps)}
              </Flash>
            ) : (
              "—"
            )}
          </span>
          <span className="muted attr-sub">
            {m.vsPassiveUsd !== null
              ? "Account value minus equal-risk long-only roll"
              : fearAlpha
                ? `Fear overlay ${fmtVsTbill(fearAlpha.usd, fearAlpha.bps)}`
                : "—"}
          </span>
        </div>

        {cfdDrag && cfdReal ? (
          <div className="attr-cell">
            <span className="kicker">CFD Drag Δ</span>
            <span className={`num attr-val ${pnlClass(cfdDrag.usd)}`}>
              <Flash value={cfdDrag.usd} epsilon={0.005}>
                {fmtVsTbill(cfdDrag.usd, cfdDrag.bps)}
              </Flash>
            </span>
            <span className="muted attr-sub">
              CFD Reality Check minus Primary (0% cash · Swap {fmtUsd(cfdReal.swap_cost ?? 0, 2)} · Spread{" "}
              {fmtUsd(cfdReal.spread_cost ?? 0, 2)})
            </span>
          </div>
        ) : null}
      </div>
    </Panel>
  );
}


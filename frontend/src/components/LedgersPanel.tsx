import type { LedgerView } from "../api/types";
import {
  fmtInt,
  fmtNum,
  fmtSignedBps,
  fmtSignedPctDirect,
  fmtSignedUsd,
  fmtUsd,
  signClass,
} from "../lib/format";
import type { ConsoleView } from "../state/store";
import { Flash } from "./Flash";
import { Panel, Skeleton } from "./Panel";
import { ScrollX } from "./ScrollX";

const LEDGER_BADGE: Record<string, { text: string; cls: string }> = {
  full_v32: { text: "Primary Account", cls: "lbadge-primary" },
  fractional_shadow: { text: "Pure Signal", cls: "lbadge-shadow" },
  tbill_cash: { text: "Cash Hurdle", cls: "lbadge-muted" },
  passive_roll: { text: "Benchmark", cls: "lbadge-muted" },
  profile_active: { text: "Profile", cls: "lbadge-muted" },
  profile_patient: { text: "Profile", cls: "lbadge-muted" },
};

const LEDGER_DESC: Record<string, string> = {
  full_v32: "Primary paper account trading whole micro contracts with stops",
  fractional_shadow: "Continuous strategy signal without whole-contract rounding",
  no_fear_twin: "Carry + Trend without Fear/Mood risk scaling",
  passive_roll: "Equal-risk buy-and-hold commodity benchmark",
  tbill_cash: "100% cash earning risk-free T-Bill yield",
  h1_only: "Panic rebound trades in isolation",
  profile_active: "Shadow of the Active profile: larger positions, rebalanced more often, tighter stops",
  profile_patient: "Shadow of the Patient profile: smaller positions held longer, wider stops",
};

export function LedgersPanel({ view }: { view: ConsoleView }) {
  const portfolio = view.snapshot?.portfolio;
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

  const startEq = portfolio.starting_equity || 250_000;
  const byId = Object.fromEntries(ledgers.map((l) => [l.id, l]));
  const tbill = byId.tbill_cash;
  const full = byId.full_v32;
  const frac = byId.fractional_shadow;
  const passive = byId.passive_roll;
  const noFear = byId.no_fear_twin;

  const tbillEq = tbill?.equity ?? startEq;
  const bpsVs = (a: number, b: number) => ((a - b) / startEq) * 10_000;

  const quantDragBps = full && frac ? bpsVs(full.equity, frac.equity) : null;
  const fearAlphaBps = full && noFear ? bpsVs(full.equity, noFear.equity) : null;
  const vsPassiveBps = full && passive ? bpsVs(full.equity, passive.equity) : null;
  const vsPassiveUsd = full && passive ? full.equity - passive.equity : null;

  return (
    <Panel
      id="ledgers"
      title="Strategy Benchmarks & Validation Books"
      scope="portfolio"
      stale={view.conn !== "open"}
      meta={
        <span className="muted">
          {ledgers.length} parallel books · identical fills
          {view.snapshot?.engine.strategy_profile ? ` · profile: ${view.snapshot.engine.strategy_profile}` : ""}
        </span>
      }
    >
      <p className="ledger-sub">
        All {ledgers.length} comparison portfolios run side-by-side on the same $250k starting capital so you can compare whole-lot
        paper execution against pure un-rounded signals, cash yield, and passive commodity holding.
      </p>

      <ScrollX className="table-scroll" label="Strategy benchmarks and validation books table">
        <table className="table ledger-table">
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
              const deltaBps = bpsVs(l.equity, tbillEq);
              const badge = LEDGER_BADGE[l.id];
              const desc = LEDGER_DESC[l.id];
              const highlight = l.id === "full_v32" || l.id === "fractional_shadow";
              return (
                <tr key={l.id} data-ledger={l.id} data-highlight={highlight || undefined}>
                  <th scope="row" className="ledger-name-cell">
                    <div className="ledger-name-top">
                      <span className="ledger-title">{l.label}</span>
                      {badge ? <span className={`lbadge ${badge.cls}`}>{badge.text}</span> : null}
                    </div>
                    {desc ? <span className="ledger-desc">{desc}</span> : null}
                  </th>
                  <td className="num r ledger-eq">
                    <Flash value={l.equity} epsilon={0.005}>
                      {fmtUsd(l.equity, 2)}
                    </Flash>
                  </td>
                  <td className={`num r ${signClass(l.return_pct, 0.001)}`}>
                    <Flash value={l.return_pct} epsilon={0.0005}>
                      {fmtSignedPctDirect(l.return_pct, 3)}
                    </Flash>
                  </td>
                  <td className={`num r ${l.id === "tbill_cash" ? "muted" : signClass(deltaBps, 0.05)}`}>
                    {l.id === "tbill_cash" ? (
                      "0.0 bps"
                    ) : (
                      <Flash value={deltaBps} epsilon={0.05}>
                        {fmtSignedBps(deltaBps, 1)}
                      </Flash>
                    )}
                  </td>
                  <td className={`num r ${l.max_dd_pct > 0.01 ? "neg" : "muted"}`}>
                    {fmtNum(l.max_dd_pct, 2)}%
                  </td>
                  <td className="num r">{fmtInt(l.trades)}</td>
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
          <span className={`num attr-val ${signClass(frac ? bpsVs(frac.equity, tbillEq) : 0, 0.05)}`}>
            {frac ? (
              <Flash value={bpsVs(frac.equity, tbillEq)} epsilon={0.05}>
                {fmtSignedBps(bpsVs(frac.equity, tbillEq), 1)}
              </Flash>
            ) : (
              "—"
            )}
          </span>
          <span className="muted attr-sub">
            {frac ? `${fmtSignedUsd(frac.equity - tbillEq, 2)} un-rounded` : "—"}
          </span>
        </div>

        <div className="attr-cell">
          <span className="kicker">Lot Quantization Δ</span>
          <span className={`num attr-val ${signClass(quantDragBps, 0.05)}`}>
            <Flash value={quantDragBps} epsilon={0.05}>
              {fmtSignedBps(quantDragBps, 1)}
            </Flash>
          </span>
          <span className="muted attr-sub">Full v3.2 minus Fractional Shadow</span>
        </div>

        <div className="attr-cell">
          <span className="kicker">Active vs Passive Roll</span>
          <span className={`num attr-val ${signClass(vsPassiveBps, 0.05)}`}>
            <Flash value={vsPassiveBps} epsilon={0.05}>
              {fmtSignedBps(vsPassiveBps, 1)}
            </Flash>
          </span>
          <span className="muted attr-sub">
            {vsPassiveUsd !== null ? `${fmtSignedUsd(vsPassiveUsd, 2)} vs equal-risk long` : `Fear overlay ${fmtSignedBps(fearAlphaBps, 1)}`}
          </span>
        </div>
      </div>
    </Panel>
  );
}


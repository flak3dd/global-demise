import { universeOrder } from "../lib/domain";
import {
  fmtInt,
  fmtNum,
  fmtSignedBps,
  fmtSignedPctDirect,
  fmtSignedUsd,
  signClass,
} from "../lib/format";
import type { ConsoleView } from "../state/store";
import { Flash } from "./Flash";
import { Tip } from "./Tip";

/** Clean summary strip at the top of `5 · Risk & Strategy`. */
export function EngineStats({ view }: { view: ConsoleView }) {
  const snap = view.snapshot;
  const e = snap?.engine;
  const p = snap?.portfolio;

  const active = snap
    ? universeOrder(snap).filter((r) => snap.commodities[r]?.active_trading).map(
        (r) => snap.commodities[r]?.exec_symbol ?? r,
      )
    : [];

  const startEq = p?.starting_equity || 250_000;
  const retPct = p ? ((p.equity - startEq) / startEq) * 100 : null;
  const primaryLedger = p?.ledgers.find((l) => l.id === "full_v32");
  const tbillLedger = p?.ledgers.find((l) => l.id === "tbill_cash");
  const vsCashUsd = p && tbillLedger ? p.equity - tbillLedger.equity : null;
  const vsCashBps = vsCashUsd !== null ? (vsCashUsd / startEq) * 10_000 : null;

  const items: { label: string; tip: string; value: string; raw?: number | null; epsilon?: number; cls?: string }[] = [
    {
      label: "Active Markets",
      tip: "Markets currently set to Active Trading (toggle in the left Markets watchlist or on the Trading chart).",
      value: active.length ? active.join(", ") : "Watching only",
    },
    {
      label: "Contract Size",
      tip: "Micro contracts allow fine-grained position sizing on a $250k paper account.",
      value: e ? (e.prefer_micro ? "Micro Futures" : "Standard Futures") : "—",
    },
    {
      label: "Bars Processed",
      tip: `5-minute bars processed (${fmtNum(e?.n_eff, 2)} effective independent markets · ${fmtInt(e?.declustered_panic_episodes)} panic episodes · ${fmtInt(e?.trials_count)} trials logged).`,
      value: fmtInt(e?.bars_processed),
    },
    {
      label: "Account Return",
      tip: "Cumulative net return on the $250,000 paper account after fees, roll costs & T-Bill cash interest.",
      value: fmtSignedPctDirect(retPct, 2),
      raw: retPct,
      epsilon: 0.0005,
      cls: signClass(retPct, 0.001),
    },
    {
      label: "Max Drawdown",
      tip: "Peak-to-trough drawdown recorded on the primary paper account.",
      value: primaryLedger ? `${fmtNum(primaryLedger.max_dd_pct, 2)}%` : "—",
      raw: primaryLedger?.max_dd_pct ?? null,
      epsilon: 0.001,
      cls: primaryLedger && primaryLedger.max_dd_pct > 0.01 ? "neg" : undefined,
    },
    {
      label: "vs T-Bill Cash",
      tip:
        vsCashBps !== null
          ? `Excess gain/loss over holding 100% cash in T-Bills (${fmtSignedBps(vsCashBps, 1)}).`
          : "Comparison against 100% risk-free T-Bill cash.",
      value: vsCashUsd !== null ? fmtSignedUsd(vsCashUsd, 2) : "—",
      raw: vsCashUsd,
      epsilon: 0.005,
      cls: signClass(vsCashUsd, 0.005),
    },
  ];

  return (
    <dl className="estats" aria-label="Account and engine summary">
      {items.map((i) => (
        <div key={i.label} className="estat">
          <dt>
            <Tip tip={i.tip}>{i.label}</Tip>
          </dt>
          <dd className={`num ${i.cls ?? ""}`.trim()}>
            {i.raw !== undefined ? (
              <Flash value={i.raw} epsilon={i.epsilon}>
                {i.value}
              </Flash>
            ) : (
              i.value
            )}
          </dd>
        </div>
      ))}
    </dl>
  );
}

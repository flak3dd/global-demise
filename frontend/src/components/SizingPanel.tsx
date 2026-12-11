import type { CommoditySnapshot } from "../api/types";
import { NEG, POS, SHORT_COMMODITY_NAME, humanizeBindingCap, signalSummary } from "../lib/domain";
import { clamp, fmtInt, fmtNum, fmtSigned, fmtSignedQty, fmtUsd, signClass } from "../lib/format";
import type { ConsoleView } from "../state/store";
import { Flash } from "./Flash";
import { Panel, Skeleton } from "./Panel";
import { Tip } from "./Tip";

function SignalBarRow({
  label,
  sub,
  value,
  emphasize = false,
}: {
  label: string;
  sub: string;
  value: number;
  emphasize?: boolean;
}) {
  const v = clamp(value, -1, 1);
  const wPct = Math.abs(v) * 50;
  const color = v >= 0 ? POS : NEG;
  return (
    <div className={`sig-row ${emphasize ? "sig-row-em" : ""}`}>
      <div className="sig-meta">
        <span className="sig-lbl">{label}</span>
        <span className="sig-sub muted">{sub}</span>
      </div>
      <div className="sig-track" aria-hidden="true">
        <span className="sig-zero" />
        <span
          className="sig-fill"
          style={{
            width: `${wPct}%`,
            left: v >= 0 ? "50%" : `${50 - wPct}%`,
            background: color,
          }}
        />
      </div>
      <span className={`num sig-val ${signClass(value, 0.005)}`}>{fmtSigned(value, 3)}</span>
    </div>
  );
}

export function SizingPanel({ view }: { view: ConsoleView }) {
  const snap = view.snapshot;
  const c: CommoditySnapshot | undefined = snap?.commodities[view.selectedRoot];

  if (!snap || !c) {
    return (
      <Panel id="sizing" title="Signal Breakdown & Lot Sizing">
        <div className="panel-pad">
          <Skeleton lines={7} />
        </div>
      </Panel>
    );
  }

  const mCb = snap.breaker.risk_scale;
  const mTotal = c.m_fear * c.m_regime * mCb * c.m_corr * c.m_event;
  const eq = snap.portfolio.equity;
  const friendly = SHORT_COMMODITY_NAME[c.root] ?? c.name;
  const sig = signalSummary(c.direction);
  const friendlyCap = humanizeBindingCap(
    c.binding_cap,
    c.active_trading,
    c.fractional_target,
    c.held_contracts,
  );

  return (
    <Panel
      id="sizing"
      title={`Signal Breakdown & Lot Sizing · ${friendly}`}
      scope="market"
      stale={view.conn !== "open"}
      meta={
        <span className={sig.cls}>
          {sig.label} · <span className="num">{fmtSigned(c.direction, 2)}</span>
        </span>
      }
    >
      {/* 1. H5 Carry + H6 Trend Decomposition */}
      <div className="sig-box">
        <div className="sig-head">
          <span className="kicker">D<sub>c</sub> = 0.5 × H5 Carry + 0.5 × H6 Trend</span>
          <span className="mono muted">[−1.00, +1.00]</span>
        </div>
        <SignalBarRow label="H5 Carry" sub="Seasonalised F1–F3 RY_sa z" value={c.carry_comp} />
        <SignalBarRow label="H6 Trend" sub="Stitched 21 / 63 / 252d TSMOM" value={c.trend_comp} />
        <SignalBarRow label={`Composite D_${c.root}`} sub="Net core direction signal" value={c.direction} emphasize />
      </div>

      {/* 2. Causal Risk Multiplier Chain */}
      <div className="mult-box">
        <div className="sig-head">
          <span className="kicker">Causal Risk Scalar Chain</span>
          <span className="num mult-total">
            M<sub>total</sub> = <b>×{fmtNum(mTotal, 3)}</b>
          </span>
        </div>
        <div className="mult-chain num">
          <div className="mult-pill">
            <span className="mult-k">M<sub>fear</sub></span>
            <b>{fmtNum(c.m_fear, 2)}</b>
            {c.conflict_df >= 0.005 ? (
              <span className="mult-sub small geo-txt" title="Conflict channel ΔF on fear; M_fear without it in brackets">
                conflict +{c.conflict_df.toFixed(2)} (×{fmtNum(c.m_fear_ex_conflict, 2)})
              </span>
            ) : null}
          </div>
          <span className="mult-op" aria-hidden="true">×</span>
          <div className="mult-pill">
            <span className="mult-k">M<sub>regime</sub></span>
            <b>{fmtNum(c.m_regime, 2)}</b>
          </div>
          <span className="mult-op" aria-hidden="true">×</span>
          <div className="mult-pill">
            <span className="mult-k">M<sub>cb</sub></span>
            <b>{fmtNum(mCb, 2)}</b>
          </div>
          <span className="mult-op" aria-hidden="true">×</span>
          <div className="mult-pill">
            <span className="mult-k">M<sub>corr</sub></span>
            <b>{fmtNum(c.m_corr, 2)}</b>
          </div>
          <span className="mult-op" aria-hidden="true">×</span>
          <div className="mult-pill">
            <span className="mult-k">M<sub>event</sub></span>
            <b>{fmtNum(c.m_event, 2)}</b>
          </div>
        </div>
      </div>

      {/* 3. Whole-Contract vs Fractional Target Comparison */}
      <div className="lots-grid">
        <div className="lot-cell">
          <span className="lot-lbl">Fractional Target</span>
          <Flash
            value={c.fractional_target}
            epsilon={0.0005}
            className={`lot-val ${signClass(c.fractional_target, 0.01)}`}
          >
            {fmtSigned(c.fractional_target, 3)}
          </Flash>
          <span className="lot-sub muted">Un-rounded (Shadow Ledger)</span>
        </div>
        <div className="lot-cell">
          <span className="lot-lbl">Target Lots</span>
          <span className={`num lot-val ${signClass(c.target_contracts, 0.0005)}`}>
            {fmtSignedQty(c.target_contracts)} <small>{c.exec_symbol}</small>
          </span>
          <span className="lot-sub muted">
            {snap.engine.margin_model === "cfd"
              ? snap.engine.cfd_dated
                ? "CFD dated order"
                : "CFD fractional order"
              : "Discrete Globex order"}
          </span>
        </div>
        <div className="lot-cell">
          <span className="lot-lbl">Currently Held</span>
          <span className={`num lot-val ${signClass(c.held_contracts, 0.0005)}`}>
            {fmtSignedQty(c.held_contracts)} <small>{c.exec_symbol}</small>
          </span>
          <span className="lot-sub mono muted">{c.held_contract}</span>
        </div>
      </div>

      <div className="cap-row">
        <span className="kicker">Sizing Constraint</span>
        <Tip tip={`Engine constraint code: ${c.binding_cap}`} className="hud-tip-trigger">
          <span className="cap-pill">{friendlyCap}</span>
        </Tip>
      </div>

      {/* 3b. Pre-Trade Edge-vs-Cost Meter (expected net edge minus commission + slippage ticks) */}
      {c.edge_cost ? (
        (() => {
          const ec = c.edge_cost;
          const maxRef = Math.max(ec.expected_edge_ticks, ec.total_cost_ticks, 0.1);
          const edgePct = clamp((ec.expected_edge_ticks / maxRef) * 100, 0, 100);
          const costPct = clamp((ec.total_cost_ticks / maxRef) * 100, 0, 100);
          const badgeCls = ec.suppressed
            ? "mini-badge-bad"
            : ec.action === "REDUCE"
              ? "mini-badge-info"
              : ec.clears_friction
                ? "mini-badge-ok"
                : "mini-badge-warn";
          const badgeLabel = ec.suppressed
            ? "AUTO-SUPPRESSED · EDGE < COST"
            : ec.action === "REDUCE"
              ? "DE-RISK EXEMPT"
              : ec.clears_friction
                ? "CLEARS FRICTION"
                : "BELOW FRICTION";
          return (
            <div className="ec-box" data-suppressed={ec.suppressed || undefined}>
              <div className="sig-head">
                <span className="kicker">
                  Pre-Trade Edge-vs-Cost Meter · <b className="mono">{ec.action}</b>
                </span>
                <span className={`mini-badge mono ${badgeCls}`} title={ec.reason}>
                  {badgeLabel}
                </span>
              </div>

              <div className="ec-bars">
                <div className="ec-bar-row">
                  <span className="ec-bar-lbl muted">Expected Edge</span>
                  <div className="ec-track">
                    <span className="ec-fill-edge" style={{ width: `${edgePct}%` }} />
                  </div>
                  <span className="num ec-bar-val pos">
                    +{ec.expected_edge_ticks.toFixed(2)}t (${ec.expected_edge_usd.toFixed(2)})
                  </span>
                </div>
                <div className="ec-bar-row">
                  <span className="ec-bar-lbl muted">
                    {ec.margin_model === "cfd" ? `Spread + Swap + Slip (${ec.regime})` : `Comm + Slip (${ec.regime})`}
                  </span>
                  <div className="ec-track">
                    <span className="ec-fill-cost" style={{ width: `${costPct}%` }} />
                  </div>
                  <span className="num ec-bar-val neg">
                    −{ec.total_cost_ticks.toFixed(2)}t (${ec.total_cost_usd.toFixed(2)})
                  </span>
                </div>
              </div>

              <div className="ec-summary num">
                <span>
                  Net Edge:{" "}
                  <b className={ec.net_edge_usd > 0 ? "pos" : "neg"}>
                    {ec.net_edge_usd >= 0 ? "+" : "−"}${Math.abs(ec.net_edge_usd).toFixed(2)} (
                    {fmtSigned(ec.net_edge_ticks, 2)} ticks · {fmtSigned(ec.net_edge_bps, 1)} bps)
                  </b>
                </span>
                <span className="muted">
                  {ec.margin_model === "cfd"
                    ? `Spread ${(ec.spread_ticks ?? 0).toFixed(2)}t + Swap ${(ec.financing_ticks ?? 0).toFixed(2)}t + Slip ${ec.slippage_ticks.toFixed(2)}t`
                    : `Comm ${ec.commission_ticks.toFixed(2)}t + Slip ${ec.slippage_ticks.toFixed(2)}t`}
                  {ec.edge_to_cost_ratio != null ? ` · ${ec.edge_to_cost_ratio.toFixed(2)}×` : ""}
                  {(c.edge_suppressed_count ?? 0) > 0 ? ` · ${c.edge_suppressed_count} suppressed` : ""}
                </span>
              </div>
            </div>
          );
        })()
      ) : null}

      {/* 4. Spec §7.2 Minimum-Account Tradeability Diagnostics */}
      {(() => {
        const calmFloorEq = c.book_min_equity * 0.35;
        const wholeLotAllRegimes = eq >= c.book_min_equity;
        const shadowTradeable = !wholeLotAllRegimes && c.book_tradeable;
        const coreBadgeClass = wholeLotAllRegimes
          ? "mini-badge-ok"
          : shadowTradeable
            ? "mini-badge-info"
            : "mini-badge-warn";
        const coreBadgeText = wholeLotAllRegimes
          ? "WHOLE-LOT TRADEABLE"
          : shadowTradeable
            ? "SHADOW TRADEABLE"
            : "FRACTIONAL ONLY";
        const coreTip = wholeLotAllRegimes
          ? `Account equity (${fmtUsd(eq, 0)}) clears the Spec §7.2 Panic-floor (0.35×) 1-lot minimum (${fmtUsd(c.book_min_equity, 0)}). Eligible for whole-contract execution across all regimes.`
          : shadowTradeable
            ? `Account equity (${fmtUsd(eq, 0)}) is below the all-regime Panic-floor 1-lot minimum (${fmtUsd(c.book_min_equity, 0)}), but above the Calm 1.0× floor (${fmtUsd(calmFloorEq, 0)}). Tracked continuously in the Fractional Shadow ledger; discrete whole lots execute only when conviction × regime clears ≥ 1 contract.`
            : `Account equity (${fmtUsd(eq, 0)}) is below even the Calm 1.0× 1-lot minimum (${fmtUsd(calmFloorEq, 0)}). Tracked exclusively in the Fractional Shadow ledger.`;

        return (
          <div className="min-eq-box">
            <div className="sig-head">
              <span className="kicker">Spec §7.2 Minimum-Account Tradeability (at {fmtUsd(eq, 0)})</span>
              <span className="mono muted">1-Lot Stop Budget</span>
            </div>
            <div className="min-eq-grid">
              <div className="min-eq-card" data-ok={wholeLotAllRegimes || undefined}>
                <div className="min-eq-top">
                  <span className="min-eq-name">Core Book Sleeve (0.60% risk)</span>
                  <Tip tip={coreTip} className="hud-tip-trigger">
                    <span className={`mini-badge mono ${coreBadgeClass}`}>{coreBadgeText}</span>
                  </Tip>
                </div>
                <div className="min-eq-detail num">
                  Panic 0.35× Floor: <b>{fmtUsd(c.book_min_equity, 0)}</b> · Calm 1.0×:{" "}
                  <b>{fmtUsd(calmFloorEq, 0)}</b> · Mgn <b>${fmtInt(c.margin_per_contract)}</b>{" "}
                  <span className="muted">
                    ({Math.round((c.margin_rate ?? (c.root === "GC" ? 0.05 : 0.1)) * 100)}% ·{" "}
                    {Math.round(c.max_leverage ?? (c.root === "GC" ? 20 : 10))}:1)
                  </span>
                </div>
              </div>

              <div className="min-eq-card" data-ok={c.h1_tradeable || undefined}>
                <div className="min-eq-top">
                  <span className="min-eq-name">H1 Panic Fade (0.15% pilot)</span>
                  <Tip
                    tip={
                      c.h1_tradeable
                        ? `Account equity (${fmtUsd(eq, 0)}) clears the H1 2nd-contract 1-lot minimum (${fmtUsd(c.h1_min_equity, 0)}).`
                        : `Account equity (${fmtUsd(eq, 0)}) is below the H1 2nd-contract (${c.second_contract}) whole-lot minimum (${fmtUsd(c.h1_min_equity, 0)}). Tracked in Fractional Shadow only; discrete Globex orders suppressed.`
                    }
                    className="hud-tip-trigger"
                  >
                    <span className={`mini-badge mono ${c.h1_tradeable ? "mini-badge-ok" : "mini-badge-bad"}`}>
                      {c.h1_tradeable ? "WHOLE-LOT TRADEABLE" : "FRACTIONAL ONLY"}
                    </span>
                  </Tip>
                </div>
                <div className="min-eq-detail num">
                  Min Eq for ≥1 {c.exec_symbol} ({c.second_contract}): <b>{fmtUsd(c.h1_min_equity, 0)}</b>
                </div>
              </div>
            </div>
          </div>
        );
      })()}
    </Panel>
  );
}


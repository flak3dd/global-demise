import type { CommoditySnapshot } from "../api/types";
import { INFO, POS, REGIME_COLOR, SHORT_COMMODITY_NAME, hexA, ivSourceLabel } from "../lib/domain";
import {
  clamp,
  fmtInt,
  fmtNum,
  fmtPct,
  fmtPrice,
  fmtSigned,
  fmtSignedPct,
  fmtUsd,
  signClass,
} from "../lib/format";
import type { ConsoleView } from "../state/store";
import { Panel, Skeleton } from "./Panel";
import { Tip } from "./Tip";

function TermStructurePlot({ c }: { c: CommoditySnapshot }) {
  const pts = [
    { label: "F1", contract: c.held_contract, price: c.f1 },
    { label: "F2", contract: c.second_contract, price: c.f2 },
    { label: "F3", contract: c.third_contract, price: c.f3 },
  ];
  const prices = pts.map((p) => p.price);
  const lo = Math.min(...prices);
  const hi = Math.max(...prices);
  const span = Math.max(hi - lo, Math.abs(c.f1) * 0.002, c.tick || 0.01);

  const W = 320;
  const H = 92;
  const px = [44, 160, 276];
  const py = (v: number) => 22 + (1 - (v - lo) / span) * 42;

  const backwardated = c.roll_yield_sa > 0.002;
  const contango = c.roll_yield_sa < -0.002;
  const stroke = backwardated ? POS : contango ? REGIME_COLOR.anxiety : "#8490a3";

  const y0 = py(pts[0]!.price);
  const y1 = py(pts[1]!.price);
  const y2 = py(pts[2]!.price);
  const linePath = `M${px[0]},${y0.toFixed(1)} L${px[1]},${y1.toFixed(1)} L${px[2]},${y2.toFixed(1)}`;
  const areaPath = `${linePath} L${px[2]},${H - 18} L${px[0]},${H - 18} Z`;

  return (
    <div className="curve-card">
      <div className="curve-head">
        <div className="curve-title-group">
          <span className="kicker">Futures Term Structure (F1 → F3)</span>
          <span
            className="curve-badge mono"
            style={{ color: stroke, borderColor: hexA(stroke, 0.55), background: hexA(stroke, 0.1) }}
          >
            {backwardated ? "BACKWARDATION" : contango ? "CONTANGO" : "FLAT CURVE"}
          </span>
        </div>
        <div className="curve-ry num">
          <Tip tip="Seasonally adjusted annualized roll yield (F1 vs F3) feeding H5 Carry.">
            <span>
              RY<sub>sa</sub>{" "}
              <b className={signClass(c.roll_yield_sa, 0.002)}>{fmtSignedPct(c.roll_yield_sa, 2)}</b>
            </span>
          </Tip>
          <span className="muted" title="Unadjusted raw annualized roll yield">
            raw {fmtSignedPct(c.roll_yield_ann, 2)}
          </span>
          <span className="muted" title="Carry z-score fed into H5">
            z<sub>carry</sub> {fmtSigned(c.z_carry, 2)}
          </span>
        </div>
      </div>

      <svg
        viewBox={`0 0 ${W} ${H}`}
        className="curve-svg"
        role="img"
        aria-label={`${c.root} term structure: ${c.held_contract} ${fmtPrice(c.f1, c.tick)}, ${
          c.second_contract
        } ${fmtPrice(c.f2, c.tick)}, ${c.third_contract} ${fmtPrice(c.f3, c.tick)}`}
      >
        <defs>
          <linearGradient id={`curve-grad-${c.root}`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={stroke} stopOpacity={0.22} />
            <stop offset="100%" stopColor={stroke} stopOpacity={0.01} />
          </linearGradient>
        </defs>
        <line x1={24} x2={W - 24} y1={H - 18} y2={H - 18} stroke="#1e2634" strokeWidth={1} />
        <path d={areaPath} fill={`url(#curve-grad-${c.root})`} />
        <path d={linePath} fill="none" stroke={stroke} strokeWidth={2} strokeLinejoin="round" />
        {pts.map((pt, idx) => {
          const cx = px[idx]!;
          const cy = py(pt.price);
          return (
            <g key={pt.label}>
              <line x1={cx} x2={cx} y1={cy} y2={H - 18} stroke="#1e2634" strokeDasharray="2 2" />
              <circle cx={cx} cy={cy} r={3.8} fill={stroke} stroke="#07090d" strokeWidth={1.4} />
              <text x={cx} y={cy - 7} textAnchor="middle" className="curve-svg-price">
                {fmtPrice(pt.price, c.tick)}
              </text>
              <text x={cx} y={H - 5} textAnchor="middle" className="curve-svg-lbl">
                {pt.label} · {pt.contract}
              </text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}

export function CurveAndSentimentPanel({ view }: { view: ConsoleView }) {
  const c = view.snapshot?.commodities[view.selectedRoot];

  if (!c) {
    return (
      <Panel id="curve" title="Futures Curve, Volatility & Positioning" scope="market">
        <div className="panel-pad">
          <Skeleton lines={7} />
        </div>
      </Panel>
    );
  }

  const ivSrc = ivSourceLabel(c.root, c.iv30_standin);
  const cotPct = c.cot_pct_rank !== null ? clamp(c.cot_pct_rank * 100, 0, 100) : null;
  const skewCallFear = c.skew_sign >= 0;
  const friendlyName = SHORT_COMMODITY_NAME[c.root] ?? c.name;

  return (
    <Panel
      id="curve"
      title={`Futures Curve, Volatility & Positioning · ${friendlyName}`}
      scope="market"
      stale={view.conn !== "open"}
      meta={
        <span className="mono muted" title="Active fear weighting mode & implied vol share">
          {c.held_contract} · IV share {fmtPct(c.iv_var_share, 0)}
        </span>
      }
    >
      <div className="curve-body">
        {/* 1. F1 -> F2 -> F3 Term Structure Curve */}
        <TermStructurePlot c={c} />

        {/* 2. Options Surface & Volatility Diagnostics Grid */}
        <div className="diag-grid">
          <div className="diag-cell">
            <div className="diag-top">
              <Tip tip="30-day implied volatility (Cboe OVX/GVZ or ETF option chain), falling back to EWMA realized vol when unavailable.">
                <span className="diag-lbl">IV30 Surface</span>
              </Tip>
              <span className={`mini-badge mono ${ivSrc.standin ? "mini-badge-warn" : "mini-badge-ok"}`}>
                {ivSrc.text}
              </span>
            </div>
            <div className="diag-val num">{fmtNum(c.iv30_pct, 2)}%</div>
            <div className="diag-sub num">
              RV EWMA {fmtPct(c.rv_ewma_ann, 1)} · FC {fmtPct(c.vol_fc_ann, 1)}
            </div>
          </div>

          <div className="diag-cell">
            <div className="diag-top">
              <Tip tip="Ratio of 1-month to 3-month implied vol. Values > 1.00 signal front-end acute vol inversion.">
                <span className="diag-lbl">IV1m / IV3m Ratio</span>
              </Tip>
              {c.iv_term_ratio !== null && c.iv_term_ratio > 1.0 ? (
                <span className="mini-badge mini-badge-warn mono">INVERTED</span>
              ) : null}
            </div>
            <div className="diag-val num">
              {c.iv_term_ratio !== null ? fmtNum(c.iv_term_ratio, 3) : "—"}
            </div>
            <div className="diag-sub muted">
              {c.iv_term_ratio !== null
                ? c.iv_term_ratio > 1.0
                  ? "Front vol richer than 3m"
                  : "Normal upward vol term"
                : "No liquid options term ratio"}
            </div>
          </div>

          <div className="diag-cell">
            <div className="diag-top">
              <Tip tip="25-delta call minus put IV skew, sign-adjusted per sector: +1 call-fear (supply scarcity) vs -1 put-fear (industrial demand).">
                <span className="diag-lbl">25Δ Risk Reversal</span>
              </Tip>
              <span
                className={`mini-badge mono ${skewCallFear ? "mini-badge-neutral" : "mini-badge-accent"}`}
              >
                s<sub>c</sub> = {skewCallFear ? "+1 CALL-FEAR" : "−1 PUT-FEAR"}
              </span>
            </div>
            <div className="diag-val num">
              {c.rr25 !== null ? `${fmtSigned(c.rr25, 2)} v` : "Stand-in"}
            </div>
            <div className="diag-sub num">
              signed z<sub>RR25</sub>{" "}
              <b className={signClass(-c.signed_rr25_z, 0.05)}>{fmtSigned(c.signed_rr25_z, 2)}</b>
            </div>
          </div>

          <div className="diag-cell">
            <div className="diag-top">
              <Tip tip="Decomposed Fear & Greed channels: F_slow (structural vol/COT), F_fast (intraday skew/term), Stretch (price z-score), and News shock.">
                <span className="diag-lbl">Channel Breakdown</span>
              </Tip>
              <span className="mono muted">z-scores</span>
            </div>
            <div className="diag-val num diag-val-sm">
              F̃ <b>{fmtSigned(c.f_tilde, 2)}</b> · G̃ <b>{fmtSigned(c.g_tilde, 2)}</b> · Ḟ{" "}
              <b>{fmtSigned(c.f_vel, 2)}</b>
            </div>
            <div className="diag-sub num">
              F<sub>slow</sub> {fmtSigned(c.f_slow, 2)} · F<sub>fast</sub> {fmtSigned(c.f_fast, 2)} · str{" "}
              {fmtSigned(c.stretch, 2)} · news {fmtSigned(c.news_shock, 2)}
            </div>
          </div>
        </div>

        {/* 3. CFTC Disaggregated COT & Physical Spreads */}
        <div className="cot-phys-row">
          <div className="cot-box">
            <div className="cot-head">
              <Tip tip="Point-in-time CFTC Disaggregated Managed Money net positioning (% of Open Interest) ranked over a 156-week rolling window.">
                <span className="kicker">CFTC Disagg Managed Money (PIT)</span>
              </Tip>
              <span className="num cot-nums">
                Net <b>{c.cot_mm_net_pct_oi !== null ? fmtSignedPct(c.cot_mm_net_pct_oi, 2) : "—"}</b> OI · 156w{" "}
                <b>{cotPct !== null ? `${Math.round(cotPct)}p` : "—"}</b>
              </span>
            </div>
            <div
              className="cot-gauge"
              role="meter"
              aria-label="CFTC 156-week Managed Money percentile"
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={cotPct !== null ? Math.round(cotPct) : 50}
            >
              <span className="cot-zone cot-zone-low" title="< 15th percentile: Crowded Managed Money Short" />
              <span className="cot-zone cot-zone-high" title="> 85th percentile: Crowded Managed Money Long" />
              {cotPct !== null ? (
                <>
                  <span
                    className="cot-fill"
                    style={{
                      width: `${cotPct}%`,
                      background:
                        cotPct >= 85 ? REGIME_COLOR.euphoria : cotPct <= 15 ? POS : INFO,
                    }}
                  />
                  <span className="cot-marker" style={{ left: `${cotPct}%` }} />
                </>
              ) : null}
            </div>
            <div className="cot-scale num" aria-hidden="true">
              <span>0p</span>
              <span>15p (Crowded Short)</span>
              <span>85p (Crowded Long)</span>
              <span>100p</span>
            </div>
          </div>

          <div className="phys-box">
            {c.crack_321_usd !== null ? (
              <>
                <span className="kicker">3-2-1 Refinery Crack</span>
                <span className="num phys-val">{fmtUsd(c.crack_321_usd, 2)}/bbl</span>
                <span className="muted phys-sub">2×RBOB + 1×HO − 3×WTI</span>
              </>
            ) : c.implied_lease !== null ? (
              <>
                <span className="kicker">Implied Bullion Lease</span>
                <span className={`num phys-val ${signClass(c.implied_lease, 0.0005)}`}>
                  {fmtSignedPct(c.implied_lease, 2)}
                </span>
                <span className="muted phys-sub">r_f − RY_raw (tightness)</span>
              </>
            ) : (
              <>
                <span className="kicker">Exec Contract Spec ({c.exec_symbol})</span>
                <span className="num phys-val">${fmtInt(c.point_value)}/pt</span>
                <span className="muted phys-sub mono">
                  tick {c.tick} · init mgn ${fmtInt(c.margin_per_contract)} (broker{" "}
                  {Math.round((c.margin_rate ?? (c.root === "GC" ? 0.05 : 0.1)) * 100)}% ·{" "}
                  {Math.round(c.max_leverage ?? (c.root === "GC" ? 20 : 10))}:1)
                </span>
              </>
            )}
          </div>
        </div>

        {/* 4. Market Condition Checks */}
        <div className="pred-strip" aria-label="Market structure checks">
          <span
            className="pred-pill"
            data-on={c.curve_not_breaking || undefined}
            title="Predicate: curve_not_breaking"
          >
            {c.curve_not_breaking ? "Curve Structure Intact" : "Curve Breaking"}
          </span>
          <span
            className="pred-pill"
            data-on={c.fear_rising || undefined}
            data-warn={c.fear_rising || undefined}
            title="Predicate: fear_rising"
          >
            {c.fear_rising ? "Fear Rising" : "Fear Steady"}
          </span>
          <span
            className="pred-pill"
            data-on={c.crowded_short || undefined}
            title="Predicate: crowded_short"
          >
            {c.crowded_short ? "Crowded Short Positioning" : "Positioning Not Crowded Short"}
          </span>
          <span
            className="pred-pill"
            data-on={c.structural_stress || undefined}
            data-warn={c.structural_stress || undefined}
            title="Predicate: structural_stress"
          >
            {c.structural_stress ? "Structural Stress Active" : "Normal Market Structure"}
          </span>
        </div>
      </div>
    </Panel>
  );
}

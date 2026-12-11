import type { CommoditySnapshot } from "../api/types";
import {
  PANIC_KIND_META,
  REGIME_COLOR,
  REGIME_LABEL,
  REGIME_PLAIN,
  SHORT_COMMODITY_NAME,
  humanizeBindingCap,
  marketFlag,
  signalSummary,
} from "../lib/domain";
import {
  clamp,
  fmtDuration,
  fmtInt,
  fmtNum,
  fmtPrice,
  fmtQty,
  fmtSigned,
  fmtSignedPctDirect,
  fmtSignedUsd,
  signClass,
} from "../lib/format";
import type { ConsoleView } from "../state/store";
import { uiPrefs } from "../state/uiPrefs";
import { Flash } from "./Flash";
import { Panel, Skeleton } from "./Panel";
import { RegimeRibbon } from "./RegimeRibbon";

/**
 * Calm Right-Hand Market & Position Summary Card on `1 · Trading`:
 * 1. Position & Target size in this market
 * 2. Plain-English Market Mood (Regime) + clean Fear/Greed meters + 5-day ribbon
 * 3. Critical alert ONLY if urgent + collapsed `<details>` "Technical metrics"
 */
export function MarketSummaryCard({ view }: { view: ConsoleView }) {
  const snap = view.snapshot;
  const c: CommoditySnapshot | undefined = snap?.commodities[view.selectedRoot];
  const stale = view.conn !== "open";

  if (!snap || !c) {
    return (
      <Panel id="market-summary" title="Market Summary" scope="market" stale={stale}>
        <div className="panel-pad">
          <Skeleton lines={5} />
        </div>
      </Panel>
    );
  }

  const friendlyName = SHORT_COMMODITY_NAME[c.root] ?? c.name;
  const rootPositions = snap.portfolio.positions.filter((p) => p.root === c.root);
  const netPosQty = rootPositions.reduce(
    (acc, p) => acc + (p.side.toUpperCase() === "SHORT" || p.qty < 0 ? -Math.abs(p.qty) : Math.abs(p.qty)),
    0,
  );
  const held = rootPositions.length > 0 ? netPosQty : c.held_contracts;
  const rootUpnl = rootPositions.reduce((acc, p) => acc + p.unrealized_pnl, 0);
  const primaryPos = rootPositions[0];
  const livePx = c.close || c.f1;
  const sig = signalSummary(c.direction);
  const sizingReason = humanizeBindingCap(
    c.binding_cap,
    c.active_trading,
    c.fractional_target,
    held,
  );

  // Show an inline alert ONLY for critical/actionable market issues (never for routine/closed noise)
  const flag = marketFlag(c);
  const urgentFlag = flag && (flag.tone === "bad" || flag.tone === "warn") ? flag : null;
  const panicWarn =
    c.regime.state === "panic"
      ? `${PANIC_KIND_META[c.regime.panic_kind].label} — ${PANIC_KIND_META[c.regime.panic_kind].note}`
      : null;

  return (
    <Panel
      id="market-summary"
      title={`${friendlyName} Summary`}
      scope="market"
      className="msum-panel"
      stale={stale}
      meta={
        <div className="msum-head-meta">
          {livePx > 0 ? (
            <span className="msum-head-quote num">
              <Flash value={livePx} className="text-strong">
                {fmtPrice(livePx, c.tick)}
              </Flash>{" "}
              <Flash value={c.change_pct} epsilon={0.001} className={signClass(c.change_pct, 0.005)}>
                {fmtSignedPctDirect(c.change_pct, 2)}
              </Flash>
            </span>
          ) : null}
          <button
            type="button"
            className="panel-link"
            onClick={() => uiPrefs.setTab("market")}
          >
            Curve &amp; News →
          </button>
        </div>
      }
    >
      <div className="msum-body">
        {/* 1. Position & Strategy Target in Selected Market */}
        {held !== 0 ? (
          <div className="msum-pos-box" data-side={held > 0 ? "long" : "short"}>
            <div className="msum-pos-top">
              <span className={`dir-pill ${held > 0 ? "dir-pill-long" : "dir-pill-short"}`}>
                {held > 0 ? `▲ LONG ${fmtQty(held)}` : `▼ SHORT ${fmtQty(Math.abs(held))}`}{" "}
                {c.exec_symbol}
              </span>
              <Flash
                value={rootUpnl}
                epsilon={0.005}
                className={`msum-pos-pnl num ${rootUpnl >= -0.005 ? "pos" : "neg"}`}
              >
                {fmtSignedUsd(rootUpnl, 2)}
              </Flash>
            </div>
            {primaryPos ? (
              <div className="msum-pos-levels num">
                <span>
                  Entry <b>{fmtPrice(primaryPos.entry_price, c.tick)}</b>
                </span>
                <span>
                  Mark{" "}
                  <Flash value={primaryPos.mark_price} className="text-strong">
                    {fmtPrice(primaryPos.mark_price, c.tick)}
                  </Flash>
                </span>
                <span>
                  Stop <b>{fmtPrice(primaryPos.stop_price, c.tick)}</b>
                </span>
                <span>
                  Risk{" "}
                  <Flash value={-primaryPos.open_stop_risk_usd} epsilon={0.005} className="text-strong">
                    {fmtSignedUsd(-primaryPos.open_stop_risk_usd, 2)}
                  </Flash>
                </span>
              </div>
            ) : null}
          </div>
        ) : (
          <div className="msum-pos-box" data-side="flat">
            <div className="msum-pos-top">
              <span className="msum-flat-title">No Open Position (Flat)</span>
              <span className={`msum-sig-badge ${sig.cls}`}>{sig.label}</span>
            </div>
            <div className="msum-flat-grid">
              <div>
                <span className="msum-kv-k">Target Size</span>
                <Flash value={c.fractional_target} epsilon={0.001} className="msum-kv-v num">
                  {`${fmtSigned(c.fractional_target, 2)} ${c.exec_symbol}`}
                </Flash>
              </div>
              <div>
                <span className="msum-kv-k">Whole Lots</span>
                <span className="msum-kv-v num">
                  {fmtQty(c.target_contracts)} {c.exec_symbol}
                </span>
              </div>
            </div>
            <p className="msum-note">{sizingReason}</p>
          </div>
        )}

        {/* 2. Market Mood (Regime) + Simple Fear / Greed Meters */}
        <div className="msum-mood">
          <div className="msum-mood-head">
            <span className="msum-mood-label">Market Mood</span>
            <span className="rail-regime-pill" data-regime={c.regime.state}>
              <i aria-hidden="true" />
              {REGIME_LABEL[c.regime.state]}
            </span>
          </div>
          <p className="msum-mood-blurb">{REGIME_PLAIN[c.regime.state]}</p>

          <div className="msum-meters">
            <div className="msum-meter">
              <div className="msum-meter-top">
                <span>Fear</span>
                <span className="num" style={{ color: REGIME_COLOR.anxiety }}>
                  {fmtSigned(c.f_tilde, 2)}
                </span>
              </div>
              <div className="hgauge-track" aria-hidden="true">
                <span
                  className="hgauge-fill"
                  style={{
                    width: `${clamp(((c.f_tilde + 1.5) / 4.0) * 100, 4, 100)}%`,
                    background: REGIME_COLOR.anxiety,
                  }}
                />
              </div>
            </div>

            <div className="msum-meter">
              <div className="msum-meter-top">
                <span>Greed</span>
                <span className="num" style={{ color: REGIME_COLOR.euphoria }}>
                  {fmtSigned(c.g_tilde, 2)}
                </span>
              </div>
              <div className="hgauge-track" aria-hidden="true">
                <span
                  className="hgauge-fill"
                  style={{
                    width: `${clamp(((c.g_tilde + 1.5) / 4.0) * 100, 4, 100)}%`,
                    background: REGIME_COLOR.euphoria,
                  }}
                />
              </div>
            </div>
          </div>

          <RegimeRibbon bars={view.bars} version={view.barsVersion} />
        </div>

        {/* Critical Alert (only rendered when an active warning exists) */}
        {panicWarn || urgentFlag ? (
          <div className="msum-alert" role="status">
            <strong>{panicWarn ? "Panic Alert:" : `${urgentFlag?.text}:`}</strong>{" "}
            <span>{panicWarn ?? urgentFlag?.tip}</span>
          </div>
        ) : null}

        {/* 3. Collapsed Technical Metrics Disclosure */}
        <details className="tech-details">
          <summary className="tech-details-summary">Technical metrics</summary>
          <dl className="tech-details-grid">
            <div>
              <dt>Front Contract</dt>
              <dd className="mono">
                {c.held_contract} (roll in {c.days_to_roll}d)
              </dd>
            </div>
            <div>
              <dt>Contract Spec</dt>
              <dd className="num">
                ${fmtInt(c.point_value)}/pt · ${fmtInt(c.margin_per_contract)} mgn (broker{" "}
                {Math.round((c.margin_rate ?? (c.root === "GC" ? 0.05 : 0.1)) * 100)}% ·{" "}
                {Math.round(c.max_leverage ?? (c.root === "GC" ? 20 : 10))}:1)
              </dd>
            </div>
            <div>
              <dt>Implied Vol (30d)</dt>
              <dd className="num">{fmtNum(c.iv30_pct, 1)}%</dd>
            </div>
            <div>
              <dt>Daily Range (ATR)</dt>
              <dd className="num">{fmtPrice(c.atr_1d, c.tick)}</dd>
            </div>
            <div>
              <dt>Regime Cutoffs</dt>
              <dd className="num">
                Anx {fmtNum(c.regime.thresholds.anx_enter, 2)} · Pan{" "}
                {fmtNum(c.regime.thresholds.panic_enter, 2)} · Euph{" "}
                {fmtNum(c.regime.thresholds.euph_enter_g, 2)}
              </dd>
            </div>
            <div>
              <dt>Time in Mood</dt>
              <dd className="num">
                {fmtDuration(c.regime.active_in_state_min)}
                {c.regime.pending_target ? ` (→ ${REGIME_LABEL[c.regime.pending_target]})` : ""}
              </dd>
            </div>
            {c.conflict_df >= 0.005 ? (
              <div>
                <dt>Conflict Risk Bump</dt>
                <dd className="num geo-txt">+{c.conflict_df.toFixed(2)} Fear</dd>
              </div>
            ) : null}
          </dl>
        </details>
      </div>
    </Panel>
  );
}


import type { CalibrationView, OutlookView, ReliabilityBinView, TrackRecordView } from "../../api/types";
import { fmtEtDate, fmtPct, fmtPrice, fmtSigned } from "../../lib/format";
import { Panel, Skeleton } from "../Panel";
import { ScrollX } from "../ScrollX";

export const LOW_CONFIDENCE =
  "Directional probabilities are shown only when out-of-sample Platt/isotonic calibration clears positive Brier Skill Score (BSS > 0) vs both 50/50 and base rate; otherwise stripped.";

const pctOf = (v: number, lo: number, hi: number) => ((v - lo) / (hi - lo)) * 100;

function fmtBss(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return "—";
  return `${v >= 0 ? "+" : "−"}${Math.abs(v).toFixed(3)}`;
}

function fmtBrier(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return "—";
  return v.toFixed(4);
}

/** 68% / 95% range bars for 1-day and 5-day horizons around the current price. */
function Fan({ o, tick }: { o: OutlookView; tick?: number }) {
  const lo = Math.min(...o.horizons.map((h) => h.lo95));
  const hi = Math.max(...o.horizons.map((h) => h.hi95));
  const span = Math.max(hi - lo, 1e-6);
  const pad = span * 0.04;
  const a = lo - pad;
  const b = hi + pad;
  const now = pctOf(o.price, a, b);
  const volScale = o.calibration?.vol_scale ?? o.vol_scale ?? 1.0;

  return (
    <div className="ofan" role="img" aria-label={`Statistical ranges around ${fmtPrice(o.price, tick)}`}>
      {o.horizons.map((h) => (
        <div className="ofan-row" key={h.horizon}>
          <span className="ofan-h mono">{h.horizon === "1d" ? "1D" : "5D"}</span>
          <div className="ofan-track">
            <i
              className="b95"
              style={{
                left: `${pctOf(h.lo95, a, b)}%`,
                width: `${pctOf(h.hi95, a, b) - pctOf(h.lo95, a, b)}%`,
              }}
            />
            <i
              className="b68"
              style={{
                left: `${pctOf(h.lo68, a, b)}%`,
                width: `${pctOf(h.hi68, a, b) - pctOf(h.lo68, a, b)}%`,
              }}
            />
            <i className="now" style={{ left: `${now}%` }} />
          </div>
          <span className="ofan-r num">
            68% <b>{fmtPrice(h.lo68, tick)}–{fmtPrice(h.hi68, tick)}</b>
            <span className="muted"> · 95% {fmtPrice(h.lo95, tick)}–{fmtPrice(h.hi95, tick)}</span>
          </span>
        </div>
      ))}
      <div className="ofan-key mono muted">
        <span>
          <i className="k68" /> 68% (±1σ)
        </span>
        <span>
          <i className="k95" /> 95% (±2σ)
        </span>
        <span>
          <i className="know" /> Spot {fmtPrice(o.price, tick)}
        </span>
        {Math.abs(volScale - 1.0) >= 0.01 ? (
          <span className="ocal-vol-chip" title="Volatility-scaled cone calibration from realised standardised residuals">
            Vol Cal ×{volScale.toFixed(2)}
          </span>
        ) : null}
      </div>
    </div>
  );
}

function Lean({ o }: { o: OutlookView }) {
  const cal = o.calibration;
  const trusted = Boolean(cal?.probability_trusted && o.p_up_calibrated != null);
  const pDisplay = trusted ? (o.p_up_calibrated as number) : null;
  const methodLabel =
    cal?.method === "isotonic" ? "Isotonic" : cal?.method === "platt" ? "Platt" : "Calibrated";

  return (
    <div className="olean">
      <div
        className="olean-track"
        role="meter"
        aria-valuemin={-1}
        aria-valuemax={1}
        aria-valuenow={o.lean}
        aria-label="Direction lean"
      >
        <span className="olean-mid" />
        <i
          className={o.lean >= 0 ? "up" : "dn"}
          data-dir={o.lean >= 0 ? "long" : "short"}
          style={
            o.lean >= 0
              ? { left: "50%", width: `${o.lean * 50}%` }
              : { right: "50%", width: `${-o.lean * 50}%` }
          }
        />
      </div>
      <div
        className="olean-lbl mono"
        title={
          trusted && pDisplay != null
            ? `Calibrated (${methodLabel}) P(up) = ${fmtPct(pDisplay, 1)} (raw ${fmtPct(o.p_up_raw ?? o.p_up, 1)}) · lean ${fmtSigned(o.lean, 2)}`
            : cal?.strip_reason || "Directional probability stripped until out-of-sample Brier skill > 0."
        }
      >
        <span className="muted">Bearish</span>
        {trusted && pDisplay != null ? (
          <b className="num pos">
            {fmtSigned(o.lean, 2)} · P↑ {fmtPct(pDisplay, 1)}{" "}
            <span className="mini-badge mini-badge-ok">{methodLabel}</span>
          </b>
        ) : (
          <b className="num muted">
            {fmtSigned(o.lean, 2)} ·{" "}
            <span className="mini-badge mini-badge-warn" title={cal?.strip_reason}>
              {cal?.status === "stripped_no_skill" ? "P↑ Stripped (BSS ≤ 0)" : "P↑ Stripped (Uncalibrated)"}
            </span>
          </b>
        )}
        <span className="muted">Bullish</span>
      </div>
    </div>
  );
}

/** Inline SVG Reliability Diagram (observed frequency vs predicted probability + sample histogram). */
function ReliabilityDiagram({ cal }: { cal: CalibrationView }) {
  const bins: ReliabilityBinView[] = cal.reliability_bins ?? [];
  const rawBins: ReliabilityBinView[] = cal.raw_reliability_bins ?? [];
  const W = 230;
  const H = 148;
  const padL = 28;
  const padR = 10;
  const padT = 10;
  const padB = 26;
  const pw = W - padL - padR;
  const ph = H - padT - padB;
  const toX = (p: number) => padL + Math.max(0, Math.min(1, p)) * pw;
  const toY = (f: number) => padT + (1 - Math.max(0, Math.min(1, f))) * ph;
  const maxCount = Math.max(1, ...bins.map((b) => b.count));

  const calPts = bins.map((b) => `${toX(b.mean_pred).toFixed(1)},${toY(b.obs_freq).toFixed(1)}`).join(" ");
  const rawPts = rawBins.map((b) => `${toX(b.mean_pred).toFixed(1)},${toY(b.obs_freq).toFixed(1)}`).join(" ");
  const showRawSeparate =
    cal.calibrated_brier != null && rawBins.length >= 2 && cal.method !== "none" && cal.method !== "vol_scaled";

  const bssCoin = cal.bss_vs_coin;
  const bssClim = cal.bss_vs_climatology;
  const bssTone = bssCoin != null && bssCoin > 0 && bssClim != null && bssClim > 0 ? "pos" : "neg";

  return (
    <div className="ocal-box">
      <div className="ocal-head">
        <span className="kicker">Calibration & Live Brier Skill Score</span>
        <span
          className={`mini-badge mono ${
            cal.probability_trusted
              ? "mini-badge-ok"
              : cal.status === "stripped_no_skill"
                ? "mini-badge-bad"
                : "mini-badge-warn"
          }`}
          title={cal.strip_reason || `Recalibrated via ${cal.method}`}
        >
          {cal.probability_trusted
            ? `CALIBRATED · ${cal.method.toUpperCase()}`
            : cal.status === "stripped_no_skill"
              ? "PROBS STRIPPED · NO SKILL"
              : `WARMING · ${cal.n_scored}/15 SCORED`}
        </span>
      </div>

      <div className="ocal-grid">
        <div className="ocal-svg-wrap">
          {bins.length >= 2 ? (
            <svg
              className="ocal-svg"
              viewBox={`0 0 ${W} ${H}`}
              role="img"
              aria-label="Probability reliability diagram comparing predicted probability against realised frequency"
            >
              {[0.25, 0.5, 0.75].map((t) => (
                <g key={t}>
                  <line x1={padL} y1={toY(t)} x2={W - padR} y2={toY(t)} className="ocal-gridline" />
                  <line x1={toX(t)} y1={padT} x2={toX(t)} y2={H - padB} className="ocal-gridline" />
                </g>
              ))}
              {/* Perfect calibration diagonal y = x */}
              <line x1={toX(0)} y1={toY(0)} x2={toX(1)} y2={toY(1)} className="ocal-diag" />

              {/* Sample-count histogram ticks along bottom */}
              {bins.map((b, i) => {
                const bh = (b.count / maxCount) * 14;
                const cx = toX(b.mean_pred);
                return (
                  <rect
                    key={`h-${i}`}
                    x={cx - 4}
                    y={H - padB - bh}
                    width={8}
                    height={bh}
                    className="ocal-hist"
                  >
                    <title>{`Bin ${fmtPct(b.bin_lo, 0)}–${fmtPct(b.bin_hi, 0)}: n=${b.count}`}</title>
                  </rect>
                );
              })}

              {/* Raw uncalibrated polyline (when recalibrator fitted) */}
              {showRawSeparate ? <polyline points={rawPts} className="ocal-line-raw" fill="none" /> : null}

              {/* Active calibration curve */}
              <polyline points={calPts} className="ocal-line" fill="none" />
              {bins.map((b, i) => {
                const r = 2.6 + (b.count / maxCount) * 2.8;
                return (
                  <circle
                    key={`pt-${i}`}
                    cx={toX(b.mean_pred)}
                    cy={toY(b.obs_freq)}
                    r={r}
                    className={cal.probability_trusted ? "ocal-dot-ok" : "ocal-dot-warn"}
                  >
                    <title>
                      {`Pred ${fmtPct(b.mean_pred, 1)} vs Obs ${fmtPct(b.obs_freq, 1)} (n=${b.count})`}
                    </title>
                  </circle>
                );
              })}

              {/* Axes */}
              <line x1={padL} y1={padT} x2={padL} y2={H - padB} className="ocal-axis" />
              <line x1={padL} y1={H - padB} x2={W - padR} y2={H - padB} className="ocal-axis" />
              <text x={padL - 4} y={toY(1) + 3} textAnchor="end" className="ocal-tick">
                1.0
              </text>
              <text x={padL - 4} y={toY(0.5) + 3} textAnchor="end" className="ocal-tick">
                0.5
              </text>
              <text x={padL - 4} y={toY(0) + 3} textAnchor="end" className="ocal-tick">
                0.0
              </text>
              <text x={toX(0)} y={H - 12} textAnchor="start" className="ocal-tick">
                0%
              </text>
              <text x={toX(0.5)} y={H - 12} textAnchor="middle" className="ocal-tick">
                50%
              </text>
              <text x={toX(1)} y={H - 12} textAnchor="end" className="ocal-tick">
                100%
              </text>
              <text x={padL + pw / 2} y={H - 2} textAnchor="middle" className="ocal-axis-lbl">
                Predicted P(up) vs Observed Freq
              </text>
            </svg>
          ) : (
            <div className="ocal-empty muted small">
              Collecting scored forecasts for reliability diagram ({cal.n_scored} scored so far; needs ≥6 for binned
              curve, ≥15 for Platt/isotonic fit).
            </div>
          )}
        </div>

        <div className="ocal-metrics num">
          <div className="ocal-stat">
            <span className="muted">BSS vs 50/50</span>
            <b className={bssCoin != null ? bssTone : "muted"}>{fmtBss(bssCoin)}</b>
          </div>
          <div className="ocal-stat">
            <span className="muted">BSS vs Base Rate</span>
            <b className={bssClim != null && bssClim > 0 ? "pos" : bssClim != null ? "neg" : "muted"}>
              {fmtBss(bssClim)}
            </b>
          </div>
          <div className="ocal-stat">
            <span className="muted">Brier (Raw → Cal)</span>
            <b>
              {fmtBrier(cal.raw_brier)} → {fmtBrier(cal.calibrated_brier ?? cal.raw_brier)}
            </b>
          </div>
          <div className="ocal-stat">
            <span className="muted">ECE / Rel / Res</span>
            <b>
              {cal.ece != null ? fmtPct(cal.ece, 1) : "—"} · {cal.reliability != null ? cal.reliability.toFixed(4) : "—"}
              {" / "}
              {cal.resolution != null ? cal.resolution.toFixed(4) : "—"}
            </b>
          </div>
          <div className="ocal-stat">
            <span className="muted">Vol Scale · 68%/95%</span>
            <b>
              ×{cal.vol_scale.toFixed(2)} ·{" "}
              {cal.cover68_calibrated != null ? fmtPct(cal.cover68_calibrated, 0) : "—"} /{" "}
              {cal.cover95_calibrated != null ? fmtPct(cal.cover95_calibrated, 0) : "—"}
            </b>
          </div>
        </div>
      </div>

      {cal.stripped && cal.strip_reason ? <p className="small muted ocal-note">{cal.strip_reason}</p> : null}
    </div>
  );
}

function Drivers({
  items,
  unit,
}: {
  items: OutlookView["vol_drivers"];
  unit: "vol" | "dir";
}) {
  const max = Math.max(0.0001, ...items.map((d) => Math.abs(d.value)));
  return (
    <ul className="odrv">
      {items.map((d) => (
        <li key={d.key}>
          <span className="odrv-l" title={d.label}>
            {d.label}
          </span>
          <span className="odrv-bar" aria-hidden="true">
            <i
              data-sign={d.value >= 0 ? "pos" : "neg"}
              data-unit={unit}
              style={
                unit === "dir"
                  ? d.value >= 0
                    ? { left: "50%", width: `${(d.value / max) * 50}%` }
                    : { right: "50%", width: `${(-d.value / max) * 50}%` }
                  : { left: 0, width: `${(Math.abs(d.value) / max) * 100}%` }
              }
            />
          </span>
          <span
            className="num odrv-v"
            title={`${d.label}: ${unit === "vol" ? `${d.value.toFixed(1)} vol pts` : `${fmtSigned(d.value, 2)} lean`}`}
          >
            {unit === "vol" ? `${d.value.toFixed(1)} pts` : fmtSigned(d.value, 2)}
          </span>
        </li>
      ))}
    </ul>
  );
}

function TrackRecord({ tr, label }: { tr: TrackRecordView; label: string }) {
  const any = tr.horizons.some((h) => h.n > 0);
  return (
    <div className="otrack">
      <div className="kicker">{label}</div>
      <ScrollX className="table-scroll" label={label}>
        <table className="table table-compact">
          <thead>
            <tr>
              <th scope="col">Horizon</th>
              <th scope="col" className="r" title="Scored forecasts (forward-only count in brackets)">
                Scored
              </th>
              <th scope="col" className="r" title="Share of outcomes inside the 68% band (target 68%)">
                In 68%
              </th>
              <th scope="col" className="r" title="Share of outcomes inside the 95% band (target 95%)">
                In 95%
              </th>
              <th scope="col" className="r" title="Direction hit rate when |lean| ≥ 0.05">
                Dir Hit
              </th>
              <th scope="col" className="r" title="Brier score vs 0.2500 coin baseline">
                Brier
              </th>
              <th scope="col" className="r" title="Brier Skill Score vs 50/50 coin (>0 beats coin)">
                BSS
              </th>
            </tr>
          </thead>
          <tbody>
            {tr.horizons.map((h) => (
              <tr key={h.horizon}>
                <th scope="row" className="mono">
                  {h.horizon.toUpperCase()}
                </th>
                <td className="num r">
                  {h.n}
                  {h.n ? <span className="muted"> ({h.n_forward})</span> : null}
                </td>
                <td className="num r">{h.cover68 == null ? "—" : fmtPct(h.cover68, 0)}</td>
                <td className="num r">{h.cover95 == null ? "—" : fmtPct(h.cover95, 0)}</td>
                <td className="num r">
                  {h.dir_hit == null ? "—" : fmtPct(h.dir_hit, 0)}
                  {h.dir_n ? <span className="muted"> /{h.dir_n}</span> : null}
                </td>
                <td className="num r">{fmtBrier(h.brier)}</td>
                <td
                  className={`num r ${
                    h.bss_vs_coin == null ? "muted" : h.bss_vs_coin > 0 ? "pos" : "neg"
                  }`}
                >
                  {fmtBss(h.bss_vs_coin)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </ScrollX>
      <p className="otrack-foot muted">
        {any
          ? `Persisted in SQLite (${tr.feed} feed, ${tr.n_sessions} session${tr.n_sessions === 1 ? "" : "s"}${tr.since ? ` since ${fmtEtDate(tr.since)}` : ""}); scored vs Panama closes. ${tr.pending} pending.`
          : `No matured horizons yet — ${tr.pending} forecast${tr.pending === 1 ? "" : "s"} maturing.`}
      </p>
    </div>
  );
}

/**
 * GROK Statistical Outlook panel for `2 · Curve & Phase` right column:
 * 1d / 5d vol-recalibrated 68% & 95% range fan, Platt/isotonic probability calibration with live BSS &
 * SVG reliability diagram (stripping uncalibrated probabilities), vol/direction drivers, and SQLite track record.
 */
export function OutlookPanel({
  o,
  tick,
  name,
  stale = false,
}: {
  o: OutlookView | null | undefined;
  tick?: number;
  name?: string;
  stale?: boolean;
}) {
  const cal = o?.calibration;
  const badgeText = cal?.probability_trusted
    ? `Calibrated · BSS ${fmtBss(cal.bss_vs_coin)}`
    : cal?.status === "stripped_no_skill"
      ? "Range Only · Probs Stripped"
      : "Range Context Only";
  const badgeCls = cal?.probability_trusted
    ? "mini-badge mini-badge-ok"
    : cal?.status === "stripped_no_skill"
      ? "mini-badge mini-badge-warn"
      : "mini-badge mini-badge-neutral";

  return (
    <Panel
      id="outlook"
      title={`Statistical Price Range (1d & 5d) · ${name ?? o?.root ?? "Market"}`}
      scope="market"
      stale={stale}
      meta={
        <span
          className={badgeCls}
          title={o ? `Model ${o.model_version} — statistical range context only; does not place orders` : undefined}
        >
          {badgeText}
        </span>
      }
    >
      {!o ? (
        <div className="panel-pad">
          <Skeleton lines={5} />
        </div>
      ) : (
        <div className="outlook-body">
          <Fan o={o} tick={tick} />

          {cal ? <ReliabilityDiagram cal={cal} /> : null}

          <div className="outlook-grid">
            <div className="outlook-col">
              <h3 className="kicker">
                Volatility Forecast <span className="num text-strong">{o.vol_ann_pct.toFixed(1)}%</span>{" "}
                <span className="muted">(base {o.base_vol_ann_pct.toFixed(1)}%)</span>
              </h3>
              <Drivers items={o.vol_drivers} unit="vol" />
              {o.iv_standin ? (
                <p className="small warn-txt" title="Implied-vol source: RV stand-in (EWMA realized volatility)">
                  IV30 unavailable — using EWMA realized-vol stand-in.
                </p>
              ) : null}
            </div>

            <div className="outlook-col">
              <h3 className="kicker">Directional Lean</h3>
              <Lean o={o} />
              <Drivers items={o.direction_drivers} unit="dir" />
              <p className="small muted">{LOW_CONFIDENCE}</p>
            </div>
          </div>

          <TrackRecord tr={o.track_record} label={`Calibration Track Record · ${o.root}`} />
        </div>
      )}
    </Panel>
  );
}

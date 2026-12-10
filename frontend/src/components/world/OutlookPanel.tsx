import type { OutlookView, TrackRecordView } from "../../api/types";
import { fmtEtDate, fmtPct, fmtPrice, fmtSigned } from "../../lib/format";
import { Panel, Skeleton } from "../Panel";
import { ScrollX } from "../ScrollX";

export const LOW_CONFIDENCE =
  "Low directional confidence — historical evaluation showed ~0 standalone directional alpha; used for statistical range context only.";

const pctOf = (v: number, lo: number, hi: number) => ((v - lo) / (hi - lo)) * 100;

/** 68% / 95% range bars for 1-day and 5-day horizons around the current price. */
function Fan({ o, tick }: { o: OutlookView; tick?: number }) {
  const lo = Math.min(...o.horizons.map((h) => h.lo95));
  const hi = Math.max(...o.horizons.map((h) => h.hi95));
  const span = Math.max(hi - lo, 1e-6);
  const pad = span * 0.04;
  const a = lo - pad;
  const b = hi + pad;
  const now = pctOf(o.price, a, b);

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
      </div>
    </div>
  );
}

function Lean({ o }: { o: OutlookView }) {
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
        title={`Directional lean ${fmtSigned(o.lean, 2)} (−1 bearish … +1 bullish) · probability of an up move ${fmtPct(o.p_up, 1)}`}
      >
        <span className="muted">Bearish</span>
        <b className="num">
          {fmtSigned(o.lean, 2)} · P↑ {fmtPct(o.p_up, 1)}
        </b>
        <span className="muted">Bullish</span>
      </div>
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
 * 1d / 5d 68% & 95% range fan, vol/direction drivers, and persistent SQLite calibration track record.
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
  return (
    <Panel
      id="outlook"
      title={`Statistical Price Range (1d & 5d) · ${name ?? o?.root ?? "Market"}`}
      scope="market"
      stale={stale}
      meta={
        <span
          className="mini-badge mini-badge-neutral"
          title={o ? `Model ${o.model_version} — statistical range context only; does not place orders` : undefined}
        >
          Range Context Only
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

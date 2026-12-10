import type { CommoditySnapshot, ConflictView } from "../../api/types";
import { REGIME_COLOR, REGIME_LABEL, REGIME_PLAIN } from "../../lib/domain";
import { clamp, fmtSigned } from "../../lib/format";
import { shortName } from "../../lib/geo";

const pct = (v: number, lo: number, hi: number) => ((clamp(v, lo, hi) - lo) / (hi - lo)) * 100;

/** Labels closer than this (percent of track width) are staggered onto a second row. */
const TICK_MIN_GAP_PCT = 30;

interface Tick {
  key: string;
  label: string;
  title: string;
  /** Position along the track, 0–100. */
  at: number;
}

/**
 * Threshold labels under a track with collision avoidance: ticks closer than TICK_MIN_GAP_PCT
 * alternate between two rows, and labels near the ends are anchored inward so they never clip.
 */
function ThresholdTicks({ ticks }: { ticks: readonly Tick[] }) {
  const sorted = [...ticks].sort((a, b) => a.at - b.at);
  const rows: number[] = [];
  let lastAtRow0 = -Infinity;
  let lastAtRow1 = -Infinity;
  for (const t of sorted) {
    if (t.at - lastAtRow0 >= TICK_MIN_GAP_PCT) {
      rows.push(0);
      lastAtRow0 = t.at;
    } else {
      rows.push(t.at - lastAtRow1 >= TICK_MIN_GAP_PCT ? 1 : rows.length % 2);
      lastAtRow1 = t.at;
    }
  }
  const stacked = rows.some((r) => r === 1);
  return (
    <div className="sscale-ticks mono muted" data-stacked={stacked ? "true" : undefined}>
      {sorted.map((t, i) => (
        <span
          key={t.key}
          title={t.title}
          data-row={rows[i]}
          data-edge={t.at < 10 ? "start" : t.at > 90 ? "end" : undefined}
          style={{ left: `${t.at}%` }}
        >
          {t.label}
        </span>
      ))}
    </div>
  );
}

/** Calm → Anxiety → Panic fear scale (F̃ vs market cutoffs), G̃ euphoria scale, and live conflict pressure. */
export function SentimentScale({
  c,
  pressure,
  related,
  channelOn = false,
}: {
  c: CommoditySnapshot;
  pressure: number;
  related: readonly ConflictView[];
  channelOn?: boolean;
}) {
  const th = c.regime.thresholds;
  const anx = th.anx_enter ?? 0.5;
  const pan = th.panic_enter ?? 2.2;
  const euph = th.euph_enter_g ?? 0.8;
  const lo = Math.min(-1.5, c.f_tilde - 0.2, c.f - 0.2);
  const hi = Math.max(pan + 1.0, 3, c.f_tilde + 0.2, c.f + 0.2);
  const pend = c.regime.pending_target;
  const gLo = -1.5;
  const gHi = Math.max(euph + 1.2, 2);
  const reg = c.regime.state;
  const contrib = related
    .map((k) => ({
      k,
      w: k.exposure[c.root] ?? 0,
      v: (k.exposure[c.root] ?? 0) * Math.max(0, (k.severity - 40) / 60),
    }))
    .filter((x) => x.v > 0)
    .sort((a, b) => b.v - a.v)
    .slice(0, 3);

  return (
    <section className="sscale" aria-label={`${c.root} sentiment scale`}>
      <header className="sscale-head">
        <span className="rail-regime-pill" data-regime={reg}>
          <i aria-hidden="true" />
          {REGIME_LABEL[reg]}
        </span>
        <span className="muted small">{REGIME_PLAIN[reg]}</span>
        {pend ? (
          <span className="small sscale-pend mono">
            → <b style={{ color: REGIME_COLOR[pend] }}>{REGIME_LABEL[pend]}</b>{" "}
            {Math.round(c.regime.pending_elapsed_min)}/{Math.round(c.regime.pending_required_min ?? 0)}m
          </span>
        ) : null}
      </header>

      <div className="sscale-row">
        <span className="sscale-lbl mono">Fear F̃</span>
        <div
          className="sscale-track"
          role="meter"
          aria-valuemin={lo}
          aria-valuemax={hi}
          aria-valuenow={c.f_tilde}
          aria-label="Smoothed fear F̃"
        >
          <i className="sg" style={{ left: 0, width: `${pct(anx, lo, hi)}%`, background: REGIME_COLOR.calm }} />
          <i
            className="sg"
            style={{
              left: `${pct(anx, lo, hi)}%`,
              width: `${pct(pan, lo, hi) - pct(anx, lo, hi)}%`,
              background: REGIME_COLOR.anxiety,
            }}
          />
          <i className="sg" style={{ left: `${pct(pan, lo, hi)}%`, right: 0, background: REGIME_COLOR.panic }} />
          <b className="needle" style={{ left: `${pct(c.f_tilde, lo, hi)}%` }} title={`F̃ ${c.f_tilde.toFixed(2)}`} />
          <b
            className="needle-raw"
            style={{ left: `${pct(c.f, lo, hi)}%` }}
            title={`Raw F ${c.f.toFixed(2)} (spikes trigger panic)`}
          />
        </div>
        <span className="num sscale-val">{fmtSigned(c.f_tilde, 2)}</span>
      </div>
      <ThresholdTicks
        ticks={[
          { key: "anx", label: `anx ${anx.toFixed(2)}`, title: `Anxiety entry threshold F̃ ≥ ${anx.toFixed(2)}`, at: pct(anx, lo, hi) },
          { key: "pan", label: `panic ${pan.toFixed(2)}`, title: `Panic entry threshold F̃ ≥ ${pan.toFixed(2)}`, at: pct(pan, lo, hi) },
        ]}
      />

      <div className="sscale-row">
        <span className="sscale-lbl mono">Greed G̃</span>
        <div
          className="sscale-track"
          role="meter"
          aria-valuemin={gLo}
          aria-valuemax={gHi}
          aria-valuenow={c.g_tilde}
          aria-label="Greed G̃"
        >
          <i className="sg" style={{ left: 0, width: `${pct(euph, gLo, gHi)}%`, background: "#1b2230" }} />
          <i className="sg" style={{ left: `${pct(euph, gLo, gHi)}%`, right: 0, background: REGIME_COLOR.euphoria }} />
          <b className="needle" style={{ left: `${pct(c.g_tilde, gLo, gHi)}%` }} />
        </div>
        <span className="num sscale-val">{fmtSigned(c.g_tilde, 2)}</span>
      </div>

      <div className="sscale-comp mono">
        <span title="Fast fear component (intraday vol / skew)">
          F<sub>fast</sub> <b>{fmtSigned(c.f_fast, 2)}</b>
        </span>
        <span title="Slow fear component">
          F<sub>slow</sub> <b>{fmtSigned(c.f_slow, 2)}</b>
        </span>
        <span title="News-shock component from the scored wire">
          news <b>{fmtSigned(c.news_shock, 2)}</b>
        </span>
        <span
          title="Conflict channel: capped ΔF added to F (included in F̃ above)"
          className={c.conflict_df >= 0.005 ? "geo-txt" : undefined}
        >
          geo ΔF <b>{channelOn ? `+${c.conflict_df.toFixed(2)}` : "off"}</b>
        </span>
      </div>

      <div className="sscale-row sscale-cp">
        <span className="sscale-lbl mono">Geo Pres.</span>
        <div
          className="sscale-track cp"
          role="meter"
          aria-valuemin={0}
          aria-valuemax={1}
          aria-valuenow={pressure}
          aria-label="Conflict pressure"
        >
          <i className="sg" style={{ left: 0, width: `${pressure * 100}%` }} />
        </div>
        <span className="num sscale-val">{pressure.toFixed(2)}</span>
      </div>

      <p className="small muted sscale-note">
        {contrib.length
          ? `Driven by ${contrib.map((x) => `${shortName(x.k.name)} (${x.k.status.toLowerCase()})`).join(", ")}. `
          : "No linked conflict above quiet baseline. "}
        {channelOn ? (
          c.conflict_df >= 0.005 ? (
            <>
              <b className="geo-txt">Conflict bump +{c.conflict_df.toFixed(2)}</b> (max +0.15) active in Fear — sizing
              scaled to ×{c.m_fear.toFixed(2)} vs ×{c.m_fear_ex_conflict.toFixed(2)} without conflict.
            </>
          ) : (
            "Conflict risk adjustment active (max +0.15); current bump is +0.00."
          )
        ) : (
          "Conflict risk adjustment off — geopolitical pressure is shown for context only."
        )}
      </p>
    </section>
  );
}

import { useEffect, useMemo, useRef, useState } from "react";
import type { BarPoint, CommoditySnapshot } from "../api/types";
import { REGIME_COLOR, hexA } from "../lib/domain";
import { clamp, fmtSigned } from "../lib/format";

interface Props {
  commodity: CommoditySnapshot;
  bars: readonly BarPoint[];
  version: number;
}

const MIN_H = 136;
const TRAIL = 144; // 12h of 5-minute bars
const G_MIN = -3.0;
const G_MAX = 3.2;
const F_MIN = -2.2;
const PAD = { l: 22, r: 8, t: 8, b: 16 };

/**
 * 2D (G̃, F̃) Phase Portrait bounded by the selected commodity's live quantile-remapped
 * regime thresholds θ_c (`anx_enter`, `panic_enter_fast`, `panic_enter`, `euph_enter_g`).
 */
export function PhasePortrait({ commodity, bars, version }: Props) {
  const ref = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState({ w: 0, h: MIN_H });
  const w = size.w;
  const H = Math.max(MIN_H, Math.min(220, size.h));

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const ro = new ResizeObserver((e) => {
      const r = e[0]?.contentRect;
      if (r) setSize({ w: Math.floor(r.width), h: Math.floor(r.height) });
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const th = commodity.regime.thresholds;
  const anxEnter = th.anx_enter ?? 0.0;
  const panicFast = th.panic_enter_fast ?? 1.6;
  const panicEnter = th.panic_enter ?? 2.2;
  const euphEnterG = th.euph_enter_g ?? 0.8;
  const euphMaxF = th.euph_enter_f ?? 0.0;

  const fMax = Math.max(3.4, Math.min(6.2, panicEnter + 0.65, commodity.f_tilde + 0.8));

  const iw = Math.max(0, w - PAD.l - PAD.r);
  const ih = H - PAD.t - PAD.b;
  const x = (g: number) => PAD.l + ((clamp(g, G_MIN, G_MAX) - G_MIN) / (G_MAX - G_MIN)) * iw;
  const y = (f: number) => PAD.t + (1 - (clamp(f, F_MIN, fMax) - F_MIN) / (fMax - F_MIN)) * ih;

  const segments = useMemo(() => {
    const pts = bars.slice(-TRAIL);
    const chunk = 12;
    const out: { d: string; o: number }[] = [];
    for (let i = 0; i < pts.length - 1; i += chunk) {
      const part = pts.slice(i, Math.min(pts.length, i + chunk + 1));
      const d = part
        .map((p, j) => `${j ? "L" : "M"}${x(p.g_tilde).toFixed(1)},${y(p.f_tilde).toFixed(1)}`)
        .join("");
      out.push({ d, o: 0.14 + 0.76 * ((i + chunk) / pts.length) });
    }
    return out;
    // `bars` mutates in place; `version` is the change signal.
  }, [bars, version, w, H, fMax]);

  const curG = commodity.g_tilde;
  const curF = commodity.f_tilde;

  const yTop = y(fMax);
  const yPanic = y(panicEnter);
  const yPanicFast = y(panicFast);
  const yAnx = y(anxEnter);
  const yEuphTop = y(euphMaxF);
  const yBot = y(F_MIN);
  const xEuph = x(euphEnterG);

  return (
    <figure className="phase">
      <figcaption className="phase-head">
        <span>(G̃, F̃) Phase Portrait · θ<sub>{commodity.root}</sub></span>
        <span className="phase-sub">
          F̃ {fmtSigned(curF, 2)} · G̃ {fmtSigned(curG, 2)}
        </span>
      </figcaption>
      <div ref={ref} className="phase-plot">
        {w > 0 ? (
          <svg
            width={w}
            height={H}
            role="img"
            aria-label={`${commodity.root} phase portrait: Fear ${curF.toFixed(2)}, Greed ${curG.toFixed(2)}`}
          >
            {/* Panic & Fast-Panic bands */}
            <rect
              x={PAD.l}
              y={yTop}
              width={iw}
              height={Math.max(0, yPanic - yTop)}
              fill={hexA(REGIME_COLOR.panic, 0.15)}
            />
            {yPanicFast > yPanic ? (
              <rect
                x={PAD.l}
                y={yPanic}
                width={iw}
                height={Math.max(0, yPanicFast - yPanic)}
                fill={hexA(REGIME_COLOR.panic, 0.06)}
              />
            ) : null}
            {/* Anxiety band */}
            <rect
              x={PAD.l}
              y={Math.min(yPanic, yAnx)}
              width={iw}
              height={Math.max(0, yAnx - yPanic)}
              fill={hexA(REGIME_COLOR.anxiety, 0.09)}
            />
            {/* Euphoria quadrant */}
            <rect
              x={xEuph}
              y={yEuphTop}
              width={Math.max(0, x(G_MAX) - xEuph)}
              height={Math.max(0, yBot - yEuphTop)}
              fill={hexA(REGIME_COLOR.euphoria, 0.13)}
            />

            {/* Quantile-remapped threshold guide lines */}
            <g className="phase-thresh">
              <line x1={PAD.l} x2={PAD.l + iw} y1={yPanic} y2={yPanic} stroke={REGIME_COLOR.panic} />
              <line
                x1={PAD.l}
                x2={PAD.l + iw}
                y1={yPanicFast}
                y2={yPanicFast}
                stroke={hexA(REGIME_COLOR.panic, 0.65)}
              />
              <line x1={PAD.l} x2={PAD.l + iw} y1={yAnx} y2={yAnx} stroke={REGIME_COLOR.anxiety} />
              <line
                x1={xEuph}
                x2={xEuph}
                y1={yEuphTop}
                y2={yBot}
                stroke={REGIME_COLOR.euphoria}
              />
            </g>

            {/* Origin axes */}
            <line className="phase-axis" x1={PAD.l} x2={PAD.l + iw} y1={y(0)} y2={y(0)} />
            <line className="phase-axis" x1={x(0)} x2={x(0)} y1={PAD.t} y2={PAD.t + ih} />
            <rect className="phase-frame" x={PAD.l} y={PAD.t} width={iw} height={ih} />

            {/* Zone labels */}
            <text className="phase-zone" x={PAD.l + 5} y={yTop + 10} fill={REGIME_COLOR.panic}>
              PANIC ≥ {panicEnter.toFixed(2)} (fast {panicFast.toFixed(2)})
            </text>
            <text
              className="phase-zone"
              x={PAD.l + 5}
              y={clamp(yAnx - 4, yTop + 21, yBot - 14)}
              fill={REGIME_COLOR.anxiety}
            >
              ANXIETY ≥ {anxEnter.toFixed(2)}
            </text>
            <text
              className="phase-zone"
              x={PAD.l + iw - 5}
              y={yBot - 5}
              fill={REGIME_COLOR.euphoria}
              textAnchor="end"
            >
              EUPHORIA ≥ {euphEnterG.toFixed(2)}
            </text>
            <text className="phase-zone" x={PAD.l + 5} y={yBot - 5} fill={REGIME_COLOR.calm}>
              CALM
            </text>

            {/* Axis labels */}
            <text className="phase-label" x={PAD.l + iw} y={H - 3} textAnchor="end">
              G̃ greed →
            </text>
            <text
              className="phase-label"
              x={6}
              y={PAD.t + ih / 2}
              transform={`rotate(-90 10 ${PAD.t + ih / 2})`}
              textAnchor="middle"
            >
              F̃ fear →
            </text>

            {/* 12h trajectory */}
            {segments.map((s, i) => (
              <path key={i} d={s.d} className="phase-trail" strokeOpacity={s.o} />
            ))}

            {/* Current live crosshair */}
            <g className="phase-now" transform={`translate(${x(curG)} ${y(curF)})`}>
              <line x1={-8} x2={8} y1={0} y2={0} stroke={REGIME_COLOR[commodity.regime.state]} strokeOpacity={0.55} />
              <line x1={0} x2={0} y1={-8} y2={8} stroke={REGIME_COLOR[commodity.regime.state]} strokeOpacity={0.55} />
              <circle r={9} className="phase-now-halo" />
              <circle r={3.6} className="phase-now-dot" />
            </g>
          </svg>
        ) : null}
      </div>
    </figure>
  );
}

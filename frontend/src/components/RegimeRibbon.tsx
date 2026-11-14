import { useEffect, useMemo, useRef, useState } from "react";
import type { BarPoint, RegimeName } from "../api/types";
import { REGIME_COLOR, REGIMES, hexA } from "../lib/domain";
import { fmtEtStamp, toTime } from "../lib/format";

interface Props {
  bars: readonly BarPoint[];
  version: number;
}

const H = 26;
const STRESS_H = 3;

/** Offset (seconds) of America/New_York vs UTC at a given instant. */
function etOffsetSec(sec: number): number {
  const d = new Date(sec * 1000);
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    hourCycle: "h23",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).formatToParts(d);
  const p = Object.fromEntries(parts.map((x) => [x.type, Number(x.value)]));
  const asUtc = Date.UTC(
    p.year ?? 0,
    (p.month ?? 1) - 1,
    p.day ?? 1,
    p.hour ?? 0,
    p.minute ?? 0,
    p.second ?? 0,
  );
  return Math.round((asUtc - d.getTime()) / 1000);
}

/**
 * DPI-scaled canvas strip rendering historical regime classification per 5m bar,
 * day boundaries in ET, and structural-stress flags along the base.
 */
export function RegimeRibbon({ bars, version }: Props) {
  const wrapRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [width, setWidth] = useState(0);
  const [hover, setHover] = useState<{ x: number; i: number } | null>(null);

  useEffect(() => {
    const el = wrapRef.current;
    if (!el) return;
    const ro = new ResizeObserver((entries) => {
      const w = entries[0]?.contentRect.width ?? 0;
      setWidth(Math.max(0, Math.floor(w)));
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  useEffect(() => {
    const c = canvasRef.current;
    if (!c || width === 0) return;
    const dpr = window.devicePixelRatio || 1;
    c.width = Math.round(width * dpr);
    c.height = Math.round(H * dpr);
    const ctx = c.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, H);

    const n = bars.length;
    ctx.fillStyle = "#141a24";
    ctx.fillRect(0, 0, width, H);
    if (n === 0) return;

    const slot = width / n;
    const bandH = H - STRESS_H - 1;
    let runStart = 0;
    let runRegime: RegimeName = bars[0]!.regime;
    const flush = (end: number) => {
      const x0 = runStart * slot;
      const x1 = end * slot;
      ctx.fillStyle = hexA(REGIME_COLOR[runRegime], 0.88);
      ctx.fillRect(x0, 0, Math.max(0.6, x1 - x0), bandH);
    };
    for (let i = 1; i < n; i++) {
      const r = bars[i]!.regime;
      if (r !== runRegime) {
        flush(i);
        runStart = i;
        runRegime = r;
      }
    }
    flush(n);

    // structural-stress strip
    ctx.fillStyle = "rgba(237, 240, 245, 0.78)";
    for (let i = 0; i < n; i++) {
      if (bars[i]!.structural_stress) {
        ctx.fillRect(i * slot, H - STRESS_H, Math.max(1, slot), STRESS_H);
      }
    }

    // ET day boundaries
    const off = etOffsetSec(toTime(bars[n - 1]!.ts));
    let prevDay = Math.floor((toTime(bars[0]!.ts) + off) / 86400);
    ctx.fillStyle = "rgba(7, 9, 13, 0.55)";
    for (let i = 1; i < n; i++) {
      const day = Math.floor((toTime(bars[i]!.ts) + off) / 86400);
      if (day !== prevDay) {
        ctx.fillRect(Math.round(i * slot), 0, 1, bandH);
        prevDay = day;
      }
    }

    // "now" cursor at the leading edge
    ctx.fillStyle = "#edf0f5";
    ctx.fillRect(width - 2, 0, 2, H);
  }, [bars, version, width]);

  const shares = useMemo(() => {
    const counts: Record<RegimeName, number> = { calm: 0, anxiety: 0, panic: 0, euphoria: 0 };
    for (const b of bars) counts[b.regime] += 1;
    return counts;
  }, [bars, version]);

  const n = bars.length;
  const hovered = hover ? bars[hover.i] : undefined;
  const first = bars[0];
  const last = bars[n - 1];

  return (
    <figure className="ribbon">
      <figcaption className="ribbon-head">
        <span className="ribbon-title">Regime History Strip</span>
        <span className="ribbon-span num">{n ? `${n.toLocaleString("en-US")} bars` : "awaiting bars"}</span>
      </figcaption>
      <div
        ref={wrapRef}
        className="ribbon-track"
        onMouseMove={(e) => {
          if (!n || !width) return;
          const rect = e.currentTarget.getBoundingClientRect();
          const x = Math.min(width - 1, Math.max(0, e.clientX - rect.left));
          setHover({ x, i: Math.min(n - 1, Math.floor((x / width) * n)) });
        }}
        onMouseLeave={() => setHover(null)}
      >
        <div className="ribbon-clip">
          <canvas
            ref={canvasRef}
            className="ribbon-canvas"
            style={{ width: `${width}px`, height: `${H}px` }}
            role="img"
            aria-label={`Regime history over the last ${n} bars: ${REGIMES.map(
              (r) => `${r} ${n ? Math.round((shares[r] / n) * 100) : 0}%`,
            ).join(", ")}`}
          />
        </div>
        {hover && hovered ? (
          <div
            className="ribbon-tip"
            style={{ left: `${hover.x}px` }}
            data-edge={hover.x > width - 120 ? "right" : hover.x < 120 ? "left" : undefined}
          >
            <span className="num">{fmtEtStamp(hovered.ts)} ET</span>
            <span className="ribbon-tip-regime" style={{ color: REGIME_COLOR[hovered.regime] }}>
              {hovered.regime}
            </span>
            {hovered.structural_stress ? <span className="ribbon-tip-stress">stress</span> : null}
          </div>
        ) : null}
      </div>
      <div className="ribbon-axis num" aria-hidden="true">
        <span>{first ? fmtEtStamp(first.ts) : "—"}</span>
        <span>{last ? `${fmtEtStamp(last.ts)} · now` : "—"}</span>
      </div>
      <ul className="ribbon-legend">
        {REGIMES.map((r) => (
          <li key={r}>
            <i style={{ background: REGIME_COLOR[r] }} aria-hidden="true" />
            <span className="ribbon-legend-name">{r}</span>
            <span className="num">{n ? `${Math.round((shares[r] / n) * 100)}%` : "—"}</span>
          </li>
        ))}
        <li className="ribbon-legend-stress">
          <i aria-hidden="true" />
          <span className="ribbon-legend-name">stress</span>
        </li>
      </ul>
    </figure>
  );
}

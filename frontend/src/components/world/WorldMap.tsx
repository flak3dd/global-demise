import { useEffect, useMemo, useRef, useState } from "react";
import type { ConflictView, RegimeName } from "../../api/types";
import { REGIME_COLOR, REGIME_LABEL } from "../../lib/domain";
import { shortName, statusColor } from "../../lib/geo";
import { COUNTRIES, GRATICULE, PROJ, WORLD_H, WORLD_W } from "../../lib/worldGeo";

/** Natural Earth I forward projection (same constants as d3-geo), into the static basemap's SVG space. */
function project(lon: number, lat: number): [number, number] {
  const l = (lon * Math.PI) / 180;
  const p = (lat * Math.PI) / 180;
  const p2 = p * p;
  const p4 = p2 * p2;
  const x = l * (0.8707 - 0.131979 * p2 + p4 * (-0.013791 + p4 * (0.003971 * p2 - 0.001529 * p4)));
  const y = p * (1.007226 + p2 * (0.015085 + p4 * (-0.044475 + 0.028874 * p2 - 0.005916 * p4)));
  return [PROJ.tx + PROJ.scale * x, PROJ.ty - PROJ.scale * y];
}

type Box = [number, number, number, number];
const FULL: Box = [0, 0, WORLD_W, WORLD_H];
const ASPECT = WORLD_W / WORLD_H;

export interface MapMarker {
  c: ConflictView;
  x: number;
  y: number;
  /** Live worst regime across this conflict's exposed markets. */
  ring: RegimeName | null;
  /** In the current focus/filter set (others are dimmed). */
  lit: boolean;
  /** Exposure of the focused market (0 when focus = all). */
  focusWeight: number;
}

export function toMarkers(
  conflicts: readonly ConflictView[],
  liveRegime: (root: string) => RegimeName | undefined,
  isLit: (c: ConflictView) => boolean,
  focusRoot: string | null,
): MapMarker[] {
  const rank: Record<RegimeName, number> = { calm: 0, euphoria: 1, anxiety: 2, panic: 3 };
  const out: MapMarker[] = [];
  for (const c of conflicts) {
    if (c.lat == null || c.lon == null) continue;
    const [x, y] = project(c.lon, c.lat);
    let ring: RegimeName | null = null;
    for (const a of c.affected) {
      const g = liveRegime(a.root) ?? a.regime;
      if (ring === null || rank[g] > rank[ring]) ring = g;
    }
    out.push({ c, x, y, ring, lit: isLit(c), focusWeight: focusRoot ? (c.exposure[focusRoot] ?? 0) : 0 });
  }
  // Draw dimmed first, then lit (smaller on top so big markers never hide small ones).
  return out.sort((a, b) => Number(a.lit) - Number(b.lit) || b.c.severity - a.c.severity);
}

interface LabelSlot {
  /** Offset in screen-normalized units (multiplied by `scale` after adding outerR). */
  ox: number;
  oy: number;
  anchor: "start" | "end";
  leader: boolean;
}

interface PlacedLabel {
  m: MapMarker;
  slot: LabelSlot;
}

const LABEL_SLOTS: readonly LabelSlot[] = [
  // Direct side slots (no leader line needed)
  { ox: 5, oy: 0, anchor: "start", leader: false },
  { ox: -5, oy: 0, anchor: "end", leader: false },
  // Primary diagonal callouts with leader lines
  { ox: 15, oy: -12, anchor: "start", leader: true },
  { ox: -15, oy: 12, anchor: "end", leader: true },
  { ox: -15, oy: -12, anchor: "end", leader: true },
  { ox: 15, oy: 12, anchor: "start", leader: true },
  // Extended callouts for dense regional clusters (e.g. Middle East / Levant / Caucasus)
  { ox: -28, oy: 7, anchor: "end", leader: true },
  { ox: -28, oy: -15, anchor: "end", leader: true },
  { ox: 26, oy: -22, anchor: "start", leader: true },
  { ox: 26, oy: 20, anchor: "start", leader: true },
];

function boxesOverlap(a: Box, b: Box): boolean {
  return a[0] < b[2] && a[2] > b[0] && a[1] < b[3] && a[3] > b[1];
}

function pointInBox(px: number, py: number, b: Box): boolean {
  return px >= b[0] && px <= b[2] && py >= b[1] && py <= b[3];
}

/**
 * Multi-slot collision-free label & leader-line placement:
 * - Reserves all lit marker circles (+ regime rings) as hard obstacles first
 * - Tries 10 candidate directional/callout slots per marker so clustered regions
 *   (Middle East, Levant, Caucasus) fan out cleanly without overlapping dots or text.
 */
function placeLabels(
  markers: readonly MapMarker[],
  selected: string | null,
  zoom: boolean,
  viewBox: Box,
): PlacedLabel[] {
  const scale = viewBox[2] / WORLD_W;
  const cand = markers
    .filter((m) => m.lit && (zoom || m.c.severity >= 60 || m.c.slug === selected))
    .sort((a, b) => Number(b.c.slug === selected) - Number(a.c.slug === selected) || b.c.severity - a.c.severity);

  const litMarkers = markers.filter((m) => m.lit);
  const markerObstacles = litMarkers.map((o) => {
    const or = (radius(o.c.severity) + (o.ring ? 4.4 : 2.0)) * scale;
    return { m: o, box: [o.x - or, o.y - or, o.x + or, o.y + or] as Box, r: or };
  });

  const placedBoxes: Box[] = [];
  const out: PlacedLabel[] = [];
  const margin = 4 * scale;
  const vx0 = viewBox[0] + margin;
  const vy0 = viewBox[1] + margin;
  const vx1 = viewBox[0] + viewBox[2] - margin;
  const vy1 = viewBox[1] + viewBox[3] - margin;

  for (const m of cand) {
    const outerR = (radius(m.c.severity) + (m.ring ? 3.8 : 1.4)) * scale;
    const text = shortName(m.c.name);
    const w = (text.length * 6.45 + 5) * scale;
    const h = 13.8 * scale;

    let chosen: { slot: LabelSlot; padBox: Box } | null = null;

    for (const slot of LABEL_SLOTS) {
      const signX = slot.ox >= 0 ? 1 : -1;
      const signY = slot.oy === 0 ? 0 : slot.oy > 0 ? 1 : -1;
      const tx = m.x + signX * outerR + slot.ox * scale;
      const ty = m.y + signY * (slot.oy !== 0 ? outerR * 0.55 : 0) + slot.oy * scale;

      const x0 = slot.anchor === "start" ? tx - 1 * scale : tx - w;
      const x1 = slot.anchor === "start" ? tx + w : tx + 1 * scale;
      const y0 = ty - h / 2;
      const y1 = ty + h / 2;
      const box: Box = [x0, y0, x1, y1];

      // Must fit cleanly inside active viewBox
      if (x0 < vx0 || x1 > vx1 || y0 < vy0 || y1 > vy1) continue;

      // Must not overlap any already-placed label
      if (placedBoxes.some((pb) => boxesOverlap(box, pb))) continue;

      // Must not overlap any other lit marker circle/ring
      const hitsMarker = markerObstacles.some((obs) => obs.m !== m && boxesOverlap(box, obs.box));
      if (hitsMarker) continue;

      // For leader-line callouts, verify the leader midpoint doesn't cut across another marker or label
      if (slot.leader) {
        const midX = (m.x + tx) * 0.5;
        const midY = (m.y + ty) * 0.5;
        const leaderBlocked =
          placedBoxes.some((pb) => pointInBox(midX, midY, pb)) ||
          markerObstacles.some((obs) => obs.m !== m && Math.hypot(obs.m.x - midX, obs.m.y - midY) < obs.r);
        if (leaderBlocked) continue;
      }

      chosen = {
        slot,
        padBox: [x0 - 2.5 * scale, y0 - 2 * scale, x1 + 2.5 * scale, y1 + 2 * scale],
      };
      break;
    }

    if (chosen) {
      placedBoxes.push(chosen.padBox);
      out.push({ m, slot: chosen.slot });
    }
  }

  return out;
}

const radius = (sev: number) => 4 + (Math.max(0, Math.min(100, sev)) / 100) * 10;

/** Fit the lit markers (with padding) into a viewBox of the basemap's aspect ratio. */
function fitBox(markers: readonly MapMarker[], zoom: boolean): Box {
  const lit = markers.filter((m) => m.lit);
  if (!zoom || lit.length === 0 || lit.length === markers.length) return FULL;
  let x0 = Math.min(...lit.map((m) => m.x));
  let x1 = Math.max(...lit.map((m) => m.x));
  let y0 = Math.min(...lit.map((m) => m.y));
  let y1 = Math.max(...lit.map((m) => m.y));
  const pad = 70;
  x0 -= pad;
  x1 += pad;
  y0 -= pad;
  y1 += pad;
  let w = Math.max(x1 - x0, 420);
  let h = Math.max(y1 - y0, w / ASPECT);
  w = Math.max(w, h * ASPECT);
  h = w / ASPECT;
  if (w >= WORLD_W * 0.92) return FULL;
  const cx = (x0 + x1) / 2;
  const cy = (y0 + y1) / 2;
  const bx = Math.min(Math.max(cx - w / 2, 0), WORLD_W - w);
  const by = Math.min(Math.max(cy - h / 2, 0), WORLD_H - h);
  return [bx, by, w, h];
}

function useTweenBox(target: Box): Box {
  const [box, setBox] = useState<Box>(target);
  const from = useRef<Box>(target);
  const key = target.map((v) => v.toFixed(1)).join(",");
  useEffect(() => {
    const start = performance.now();
    const a = from.current;
    let raf = 0;
    const reduce = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    const step = (t: number) => {
      const k = reduce ? 1 : Math.min(1, (t - start) / 420);
      const e = 1 - Math.pow(1 - k, 3);
      const b = a.map((v, i) => v + (target[i]! - v) * e) as Box;
      from.current = b;
      setBox(b);
      if (k < 1) raf = requestAnimationFrame(step);
    };
    raf = requestAnimationFrame(step);
    return () => cancelAnimationFrame(raf);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  return box;
}

export function WorldMap({
  markers,
  selected,
  onSelect,
  zoom,
  label,
}: {
  markers: readonly MapMarker[];
  selected: string | null;
  onSelect: (slug: string | null) => void;
  /** Zoom to the lit markers (commodity focus). */
  zoom: boolean;
  label: string;
}) {
  const target = useMemo(() => fitBox(markers, zoom), [markers, zoom]);
  const box = useTweenBox(target);
  const scale = box[2] / WORLD_W; // keep marker sizes constant on screen while zooming
  const [hover, setHover] = useState<string | null>(null);
  const hoverM = markers.find((m) => m.c.slug === hover) ?? null;
  const placedLabels = useMemo(
    () => placeLabels(markers, selected, zoom, target),
    [markers, selected, zoom, target],
  );

  return (
    <div className="wmap" data-zoomed={target !== FULL || undefined}>
      <svg
        className="wmap-svg"
        viewBox={box.join(" ")}
        role="img"
        aria-label={label}
        onClick={(e) => {
          if (e.target === e.currentTarget) onSelect(null);
        }}
      >
        <rect x={-50} y={-50} width={WORLD_W + 100} height={WORLD_H + 100} className="wmap-sea" onClick={() => onSelect(null)} />
        <path d={GRATICULE} className="wmap-grat" style={{ strokeWidth: 0.6 * scale }} />
        <g className="wmap-land" style={{ strokeWidth: 0.5 * scale }}>
          {COUNTRIES.map((c) => (
            <path key={c.id + c.n} d={c.d} />
          ))}
        </g>
        <g>
          {markers.map((m) => {
            const r = radius(m.c.severity) * scale;
            const isSel = m.c.slug === selected;
            const fill = statusColor(m.c.status);
            return (
              <g
                key={m.c.slug}
                className="wmap-m"
                data-lit={m.lit || undefined}
                data-sel={isSel || undefined}
                transform={`translate(${m.x} ${m.y})`}
                tabIndex={0}
                role="button"
                aria-label={`${m.c.name}: ${m.c.status}, severity ${Math.round(m.c.severity)}${
                  m.ring ? `, worst linked market regime ${REGIME_LABEL[m.ring]}` : ""
                }`}
                onClick={(e) => {
                  e.stopPropagation();
                  onSelect(isSel ? null : m.c.slug);
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onSelect(isSel ? null : m.c.slug);
                  }
                }}
                onMouseEnter={() => setHover(m.c.slug)}
                onMouseLeave={() => setHover((h) => (h === m.c.slug ? null : h))}
                onFocus={() => setHover(m.c.slug)}
                onBlur={() => setHover((h) => (h === m.c.slug ? null : h))}
              >
                {isSel ? <circle r={r + 7 * scale} className="wmap-sel" style={{ strokeWidth: 1.5 * scale }} /> : null}
                {m.ring ? (
                  <circle
                    r={r + 2.6 * scale}
                    fill="none"
                    stroke={REGIME_COLOR[m.ring]}
                    style={{ strokeWidth: 2.2 * scale }}
                    className="wmap-ring"
                  />
                ) : null}
                <circle r={r} fill={fill} className="wmap-dot" style={{ strokeWidth: 1 * scale }} />
              </g>
            );
          })}
        </g>
        {/* Top callout & label layer rendered above all marker circles */}
        <g className="wmap-labels" aria-hidden="true">
          {placedLabels.map(({ m, slot }) => {
            const outerR = (radius(m.c.severity) + (m.ring ? 3.8 : 1.4)) * scale;
            const signX = slot.ox >= 0 ? 1 : -1;
            const signY = slot.oy === 0 ? 0 : slot.oy > 0 ? 1 : -1;
            const tx = m.x + signX * outerR + slot.ox * scale;
            const ty = m.y + signY * (slot.oy !== 0 ? outerR * 0.55 : 0) + slot.oy * scale;

            let leaderPath: string | null = null;
            if (slot.leader) {
              const tickLen = 4.5 * scale;
              const endX = slot.anchor === "start" ? tx - 2 * scale : tx + 2 * scale;
              const elbowX = slot.anchor === "start" ? endX - tickLen : endX + tickLen;
              const elbowY = ty;
              const dxE = elbowX - m.x;
              const dyE = elbowY - m.y;
              const distE = Math.hypot(dxE, dyE) || 1;
              const startX = m.x + (dxE / distE) * (outerR + 1.2 * scale);
              const startY = m.y + (dyE / distE) * (outerR + 1.2 * scale);
              leaderPath = `M${startX.toFixed(1)},${startY.toFixed(1)}L${elbowX.toFixed(1)},${elbowY.toFixed(1)}L${endX.toFixed(1)},${ty.toFixed(1)}`;
            }

            return (
              <g key={`lbl-${m.c.slug}`} className="wmap-callout">
                {leaderPath ? (
                  <path d={leaderPath} className="wmap-leader" style={{ strokeWidth: 0.9 * scale }} />
                ) : null}
                <text
                  className="wmap-lbl"
                  x={tx}
                  y={ty + 3.5 * scale}
                  textAnchor={slot.anchor}
                  style={{ fontSize: 10.5 * scale, strokeWidth: 3 * scale }}
                >
                  {shortName(m.c.name)}
                </text>
              </g>
            );
          })}
        </g>
      </svg>
      {hoverM ? (
        <div
          className="wmap-tip"
          style={{
            left: `${((hoverM.x - box[0]) / box[2]) * 100}%`,
            top: `${((hoverM.y - box[1]) / box[3]) * 100}%`,
          }}
          role="tooltip"
        >
          <strong>{hoverM.c.name}</strong>
          <span>
            <i className="dot" style={{ background: statusColor(hoverM.c.status) }} /> {hoverM.c.status || "n/a"} · impact{" "}
            {hoverM.c.us_impact || "n/a"} · severity {Math.round(hoverM.c.severity)}
          </span>
          <span className="muted">
            {hoverM.c.affected.length
              ? hoverM.c.affected
                  .slice(0, 4)
                  .map((a) => a.root)
                  .join(" · ")
              : "No tracked market exposure"}
          </span>
        </div>
      ) : null}
    </div>
  );
}

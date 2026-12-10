import {
  BaselineSeries,
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  LineStyle,
  TickMarkType,
  createChart,
  createSeriesMarkers,
  type AutoscaleInfo,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type ISeriesMarkersPluginApi,
  type SeriesMarker,
  type Time,
  type UTCTimestamp,
} from "lightweight-charts";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { api } from "../api/client";
import type { BarPoint, CommoditySnapshot, OutlookView, PositionView, TradeView } from "../api/types";
import {
  NEG,
  POS,
  REGIME_COLOR,
  REGIME_LABEL,
  REGIME_PLAIN,
  hexA,
  priceDigitsForTick,
} from "../lib/domain";
import {
  fmtEpochEtDay,
  fmtEpochEtHm,
  fmtEpochEtStamp,
  fmtEtStamp,
  fmtPrice,
  fmtQty,
  fmtSigned,
  fmtSignedPctDirect,
  fmtUsd,
  signClass,
  toTime,
} from "../lib/format";
import { useActions } from "../state/actions";
import { consoleStore, type BarFeed, type ConsoleView } from "../state/store";
import { Flash } from "./Flash";
import { EmptyState, Panel } from "./Panel";
import { Tip } from "./Tip";
import { DIR_LONG, DIR_SHORT } from "../lib/labels";

interface Handles {
  chart: IChartApi;
  shade: ISeriesApi<"Histogram">;
  /** Null in clean/simple mode (no oscillator pane). */
  shadeFG: ISeriesApi<"Histogram"> | null;
  candle: ISeriesApi<"Candlestick">;
  panama: ISeriesApi<"Line"> | null;
  fear: ISeriesApi<"Line"> | null;
  greed: ISeriesApi<"Line"> | null;
  /** Null in focus mode (price + sentiment only). */
  equity: ISeriesApi<"Baseline"> | null;
  markers: ISeriesMarkersPluginApi<Time>;
  threshLines: IPriceLine[];
  posLines: IPriceLine[];
  bandLines: IPriceLine[];
  panicTopRef: { current: number };
  soft: boolean;
}

const C = {
  text: "#8490a3",
  hair: "#1e2634",
  grid: "#141a24",
  up: "#c5ccd8",
  down: "#586376",
  panama: "#60a5fa",
  fear: REGIME_COLOR.anxiety,
  greed: REGIME_COLOR.euphoria,
};
const FONT = "'JetBrains Mono Variable', ui-monospace, SFMono-Regular, Menlo, monospace";
const INITIAL_WINDOW = 360;

const shadeColor = (b: BarPoint, soft = false) =>
  hexA(REGIME_COLOR[b.regime], b.regime === "calm" ? (soft ? 0.02 : 0.045) : soft ? 0.065 : 0.12);

function seed(h: Handles, bars: readonly BarPoint[]): void {
  const candle = [];
  const panama = [];
  const shade = [];
  const shadeFG = [];
  const fear = [];
  const greed = [];
  const eq = [];
  for (const b of bars) {
    const time = toTime(b.ts);
    candle.push({ time, open: b.open, high: b.high, low: b.low, close: b.close });
    panama.push({ time, value: b.panama_close });
    const color = shadeColor(b, h.soft);
    shade.push({ time, value: 1, color });
    shadeFG.push({ time, value: 1, color });
    fear.push({ time, value: b.f_tilde });
    greed.push({ time, value: b.g_tilde });
    eq.push({ time, value: b.equity });
  }
  h.shade.setData(shade);
  h.shadeFG?.setData(shadeFG);
  h.candle.setData(candle);
  h.panama?.setData(panama);
  h.fear?.setData(fear);
  h.greed?.setData(greed);
  h.equity?.setData(eq);
}

function push(h: Handles, b: BarPoint): void {
  const time = toTime(b.ts);
  const color = shadeColor(b, h.soft);
  h.shade.update({ time, value: 1, color });
  h.shadeFG?.update({ time, value: 1, color });
  h.candle.update({ time, open: b.open, high: b.high, low: b.low, close: b.close });
  h.panama?.update({ time, value: b.panama_close });
  h.fear?.update({ time, value: b.f_tilde });
  h.greed?.update({ time, value: b.g_tilde });
  h.equity?.update({ time, value: b.equity });
}

function snap(bars: readonly BarPoint[], t: number): UTCTimestamp | null {
  let lo = 0;
  let hi = bars.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (toTime(bars[mid]!.ts) <= t) {
      found = mid;
      lo = mid + 1;
    } else hi = mid - 1;
  }
  return found < 0 ? null : toTime(bars[found]!.ts);
}

function buildMarkers(
  bars: readonly BarPoint[],
  root: string,
  trades: readonly TradeView[],
  positions: readonly PositionView[],
): SeriesMarker<Time>[] {
  if (!bars.length) return [];
  const out: SeriesMarker<Time>[] = [];
  const isLong = (side: string, qty: number) =>
    side.toUpperCase() !== "SHORT" && !side.startsWith("-") && qty >= 0;

  const entry = (ts: string, longSide: boolean, qtyAbs: number) => {
    const time = snap(bars, toTime(ts));
    if (time === null) return;
    out.push({
      time,
      position: longSide ? "belowBar" : "aboveBar",
      shape: longSide ? "arrowUp" : "arrowDown",
      color: longSide ? DIR_LONG : DIR_SHORT,
      text: longSide ? `BUY +${fmtQty(qtyAbs)}` : `SHORT -${fmtQty(qtyAbs)}`,
    });
  };

  for (const t of trades) {
    if (t.root !== root) continue;
    const qtyAbs = Math.abs(t.qty) || 1;
    const longSide = isLong(t.side, t.qty);
    entry(t.entry_ts, longSide, qtyAbs);
    const time = snap(bars, toTime(t.exit_ts));
    if (time !== null) {
      const rounded = Math.round(t.net_pnl);
      out.push({
        time,
        position: longSide ? "aboveBar" : "belowBar",
        shape: "circle",
        color: t.net_pnl >= 0 ? POS : NEG,
        text: `${rounded >= 0 ? "+$" : "-$"}${Math.abs(rounded)}`,
      });
    }
  }
  for (const p of positions) {
    if (p.root !== root) continue;
    const qtyAbs = Math.abs(p.qty) || 1;
    entry(p.opened_at, isLong(p.side, p.qty), qtyAbs);
  }
  out.sort((a, b) => (a.time as number) - (b.time as number));
  return out;
}

function findBar(bars: readonly BarPoint[], t: number): BarPoint | undefined {
  let lo = 0;
  let hi = bars.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const mt = toTime(bars[mid]!.ts);
    if (mt === t) return bars[mid];
    if (mt < t) lo = mid + 1;
    else hi = mid - 1;
  }
  return undefined;
}

function Legend({
  bar,
  commodity,
  live,
  technical,
  focus = false,
}: {
  bar: BarPoint | undefined;
  commodity: CommoditySnapshot | undefined;
  live: boolean;
  technical: boolean;
  focus?: boolean;
}) {
  if (!bar) return null;
  const tick = commodity?.tick;
  const chg = bar.open ? (bar.close - bar.open) / bar.open : 0;

  return (
    <div className="chart-legend" aria-hidden="true">
      <div className="legend-group">
        <span className="legend-time num">
          {fmtEtStamp(bar.ts)} ET{live ? <em> · live</em> : null}
        </span>
        <span className="legend-contract mono">{bar.contract} · 5m</span>
        <span className="num">
          O <b>{fmtPrice(bar.open, tick)}</b> H <b>{fmtPrice(bar.high, tick)}</b> L{" "}
          <b>{fmtPrice(bar.low, tick)}</b> C <b>{fmtPrice(bar.close, tick)}</b>
        </span>
        <span className={`num ${signClass(chg)}`}>{fmtSigned(chg * 100, 2)}%</span>
        {!focus ? (
          <span className="num legend-eq">
            Account <b>{fmtUsd(bar.equity, 0)}</b>
          </span>
        ) : null}
      </div>

      {technical || focus ? (
        <div className="legend-group">
          {technical ? (
            <span className="num legend-panama">
              Panama <b>{fmtPrice(bar.panama_close, tick)}</b>
            </span>
          ) : null}
          <span className="num legend-fear">
            Fear <b>{fmtSigned(bar.f_tilde, 2)}</b>
          </span>
          <span className="num legend-greed">
            Greed <b>{fmtSigned(bar.g_tilde, 2)}</b>
          </span>
        </div>
      ) : null}
    </div>
  );
}

function chartFontSize(): number {
  const root = parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
  return Math.round(((11 * root) / 16) * 2) / 2;
}

export function MainChart({
  view,
  variant = "simple",
  integratedHeader = false,
  title,
  headline,
  bands,
}: {
  view: ConsoleView;
  variant?: "full" | "simple" | "focus";
  /** When true on `1 · Trading`, merges the Market Header + Clean/Technical switch into the Chart Card header. */
  integratedHeader?: boolean;
  title?: string;
  headline?: ReactNode;
  bands?: OutlookView | null;
}) {
  const { run, busy } = useActions();
  const [overlayMode, setOverlayMode] = useState<"clean" | "technical">(
    variant === "full" && !integratedHeader ? "technical" : "clean",
  );

  const effectiveVariant: "full" | "simple" | "focus" =
    variant === "focus"
      ? "focus"
      : integratedHeader
        ? overlayMode === "technical"
          ? "full"
          : "simple"
        : variant;

  const simple = effectiveVariant === "simple";
  const focus = effectiveVariant === "focus";
  const technical = effectiveVariant === "full";

  const bandRange = useRef<{ lo: number; hi: number } | null>(null);
  const hostRef = useRef<HTMLDivElement>(null);
  const handles = useRef<Handles | null>(null);
  const panicTopRef = useRef<number>(2.5);
  const [resets, setResets] = useState(0);
  const [hoverBar, setHoverBar] = useState<BarPoint | undefined>(undefined);

  const commodity = view.snapshot?.commodities[view.selectedRoot];

  // ---- Create / rebuild chart when mode (`simple` vs `full` vs `focus`) changes ----
  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const chart = createChart(host, {
      autoSize: true,
      layout: {
        background: { type: ColorType.Solid, color: "transparent" },
        textColor: C.text,
        fontFamily: FONT,
        fontSize: chartFontSize(),
        attributionLogo: false,
        panes: { separatorColor: C.hair, separatorHoverColor: "#2c384e", enableResize: true },
      },
      grid: { vertLines: { color: C.grid }, horzLines: { color: C.grid } },
      // entireTextOnly: never draw a half-clipped edge tick label that bleeds into the adjacent pane's
      // axis gutter (the "83.00" over "10070.00" collision between price and account panes).
      rightPriceScale: { borderColor: C.hair, scaleMargins: { top: 0.1, bottom: 0.1 }, entireTextOnly: true },
      timeScale: {
        borderColor: C.hair,
        timeVisible: true,
        secondsVisible: false,
        rightOffset: 4,
        tickMarkFormatter: (time: Time, type: TickMarkType) => {
          if (typeof time !== "number") return null;
          if (type === TickMarkType.Year) return String(new Date(time * 1000).getUTCFullYear());
          if (type === TickMarkType.Month || type === TickMarkType.DayOfMonth) return fmtEpochEtDay(time);
          return fmtEpochEtHm(time);
        },
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: { color: "#2c384e", labelBackgroundColor: "#1b2230", style: LineStyle.Solid, width: 1 },
        horzLine: { color: "#2c384e", labelBackgroundColor: "#1b2230", style: LineStyle.Dashed, width: 1 },
      },
      localization: {
        timeFormatter: (time: Time) => (typeof time === "number" ? `${fmtEpochEtStamp(time)} ET` : String(time)),
      },
    });

    const fullRange = () => ({ priceRange: { minValue: 0, maxValue: 1 } });
    const shadeOpts = {
      priceScaleId: "",
      lastValueVisible: false,
      priceLineVisible: false,
      base: 0,
      autoscaleInfoProvider: fullRange,
    } as const;

    // Pane 0 — Price Candlesticks (+ soft regime background; Panama line only in Technical mode)
    const shade = chart.addSeries(HistogramSeries, shadeOpts, 0);
    shade.priceScale().applyOptions({ scaleMargins: { top: 0, bottom: 0 } });
    const candle = chart.addSeries(
      CandlestickSeries,
      {
        upColor: "rgba(11,13,16,0)",
        downColor: C.down,
        borderUpColor: C.up,
        borderDownColor: C.down,
        wickUpColor: C.up,
        wickDownColor: C.down,
        priceLineColor: "#586376",
        priceLineStyle: LineStyle.Dotted,
        autoscaleInfoProvider: (original: () => AutoscaleInfo | null) => {
          const r = original();
          const b = bandRange.current;
          if (!r || !r.priceRange || !b) return r;
          return {
            ...r,
            priceRange: {
              minValue: Math.min(r.priceRange.minValue, b.lo),
              maxValue: Math.max(r.priceRange.maxValue, b.hi),
            },
          };
        },
      },
      0,
    );
    const panama =
      simple || focus
        ? null
        : chart.addSeries(
            LineSeries,
            {
              color: hexA(C.panama, 0.55),
              lineWidth: 1,
              lineStyle: LineStyle.Dashed,
              title: "Panama",
              priceLineVisible: false,
              lastValueVisible: false,
              crosshairMarkerVisible: false,
            },
            0,
          );

    // Pane 1 — Fear & Greed Sentiment Oscillator (Technical / Focus modes only)
    const shadeFG = simple ? null : chart.addSeries(HistogramSeries, shadeOpts, 1);
    shadeFG?.priceScale().applyOptions({ scaleMargins: { top: 0, bottom: 0 } });
    const fear = simple
      ? null
      : chart.addSeries(
          LineSeries,
          {
            color: C.fear,
            lineWidth: 2,
            title: "Fear",
            priceLineVisible: false,
            crosshairMarkerRadius: 3,
            priceFormat: { type: "price", precision: 2, minMove: 0.01 },
            autoscaleInfoProvider: (original: () => AutoscaleInfo | null) => {
              const r = original();
              if (!r || !r.priceRange) return r;
              return {
                ...r,
                priceRange: {
                  minValue: Math.min(r.priceRange.minValue, -1.2),
                  maxValue: Math.max(r.priceRange.maxValue, panicTopRef.current + 0.25),
                },
              };
            },
          },
          1,
        );
    const greed = simple
      ? null
      : chart.addSeries(
          LineSeries,
          {
            color: C.greed,
            lineWidth: 2,
            title: "Greed",
            priceLineVisible: false,
            crosshairMarkerRadius: 3,
            priceFormat: { type: "price", precision: 2, minMove: 0.01 },
          },
          1,
        );
    fear?.createPriceLine({
      price: 0,
      color: "#1e2634",
      lineWidth: 1,
      lineStyle: LineStyle.Solid,
      axisLabelVisible: false,
      title: "",
    });

    // Account Equity Curve vs $250k starting capital
    const equity = focus
      ? null
      : chart.addSeries(
          BaselineSeries,
          {
            baseValue: { type: "price", price: 249_999.99 },
            topLineColor: POS,
            topFillColor1: hexA(POS, 0.22),
            topFillColor2: hexA(POS, 0.02),
            bottomLineColor: NEG,
            bottomFillColor1: hexA(NEG, 0.02),
            bottomFillColor2: hexA(NEG, 0.22),
            lineWidth: 1,
            title: "Account",
            priceLineVisible: false,
            priceFormat: { type: "price", precision: 0, minMove: 1 },
          },
          simple ? 1 : 2,
        );

    const panes = chart.panes();
    if (simple) {
      panes[0]?.setStretchFactor(7.6);
      panes[1]?.setStretchFactor(2.4);
    } else if (focus) {
      panes[0]?.setStretchFactor(6.6);
      panes[1]?.setStretchFactor(3.4);
    } else {
      panes[0]?.setStretchFactor(5.4);
      panes[1]?.setStretchFactor(2.5);
      panes[2]?.setStretchFactor(2.1);
    }
    // Each pane owns its own right price scale (v5): give every one generous edge margins and
    // whole-label-only edges so tick labels of neighbouring panes can never overlap.
    panes.forEach((_, i) => {
      chart.priceScale("right", i).applyOptions({
        entireTextOnly: true,
        scaleMargins: i === 0 ? { top: 0.08, bottom: 0.1 } : { top: 0.16, bottom: 0.14 },
      });
    });

    const markers = createSeriesMarkers(candle, [], { zOrder: "top" });
    const h: Handles = {
      chart,
      shade,
      shadeFG,
      candle,
      panama,
      fear,
      greed,
      equity,
      markers,
      threshLines: [],
      posLines: [],
      bandLines: [],
      panicTopRef,
      soft: simple || focus,
    };
    handles.current = h;

    let lastRoot = "";
    const applyFeed = (f: BarFeed) => {
      if (f.kind === "reset") {
        const ts = chart.timeScale();
        const rootChanged = f.root !== lastRoot;
        lastRoot = f.root;
        seed(h, f.bars);
        setHoverBar(undefined);
        if (f.bars.length) {
          const n = f.bars.length;
          if (rootChanged) {
            ts.setVisibleLogicalRange({ from: Math.max(0, n - INITIAL_WINDOW), to: n + 4 });
          } else {
            ts.scrollToRealTime();
          }
        }
        setResets((r) => r + 1);
      } else {
        push(h, f.bar);
      }
    };
    const v = consoleStore.getView();
    applyFeed({ kind: "reset", bars: v.bars, root: v.selectedRoot });
    const off = consoleStore.onBars(applyFeed);

    chart.subscribeCrosshairMove((param) => {
      if (param.time === undefined || typeof param.time !== "number") {
        setHoverBar(undefined);
        return;
      }
      setHoverBar(findBar(consoleStore.getView().bars, param.time));
    });

    let lastFs = chartFontSize();
    const ro = new ResizeObserver(() => {
      const fs = chartFontSize();
      if (fs !== lastFs) {
        lastFs = fs;
        chart.applyOptions({ layout: { fontSize: fs } });
      }
    });
    ro.observe(host);

    return () => {
      ro.disconnect();
      off();
      handles.current = null;
      chart.remove();
    };
  }, [simple, focus]);

  // ---- Update candle/panama price precision when selected commodity or mode changes ----
  const tick = commodity?.tick;
  useEffect(() => {
    const h = handles.current;
    if (!h || !tick) return;
    const precision = priceDigitsForTick(tick);
    const minMove = Number(tick.toFixed(precision)) || 0.01;
    h.candle.applyOptions({ priceFormat: { type: "price", precision, minMove } });
    h.panama?.applyOptions({ priceFormat: { type: "price", precision, minMove } });
  }, [tick, view.selectedRoot, effectiveVariant]);

  // ---- Update per-commodity quantile-remapped threshold lines (axisLabelVisible: false!) ----
  const thKey = commodity
    ? `${commodity.root}|${commodity.regime.thresholds.anx_enter}|${commodity.regime.thresholds.panic_enter_fast}|${commodity.regime.thresholds.panic_enter}|${commodity.regime.thresholds.euph_enter_g}`
    : "";
  useEffect(() => {
    const h = handles.current;
    if (!h || !commodity || !h.fear || !h.greed) return;
    const { fear, greed } = h;
    for (const l of h.threshLines) {
      try {
        fear.removePriceLine(l);
      } catch {
        /* belongs to greed */
      }
      try {
        greed.removePriceLine(l);
      } catch {
        /* belongs to fear */
      }
    }
    h.threshLines = [];

    const th = commodity.regime.thresholds;
    const anx = th.anx_enter ?? 0;
    const pFast = th.panic_enter_fast ?? 1.6;
    const pEnt = th.panic_enter ?? 2.2;
    const euphG = th.euph_enter_g ?? 0.8;
    panicTopRef.current = Math.max(2.2, pEnt);

    // axisLabelVisible: false prevents static cutoff labels from colliding on the right Y-axis
    h.threshLines.push(
      fear.createPriceLine({
        price: anx,
        color: hexA(REGIME_COLOR.anxiety, 0.65),
        lineWidth: 1,
        lineStyle: LineStyle.Dashed,
        axisLabelVisible: false,
        title: "anx",
      }),
      fear.createPriceLine({
        price: pFast,
        color: hexA(REGIME_COLOR.panic, 0.45),
        lineWidth: 1,
        lineStyle: LineStyle.Dotted,
        axisLabelVisible: false,
        title: "fast",
      }),
      fear.createPriceLine({
        price: pEnt,
        color: hexA(REGIME_COLOR.panic, 0.8),
        lineWidth: 1,
        lineStyle: LineStyle.Dashed,
        axisLabelVisible: false,
        title: "panic",
      }),
      greed.createPriceLine({
        price: euphG,
        color: hexA(REGIME_COLOR.euphoria, 0.7),
        lineWidth: 1,
        lineStyle: LineStyle.Dashed,
        axisLabelVisible: false,
        title: "euph",
      }),
    );
  }, [thKey, effectiveVariant]);

  // ---- Update active position Entry & Stop price lines on Pane 0 ------------------
  const positions = view.snapshot?.portfolio.positions;
  const activePosKey =
    positions
      ?.filter((p) => p.root === view.selectedRoot)
      .map((p) => `${p.id}|${p.entry_price}|${p.stop_price}|${p.qty}`)
      .join(",") ?? "";
  useEffect(() => {
    const h = handles.current;
    if (!h) return;
    for (const l of h.posLines) h.candle.removePriceLine(l);
    h.posLines = [];
    if (!positions) return;
    for (const p of positions) {
      if (p.root !== view.selectedRoot) continue;
      h.posLines.push(
        h.candle.createPriceLine({
          price: p.entry_price,
          color: p.side.toUpperCase() === "SHORT" || p.qty < 0 ? DIR_SHORT : DIR_LONG,
          lineWidth: 1,
          lineStyle: LineStyle.Solid,
          axisLabelVisible: true,
          title: `${p.exec_symbol} ENTRY`,
        }),
        h.candle.createPriceLine({
          price: p.stop_price,
          color: NEG,
          lineWidth: 1,
          lineStyle: LineStyle.Dashed,
          axisLabelVisible: true,
          title: "STOP",
        }),
      );
    }
  }, [activePosKey, view.selectedRoot, positions, effectiveVariant]);

  // ---- Equity baseline follows starting capital ($250,000) ------------------------
  const startEq = view.snapshot?.portfolio.starting_equity;
  useEffect(() => {
    if (startEq && handles.current) {
      handles.current.equity?.applyOptions({ baseValue: { type: "price", price: startEq - 0.01 } });
    }
  }, [startEq, effectiveVariant]);

  // ---- GROK outlook bands (optional analysis lines) -------------------------------
  const d1 = bands && bands.root === view.selectedRoot ? bands.horizons.find((x) => x.horizon === "1d") : undefined;
  const bandKey = d1 ? `${d1.lo95}|${d1.lo68}|${d1.hi68}|${d1.hi95}` : "";
  useEffect(() => {
    const h = handles.current;
    if (!h) return;
    for (const l of h.bandLines) h.candle.removePriceLine(l);
    h.bandLines = [];
    if (!d1) {
      bandRange.current = null;
      return;
    }
    bandRange.current = { lo: d1.lo95, hi: d1.hi95 };
    const mk = (price: number, lbl: string, strong: boolean) =>
      h.candle.createPriceLine({
        price,
        color: hexA("#60a5fa", strong ? 0.75 : 0.45),
        lineWidth: 1,
        lineStyle: strong ? LineStyle.Dashed : LineStyle.Dotted,
        axisLabelVisible: true,
        title: lbl,
      });
    h.bandLines.push(
      mk(d1.hi95, "1d 95%", false),
      mk(d1.hi68, "1d 68%", true),
      mk(d1.lo68, "1d 68%", true),
      mk(d1.lo95, "1d 95%", false),
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bandKey, effectiveVariant]);

  // ---- Trade markers for selected commodity ---------------------------------------
  const markerList = useMemo(
    () => buildMarkers(consoleStore.getView().bars, view.selectedRoot, view.trades, positions ?? []),
    [view.trades, activePosKey, view.selectedRoot, resets],
  );
  useEffect(() => {
    handles.current?.markers.setMarkers(markerList);
  }, [markerList, effectiveVariant]);

  const lastBar = view.bars.length ? view.bars[view.bars.length - 1] : undefined;
  const empty = view.bars.length === 0;
  const offline = view.conn !== "open";

  // Integrated Market + Chart Card Header on `1 · Trading` (eliminates stacked double headers)
  if (integratedHeader) {
    const px = commodity ? commodity.close || commodity.f1 : null;
    const busyKey = commodity ? `comm:${commodity.root}` : "comm";

    return (
      <section
        className={`panel chart-panel chart-panel-${effectiveVariant} chart-panel-integrated`}
        aria-label={commodity ? `${commodity.name} price chart` : "Market price chart"}
        data-scope="market"
        data-stale={offline || undefined}
      >
        <header className="chart-mhead">
          <div className="chart-mhead-left">
            <div className="chart-mhead-ident">
              <h1 className="chart-mhead-name">
                {commodity ? commodity.name : view.selectedRoot}
              </h1>
              {commodity ? (
                <span className="chart-mhead-sym mono">
                  {commodity.root} · {commodity.exec_symbol}
                </span>
              ) : null}
            </div>

            {commodity && px !== null ? (
              <div className="chart-mhead-quote">
                <Flash value={px} className="chart-mhead-price num">
                  {fmtPrice(px, commodity.tick)}
                </Flash>
                <Flash
                  value={commodity.change_pct}
                  epsilon={0.001}
                  className={`chart-mhead-chg ${signClass(commodity.change_pct, 0.005)}`}
                >
                  {fmtSignedPctDirect(commodity.change_pct, 2)}
                </Flash>
              </div>
            ) : null}

            {commodity ? (
              <Tip
                tip={`${REGIME_PLAIN[commodity.regime.state]} (Fear ${fmtSigned(commodity.f_tilde, 2)} · Greed ${fmtSigned(commodity.g_tilde, 2)})`}
                className="hud-tip-trigger"
              >
                <span className="rail-regime-pill" data-regime={commodity.regime.state}>
                  <i aria-hidden="true" />
                  {REGIME_LABEL[commodity.regime.state]}
                </span>
              </Tip>
            ) : null}
          </div>

          <div className="chart-mhead-right">
            {commodity ? (
              <button
                type="button"
                className={`mstrip-exec-toggle ${commodity.active_trading ? "is-exec" : "is-watch"}`}
                aria-pressed={commodity.active_trading}
                disabled={offline || busy.has(busyKey)}
                onClick={() =>
                  void run(
                    busyKey,
                    `${commodity.name} → ${commodity.active_trading ? "Watching" : "Trading"}`,
                    () => api.setCommodityActive(commodity.root, !commodity.active_trading),
                  )
                }
                title={
                  commodity.active_trading
                    ? "Trading enabled: strategy can open/adjust paper positions in this market. Click to switch to Watching."
                    : "Watching only: live quotes & signals active, paper orders paused. Click to enable Trading."
                }
              >
                <span className="mstrip-exec-dot" aria-hidden="true" />
                {commodity.active_trading ? "Trading" : "Watching"}
              </button>
            ) : null}

            <div className="tab-seg" role="group" aria-label="Chart display mode">
              <button
                type="button"
                className="tab-btn"
                aria-pressed={overlayMode === "clean"}
                onClick={() => setOverlayMode("clean")}
                title="Clean chart: Price candles, buy/sell trade markers, live entry/stop lines & account value"
              >
                Clean
              </button>
              <button
                type="button"
                className="tab-btn"
                aria-pressed={overlayMode === "technical"}
                onClick={() => setOverlayMode("technical")}
                title="Technical overlays: adds back-adjusted Panama curve & Fear/Greed oscillator pane"
              >
                Technical
              </button>
            </div>
          </div>
        </header>

        <div className="panel-body">
          <div className="chart-wrap">
            <Legend
              bar={hoverBar ?? lastBar}
              commodity={commodity}
              live={!hoverBar}
              technical={technical}
              focus={false}
            />
            <div ref={hostRef} className="chart-host" />
            {empty ? (
              <div className="chart-overlay">
                {view.conn === "closed" ? (
                  <EmptyState title="No data — engine offline">
                    5-minute bars will load automatically as soon as the connection restores.
                  </EmptyState>
                ) : view.syncing || view.switchingRoot || view.conn === "connecting" ? (
                  <EmptyState title={`Loading ${commodity?.name ?? view.selectedRoot} chart…`}>
                    Fetching 5-minute contract history.
                  </EmptyState>
                ) : (
                  <EmptyState title="Waiting for first bar">
                    Price candles appear as soon as {view.selectedRoot} publishes its initial bar.
                  </EmptyState>
                )}
              </div>
            ) : null}
            {view.syncError ? (
              <p className="chart-error" role="alert">
                History backfill failed ({view.syncError}) — displaying live stream bars only.
              </p>
            ) : null}
          </div>
        </div>
      </section>
    );
  }

  const titleStr =
    title ??
    (commodity
      ? `${commodity.name} (${commodity.held_contract})`
      : `${view.selectedRoot} Price Chart`);

  return (
    <Panel
      id="chart"
      title={titleStr}
      className={`chart-panel chart-panel-${effectiveVariant}`}
      stale={offline}
      meta={
        <span className="chart-key">
          {view.switchingRoot ? <span className="mono accent-txt">Switching…</span> : <span>5m bars</span>}
          {technical ? <span className="key key-panama">Panama</span> : null}
          {!simple ? <span className="key key-fear">Fear</span> : null}
          {!simple ? <span className="key key-greed">Greed</span> : null}
          {!focus ? <span className="key key-eq">Account</span> : null}
        </span>
      }
    >
      {headline ? <div className="chart-headline">{headline}</div> : null}
      <div className="chart-wrap">
        <Legend
          bar={hoverBar ?? lastBar}
          commodity={commodity}
          live={!hoverBar}
          technical={technical}
          focus={focus}
        />
        <div ref={hostRef} className="chart-host" />
        {empty ? (
          <div className="chart-overlay">
            <EmptyState title={`Loading ${view.selectedRoot} chart…`} />
          </div>
        ) : null}
      </div>
    </Panel>
  );
}

import {
  AreaSeries,
  BaselineSeries,
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  HistogramSeries,
  LastPriceAnimationMode,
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
import { useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api/client";
import type {
  BarPoint,
  CommoditySnapshot,
  EquityPoint,
  FillView,
  PositionView,
  RegimeName,
  TickPoint,
  TradeView,
} from "../api/types";
import {
  INFO,
  NEG,
  POS,
  REGIME_COLOR,
  REGIME_LABEL,
  REGIME_PLAIN,
  SHORT_COMMODITY_NAME,
  universeOrder,
  hexA,
  humanizeExitReason,
  priceDigitsForTick,
} from "../lib/domain";
import {
  fmtEpochEtClock,
  fmtEpochEtDay,
  fmtEpochEtHm,
  fmtEpochEtStamp,
  fmtEpochEtStampSec,
  fmtEtClock,
  fmtEtStamp,
  fmtEtStampSec,
  fmtInt,
  fmtNum,
  fmtPrice,
  fmtQty,
  fmtSigned,
  fmtSignedBps,
  fmtSignedPctDirect,
  fmtSignedUsd,
  fmtUsd,
  signClass,
  toTime,
} from "../lib/format";
import { useActions } from "../state/actions";
import { equityStore, useEquityHistory } from "../state/equity";
import { consoleStore, type BarFeed, type ConsoleView, type TickFeed } from "../state/store";
import {
  REALIZED_PNL_TIP,
  drawdownClass,
  fmtDrawdown,
  fmtVsTbill,
  pnlClass,
  portfolioMetrics,
} from "../lib/metrics";
import { DIR_LONG, DIR_SHORT } from "../lib/labels";
import { Flash } from "./Flash";
import { EmptyState } from "./Panel";
import { ScrollX } from "./ScrollX";
import { Tip } from "./Tip";

export type HeroMode = "ticks" | "candles" | "technical" | "equity";
type IntraRangeKey = "15M" | "1H" | "4H" | "1D" | "ALL";
type EqRangeKey = "1D" | "1W" | "1M" | "3M" | "ALL";

const HERO_MODES: readonly { key: HeroMode; label: string; tip: string }[] = [
  {
    key: "ticks",
    label: "Ticks",
    tip: "Live sub-bar price ticks + order execution fills (top) synchronized with Account Value $ (bottom)",
  },
  {
    key: "candles",
    label: "5m Candles",
    tip: "5-minute OHLC candles with live forming tip bar, order executions, Entry/Stop lines & Account Value $",
  },
  {
    key: "technical",
    label: "Technical",
    tip: "3-pane view: 5m Candles + Panama continuous curve, Fear/Greed sentiment oscillators & Account Value $",
  },
  {
    key: "equity",
    label: "Run Equity",
    tip: "Whole-run portfolio Account Value ($) vs T-Bill/twin benchmarks and underwater drawdown (%)",
  },
];

const INTRA_RANGES: readonly { key: IntraRangeKey; label: string; secs: number | null; tip: string }[] = [
  { key: "15M", label: "15m", secs: 15 * 60, tip: "Last 15 minutes of market activity" },
  { key: "1H", label: "1H", secs: 3_600, tip: "Last 1 hour of market activity" },
  { key: "4H", label: "4H", secs: 4 * 3_600, tip: "Last 4 hours of market activity" },
  { key: "1D", label: "1D", secs: 86_400, tip: "Last 24 hours of market activity" },
  { key: "ALL", label: "All", secs: null, tip: "Entire loaded intraday buffer" },
];

const EQ_RANGES: readonly { key: EqRangeKey; label: string; secs: number | null; tip: string }[] = [
  { key: "1D", label: "1D", secs: 86_400, tip: "Last 24 hours" },
  { key: "1W", label: "1W", secs: 7 * 86_400, tip: "Last 7 days" },
  { key: "1M", label: "1M", secs: 30 * 86_400, tip: "Last 30 days" },
  { key: "3M", label: "3M", secs: 91 * 86_400, tip: "Last 3 months" },
  { key: "ALL", label: "All", secs: null, tip: "Entire run, including the warm-up replay" },
];

/** Twin ledgers that can be overlaid in `Run Equity` mode. */
const COMPARE: readonly { id: string; label: string; color: string; tip: string }[] = [
  { id: "tbill_cash", label: "T-Bill cash", color: "#8490a3", tip: "100% cash earning the risk-free T-Bill yield (the hurdle)" },
  {
    id: "cfd_realistic",
    label: "CFD reality",
    color: "#fb7185",
    tip: "Fractional undated CFD twin — 0% T-bill yield, OTC variable spreads, 3% p.a. swap markup, 5× cap & 50% MCO",
  },
  { id: "passive_roll", label: "Passive roll", color: INFO, tip: "Equal-risk buy-and-hold commodity benchmark" },
  { id: "fractional_shadow", label: "Pure signal", color: "#c084fc", tip: "Same strategy without whole-contract rounding" },
  { id: "no_fear_twin", label: "No-fear twin", color: "#f59e0b", tip: "Carry + Trend without Fear/Mood risk scaling" },
];

const FONT = "'JetBrains Mono Variable', ui-monospace, SFMono-Regular, Menlo, monospace";
const C = {
  text: "#8490a3",
  hair: "#1e2634",
  grid: "#141a24",
  up: "#c5ccd8",
  down: "#586376",
  tickLine: "#38bdf8",
  panama: "#60a5fa",
  fear: REGIME_COLOR.anxiety,
  greed: REGIME_COLOR.euphoria,
  warm: hexA("#8490a3", 0.07),
};
const MARKER_TEXT_MAX = 36;
const MARKER_RECENT_LABELED = 24;

const PREFS_KEY = "msa.tradingHeroPrefs";
interface HeroPrefs {
  mode: HeroMode;
  intraRange: IntraRangeKey;
  eqRange: EqRangeKey;
  compare: string[];
  showExecs: boolean;
}

function readPrefs(): HeroPrefs {
  const d: HeroPrefs = {
    mode: "ticks",
    intraRange: "4H",
    eqRange: "ALL",
    compare: ["tbill_cash"],
    showExecs: true,
  };
  try {
    const raw = JSON.parse(localStorage.getItem(PREFS_KEY) ?? "null") as Partial<HeroPrefs> | null;
    if (!raw) return d;
    return {
      mode: HERO_MODES.some((m) => m.key === raw.mode) ? (raw.mode as HeroMode) : d.mode,
      intraRange: INTRA_RANGES.some((r) => r.key === raw.intraRange) ? (raw.intraRange as IntraRangeKey) : d.intraRange,
      eqRange: EQ_RANGES.some((r) => r.key === raw.eqRange) ? (raw.eqRange as EqRangeKey) : d.eqRange,
      compare: Array.isArray(raw.compare) ? raw.compare.filter((id) => COMPARE.some((c) => c.id === id)) : d.compare,
      showExecs: typeof raw.showExecs === "boolean" ? raw.showExecs : d.showExecs,
    };
  } catch {
    return d;
  }
}

function writePrefs(p: HeroPrefs): void {
  try {
    localStorage.setItem(PREFS_KEY, JSON.stringify(p));
  } catch {
    /* storage unavailable */
  }
}

export interface FillDescriptor {
  verb: "BUY" | "SHORT" | "ADD" | "TRIM" | "EXIT" | "COVER" | "STOP" | "ROLL";
  isBuyOrder: boolean;
  isRoll: boolean;
  isClosing: boolean;
  absQty: number;
  signedQtyLabel: string;
  color: string;
  shortText: string;
  ticketText: string;
}

/** Human-readable trader classification for an individual order fill. */
export function describeFill(f: FillView, tick?: number): FillDescriptor {
  const sideUp = f.side.toUpperCase();
  const reasonLow = f.reason.toLowerCase();
  const isRoll = sideUp === "ROLL" || reasonLow === "roll";
  const absQty = Math.abs(f.qty) || 1;
  if (isRoll) {
    return {
      verb: "ROLL",
      isBuyOrder: f.qty >= 0,
      isRoll: true,
      isClosing: false,
      absQty,
      signedQtyLabel: `↻${fmtQty(absQty)}`,
      color: INFO,
      shortText: `ROLL ${fmtQty(absQty)} @ ${fmtPrice(f.price, tick)}`,
      ticketText: `ROLL ${fmtQty(absQty)} ${f.contract || f.exec_symbol} @ ${fmtPrice(f.price, tick)}`,
    };
  }

  const isBuyOrder = f.qty > 0 || (f.qty === 0 && sideUp === "BUY");
  const prevQty = f.pos_qty_after - f.qty;
  let verb: FillDescriptor["verb"];
  let isClosing = false;

  if (f.pos_qty_after === 0 && prevQty !== 0) {
    isClosing = true;
    if (reasonLow.includes("stop")) verb = "STOP";
    else if (prevQty < 0) verb = "COVER";
    else verb = "EXIT";
  } else if (prevQty === 0 || prevQty * f.pos_qty_after < 0) {
    verb = f.pos_qty_after > 0 ? "BUY" : "SHORT";
  } else if (Math.abs(f.pos_qty_after) > Math.abs(prevQty)) {
    verb = "ADD";
  } else {
    isClosing = true;
    verb = "TRIM";
  }

  const signedQtyLabel = `${isBuyOrder ? "+" : "−"}${fmtQty(absQty)}`;
  const color = isBuyOrder ? POS : NEG;
  const pnlPart =
    isClosing && Math.abs(f.realized_pnl) >= 0.5 ? ` (${fmtSignedUsd(f.realized_pnl, 0)})` : "";
  const shortText = `${verb} ${signedQtyLabel} @ ${fmtPrice(f.price, tick)}${pnlPart}`;
  const rawReason = humanizeExitReason(f.reason);
  const cleanReason = rawReason === "Daily Settlement" ? "Settlement" : rawReason;
  const reasonPart =
    f.reason && f.reason !== "entry" && f.reason !== "open_position" ? ` · ${cleanReason}` : "";
  const feePart = f.commission > 0.005 ? ` · fee ${fmtUsd(f.commission, 2)}` : "";
  const fullPnlPart =
    isClosing && Math.abs(f.realized_pnl) >= 0.01 ? ` · P&L ${fmtSignedUsd(f.realized_pnl, 2)}` : "";
  const ticketText = `${verb} ${signedQtyLabel} ${f.contract || f.exec_symbol} @ ${fmtPrice(f.price, tick)}${fullPnlPart}${feePart}${reasonPart}`;

  return {
    verb,
    isBuyOrder,
    isRoll: false,
    isClosing,
    absQty,
    signedQtyLabel,
    color,
    shortText,
    ticketText,
  };
}

interface CandleRow {
  time: UTCTimestamp;
  contract: string;
  open: number;
  high: number;
  low: number;
  close: number;
  panama_close: number;
  f_tilde: number;
  g_tilde: number;
  equity: number;
  regime: RegimeName;
  forming: boolean;
}

interface Handles {
  mode: HeroMode;
  chart: IChartApi;
  shade: ISeriesApi<"Histogram"> | null;
  shadeFG: ISeriesApi<"Histogram"> | null;
  tickPrice: ISeriesApi<"Area"> | null;
  candle: ISeriesApi<"Candlestick"> | null;
  panama: ISeriesApi<"Line"> | null;
  fear: ISeriesApi<"Line"> | null;
  greed: ISeriesApi<"Line"> | null;
  equity: ISeriesApi<"Baseline">;
  dd: ISeriesApi<"Baseline"> | null;
  warm: ISeriesApi<"Histogram"> | null;
  ledgers: Record<string, ISeriesApi<"Line">>;
  markers: ISeriesMarkersPluginApi<Time>;
  threshLines: IPriceLine[];
  posLines: IPriceLine[];
  seriesTimes: number[];
  candleRows: Map<number, CandleRow>;
  tickRows: Map<number, TickPoint>;
  lastTime: number;
}

type HoverInfo =
  | {
      kind: "tick";
      time: number;
      tickPt: TickPoint;
      regime: RegimeName | null;
      fills: readonly FillView[];
    }
  | {
      kind: "candle";
      time: number;
      row: CandleRow;
      fills: readonly FillView[];
    }
  | {
      kind: "equity";
      p: EquityPoint;
      dd: number;
    };

function chartFontSize(): number {
  const root = parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
  return Math.round(((11 * root) / 16) * 2) / 2;
}

const shadeColor = (regime: RegimeName, soft = true) =>
  hexA(REGIME_COLOR[regime], regime === "calm" ? (soft ? 0.018 : 0.04) : soft ? 0.06 : 0.11);

/** Index of last element in sorted ascending `times` with `times[i] <= t` (-1 if none). */
function floorNumIdx(times: readonly number[], t: number): number {
  let lo = 0;
  let hi = times.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if ((times[mid] ?? Infinity) <= t) {
      found = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return found;
}

function floorBar(bars: readonly BarPoint[], t: number): BarPoint | undefined {
  let lo = 0;
  let hi = bars.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const b = bars[mid];
    if (b && toTime(b.ts) <= t) {
      found = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return found >= 0 ? bars[found] : undefined;
}

function floorEqIdx(pts: readonly EquityPoint[], t: number): number {
  let lo = 0;
  let hi = pts.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const p = pts[mid];
    if (p && toTime(p.ts) <= t) {
      found = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return found;
}

/**
 * Combines finalized 5m bars with live sub-bar ticks to keep the rightmost 5m candle
 * breathing in real time without generating phantom weekend bars.
 */
function buildCandleRows(
  bars: readonly BarPoint[],
  ticks: readonly TickPoint[],
  isLiveFeed: boolean,
): CandleRow[] {
  const out: CandleRow[] = [];
  for (const b of bars) {
    const time = toTime(b.ts);
    if (!Number.isFinite(time)) continue;
    if (out.length && out[out.length - 1]!.time === time) {
      out[out.length - 1] = {
        time,
        contract: b.contract,
        open: b.open,
        high: b.high,
        low: b.low,
        close: b.close,
        panama_close: b.panama_close,
        f_tilde: b.f_tilde,
        g_tilde: b.g_tilde,
        equity: b.equity,
        regime: b.regime,
        forming: false,
      };
    } else if (!out.length || time > out[out.length - 1]!.time) {
      out.push({
        time,
        contract: b.contract,
        open: b.open,
        high: b.high,
        low: b.low,
        close: b.close,
        panama_close: b.panama_close,
        f_tilde: b.f_tilde,
        g_tilde: b.g_tilde,
        equity: b.equity,
        regime: b.regime,
        forming: false,
      });
    }
  }

  if (!out.length || !ticks.length) return out;
  const baseBar = out[out.length - 1]!;
  const lastBarSec = baseBar.time as number;
  const panamaSpread = baseBar.panama_close - baseBar.close;

  for (const tp of ticks) {
    const tSec = toTime(tp.ts) as number;
    if (!Number.isFinite(tSec)) continue;
    if (isLiveFeed ? tSec < lastBarSec : tSec <= lastBarSec) continue;

    const bucketSec = isLiveFeed
      ? lastBarSec + Math.floor((tSec - lastBarSec) / 300) * 300
      : lastBarSec + Math.ceil((tSec - lastBarSec) / 300) * 300;
    const bucketTime = bucketSec as UTCTimestamp;
    const tip = out[out.length - 1]!;

    if (bucketSec === (tip.time as number)) {
      tip.high = Math.max(tip.high, tp.price);
      tip.low = Math.min(tip.low, tp.price);
      tip.close = tp.price;
      tip.panama_close = tp.price + panamaSpread;
      tip.equity = tp.equity;
      if (bucketSec > lastBarSec) tip.forming = true;
    } else if (bucketSec > (tip.time as number)) {
      const openPx = tip.close;
      out.push({
        time: bucketTime,
        contract: tp.contract || tip.contract,
        open: openPx,
        high: Math.max(openPx, tp.price),
        low: Math.min(openPx, tp.price),
        close: tp.price,
        panama_close: tp.price + panamaSpread,
        f_tilde: tip.f_tilde,
        g_tilde: tip.g_tilde,
        equity: tp.equity,
        regime: tip.regime,
        forming: true,
      });
    }
  }
  return out;
}

function fitTimesRange(chart: IChartApi, times: readonly number[], secs: number | null): void {
  if (!times.length) return;
  const ts = chart.timeScale();
  if (secs === null) {
    ts.fitContent();
    return;
  }
  const last = times[times.length - 1]!;
  let startIdx = Math.max(0, floorNumIdx(times, last - secs - 1) + 1);
  // Guarantee at least 24 points in view across weekend/overnight session boundaries.
  const minVisible = Math.min(times.length, 24);
  if (times.length - startIdx < minVisible) {
    startIdx = Math.max(0, times.length - minVisible);
  }
  ts.setVisibleLogicalRange({ from: startIdx, to: times.length - 1 + 4 });
}

function buildPriceFillMarkers(
  times: readonly number[],
  fills: readonly FillView[],
  heldContract: string | undefined,
  tick: number | undefined,
  showExecs: boolean,
  pinToPrice: boolean,
): { markers: SeriesMarker<Time>[]; byTime: Map<number, FillView[]> } {
  const byTime = new Map<number, FillView[]>();
  if (!times.length || !fills.length) return { markers: [], byTime };

  const firstTime = times[0]!;
  const snapped: { time: UTCTimestamp; fill: FillView; desc: FillDescriptor }[] = [];

  for (const f of fills) {
    const fSec = toTime(f.ts) as number;
    if (!Number.isFinite(fSec) || fSec < firstTime - 300) continue;
    const idx = fSec < firstTime ? 0 : floorNumIdx(times, fSec);
    if (idx < 0) continue;
    const snappedSec = times[idx]!;
    const bucket = byTime.get(snappedSec);
    if (bucket) bucket.push(f);
    else byTime.set(snappedSec, [f]);
    snapped.push({ time: snappedSec as UTCTimestamp, fill: f, desc: describeFill(f, tick) });
  }

  if (!showExecs || !snapped.length) return { markers: [], byTime };

  // Group fills landing on the same timestamp + visual lane so labels never stack on top of each other.
  type GroupKey = string;
  const groups = new Map<
    GroupKey,
    {
      time: UTCTimestamp;
      lane: "buy" | "sell" | "roll";
      items: { fill: FillView; desc: FillDescriptor }[];
      latestIdx: number;
    }
  >();

  snapped.forEach((entry, idx) => {
    const lane: "buy" | "sell" | "roll" = entry.desc.isRoll
      ? "roll"
      : entry.desc.isBuyOrder
        ? "buy"
        : "sell";
    const k = `${entry.time}|${lane}`;
    const existing = groups.get(k);
    if (existing) {
      existing.items.push({ fill: entry.fill, desc: entry.desc });
      existing.latestIdx = idx;
    } else {
      groups.set(k, {
        time: entry.time,
        lane,
        items: [{ fill: entry.fill, desc: entry.desc }],
        latestIdx: idx,
      });
    }
  });

  const labelCutoff = snapped.length > MARKER_TEXT_MAX ? snapped.length - MARKER_RECENT_LABELED : 0;
  const out: SeriesMarker<Time>[] = [];

  for (const g of groups.values()) {
    const last = g.items[g.items.length - 1]!;
    const showText = g.latestIdx >= labelCutoff;
    const combinedText = !showText
      ? ""
      : g.items.length === 1
        ? last.desc.shortText
        : `${g.items.length}× ${last.desc.shortText}`;

    const sameContract =
      pinToPrice &&
      g.lane !== "roll" &&
      Number.isFinite(last.fill.price) &&
      (!heldContract || !last.fill.contract || last.fill.contract === heldContract);

    if (g.lane === "roll") {
      out.push({
        time: g.time,
        position: "aboveBar",
        shape: "square",
        color: INFO,
        size: 0.9,
        text: combinedText,
      });
    } else if (sameContract) {
      out.push({
        time: g.time,
        position: g.lane === "buy" ? "atPriceBottom" : "atPriceTop",
        price: last.fill.price,
        shape: g.lane === "buy" ? "arrowUp" : "arrowDown",
        color: g.lane === "buy" ? DIR_LONG : DIR_SHORT,
        size: 1.15,
        text: combinedText,
      });
    } else {
      out.push({
        time: g.time,
        position: g.lane === "buy" ? "belowBar" : "aboveBar",
        shape: g.lane === "buy" ? "arrowUp" : "arrowDown",
        color: g.lane === "buy" ? DIR_LONG : DIR_SHORT,
        size: 1.1,
        text: combinedText,
      });
    }
  }

  out.sort((a, b) => (a.time as number) - (b.time as number));
  return { markers: out, byTime };
}

type ExitAgg = { pnl: number; n: number };

function tradeExits(pts: readonly EquityPoint[], trades: readonly TradeView[]): Map<number, ExitAgg> {
  const byTime = new Map<number, ExitAgg>();
  if (!pts.length) return byTime;
  for (const t of trades) {
    const i = floorEqIdx(pts, toTime(t.exit_ts));
    if (i < 0) continue;
    const p = pts[i]!;
    const time = toTime(p.ts);
    const agg = byTime.get(time) ?? { pnl: 0, n: 0 };
    agg.pnl += t.net_pnl;
    agg.n += 1;
    byTime.set(time, agg);
  }
  return byTime;
}

const exitLabel = ({ pnl, n }: ExitAgg) => {
  const usd = `${pnl >= 0 ? "+" : "−"}$${fmtInt(Math.abs(pnl))}`;
  return n > 1 ? `${n}× ${usd}` : usd;
};

function buildRunEquityMarkers(
  pts: readonly EquityPoint[],
  exits: ReadonlyMap<number, ExitAgg>,
  showTrades: boolean,
  liveSinceT: number | null,
): SeriesMarker<Time>[] {
  if (!pts.length) return [];
  const out: SeriesMarker<Time>[] = [];
  const liveIdx = liveSinceT !== null ? floorEqIdx(pts, liveSinceT) : -1;
  const liveT = liveIdx >= 0 ? toTime(pts[liveIdx]!.ts) : null;
  const tradePos = new Map<number, "aboveBar" | "belowBar">();
  if (showTrades) {
    let liveCount = 0;
    for (const time of exits.keys()) if (liveT === null || time > liveT) liveCount += 1;
    const liveText = liveCount <= 60;
    for (const [time, agg] of exits) {
      const win = agg.pnl >= 0;
      const isLive = liveT === null || time > liveT;
      tradePos.set(time, win ? "aboveBar" : "belowBar");
      out.push({
        time: time as UTCTimestamp,
        position: win ? "aboveBar" : "belowBar",
        shape: "circle",
        color: isLive ? (win ? POS : NEG) : hexA(win ? POS : NEG, 0.7),
        size: 0.65,
        text: isLive && liveText ? exitLabel(agg) : "",
      });
    }
  }
  if (liveT !== null) {
    const below = tradePos.get(liveT) !== "belowBar";
    out.push({
      time: liveT as UTCTimestamp,
      position: below ? "belowBar" : "aboveBar",
      shape: below ? "arrowUp" : "arrowDown",
      color: INFO,
      size: 1.2,
    });
  }
  out.sort((a, b) => (a.time as number) - (b.time as number));
  return out;
}

export function EquityHistoryChart({ view }: { view: ConsoleView }) {
  const eq = useEquityHistory(view);
  const { run, busy } = useActions();

  const hostRef = useRef<HTMLDivElement>(null);
  const handles = useRef<Handles | null>(null);
  const eqApplied = useRef<{ reset: number; len: number; peaks: number[] }>({ reset: -1, len: 0, peaks: [] });
  const panicTopRef = useRef<number>(2.5);
  const posLevelRangeRef = useRef<{ entry: number; stop: number } | null>(null);

  const [mode, setMode] = useState<HeroMode>(() => readPrefs().mode);
  const [intraRange, setIntraRange] = useState<IntraRangeKey>(() => readPrefs().intraRange);
  const [eqRange, setEqRange] = useState<EqRangeKey>(() => readPrefs().eqRange);
  const [compare, setCompare] = useState<ReadonlySet<string>>(() => new Set(readPrefs().compare));
  const [showExecs, setShowExecs] = useState<boolean>(() => readPrefs().showExecs);
  const [seedSeq, setSeedSeq] = useState(0);
  const [hover, setHover] = useState<HoverInfo | null>(null);

  const intraRangeRef = useRef(intraRange);
  intraRangeRef.current = intraRange;
  const eqRangeRef = useRef(eqRange);
  eqRangeRef.current = eqRange;
  const fillsByTimeRef = useRef<Map<number, FillView[]>>(new Map());

  useEffect(() => {
    writePrefs({
      mode,
      intraRange,
      eqRange,
      compare: [...compare],
      showExecs,
    });
  }, [mode, intraRange, eqRange, compare, showExecs]);

  const snap = view.snapshot;
  const portfolio = snap?.portfolio;
  const commodities = snap?.commodities;
  const commodity: CommoditySnapshot | undefined = commodities?.[view.selectedRoot];
  const isLiveFeed = snap?.engine.feed === "live";
  const engineRunning = snap?.engine.status === "running";
  const startEq = eq.startingEquity ?? portfolio?.starting_equity ?? 250_000;
  const liveSinceT = eq.liveSince ? toTime(eq.liveSince) : null;

  // Keep active position price levels available to Pane 0 autoscale so Entry/Stop lines stay visible when nearby.
  const selectedPositions = useMemo(
    () => (portfolio?.positions ?? []).filter((p) => p.root === view.selectedRoot),
    [portfolio?.positions, view.selectedRoot],
  );
  const primaryPos: PositionView | undefined = selectedPositions[0];
  posLevelRangeRef.current = primaryPos
    ? { entry: primaryPos.entry_price, stop: primaryPos.stop_price }
    : null;

  const fillsForRoot = useMemo(
    () => view.fills.filter((f) => f.root === view.selectedRoot),
    [view.fills, view.selectedRoot],
  );

  // ---- Build / rebuild chart whenever `mode` changes --------------------------------------
  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    setHover(null);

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
      // axis gutter (the "46.625" over "10070.00" collision between price and account panes).
      rightPriceScale: { borderColor: C.hair, scaleMargins: { top: 0.1, bottom: 0.1 }, entireTextOnly: true },
      timeScale: {
        borderColor: C.hair,
        timeVisible: true,
        secondsVisible: mode === "ticks",
        rightOffset: 4,
        tickMarkFormatter: (time: Time, type: TickMarkType) => {
          if (typeof time !== "number") return null;
          if (type === TickMarkType.Year) return String(new Date(time * 1000).getUTCFullYear());
          if (type === TickMarkType.Month || type === TickMarkType.DayOfMonth) return fmtEpochEtDay(time);
          if (type === TickMarkType.TimeWithSeconds) return fmtEpochEtClock(time);
          return fmtEpochEtHm(time);
        },
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: { color: "#2c384e", labelBackgroundColor: "#1b2230", style: LineStyle.Solid, width: 1 },
        horzLine: { color: "#2c384e", labelBackgroundColor: "#1b2230", style: LineStyle.Dashed, width: 1 },
      },
      localization: {
        timeFormatter: (time: Time) => {
          if (typeof time !== "number") return String(time);
          return mode === "ticks" ? `${fmtEpochEtStampSec(time)} ET` : `${fmtEpochEtStamp(time)} ET`;
        },
      },
    });

    const fullUnitRange = () => ({ priceRange: { minValue: 0, maxValue: 1 } });
    const shadeOpts = {
      priceScaleId: "",
      lastValueVisible: false,
      priceLineVisible: false,
      base: 0,
      autoscaleInfoProvider: fullUnitRange,
    } as const;

    // Autoscale helper that gently expands Pane 0 to keep nearby Entry/Stop lines in frame (within 10% of price).
    const withPosLevelsAutoscale = (original: () => AutoscaleInfo | null): AutoscaleInfo | null => {
      const r = original();
      const lvl = posLevelRangeRef.current;
      if (!r || !r.priceRange || !lvl) return r;
      let { minValue, maxValue } = r.priceRange;
      const mid = (minValue + maxValue) / 2 || lvl.entry;
      const maxReach = Math.abs(mid) * 0.1;
      if (Math.abs(lvl.entry - mid) <= maxReach) {
        minValue = Math.min(minValue, lvl.entry);
        maxValue = Math.max(maxValue, lvl.entry);
      }
      if (lvl.stop > 0 && Math.abs(lvl.stop - mid) <= maxReach) {
        minValue = Math.min(minValue, lvl.stop);
        maxValue = Math.max(maxValue, lvl.stop);
      }
      const pad = (maxValue - minValue) * 0.04;
      return { ...r, priceRange: { minValue: minValue - pad, maxValue: maxValue + pad } };
    };

    let shade: ISeriesApi<"Histogram"> | null = null;
    let shadeFG: ISeriesApi<"Histogram"> | null = null;
    let tickPrice: ISeriesApi<"Area"> | null = null;
    let candle: ISeriesApi<"Candlestick"> | null = null;
    let panama: ISeriesApi<"Line"> | null = null;
    let fear: ISeriesApi<"Line"> | null = null;
    let greed: ISeriesApi<"Line"> | null = null;
    let equity: ISeriesApi<"Baseline">;
    let dd: ISeriesApi<"Baseline"> | null = null;
    let warm: ISeriesApi<"Histogram"> | null = null;
    const ledgers: Record<string, ISeriesApi<"Line">> = {};
    let markers: ISeriesMarkersPluginApi<Time>;

    if (mode === "equity") {
      warm = chart.addSeries(HistogramSeries, shadeOpts, 0);
      warm.priceScale().applyOptions({ scaleMargins: { top: 0, bottom: 0 } });
      for (const c of COMPARE) {
        ledgers[c.id] = chart.addSeries(
          LineSeries,
          {
            color: hexA(c.color, 0.82),
            lineWidth: 1,
            lineStyle: c.id === "tbill_cash" || c.id === "cfd_realistic" ? LineStyle.Dashed : LineStyle.Solid,
            priceLineVisible: false,
            lastValueVisible: false,
            crosshairMarkerVisible: false,
            visible: compare.has(c.id),
            priceFormat: { type: "price", precision: 2, minMove: 0.01 },
          },
          0,
        );
      }
      equity = chart.addSeries(
        BaselineSeries,
        {
          baseValue: { type: "price", price: startEq - 0.01 },
          topLineColor: POS,
          topFillColor1: hexA(POS, 0.26),
          topFillColor2: hexA(POS, 0.03),
          bottomLineColor: NEG,
          bottomFillColor1: hexA(NEG, 0.03),
          bottomFillColor2: hexA(NEG, 0.26),
          lineWidth: 2,
          title: "Account",
          priceLineVisible: true,
          priceLineStyle: LineStyle.Dotted,
          priceFormat: { type: "price", precision: 2, minMove: 0.01 },
        },
        0,
      );
      dd = chart.addSeries(
        BaselineSeries,
        {
          baseValue: { type: "price", price: 0 },
          topLineColor: "rgba(0,0,0,0)",
          topFillColor1: "rgba(0,0,0,0)",
          topFillColor2: "rgba(0,0,0,0)",
          bottomLineColor: hexA(NEG, 0.9),
          bottomFillColor1: hexA(NEG, 0.08),
          bottomFillColor2: hexA(NEG, 0.32),
          lineWidth: 1,
          title: "Drawdown",
          priceLineVisible: false,
          priceFormat: { type: "custom", formatter: (v: number) => `${fmtNum(v, 2)}%`, minMove: 0.01 },
          autoscaleInfoProvider: (original: () => AutoscaleInfo | null) => {
            const r = original();
            if (!r || !r.priceRange) return r;
            return { ...r, priceRange: { minValue: Math.min(r.priceRange.minValue, -0.5), maxValue: 0 } };
          },
        },
        1,
      );
      const panes = chart.panes();
      panes[0]?.setStretchFactor(7.4);
      panes[1]?.setStretchFactor(2.6);
      markers = createSeriesMarkers(equity, [], { zOrder: "top" });
    } else if (mode === "ticks") {
      shade = chart.addSeries(HistogramSeries, shadeOpts, 0);
      shade.priceScale().applyOptions({ scaleMargins: { top: 0, bottom: 0 } });
      tickPrice = chart.addSeries(
        AreaSeries,
        {
          lineColor: C.tickLine,
          topColor: hexA(C.tickLine, 0.22),
          bottomColor: hexA(C.tickLine, 0.01),
          lineWidth: 2,
          lastPriceAnimation: LastPriceAnimationMode.Continuous,
          priceLineVisible: true,
          priceLineColor: hexA(C.tickLine, 0.75),
          priceLineStyle: LineStyle.Dotted,
          crosshairMarkerRadius: 4,
          autoscaleInfoProvider: withPosLevelsAutoscale,
        },
        0,
      );
      equity = chart.addSeries(
        BaselineSeries,
        {
          baseValue: { type: "price", price: startEq - 0.01 },
          topLineColor: POS,
          topFillColor1: hexA(POS, 0.24),
          topFillColor2: hexA(POS, 0.02),
          bottomLineColor: NEG,
          bottomFillColor1: hexA(NEG, 0.02),
          bottomFillColor2: hexA(NEG, 0.24),
          lineWidth: 2,
          title: "Account",
          priceLineVisible: true,
          priceLineStyle: LineStyle.Dotted,
          priceFormat: { type: "price", precision: 2, minMove: 0.01 },
        },
        1,
      );
      const panes = chart.panes();
      panes[0]?.setStretchFactor(7.2);
      panes[1]?.setStretchFactor(2.8);
      markers = createSeriesMarkers(tickPrice, [], { zOrder: "top" });
    } else {
      const isTech = mode === "technical";
      shade = chart.addSeries(HistogramSeries, shadeOpts, 0);
      shade.priceScale().applyOptions({ scaleMargins: { top: 0, bottom: 0 } });
      candle = chart.addSeries(
        CandlestickSeries,
        {
          upColor: hexA(POS, 0.2),
          downColor: C.down,
          borderUpColor: POS,
          borderDownColor: C.down,
          wickUpColor: POS,
          wickDownColor: C.down,
          priceLineColor: "#586376",
          priceLineStyle: LineStyle.Dotted,
          autoscaleInfoProvider: withPosLevelsAutoscale,
        },
        0,
      );
      if (isTech) {
        panama = chart.addSeries(
          LineSeries,
          {
            color: hexA(C.panama, 0.6),
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            title: "Panama",
            priceLineVisible: false,
            lastValueVisible: false,
            crosshairMarkerVisible: false,
          },
          0,
        );
        shadeFG = chart.addSeries(HistogramSeries, shadeOpts, 1);
        shadeFG.priceScale().applyOptions({ scaleMargins: { top: 0, bottom: 0 } });
        fear = chart.addSeries(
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
        greed = chart.addSeries(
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
        fear.createPriceLine({
          price: 0,
          color: "#1e2634",
          lineWidth: 1,
          lineStyle: LineStyle.Solid,
          axisLabelVisible: false,
          title: "",
        });
      }

      equity = chart.addSeries(
        BaselineSeries,
        {
          baseValue: { type: "price", price: startEq - 0.01 },
          topLineColor: POS,
          topFillColor1: hexA(POS, 0.24),
          topFillColor2: hexA(POS, 0.02),
          bottomLineColor: NEG,
          bottomFillColor1: hexA(NEG, 0.02),
          bottomFillColor2: hexA(NEG, 0.24),
          lineWidth: 2,
          title: "Account",
          priceLineVisible: true,
          priceLineStyle: LineStyle.Dotted,
          priceFormat: { type: "price", precision: 2, minMove: 0.01 },
        },
        isTech ? 2 : 1,
      );

      const panes = chart.panes();
      if (isTech) {
        panes[0]?.setStretchFactor(5.4);
        panes[1]?.setStretchFactor(2.3);
        panes[2]?.setStretchFactor(2.3);
      } else {
        panes[0]?.setStretchFactor(7.2);
        panes[1]?.setStretchFactor(2.8);
      }
      markers = createSeriesMarkers(candle, [], { zOrder: "top" });
    }

    // Each pane owns its own right price scale (v5): generous edge margins + whole-label-only edges
    // so the bottom tick of the price pane can never overlap the top tick of the account pane.
    chart.panes().forEach((_, i) => {
      chart.priceScale("right", i).applyOptions({
        entireTextOnly: true,
        scaleMargins: i === 0 ? { top: 0.08, bottom: 0.1 } : { top: 0.16, bottom: 0.14 },
      });
    });

    const h: Handles = {
      mode,
      chart,
      shade,
      shadeFG,
      tickPrice,
      candle,
      panama,
      fear,
      greed,
      equity,
      dd,
      warm,
      ledgers,
      markers,
      threshLines: [],
      posLines: [],
      seriesTimes: [],
      candleRows: new Map(),
      tickRows: new Map(),
      lastTime: -Infinity,
    };
    handles.current = h;
    eqApplied.current = { reset: -1, len: 0, peaks: [] };

    const offs: (() => void)[] = [];

    if (mode === "ticks") {
      let seededRoot = "";
      const seedTicks = (ticks: readonly TickPoint[], root: string) => {
        const bars = consoleStore.getView().bars;
        const priceData: { time: UTCTimestamp; value: number }[] = [];
        const eqData: { time: UTCTimestamp; value: number }[] = [];
        const shadeData: { time: UTCTimestamp; value: number; color: string }[] = [];
        const times: number[] = [];
        const map = new Map<number, TickPoint>();
        let prevT = -Infinity;

        for (const tp of ticks) {
          const time = toTime(tp.ts);
          const tNum = time as number;
          if (!Number.isFinite(tNum) || tNum < prevT) continue;
          const b = floorBar(bars, tNum);
          const color = shadeColor(b?.regime ?? "calm", true);
          if (tNum === prevT && priceData.length) {
            priceData[priceData.length - 1] = { time, value: tp.price };
            eqData[eqData.length - 1] = { time, value: tp.equity };
            shadeData[shadeData.length - 1] = { time, value: 1, color };
          } else {
            priceData.push({ time, value: tp.price });
            eqData.push({ time, value: tp.equity });
            shadeData.push({ time, value: 1, color });
            times.push(tNum);
            prevT = tNum;
          }
          map.set(tNum, tp);
        }

        h.shade?.setData(shadeData);
        h.tickPrice?.setData(priceData);
        h.equity.setData(eqData);
        h.seriesTimes = times;
        h.tickRows = map;
        h.lastTime = prevT;
        setHover(null);

        const secs = INTRA_RANGES.find((r) => r.key === intraRangeRef.current)?.secs ?? null;
        if (root !== seededRoot || secs !== null) {
          seededRoot = root;
          fitTimesRange(chart, times, secs);
        } else {
          chart.timeScale().fitContent();
        }
        setSeedSeq((s) => s + 1);
      };

      const onTickFeed = (f: TickFeed) => {
        if (f.kind === "reset") {
          seedTicks(f.ticks, f.root);
          return;
        }
        const tp = f.tick;
        const time = toTime(tp.ts);
        const tNum = time as number;
        if (!Number.isFinite(tNum)) return;
        if (tNum < h.lastTime) {
          const v = consoleStore.getView();
          seedTicks(v.ticks, v.selectedRoot);
          return;
        }
        const b = floorBar(consoleStore.getView().bars, tNum);
        const color = shadeColor(b?.regime ?? "calm", true);
        h.shade?.update({ time, value: 1, color });
        h.tickPrice?.update({ time, value: tp.price });
        h.equity.update({ time, value: tp.equity });
        h.tickRows.set(tNum, tp);
        if (tNum > h.lastTime) {
          h.seriesTimes.push(tNum);
          h.lastTime = tNum;
        }
        if (intraRangeRef.current === "ALL") {
          chart.timeScale().fitContent();
        }
      };

      const cur = consoleStore.getView();
      seedTicks(cur.ticks, cur.selectedRoot);
      offs.push(consoleStore.onTicks(onTickFeed));
    } else if (mode === "candles" || mode === "technical") {
      const soft = mode === "candles";
      let seededRoot = "";

      const seedCandles = (root: string) => {
        const cur = consoleStore.getView();
        const liveFeed = cur.snapshot?.engine.feed === "live";
        const rows = buildCandleRows(cur.bars, cur.ticks, liveFeed);

        const cData = [];
        const pData = [];
        const sData = [];
        const sFGData = [];
        const fData = [];
        const gData = [];
        const eqData = [];
        const times: number[] = [];
        const map = new Map<number, CandleRow>();

        for (const r of rows) {
          const tNum = r.time as number;
          const color = shadeColor(r.regime, soft);
          cData.push({ time: r.time, open: r.open, high: r.high, low: r.low, close: r.close });
          pData.push({ time: r.time, value: r.panama_close });
          sData.push({ time: r.time, value: 1, color });
          sFGData.push({ time: r.time, value: 1, color });
          fData.push({ time: r.time, value: r.f_tilde });
          gData.push({ time: r.time, value: r.g_tilde });
          eqData.push({ time: r.time, value: r.equity });
          times.push(tNum);
          map.set(tNum, r);
        }

        h.shade?.setData(sData);
        h.shadeFG?.setData(sFGData);
        h.candle?.setData(cData);
        h.panama?.setData(pData);
        h.fear?.setData(fData);
        h.greed?.setData(gData);
        h.equity.setData(eqData);
        h.seriesTimes = times;
        h.candleRows = map;
        h.lastTime = times.length ? times[times.length - 1]! : -Infinity;
        setHover(null);

        const secs = INTRA_RANGES.find((r) => r.key === intraRangeRef.current)?.secs ?? null;
        if (root !== seededRoot || secs !== null) {
          seededRoot = root;
          fitTimesRange(chart, times, secs);
        } else {
          chart.timeScale().fitContent();
        }
        setSeedSeq((s) => s + 1);
      };

      const pushRow = (r: CandleRow) => {
        const tNum = r.time as number;
        if (tNum < h.lastTime) {
          seedCandles(consoleStore.getView().selectedRoot);
          return;
        }
        const color = shadeColor(r.regime, soft);
        h.shade?.update({ time: r.time, value: 1, color });
        h.shadeFG?.update({ time: r.time, value: 1, color });
        h.candle?.update({ time: r.time, open: r.open, high: r.high, low: r.low, close: r.close });
        h.panama?.update({ time: r.time, value: r.panama_close });
        h.fear?.update({ time: r.time, value: r.f_tilde });
        h.greed?.update({ time: r.time, value: r.g_tilde });
        h.equity.update({ time: r.time, value: r.equity });
        h.candleRows.set(tNum, r);
        if (tNum > h.lastTime) {
          h.seriesTimes.push(tNum);
          h.lastTime = tNum;
        }
        if (intraRangeRef.current === "ALL") {
          chart.timeScale().fitContent();
        }
      };

      const onBarFeed = (f: BarFeed) => {
        if (f.kind === "reset") {
          seedCandles(f.root);
          return;
        }
        const b = f.bar;
        const time = toTime(b.ts);
        pushRow({
          time,
          contract: b.contract,
          open: b.open,
          high: b.high,
          low: b.low,
          close: b.close,
          panama_close: b.panama_close,
          f_tilde: b.f_tilde,
          g_tilde: b.g_tilde,
          equity: b.equity,
          regime: b.regime,
          forming: false,
        });
      };

      const onTickFeed = (f: TickFeed) => {
        if (f.kind === "reset") {
          seedCandles(f.root);
          return;
        }
        const cur = consoleStore.getView();
        const lastBar = cur.bars.at(-1);
        if (!lastBar || !h.seriesTimes.length) return;
        const liveFeed = cur.snapshot?.engine.feed === "live";
        const lastBarSec = toTime(lastBar.ts) as number;
        const tp = f.tick;
        const tSec = toTime(tp.ts) as number;
        if (!Number.isFinite(tSec) || (liveFeed ? tSec < lastBarSec : tSec <= lastBarSec)) return;

        const bucketSec = liveFeed
          ? lastBarSec + Math.floor((tSec - lastBarSec) / 300) * 300
          : lastBarSec + Math.ceil((tSec - lastBarSec) / 300) * 300;
        if (bucketSec < h.lastTime) return;

        const panamaSpread = lastBar.panama_close - lastBar.close;
        const existing = h.candleRows.get(bucketSec);
        const prevRow = h.candleRows.get(h.lastTime);
        if (existing) {
          pushRow({
            ...existing,
            high: Math.max(existing.high, tp.price),
            low: Math.min(existing.low, tp.price),
            close: tp.price,
            panama_close: tp.price + panamaSpread,
            equity: tp.equity,
            forming: bucketSec > lastBarSec ? true : existing.forming,
          });
        } else if (prevRow) {
          const openPx = prevRow.close;
          pushRow({
            time: bucketSec as UTCTimestamp,
            contract: tp.contract || prevRow.contract,
            open: openPx,
            high: Math.max(openPx, tp.price),
            low: Math.min(openPx, tp.price),
            close: tp.price,
            panama_close: tp.price + panamaSpread,
            f_tilde: prevRow.f_tilde,
            g_tilde: prevRow.g_tilde,
            equity: tp.equity,
            regime: prevRow.regime,
            forming: true,
          });
        }
      };

      seedCandles(consoleStore.getView().selectedRoot);
      offs.push(consoleStore.onBars(onBarFeed), consoleStore.onTicks(onTickFeed));
    }

    chart.subscribeCrosshairMove((param) => {
      if (param.time === undefined || typeof param.time !== "number") {
        setHover(null);
        return;
      }
      const tNum = param.time;
      if (mode === "equity") {
        const pts = equityStore.get().points;
        const i = floorEqIdx(pts, tNum);
        const p = i >= 0 ? pts[i] : undefined;
        if (!p) {
          setHover(null);
          return;
        }
        const peak = eqApplied.current.peaks[i] ?? p.equity;
        setHover({ kind: "equity", p, dd: peak > 0 ? (p.equity / peak - 1) * 100 : 0 });
        return;
      }
      if (mode === "ticks") {
        const tp = h.tickRows.get(tNum);
        if (!tp) {
          setHover(null);
          return;
        }
        const b = floorBar(consoleStore.getView().bars, tNum);
        setHover({
          kind: "tick",
          time: tNum,
          tickPt: tp,
          regime: b?.regime ?? null,
          fills: fillsByTimeRef.current.get(tNum) ?? [],
        });
        return;
      }
      const row = h.candleRows.get(tNum);
      if (!row) {
        setHover(null);
        return;
      }
      setHover({
        kind: "candle",
        time: tNum,
        row,
        fills: fillsByTimeRef.current.get(tNum) ?? [],
      });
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
      for (const off of offs) off();
      handles.current = null;
      chart.remove();
    };
    // `compare` and `startEq` have dedicated lightweight option effects below so toggling them never rebuilds the chart.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode]);

  // ---- Baseline tracks starting capital ----------------------------------------------------
  useEffect(() => {
    handles.current?.equity.applyOptions({ baseValue: { type: "price", price: startEq - 0.01 } });
  }, [startEq, mode]);

  // ---- Keep lower Account pane synced when ANY of the 8 markets ticks ----------------------
  const livePortfolioEq = portfolio?.equity;
  useEffect(() => {
    const h = handles.current;
    if (!h || mode === "equity" || livePortfolioEq === undefined || !Number.isFinite(h.lastTime)) return;
    h.equity.update({ time: h.lastTime as UTCTimestamp, value: livePortfolioEq });
    if (mode === "ticks") {
      const curTp = h.tickRows.get(h.lastTime);
      if (curTp && curTp.equity !== livePortfolioEq) {
        h.tickRows.set(h.lastTime, { ...curTp, equity: livePortfolioEq });
      }
    } else {
      const curRow = h.candleRows.get(h.lastTime);
      if (curRow && curRow.equity !== livePortfolioEq) {
        h.candleRows.set(h.lastTime, { ...curRow, equity: livePortfolioEq });
      }
    }
  }, [livePortfolioEq, mode]);

  // ---- Price precision tracks selected commodity tick size ---------------------------------
  const tickSize = commodity?.tick;
  useEffect(() => {
    const h = handles.current;
    if (!h || !tickSize) return;
    const precision = priceDigitsForTick(tickSize);
    const minMove = Number(tickSize.toFixed(precision)) || 0.01;
    h.tickPrice?.applyOptions({ priceFormat: { type: "price", precision, minMove } });
    h.candle?.applyOptions({ priceFormat: { type: "price", precision, minMove } });
    h.panama?.applyOptions({ priceFormat: { type: "price", precision, minMove } });
  }, [tickSize, view.selectedRoot, mode]);

  // ---- Technical mode quantile-remapped Fear/Greed threshold lines -------------------------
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
  }, [thKey, mode, commodity]);

  // ---- Active position Entry / Stop / Target price lines on Pane 0 -------------------------
  const activePosKey = selectedPositions
    .map((p) => `${p.id}|${p.entry_price}|${p.stop_price}|${p.target_price ?? ""}|${p.qty}`)
    .join(",");
  useEffect(() => {
    const h = handles.current;
    if (!h) return;
    const targetSeries = h.tickPrice ?? h.candle;
    if (!targetSeries) return;
    for (const l of h.posLines) {
      try {
        targetSeries.removePriceLine(l);
      } catch {
        /* stale line */
      }
    }
    h.posLines = [];
    for (const p of selectedPositions) {
      const isShort = p.side.toUpperCase() === "SHORT" || p.qty < 0;
      const qtyAbs = Math.abs(p.qty) || 1;
      h.posLines.push(
        targetSeries.createPriceLine({
          price: p.entry_price,
          color: isShort ? DIR_SHORT : DIR_LONG,
          lineWidth: 1,
          lineStyle: LineStyle.Solid,
          axisLabelVisible: true,
          title: `${isShort ? `SHORT −${fmtQty(qtyAbs)}` : `LONG +${fmtQty(qtyAbs)}`} ENTRY`,
        }),
      );
      if (p.stop_price > 0) {
        h.posLines.push(
          targetSeries.createPriceLine({
            price: p.stop_price,
            color: NEG,
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            axisLabelVisible: true,
            title: "STOP",
          }),
        );
      }
      if (p.target_price !== null && p.target_price > 0) {
        h.posLines.push(
          targetSeries.createPriceLine({
            price: p.target_price,
            color: POS,
            lineWidth: 1,
            lineStyle: LineStyle.Dotted,
            axisLabelVisible: true,
            title: "TARGET",
          }),
        );
      }
    }
  }, [activePosKey, selectedPositions, mode, seedSeq]);

  // ---- Intraday range button changes (`Ticks`, `5m Candles`, `Technical`) ------------------
  useEffect(() => {
    const h = handles.current;
    if (!h || mode === "equity") return;
    const secs = INTRA_RANGES.find((r) => r.key === intraRange)?.secs ?? null;
    fitTimesRange(h.chart, h.seriesTimes, secs);
  }, [intraRange, mode]);

  // ---- Order Execution Fill markers (`Ticks`, `5m Candles`, `Technical`) -------------------
  const latestFillSec = fillsForRoot.length ? (toTime(fillsForRoot[fillsForRoot.length - 1]!.ts) as number) : 0;
  const seriesCoversLatestFill =
    latestFillSec > 0 && (handles.current?.lastTime ?? -Infinity) >= latestFillSec;

  const fillMarkerBundle = useMemo(() => {
    const h = handles.current;
    if (!h || mode === "equity") {
      return { markers: [] as SeriesMarker<Time>[], byTime: new Map<number, FillView[]>() };
    }
    return buildPriceFillMarkers(
      h.seriesTimes,
      fillsForRoot,
      commodity?.held_contract,
      commodity?.tick,
      showExecs,
      false,
    );
    // `seedSeq` + `seriesCoversLatestFill` ensure markers attach immediately both on initial backfill and live fills.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    mode,
    fillsForRoot,
    commodity?.held_contract,
    commodity?.tick,
    showExecs,
    seedSeq,
    seriesCoversLatestFill,
  ]);

  useEffect(() => {
    if (mode === "equity") return;
    fillsByTimeRef.current = fillMarkerBundle.byTime;
    handles.current?.markers.setMarkers(fillMarkerBundle.markers);
  }, [fillMarkerBundle, mode]);

  // ---- Whole-run `Run Equity` data, range, compare overlays & markers ----------------------
  useEffect(() => {
    const h = handles.current;
    if (!h || mode !== "equity" || !h.dd || !h.warm) return;
    const pts = eq.points;
    const a = eqApplied.current;
    const full = a.reset !== eq.resetSeq || pts.length < a.len;

    if (full) {
      const eqData = [];
      const ddData = [];
      const warmData = [];
      const led: Record<string, { time: UTCTimestamp; value: number }[]> = {};
      for (const c of COMPARE) led[c.id] = [];
      const peaks: number[] = [];
      const times: number[] = [];
      let peak = -Infinity;
      for (const p of pts) {
        const time = toTime(p.ts);
        peak = Math.max(peak, p.equity);
        peaks.push(peak);
        times.push(time as number);
        eqData.push({ time, value: p.equity });
        ddData.push({ time, value: peak > 0 ? (p.equity / peak - 1) * 100 : 0 });
        if (liveSinceT !== null && time < liveSinceT) warmData.push({ time, value: 1, color: C.warm });
        for (const c of COMPARE) {
          const v = p.ledgers[c.id];
          if (v !== undefined) led[c.id]!.push({ time, value: v });
        }
      }
      h.equity.setData(eqData);
      h.dd.setData(ddData);
      h.warm.setData(warmData);
      for (const c of COMPARE) h.ledgers[c.id]?.setData(led[c.id]!);
      h.seriesTimes = times;
      h.lastTime = times.length ? times[times.length - 1]! : -Infinity;
      eqApplied.current = { reset: eq.resetSeq, len: pts.length, peaks };
      const secs = EQ_RANGES.find((r) => r.key === eqRangeRef.current)?.secs ?? null;
      fitTimesRange(h.chart, times, secs);
      return;
    }

    for (let i = Math.max(0, a.len - 1); i < pts.length; i++) {
      const p = pts[i]!;
      const time = toTime(p.ts);
      const peak = Math.max(i > 0 ? (a.peaks[i - 1] ?? p.equity) : p.equity, p.equity);
      a.peaks[i] = peak;
      h.equity.update({ time, value: p.equity });
      h.dd.update({ time, value: peak > 0 ? (p.equity / peak - 1) * 100 : 0 });
      for (const c of COMPARE) {
        const v = p.ledgers[c.id];
        if (v !== undefined) h.ledgers[c.id]?.update({ time, value: v });
      }
      if ((time as number) > h.lastTime) {
        h.seriesTimes.push(time as number);
        h.lastTime = time as number;
      }
    }
    a.len = pts.length;
    if (eqRangeRef.current === "ALL") h.chart.timeScale().fitContent();
  }, [eq.seq, eq.resetSeq, liveSinceT, mode, eq.points]);

  useEffect(() => {
    const h = handles.current;
    if (!h || mode !== "equity") return;
    const secs = EQ_RANGES.find((r) => r.key === eqRange)?.secs ?? null;
    fitTimesRange(h.chart, h.seriesTimes, secs);
  }, [eqRange, mode]);

  useEffect(() => {
    const h = handles.current;
    if (!h || mode !== "equity") return;
    for (const c of COMPARE) h.ledgers[c.id]?.applyOptions({ visible: compare.has(c.id) });
    const secs = EQ_RANGES.find((r) => r.key === eqRangeRef.current)?.secs ?? null;
    fitTimesRange(h.chart, h.seriesTimes, secs);
  }, [compare, mode]);

  const eqExits = useMemo(
    () => tradeExits(eq.points, view.trades),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [eq.resetSeq, eq.points.length, view.trades],
  );
  const runEquityMarkers = useMemo(
    () => buildRunEquityMarkers(eq.points, eqExits, showExecs, liveSinceT),
    [eq.points, eqExits, showExecs, liveSinceT],
  );
  useEffect(() => {
    if (mode !== "equity") return;
    handles.current?.markers.setMarkers(runEquityMarkers);
  }, [runEquityMarkers, mode]);

  // ---- Portfolio KPIs & Market Quick-Switch Ordering ---------------------------------------
  const lastEqPt = eq.points.at(-1);
  const lastTick = view.ticks.at(-1);
  const lastBar = view.bars.at(-1);
  const livePrice =
    lastTick && lastTick.root === view.selectedRoot
      ? lastTick.price
      : commodity
        ? commodity.close || commodity.f1
        : null;
  // Headline KPIs come from the SAME live snapshot helper as the command bar / engine stats / ledgers, so the
  // cards never differ from the header by a cent or by unit. The separately-fetched equity history is only a
  // fallback before the first snapshot arrives.
  const metrics = portfolioMetrics(portfolio);
  const equityNow = metrics.equity ?? lastTick?.equity ?? lastEqPt?.equity ?? null;
  const pnl = metrics.totalPnl ?? (equityNow !== null ? equityNow - startEq : null);
  const pnlPct = metrics.totalRetPct ?? (pnl !== null ? (pnl / startEq) * 100 : null);
  const selectedNetQty = selectedPositions.reduce(
    (acc, p) => acc + (p.side.toUpperCase() === "SHORT" || p.qty < 0 ? -Math.abs(p.qty) : Math.abs(p.qty)),
    0,
  );
  const selectedUpnl = selectedPositions.reduce((acc, p) => acc + p.unrealized_pnl, 0);
  const ledgersById = Object.fromEntries((portfolio?.ledgers ?? []).map((l) => [l.id, l]));
  const full = ledgersById.full_v32;

  const maxDd = useMemo(() => {
    let peak = -Infinity;
    let worst = 0;
    for (const p of eq.points) {
      peak = Math.max(peak, p.equity);
      if (peak > 0) worst = Math.min(worst, p.equity / peak - 1);
    }
    return worst * 100;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [eq.seq]);
  /** Positive magnitude (1.10 = 1.10%); primary ledger first so it matches Engine stats & Ledgers. */
  const maxDdMag = metrics.maxDdPct ?? Math.abs(maxDd);
  const wins = view.trades.filter((t) => t.net_pnl > 0).length;
  const winRate = view.trades.length ? wins / view.trades.length : null;
  const tradesCount = full?.trades ?? view.trades.length;

  const quickSwitchItems = useMemo(() => {
    const posAggByRoot = new Map<string, { netQty: number; upnl: number }>();
    for (const p of portfolio?.positions ?? []) {
      const signed = p.side.toUpperCase() === "SHORT" || p.qty < 0 ? -Math.abs(p.qty) : Math.abs(p.qty);
      const prev = posAggByRoot.get(p.root) ?? { netQty: 0, upnl: 0 };
      prev.netQty += signed;
      prev.upnl += p.unrealized_pnl;
      posAggByRoot.set(p.root, prev);
    }
    const fillCountByRoot = new Map<string, number>();
    for (const f of view.fills) {
      fillCountByRoot.set(f.root, (fillCountByRoot.get(f.root) ?? 0) + 1);
    }

    return universeOrder(snap).map((r, idx) => {
      const c = commodities?.[r];
      const posAgg = posAggByRoot.get(r);
      const hasPos = Boolean(posAgg && posAgg.netQty !== 0);
      const fillCount = fillCountByRoot.get(r) ?? 0;
      const rank = hasPos ? 0 : fillCount > 0 ? 1 : c?.active_trading ? 2 : 3;
      return { root: r, idx, comm: c, posAgg: hasPos ? posAgg : undefined, fillCount, rank };
    }).sort((a, b) => a.rank - b.rank || b.fillCount - a.fillCount || a.idx - b.idx);
  }, [portfolio?.positions, view.fills, commodities, snap]);

  const offline = view.conn !== "open";
  const empty =
    mode === "equity"
      ? eq.points.length === 0
      : mode === "ticks"
        ? view.ticks.length === 0
        : view.bars.length === 0;

  const toggleCompare = (id: string) =>
    setCompare((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const busyKey = commodity ? `comm:${commodity.root}` : "comm";
  const latestRootFill = fillsForRoot.at(-1);
  const latestRootFillDesc = latestRootFill ? describeFill(latestRootFill, commodity?.tick) : null;
  const latestStreamTs = useMemo(() => {
    const cands = [snap?.engine.market_time, lastTick?.ts, lastBar?.ts].filter(
      (s): s is string => Boolean(s),
    );
    if (!cands.length) return null;
    return cands.reduce((best, cur) => ((toTime(cur) as number) >= (toTime(best) as number) ? cur : best));
  }, [snap?.engine.market_time, lastTick?.ts, lastBar?.ts]);

  return (
    <section
      className={`panel eqh-panel eqh-mode-${mode}`}
      aria-labelledby="eqh-title"
      data-area="equity-history"
      data-scope="portfolio"
      data-stale={offline || undefined}
    >
      <header className="eqh-head">
        {/* Row 1: Title + Live Tick Stream Pill | Chart Mode + Time Range + Overlays */}
        <div className="eqh-top-bar">
          <div className="eqh-title-row">
            <h2 id="eqh-title" className="panel-title">
              Trading history · account value
            </h2>
            <span
              className={`eqh-live-badge mono ${
                offline || !engineRunning ? "is-paused" : isLiveFeed ? "is-live" : "is-sim"
              }`}
            >
              <i aria-hidden="true" />
              {offline
                ? "OFFLINE"
                : !engineRunning
                  ? (snap?.engine.status ?? "PAUSED").toUpperCase()
                  : isLiveFeed
                    ? "LIVE TICKS"
                    : "SIM TICKS"}
              {latestStreamTs ? <span>· {fmtEtClock(latestStreamTs)} ET</span> : null}
            </span>
            <span className="eqh-sub muted">
              {eq.liveSince ? (
                <>Live paper since {fmtEtStamp(eq.liveSince)} ET</>
              ) : snap?.engine.status === "warming" ? (
                "Warming up history…"
              ) : null}
            </span>
          </div>

          <div className="eqh-controls">
            <div className="tab-seg" role="group" aria-label="Chart display mode">
              {HERO_MODES.map((m) => (
                <button
                  key={m.key}
                  type="button"
                  className="tab-btn"
                  aria-pressed={mode === m.key}
                  title={m.tip}
                  onClick={() => setMode(m.key)}
                >
                  {m.label}
                </button>
              ))}
            </div>

            {mode === "equity" ? (
              <div className="tab-seg" role="group" aria-label="Equity time range">
                {EQ_RANGES.map((r) => (
                  <button
                    key={r.key}
                    type="button"
                    className="tab-btn"
                    aria-pressed={eqRange === r.key}
                    title={r.tip}
                    onClick={() => setEqRange(r.key)}
                  >
                    {r.label}
                  </button>
                ))}
              </div>
            ) : (
              <div className="tab-seg" role="group" aria-label="Intraday time range">
                {INTRA_RANGES.map((r) => (
                  <button
                    key={r.key}
                    type="button"
                    className="tab-btn"
                    aria-pressed={intraRange === r.key}
                    title={r.tip}
                    onClick={() => setIntraRange(r.key)}
                  >
                    {r.label}
                  </button>
                ))}
              </div>
            )}

            <div className="eqh-toggles" role="group" aria-label="Chart overlays">
              <button
                type="button"
                className="eqh-toggle"
                aria-pressed={showExecs}
                onClick={() => setShowExecs((v) => !v)}
                title={
                  mode === "equity"
                    ? "Show closed-trade P&L markers on the portfolio curve"
                    : "Show order execution fills (BUY, SHORT, ADD, TRIM, STOP, EXIT, ROLL) pinned to price"
                }
              >
                <i className="eqh-swatch eqh-swatch-dot" aria-hidden="true" />
                Executions{" "}
                <span className="num">
                  ({fmtInt(mode === "equity" ? view.trades.length : fillsForRoot.length)})
                </span>
              </button>

              {mode === "equity"
                ? COMPARE.map((c) => (
                    <button
                      key={c.id}
                      type="button"
                      className="eqh-toggle"
                      aria-pressed={compare.has(c.id)}
                      onClick={() => toggleCompare(c.id)}
                      title={eq.ledgerLabels[c.id] ?? c.tip}
                    >
                      <i className="eqh-swatch" style={{ background: c.color }} aria-hidden="true" />
                      {c.label}
                    </button>
                  ))
                : null}
            </div>
          </div>
        </div>

        {/* Row 2: Active Market Live Quote Strip + Position-First Quick-Switch Pills */}
        {mode !== "equity" ? (
          <div className="eqh-market-bar">
            <div className="eqh-mquote">
              <div className="eqh-mident">
                <span className="eqh-mname">
                  {commodity ? SHORT_COMMODITY_NAME[commodity.root] ?? commodity.name : view.selectedRoot}
                </span>
                {commodity ? (
                  <span className="eqh-msym mono">
                    {commodity.exec_symbol} · {commodity.held_contract}
                  </span>
                ) : null}
              </div>

              {commodity && livePrice !== null ? (
                <div className="eqh-mpx-wrap">
                  <Flash value={livePrice} className="eqh-mpx num">
                    {fmtPrice(livePrice, commodity.tick)}
                  </Flash>
                  <Flash
                    value={commodity.change_pct}
                    epsilon={0.001}
                    className={`eqh-mchg ${signClass(commodity.change_pct, 0.005)}`}
                  >
                    {fmtSignedPctDirect(commodity.change_pct, 2)}
                  </Flash>
                </div>
              ) : null}

              {primaryPos && selectedNetQty !== 0 ? (
                <span
                  className={`dir-pill ${selectedNetQty < 0 ? "dir-pill-short" : "dir-pill-long"}`}
                  title={`Entry ${fmtPrice(primaryPos.entry_price, commodity?.tick)} · Mark ${fmtPrice(primaryPos.mark_price, commodity?.tick)} · Stop ${fmtPrice(primaryPos.stop_price, commodity?.tick)}`}
                >
                  {selectedNetQty < 0
                    ? `▼ SHORT ${fmtQty(Math.abs(selectedNetQty))}`
                    : `▲ LONG ${fmtQty(Math.abs(selectedNetQty))}`}{" "}
                  ·{" "}
                  <Flash value={selectedUpnl} epsilon={0.005}>
                    {fmtSignedUsd(selectedUpnl, 2)}
                  </Flash>
                </span>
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
            </div>

            <ScrollX className="eqh-qswitch-scroll" label="Quick market switcher">
              <div className="eqh-qswitch" role="group" aria-label="Switch market on price chart">
                {quickSwitchItems.map(({ root, comm, posAgg, fillCount }) => {
                  const selected = root === view.selectedRoot;
                  const friendly = SHORT_COMMODITY_NAME[root] ?? comm?.name ?? root;
                  const isShort = posAgg ? posAgg.netQty < 0 : false;
                  const absPos = posAgg ? Math.abs(posAgg.netQty) : 0;
                  const qPx = comm ? comm.close || comm.f1 : 0;

                  return (
                    <button
                      key={root}
                      type="button"
                      className="eqh-qpill"
                      data-selected={selected || undefined}
                      data-pos={posAgg ? (isShort ? "short" : "long") : undefined}
                      data-active={comm?.active_trading || undefined}
                      onClick={() => void consoleStore.selectRoot(root)}
                      title={
                        posAgg
                          ? `${friendly} (${root} · ${fmtPrice(qPx, comm?.tick)}): ${isShort ? "SHORT" : "LONG"} ${absPos} · Open P&L ${fmtSignedUsd(posAgg.upnl, 2)} · ${fillCount} fills`
                          : `${friendly} (${root}${qPx > 0 ? ` · ${fmtPrice(qPx, comm?.tick)}` : ""})${fillCount ? ` · ${fillCount} order fills` : ""}${comm?.active_trading ? " · Trading enabled" : " · Watching"}`
                      }
                    >
                      <span className="eqh-qpill-root mono">{root}</span>
                      <span className="eqh-qpill-name">{friendly}</span>
                      {posAgg ? (
                        <span className="eqh-qpill-pos mono">
                          <span className="eqh-qpill-dir" data-dir={isShort ? "short" : "long"}>
                            {isShort ? `▼${absPos}` : `▲${absPos}`}
                          </span>{" "}
                          ·{" "}
                          <span className={pnlClass(posAgg.upnl)}>
                            <Flash value={posAgg.upnl} epsilon={0.005}>
                              {fmtSignedUsd(posAgg.upnl, 2)}
                            </Flash>
                          </span>
                        </span>
                      ) : fillCount > 0 ? (
                        <span className="eqh-qpill-fills mono">×{fillCount}</span>
                      ) : comm?.active_trading ? (
                        <span className="eqh-qpill-dot" aria-hidden="true" />
                      ) : null}
                    </button>
                  );
                })}
              </div>
            </ScrollX>
          </div>
        ) : null}

        {/* Row 3: 6 Portfolio Account KPIs */}
        <dl className="eqh-kpis">
          <div className="eqh-kpi eqh-kpi-main">
            <dt className="kicker">Account value</dt>
            <dd>
              <Flash value={equityNow} epsilon={0.005} className="eqh-kpi-val eqh-kpi-big">
                {fmtUsd(equityNow, 2)}
              </Flash>
            </dd>
          </div>
          <div className="eqh-kpi">
            <dt className="kicker">Total P&amp;L</dt>
            <dd className={`eqh-kpi-val num ${pnlClass(pnl)}`}>
              <Flash value={pnl} epsilon={0.005}>
                {fmtSignedUsd(pnl, 2)}
              </Flash>
              <span className="eqh-kpi-sub">
                {pnlPct !== null ? (
                  <Flash value={pnlPct} epsilon={0.0005}>
                    {fmtSignedPctDirect(pnlPct, 2)}
                  </Flash>
                ) : (
                  "—"
                )}
              </span>
            </dd>
          </div>
          <div className="eqh-kpi">
            <dt className="kicker">
              <Tip tip={`${REALIZED_PNL_TIP} Open = unrealized P&L of current positions.`}>Realized / Open</Tip>
            </dt>
            <dd className="eqh-kpi-val num">
              <span title={REALIZED_PNL_TIP}>
                <Flash value={metrics.realizedPnl} epsilon={0.005} className={pnlClass(metrics.realizedPnl)}>
                  {fmtSignedUsd(metrics.realizedPnl, 2)}
                </Flash>
              </span>
              <span className="eqh-kpi-sep">/</span>
              <Flash value={portfolio ? metrics.openUpnl : null} epsilon={0.005} className={pnlClass(portfolio ? metrics.openUpnl : null)}>
                {fmtSignedUsd(portfolio ? metrics.openUpnl : null, 2)}
              </Flash>
            </dd>
          </div>
          <div className="eqh-kpi">
            <dt className="kicker">Max drawdown</dt>
            <dd className={`eqh-kpi-val num ${drawdownClass(maxDdMag)}`}>
              <Flash value={maxDdMag} epsilon={0.001}>
                {fmtDrawdown(maxDdMag)}
              </Flash>
            </dd>
          </div>
          <div className="eqh-kpi">
            <dt className="kicker">
              <Tip tip="Account value minus the 100% T-Bill cash twin ($), with the same gap in basis points of starting capital">
                vs T-Bill cash
              </Tip>
            </dt>
            <dd className={`eqh-kpi-val num ${pnlClass(metrics.vsTbillUsd)}`}>
              <Flash value={metrics.vsTbillUsd} epsilon={0.005}>
                {fmtVsTbill(metrics.vsTbillUsd, null)}
              </Flash>
              {metrics.vsTbillBps !== null ? (
                <span className="eqh-kpi-sub">{fmtSignedBps(metrics.vsTbillBps, 1)}</span>
              ) : null}
            </dd>
          </div>
          <div className="eqh-kpi">
            <dt className="kicker">
              <Tip
                tip={`${fmtInt(view.fills.length)} order executions across all markets (${fmtInt(fillsForRoot.length)} in ${view.selectedRoot}). ${fmtInt(tradesCount)} closed round-trips.`}
              >
                Executions · Closed
              </Tip>
            </dt>
            <dd className="eqh-kpi-val num">
              {fmtInt(view.fills.length)} fills
              <span className="eqh-kpi-sub">
                {fmtInt(tradesCount)} closed{winRate !== null ? ` · ${fmtNum(winRate * 100, 0)}%` : ""}
              </span>
            </dd>
          </div>
        </dl>
      </header>

      <div className="panel-body">
        <div className="chart-wrap">
          <div className="chart-legend" aria-hidden="true">
            <div className="legend-group">
              {hover?.kind === "tick" ? (
                <>
                  <span className="legend-time num">{fmtEpochEtStampSec(hover.time)} ET</span>
                  <span className="legend-contract mono">{hover.tickPt.contract} · tick</span>
                  <span className="num">
                    Price <b>{fmtPrice(hover.tickPt.price, commodity?.tick)}</b>
                  </span>
                  {hover.tickPt.volume > 0 ? (
                    <span className="num muted">Vol {fmtInt(hover.tickPt.volume)}</span>
                  ) : null}
                  <span className="num legend-eq">
                    Account <b>{fmtUsd(hover.tickPt.equity, 2)}</b>
                  </span>
                  {hover.fills.map((f) => {
                    const d = describeFill(f, commodity?.tick);
                    return (
                      <span
                        key={f.id}
                        className={`legend-exec mono ${d.isRoll ? "is-roll" : d.isBuyOrder ? "is-buy" : "is-sell"}`}
                      >
                        {d.ticketText}
                      </span>
                    );
                  })}
                </>
              ) : hover?.kind === "candle" ? (
                <>
                  <span className="legend-time num">
                    {fmtEpochEtStamp(hover.time)} ET{hover.row.forming ? <em> · forming</em> : null}
                  </span>
                  <span className="legend-contract mono">{hover.row.contract} · 5m</span>
                  <span className="num">
                    O <b>{fmtPrice(hover.row.open, commodity?.tick)}</b> H{" "}
                    <b>{fmtPrice(hover.row.high, commodity?.tick)}</b> L{" "}
                    <b>{fmtPrice(hover.row.low, commodity?.tick)}</b> C{" "}
                    <b>{fmtPrice(hover.row.close, commodity?.tick)}</b>
                  </span>
                  <span className="num legend-eq">
                    Account <b>{fmtUsd(hover.row.equity, 2)}</b>
                  </span>
                  {mode === "technical" ? (
                    <>
                      <span className="num legend-panama">
                        Panama <b>{fmtPrice(hover.row.panama_close, commodity?.tick)}</b>
                      </span>
                      <span className="num legend-fear">
                        Fear <b>{fmtSigned(hover.row.f_tilde, 2)}</b>
                      </span>
                      <span className="num legend-greed">
                        Greed <b>{fmtSigned(hover.row.g_tilde, 2)}</b>
                      </span>
                    </>
                  ) : null}
                  {hover.fills.map((f) => {
                    const d = describeFill(f, commodity?.tick);
                    return (
                      <span
                        key={f.id}
                        className={`legend-exec mono ${d.isRoll ? "is-roll" : d.isBuyOrder ? "is-buy" : "is-sell"}`}
                      >
                        {d.ticketText}
                      </span>
                    );
                  })}
                </>
              ) : hover?.kind === "equity" ? (
                <>
                  <span className="legend-time num">{fmtEtStamp(hover.p.ts)} ET</span>
                  <span className="num legend-eq">
                    Account <b>{fmtUsd(hover.p.equity, 2)}</b>
                  </span>
                  <span className={`num ${signClass(hover.p.equity - startEq, 0.005)}`}>
                    {fmtSignedUsd(hover.p.equity - startEq, 2)}
                  </span>
                  <span className="num">
                    DD <b className={hover.dd < -0.005 ? "neg" : ""}>{fmtNum(hover.dd, 2)}%</b>
                  </span>
                  {COMPARE.filter((c) => compare.has(c.id) && hover.p.ledgers[c.id] !== undefined).map((c) => (
                    <span key={c.id} className="num">
                      {c.label} <b style={{ color: c.color }}>{fmtUsd(hover.p.ledgers[c.id], 0)}</b>
                    </span>
                  ))}
                  {showExecs && eqExits.has(toTime(hover.p.ts)) ? (
                    <span className="num">
                      Closed{" "}
                      <b className={(eqExits.get(toTime(hover.p.ts))?.pnl ?? 0) >= 0 ? "pos" : "neg"}>
                        {exitLabel(eqExits.get(toTime(hover.p.ts))!)}
                      </b>
                    </span>
                  ) : null}
                  {liveSinceT !== null && toTime(hover.p.ts) <= liveSinceT ? <em>warm-up replay</em> : null}
                </>
              ) : mode === "equity" ? (
                <span className="num">
                  {lastEqPt ? <>Last mark {fmtEtStamp(lastEqPt.ts)} ET</> : "No marks yet"}
                  {eq.downsampled ? (
                    <em> · {fmtInt(eq.totalPoints)} marks, downsampled (peaks &amp; troughs kept)</em>
                  ) : null}
                </span>
              ) : (
                <>
                  <span className="legend-time num">
                    {latestStreamTs ? `${fmtEtStampSec(latestStreamTs)} ET` : "—"}
                  </span>
                  {commodity && livePrice !== null ? (
                    <span className="num">
                      {commodity.exec_symbol}{" "}
                      <Flash value={livePrice} className="text-strong">
                        {fmtPrice(livePrice, commodity.tick)}
                      </Flash>
                    </span>
                  ) : null}
                  <span className="num legend-eq">
                    Account{" "}
                    <Flash value={equityNow} epsilon={0.005} className="text-strong">
                      {fmtUsd(equityNow, 2)}
                    </Flash>
                  </span>
                  {latestRootFill && latestRootFillDesc ? (
                    <span
                      className={`legend-exec mono ${
                        latestRootFillDesc.isRoll
                          ? "is-roll"
                          : latestRootFillDesc.isBuyOrder
                            ? "is-buy"
                            : "is-sell"
                      }`}
                    >
                      Last fill: {latestRootFillDesc.shortText} · {fmtEtStampSec(latestRootFill.ts)} ET
                    </span>
                  ) : (
                    <span className="muted">
                      {commodity?.active_trading
                        ? `No fills in ${view.selectedRoot} yet — awaiting entry trigger`
                        : `${view.selectedRoot} in Watching mode — click Trading above to enable paper orders`}
                    </span>
                  )}
                </>
              )}
            </div>

            <div className="legend-group">
              {mode === "equity" ? (
                <>
                  {liveSinceT !== null ? <span className="key key-warm">Warm-up replay</span> : null}
                  {liveSinceT !== null ? <span className="key-live">▲ Live run start</span> : null}
                  <span className="key key-eq">Account</span>
                  <span className="key key-dd">Drawdown</span>
                </>
              ) : (
                <>
                  {mode === "ticks" ? <span className="key key-tick">Tick price</span> : null}
                  {mode === "technical" ? <span className="key key-panama">Panama</span> : null}
                  {mode === "technical" ? <span className="key key-fear">Fear</span> : null}
                  {mode === "technical" ? <span className="key key-greed">Greed</span> : null}
                  <span className="key-exec-buy">▲ Buy fill</span>
                  <span className="key-exec-sell">▼ Sell fill</span>
                  <span className="key key-eq">Account $</span>
                </>
              )}
            </div>
          </div>

          <div
            ref={hostRef}
            className={`chart-host eqh-host ${mode === "technical" ? "eqh-host-tall" : ""}`}
          />

          {empty ? (
            <div className="chart-overlay">
              {offline ? (
                <EmptyState title="No data — engine offline">
                  Live ticks and account history resume automatically when the connection comes back.
                </EmptyState>
              ) : view.switchingRoot || view.syncing ? (
                <EmptyState title={`Loading ${view.selectedRoot} tick & execution history…`} />
              ) : mode === "equity" && eq.error ? (
                <EmptyState title="Couldn't load account history">{eq.error}</EmptyState>
              ) : (
                <EmptyState title="Waiting for first market ticks…">
                  The live price and account curve populate as soon as warm-up completes.
                </EmptyState>
              )}
            </div>
          ) : null}
        </div>
      </div>
    </section>
  );
}

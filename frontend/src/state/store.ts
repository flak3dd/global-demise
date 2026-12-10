import { api, connectStream, type ConnectionState } from "../api/client";
import type {
  BarPoint,
  EventView,
  FillView,
  PositionView,
  ServerMessage,
  StateSnapshot,
  TickPoint,
  TradeView,
} from "../api/types";
import { toTime } from "../lib/format";

/** Ring-buffer caps. The chart is re-seeded (setData) only on resync, root switch, or when the ring trims. */
export const BAR_CAP = 3000;
const BAR_TRIM_SLACK = 250;
export const TICK_CAP = 3600;
const TICK_TRIM_SLACK = 300;
const EVENT_CAP = 500;
const TRADE_CAP = 500;
const FILL_CAP = 1000;
const HISTORY_LIMIT = 600;
const TICK_LIMIT = 1500;

export type BarFeed =
  | { kind: "reset"; bars: readonly BarPoint[]; root: string }
  | { kind: "append"; bar: BarPoint; replaced: boolean };

export type TickFeed =
  | { kind: "reset"; ticks: readonly TickPoint[]; root: string }
  | { kind: "append"; tick: TickPoint; replaced: boolean };

export interface ConsoleView {
  conn: ConnectionState;
  everConnected: boolean;
  /** Consecutive failed connection attempts since the last open socket. */
  retries: number;
  snapshot: StateSnapshot | null;
  /** Currently inspected commodity root (e.g. "CL", "GC", ...). */
  selectedRoot: string;
  /** Live 5m bar ring buffer for `selectedRoot` (mutated in place); use `barsVersion` as the change signal. */
  bars: readonly BarPoint[];
  barsVersion: number;
  /** Live sub-bar tick ring buffer for `selectedRoot` (mutated in place); use `ticksVersion` as the change signal. */
  ticks: readonly TickPoint[];
  ticksVersion: number;
  events: readonly EventView[];
  trades: readonly TradeView[];
  /** Individual order executions across all markets (entries, trims, stops, exits, rolls). */
  fills: readonly FillView[];
  syncing: boolean;
  switchingRoot: boolean;
  syncError: string | null;
  /** `performance.now()` of the last stream message (0 = none yet). Drives the STALE / OFFLINE badge. */
  lastMsgAt: number;
}

const tradeKey = (t: TradeView) => t.id || `${t.entry_ts}|${t.exit_ts}|${t.root}|${t.qty}|${t.side}`;
const fillKey = (f: FillView) => `${f.id}|${f.ts}|${f.root}|${f.qty}|${f.price}`;

function barToTick(b: BarPoint): TickPoint {
  return {
    ts: b.ts,
    root: b.root,
    contract: b.contract,
    price: b.close,
    volume: 0,
    equity: b.equity,
  };
}

/** Graceful fallback when connected to a pre-restart backend without `GET /api/fills`. */
function synthesizeFallbackFills(trades: readonly TradeView[], positions: readonly PositionView[]): FillView[] {
  const out: FillView[] = [];
  let seq = 1;
  for (const t of trades) {
    const isLong = t.side.toUpperCase() !== "SHORT" && t.qty >= 0;
    const absQ = Math.abs(t.qty) || 1;
    const entryQ = isLong ? absQ : -absQ;
    out.push({
      id: seq++,
      ts: t.entry_ts,
      root: t.root,
      exec_symbol: t.exec_symbol,
      contract: t.contract,
      sleeve: t.sleeve,
      hypothesis: t.hypothesis,
      side: entryQ > 0 ? "BUY" : "SELL",
      qty: entryQ,
      pos_qty_after: entryQ,
      price: t.entry_price,
      commission: t.fees / 2,
      slippage_pts: 0,
      realized_pnl: -t.fees / 2,
      reason: "entry",
    });
    out.push({
      id: seq++,
      ts: t.exit_ts,
      root: t.root,
      exec_symbol: t.exec_symbol,
      contract: t.contract,
      sleeve: t.sleeve,
      hypothesis: t.hypothesis,
      side: entryQ > 0 ? "SELL" : "BUY",
      qty: -entryQ,
      pos_qty_after: 0,
      price: t.exit_price,
      commission: t.fees / 2,
      slippage_pts: 0,
      realized_pnl: t.net_pnl,
      reason: t.exit_reason,
    });
  }
  for (const p of positions) {
    const isShort = p.side.toUpperCase() === "SHORT" || p.qty < 0;
    const absQ = Math.abs(p.qty) || 1;
    const signedQ = isShort ? -absQ : absQ;
    out.push({
      id: seq++,
      ts: p.opened_at,
      root: p.root,
      exec_symbol: p.exec_symbol,
      contract: p.contract,
      sleeve: p.sleeve,
      hypothesis: p.hypothesis,
      side: signedQ > 0 ? "BUY" : "SELL",
      qty: signedQ,
      pos_qty_after: signedQ,
      price: p.entry_price,
      commission: 0,
      slippage_pts: 0,
      realized_pnl: 0,
      reason: "open_position",
    });
  }
  out.sort((a, b) => toTime(a.ts) - toTime(b.ts) || a.id - b.id);
  return out;
}

class ConsoleStore {
  private view: ConsoleView = {
    conn: "connecting",
    everConnected: false,
    retries: 0,
    snapshot: null,
    selectedRoot: "CL",
    bars: [],
    barsVersion: 0,
    ticks: [],
    ticksVersion: 0,
    events: [],
    trades: [],
    fills: [],
    syncing: false,
    switchingRoot: false,
    syncError: null,
    lastMsgAt: 0,
  };
  private bars: BarPoint[] = [];
  private lastTime = 0;
  private ticks: TickPoint[] = [];
  private lastTickTime = 0;
  private events: EventView[] = [];
  private eventIds = new Set<number>();
  private trades: TradeView[] = [];
  private tradeKeys = new Set<string>();
  private fills: FillView[] = [];
  private fillKeys = new Set<string>();

  private listeners = new Set<() => void>();
  private barListeners = new Set<(f: BarFeed) => void>();
  private tickListeners = new Set<(f: TickFeed) => void>();
  private dispose: (() => void) | null = null;
  private refs = 0;
  private syncGen = 0;
  private rootGen = 0;
  private buffered: ServerMessage[] = [];
  private bufferedRootBars: BarPoint[] = [];
  private bufferedRootTicks: TickPoint[] = [];
  private helloSeen = false;

  // ---- React integration (useSyncExternalStore) -------------------------------------
  subscribe = (fn: () => void): (() => void) => {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  };
  getView = (): ConsoleView => this.view;

  /** Chart subscribes here for incremental 5m bar updates without React re-render cost. */
  onBars(fn: (f: BarFeed) => void): (() => void) {
    this.barListeners.add(fn);
    return () => this.barListeners.delete(fn);
  }

  /** Chart subscribes here for incremental sub-bar tick updates without React re-render cost. */
  onTicks(fn: (f: TickFeed) => void): (() => void) {
    this.tickListeners.add(fn);
    return () => this.tickListeners.delete(fn);
  }

  private commit(patch: Partial<ConsoleView>): void {
    this.view = { ...this.view, ...patch };
    for (const l of this.listeners) l();
  }

  // ---- lifecycle --------------------------------------------------------------------
  /** Ref-counted so React StrictMode's double-mount doesn't open two sockets. */
  start(): () => void {
    this.refs += 1;
    if (!this.dispose) this.open();
    return () => {
      this.refs -= 1;
      if (this.refs <= 0 && this.dispose) {
        this.dispose();
        this.dispose = null;
      }
    };
  };

  /** Drop the socket and reconnect immediately (e.g. after entering an API token). */
  reconnect(): void {
    this.dispose?.();
    this.open();
  }

  private open(): void {
    this.dispose = connectStream(
      (msg) => this.onMessage(msg),
      (conn) => {
        if (conn === "open") this.commit({ conn, everConnected: true, retries: 0 });
        else if (conn === "closed") this.commit({ conn, retries: this.view.retries + 1 });
        else this.commit({ conn });
      },
    );
  }

  // ---- Commodity selection ----------------------------------------------------------
  /**
   * Optimistically switches the active commodity root across Hero, Curve, Sizing, and Chart,
   * persists selection on the backend (`POST /api/commodities/select`), and backfills `history` + `ticks`.
   */
  async selectRoot(rawRoot: string): Promise<void> {
    const root = rawRoot.toUpperCase();
    if (
      root === this.view.selectedRoot &&
      !this.view.switchingRoot &&
      this.bars.length > 0 &&
      this.ticks.length > 0
    ) {
      return;
    }
    const gen = ++this.rootGen;
    this.bufferedRootBars = [];
    this.bufferedRootTicks = [];
    this.commit({ selectedRoot: root, switchingRoot: true, syncError: null });

    const selectPromise = api.selectCommodity(root).catch(() => undefined);
    let syncError: string | null = null;
    try {
      const [history, rawTicks] = await Promise.all([
        api.history(root, HISTORY_LIMIT),
        api.ticks(root, TICK_LIMIT).catch(() => null),
      ]);
      if (gen !== this.rootGen) return;

      this.bars = [];
      this.lastTime = 0;
      for (const b of history) this.pushBar(b);
      for (const b of this.bufferedRootBars) {
        if (b.root === root) this.pushBar(b);
      }

      this.ticks = [];
      this.lastTickTime = 0;
      const tickSource = rawTicks && rawTicks.length > 0 ? rawTicks : this.bars.map(barToTick);
      for (const tp of tickSource) this.pushTick(tp);
      for (const tp of this.bufferedRootTicks) {
        if (tp.root === root) this.pushTick(tp);
      }
    } catch (err) {
      if (gen !== this.rootGen) return;
      syncError = err instanceof Error ? err.message : String(err);
    }
    await selectPromise;
    if (gen !== this.rootGen) return;

    this.bufferedRootBars = [];
    this.bufferedRootTicks = [];
    this.emitBars({ kind: "reset", bars: this.bars, root });
    this.emitTicks({ kind: "reset", ticks: this.ticks, root });
    this.commit({
      switchingRoot: false,
      syncError,
      bars: this.bars,
      barsVersion: this.view.barsVersion + 1,
      ticks: this.ticks,
      ticksVersion: this.view.ticksVersion + 1,
    });
  }

  // ---- stream handling ---------------------------------------------------------------
  private onMessage(msg: ServerMessage): void {
    // Liveness stamp rides along with the commit each message already triggers (no extra render).
    this.view = { ...this.view, lastMsgAt: performance.now() };
    if (msg.type === "hello") {
      const serverRoot = msg.state.engine.selected_root || "CL";
      let root = this.helloSeen ? this.view.selectedRoot : serverRoot;
      if (!this.helloSeen) {
        const positions = msg.state.portfolio.positions ?? [];
        if (positions.length > 0 && !positions.some((p) => p.root === root)) {
          root = positions[0]!.root;
          void api.selectCommodity(root).catch(() => undefined);
        }
      }
      this.helloSeen = true;
      this.commit({ snapshot: msg.state, selectedRoot: root });
      void this.resync(root);
      return;
    }
    if (this.view.syncing) {
      this.buffered.push(msg);
      this.commit({ snapshot: msg.state });
      return;
    }
    this.apply(msg);
    this.publish(msg.state);
  }

  private apply(msg: ServerMessage): void {
    if (msg.type === "tick") {
      const root = this.view.selectedRoot;
      const bar = msg.bars[root];
      if (bar) {
        if (this.view.switchingRoot) {
          this.bufferedRootBars.push(bar);
        } else {
          this.appendBar(bar);
        }
      }
      const tick = msg.ticks?.[root] ?? (!msg.ticks && bar ? barToTick(bar) : undefined);
      if (tick) {
        if (this.view.switchingRoot) {
          this.bufferedRootTicks.push(tick);
        } else {
          this.appendTick(tick);
        }
      }
      this.appendEvents(msg.events);
      this.appendTrades(msg.trades);
      if (msg.fills?.length) this.appendFills(msg.fills);
    } else if (msg.type === "status") {
      this.appendEvents(msg.events);
      if (msg.trades?.length) this.appendTrades(msg.trades);
      if (msg.fills?.length) this.appendFills(msg.fills);
      // If another operator client changed selected_root on the server while we're idle, follow it.
      const serverRoot = msg.state.engine.selected_root;
      if (serverRoot && serverRoot !== this.view.selectedRoot && !this.view.switchingRoot) {
        void this.selectRoot(serverRoot);
      }
    }
  }

  private publish(snapshot: StateSnapshot): void {
    this.commit({
      snapshot,
      bars: this.bars,
      barsVersion: this.view.barsVersion + 1,
      ticks: this.ticks,
      ticksVersion: this.view.ticksVersion + 1,
      events: this.events,
      trades: this.trades,
      fills: this.fills,
    });
  }

  /** Full re-sync on every (re)connect: backfill history/ticks/events/trades/fills, then replay buffered frames. */
  private async resync(root: string): Promise<void> {
    const gen = ++this.syncGen;
    const rGen = ++this.rootGen;
    this.buffered = [];
    this.bufferedRootBars = [];
    this.bufferedRootTicks = [];
    this.commit({ syncing: true, switchingRoot: false });
    let syncError: string | null = null;
    try {
      const [history, rawTicks, events, trades, rawFills] = await Promise.all([
        api.history(root, HISTORY_LIMIT),
        api.ticks(root, TICK_LIMIT).catch(() => null),
        api.events(200),
        api.trades(200),
        api.fills(undefined, 400).catch(() => null),
      ]);
      if (gen !== this.syncGen || rGen !== this.rootGen) return;

      this.bars = [];
      this.lastTime = 0;
      for (const b of history) this.pushBar(b);

      this.ticks = [];
      this.lastTickTime = 0;
      const tickSource = rawTicks && rawTicks.length > 0 ? rawTicks : this.bars.map(barToTick);
      for (const tp of tickSource) this.pushTick(tp);

      this.events = [];
      this.eventIds.clear();
      this.appendEvents(events);

      this.trades = [];
      this.tradeKeys.clear();
      this.appendTrades(trades);

      this.fills = [];
      this.fillKeys.clear();
      const fillSource =
        rawFills !== null
          ? rawFills
          : synthesizeFallbackFills(trades, this.view.snapshot?.portfolio.positions ?? []);
      this.appendFills(fillSource);
    } catch (err) {
      if (gen !== this.syncGen) return;
      syncError = err instanceof Error ? err.message : String(err);
    }
    this.emitBars({ kind: "reset", bars: this.bars, root });
    this.emitTicks({ kind: "reset", ticks: this.ticks, root });
    const pending = this.buffered;
    this.buffered = [];
    for (const m of pending) this.apply(m);
    const last = pending.at(-1);
    this.commit({ syncing: false, syncError });
    if (last) {
      this.publish(last.state);
    } else if (this.view.snapshot) {
      this.publish(this.view.snapshot);
    }
  }

  // ---- buffers -----------------------------------------------------------------------
  private pushBar(bar: BarPoint): "append" | "replace" | "stale" {
    const t = toTime(bar.ts);
    if (!Number.isFinite(t)) return "stale";
    if (t < this.lastTime) return "stale";
    if (t === this.lastTime && this.bars.length) {
      this.bars[this.bars.length - 1] = bar;
      return "replace";
    }
    this.bars.push(bar);
    this.lastTime = t;
    return "append";
  }

  private appendBar(bar: BarPoint): void {
    const r = this.pushBar(bar);
    if (r === "stale") return;
    if (this.bars.length > BAR_CAP + BAR_TRIM_SLACK) {
      this.bars.splice(0, this.bars.length - BAR_CAP);
      this.emitBars({ kind: "reset", bars: this.bars, root: this.view.selectedRoot });
      return;
    }
    this.emitBars({ kind: "append", bar, replaced: r === "replace" });
  }

  private pushTick(tick: TickPoint): "append" | "replace" | "stale" {
    const t = toTime(tick.ts);
    if (!Number.isFinite(t)) return "stale";
    if (t < this.lastTickTime) return "stale";
    if (t === this.lastTickTime && this.ticks.length) {
      this.ticks[this.ticks.length - 1] = tick;
      return "replace";
    }
    this.ticks.push(tick);
    this.lastTickTime = t;
    return "append";
  }

  private appendTick(tick: TickPoint): void {
    const r = this.pushTick(tick);
    if (r === "stale") return;
    if (this.ticks.length > TICK_CAP + TICK_TRIM_SLACK) {
      this.ticks.splice(0, this.ticks.length - TICK_CAP);
      this.emitTicks({ kind: "reset", ticks: this.ticks, root: this.view.selectedRoot });
      return;
    }
    this.emitTicks({ kind: "append", tick, replaced: r === "replace" });
  }

  private appendEvents(evs: readonly EventView[]): void {
    let changed = false;
    for (const e of evs) {
      if (this.eventIds.has(e.id)) continue;
      this.eventIds.add(e.id);
      this.events.push(e);
      changed = true;
    }
    if (!changed) return;
    if (this.events.length > EVENT_CAP) {
      for (const e of this.events.splice(0, this.events.length - EVENT_CAP)) this.eventIds.delete(e.id);
    }
    this.events = this.events.slice();
  }

  private appendTrades(trs: readonly TradeView[]): void {
    let changed = false;
    for (const t of trs) {
      const k = tradeKey(t);
      if (this.tradeKeys.has(k)) continue;
      this.tradeKeys.add(k);
      this.trades.push(t);
      changed = true;
    }
    if (!changed) return;
    if (this.trades.length > TRADE_CAP) {
      for (const t of this.trades.splice(0, this.trades.length - TRADE_CAP)) this.tradeKeys.delete(tradeKey(t));
    }
    this.trades = this.trades.slice();
  }

  private appendFills(fls: readonly FillView[]): void {
    let changed = false;
    for (const f of fls) {
      const k = fillKey(f);
      if (this.fillKeys.has(k)) continue;
      this.fillKeys.add(k);
      this.fills.push(f);
      changed = true;
    }
    if (!changed) return;
    this.fills.sort((a, b) => toTime(a.ts) - toTime(b.ts) || a.id - b.id);
    if (this.fills.length > FILL_CAP) {
      for (const f of this.fills.splice(0, this.fills.length - FILL_CAP)) this.fillKeys.delete(fillKey(f));
    }
    this.fills = this.fills.slice();
  }

  private emitBars(f: BarFeed): void {
    for (const l of this.barListeners) {
      try {
        l(f);
      } catch (err) {
        console.error("bar listener failed", err);
      }
    }
  }

  private emitTicks(f: TickFeed): void {
    for (const l of this.tickListeners) {
      try {
        l(f);
      } catch (err) {
        console.error("tick listener failed", err);
      }
    }
  }
}

export const consoleStore = new ConsoleStore();

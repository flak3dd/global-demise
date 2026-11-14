import { useEffect, useSyncExternalStore } from "react";
import { api } from "../api/client";
import type { EquityPoint, StateSnapshot } from "../api/types";
import { toTime } from "../lib/format";
import type { ConsoleView } from "./store";

/**
 * Whole-run account equity curve for the `1 · Trading` hero chart.
 *
 * Backfilled from `GET /api/equity` (server-side min/max downsampled) on every (re)connect, then extended
 * from each streamed snapshot (`engine.market_time`, `portfolio.equity`, `portfolio.ledgers`), which is the
 * same mark the backend persists to its `equity` table on every live bar.
 */
export interface EquityState {
  points: readonly EquityPoint[];
  startingEquity: number | null;
  liveSince: string | null;
  ledgerLabels: Readonly<Record<string, string>>;
  totalPoints: number;
  downsampled: boolean;
  loading: boolean;
  loaded: boolean;
  error: string | null;
  /** Bumps when `points` is replaced wholesale (chart must `setData`); otherwise points only append/replace-last. */
  resetSeq: number;
  /** Bumps on every change. */
  seq: number;
}

const MAX_POINTS = 2000;
/** Once live appends grow the client copy past this, refetch a fresh downsampled curve from the server. */
const REFETCH_AT = 6000;

let state: EquityState = {
  points: [],
  startingEquity: null,
  liveSince: null,
  ledgerLabels: {},
  totalPoints: 0,
  downsampled: false,
  loading: false,
  loaded: false,
  error: null,
  resetSeq: 0,
  seq: 0,
};
let points: EquityPoint[] = [];
let lastT = 0;
let fetchGen = 0;
let inflight: Promise<void> | null = null;
/** Snapshots that arrive while a backfill is in flight; replayed (deduped by time) once it lands. */
let pending: StateSnapshot[] = [];

const listeners = new Set<() => void>();
const commit = (patch: Partial<EquityState>) => {
  state = { ...state, ...patch, seq: state.seq + 1 };
  for (const l of listeners) l();
};
const subscribe = (fn: () => void) => {
  listeners.add(fn);
  return () => listeners.delete(fn);
};

function pointFromSnapshot(s: StateSnapshot): EquityPoint | null {
  const ts = s.engine.market_time;
  if (!ts || s.engine.status === "warming") return null;
  const ledgers: Record<string, number> = {};
  for (const l of s.portfolio.ledgers) ledgers[l.id] = l.equity;
  return { ts, equity: s.portfolio.equity, ledgers };
}

/** Appends (or replaces the last mark at the same second). Returns false for stale / out-of-order marks. */
function pushPoint(p: EquityPoint): boolean {
  const t = toTime(p.ts);
  if (!Number.isFinite(t) || t < lastT) return false;
  if (t === lastT && points.length) points[points.length - 1] = p;
  else {
    points.push(p);
    lastT = t;
  }
  return true;
}

function refetch(): Promise<void> {
  const gen = ++fetchGen;
  pending = [];
  commit({ loading: true });
  inflight = api
    .equity(MAX_POINTS)
    .then((h) => {
      if (gen !== fetchGen) return;
      points = [];
      lastT = 0;
      for (const p of h.points) pushPoint(p);
      for (const s of pending) {
        const p = pointFromSnapshot(s);
        if (p) pushPoint(p);
      }
      commit({
        points,
        startingEquity: h.starting_equity,
        liveSince: h.live_since,
        ledgerLabels: h.ledger_labels,
        totalPoints: h.total_points,
        downsampled: h.downsampled,
        loaded: true,
        error: null,
        resetSeq: state.resetSeq + 1,
      });
    })
    .catch((e: unknown) => {
      if (gen !== fetchGen) return;
      commit({ error: e instanceof Error ? e.message : String(e) });
    })
    .finally(() => {
      if (gen !== fetchGen) return;
      inflight = null;
      pending = [];
      commit({ loading: false });
    });
  return inflight;
}

function ingest(s: StateSnapshot): void {
  if (inflight) {
    pending.push(s);
    return;
  }
  if (!state.loaded) return;
  // Fetched while the engine was still warming: refetch once the live run has started so warm-up marks land.
  if (state.liveSince === null && s.engine.status !== "warming") {
    void refetch();
    return;
  }
  const p = pointFromSnapshot(s);
  if (!p || !pushPoint(p)) return;
  if (points.length > REFETCH_AT) {
    void refetch();
    return;
  }
  commit({ points, totalPoints: state.totalPoints + 1 });
}

export const equityStore = { get: () => state, refetch, ingest };

/** Subscribes to the equity curve; refetches on every socket (re)open and folds in each streamed snapshot. */
export function useEquityHistory(view: ConsoleView): EquityState {
  const s = useSyncExternalStore(subscribe, equityStore.get, equityStore.get);
  const open = view.conn === "open";
  useEffect(() => {
    if (open) void refetch();
  }, [open]);
  useEffect(() => {
    if (view.snapshot) ingest(view.snapshot);
  }, [view.snapshot]);
  return s;
}


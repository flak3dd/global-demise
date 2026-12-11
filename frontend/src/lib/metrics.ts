import type { PortfolioView, PositionView } from "../api/types";
import { fmtNum, fmtSignedBps, fmtSignedUsd, signClass } from "./format";

/**
 * Single source of truth for headline portfolio metrics. Every surface (command bar, sticky bar,
 * equity cards, engine stats, ledgers) derives from the SAME snapshot via these helpers so the
 * numbers never disagree by a cent or by unit.
 */
export interface PortfolioMetrics {
  equity: number | null;
  startEq: number;
  /** equity − starting equity (header "Total P&L"). */
  totalPnl: number | null;
  totalRetPct: number | null;
  /** Account value minus the 100% T-bill cash twin ($) and the same in bps of starting capital. */
  vsTbillUsd: number | null;
  vsTbillBps: number | null;
  vsPassiveUsd: number | null;
  vsPassiveBps: number | null;
  /** Peak-to-trough drawdown of the primary ledger, as a POSITIVE magnitude in percent (1.10 = 1.10%). */
  maxDdPct: number | null;
  /** Initial margin used ÷ equity (fraction, 0.12 = 12%). */
  marginUsedFrac: number | null;
  /** Sum of open-position unrealized P&L (same number in header pill, nav badge and cards). */
  openUpnl: number;
  realizedPnl: number | null;
}

export const DEFAULT_START_EQUITY = 250_000;

export function portfolioMetrics(p: PortfolioView | null | undefined): PortfolioMetrics {
  const startEq = p?.starting_equity || DEFAULT_START_EQUITY;
  const equity = p ? p.equity : null;
  const totalPnl = equity !== null ? equity - startEq : null;
  const led = (id: string) => p?.ledgers.find((l) => l.id === id);
  const tbill = led("tbill_cash");
  const passive = led("passive_roll");
  const primary = led("full_v32");
  const vsTbillUsd = equity !== null && tbill ? equity - tbill.equity : null;
  const vsPassiveUsd = equity !== null && passive ? equity - passive.equity : null;
  return {
    equity,
    startEq,
    totalPnl,
    totalRetPct: totalPnl !== null ? (totalPnl / startEq) * 100 : null,
    vsTbillUsd,
    vsTbillBps: vsTbillUsd !== null ? (vsTbillUsd / startEq) * 10_000 : null,
    vsPassiveUsd,
    vsPassiveBps: vsPassiveUsd !== null ? (vsPassiveUsd / startEq) * 10_000 : null,
    maxDdPct: primary ? Math.abs(primary.max_dd_pct) : null,
    marginUsedFrac: p && p.equity > 0 ? p.initial_margin_used / p.equity : null,
    openUpnl: (p?.positions ?? []).reduce((a, x) => a + x.unrealized_pnl, 0),
    realizedPnl: p ? p.realized_pnl : null,
  };
}

/** "vs T-bill" is ALWAYS shown as dollars first, bps secondary: "+$58.21 (+2.3 bps)". */
export function fmtVsTbill(usd: number | null | undefined, bps: number | null | undefined, usdDigits = 2): string {
  if (usd === null || usd === undefined || !Number.isFinite(usd)) return "—";
  const b = bps === null || bps === undefined ? "" : ` (${fmtSignedBps(bps, 1)})`;
  return `${fmtSignedUsd(usd, usdDigits)}${b}`;
}

/** Drawdown is ALWAYS displayed as a negative percentage ("−1.10%"), coloured `neg` when non-trivial. */
export function fmtDrawdown(ddPctMagnitude: number | null | undefined, digits = 2): string {
  if (ddPctMagnitude === null || ddPctMagnitude === undefined || !Number.isFinite(ddPctMagnitude)) return "—";
  const m = Math.abs(ddPctMagnitude);
  const s = fmtNum(m, digits);
  return s.replace(/[0.,]/g, "") === "" ? `${s}%` : `\u2212${s}%`;
}
export const drawdownClass = (ddPctMagnitude: number | null | undefined): "neg" | "flat" =>
  ddPctMagnitude !== null && ddPctMagnitude !== undefined && Math.abs(ddPctMagnitude) >= 0.005 ? "neg" : "flat";

/** P&L sign class (green/red are reserved for P&L / gains-losses only). */
export const pnlClass = (v: number | null | undefined) => signClass(v, 0.005);

export const REALIZED_PNL_TIP =
  "Realized P&L = closed-trade P&L (after fees & slippage) + roll P&L + T-bill interest earned on idle cash. " +
  "It can therefore be positive while the closed-trade total is negative.";

// ---- Position roll-ups (net per market + legs) ---------------------------------------------------

export interface NetPosition {
  root: string;
  exec_symbol: string;
  /** Signed net contracts (long > 0, short < 0) summed across legs. */
  netQty: number;
  side: "LONG" | "SHORT" | "FLAT";
  upnl: number;
  notional: number;
  stopRisk: number;
  legs: PositionView[];
}

/** Signed quantity of one leg (backend `qty` may be unsigned with a `side` string). */
export function signedQty(p: PositionView): number {
  const abs = Math.abs(p.qty);
  return p.side.toUpperCase() === "SHORT" || p.qty < 0 ? -abs : abs;
}

/** Net position per market root, in the order first seen (stable). */
export function netPositions(positions: readonly PositionView[]): NetPosition[] {
  const by = new Map<string, NetPosition>();
  for (const p of positions) {
    let n = by.get(p.root);
    if (!n) {
      n = { root: p.root, exec_symbol: p.exec_symbol, netQty: 0, side: "FLAT", upnl: 0, notional: 0, stopRisk: 0, legs: [] };
      by.set(p.root, n);
    }
    n.netQty += signedQty(p);
    n.upnl += p.unrealized_pnl;
    n.notional += Math.abs(p.notional_usd);
    n.stopRisk += p.open_stop_risk_usd;
    n.legs.push(p);
  }
  for (const n of by.values()) {
    const q = Math.abs(n.netQty) < 1e-9 ? 0 : n.netQty;
    n.netQty = q;
    n.side = q > 0 ? "LONG" : q < 0 ? "SHORT" : "FLAT";
  }
  return [...by.values()];
}

/** Signed net held contracts per root (for sizing comparisons). */
export function netQtyByRoot(positions: readonly PositionView[]): Record<string, number> {
  const out: Record<string, number> = {};
  for (const n of netPositions(positions)) out[n.root] = n.netQty;
  return out;
}

// ---- Human labels for internal ids ---------------------------------------------------------------

const HUMAN: Record<string, string> = {
  rv_standin: "RV stand-in",
  iv_standin: "IV stand-in",
  full_v32: "Primary",
  tbill_cash: "T-bill cash",
  passive_roll: "Passive roll",
  profile_active: "Active profile",
  profile_patient: "Patient profile",
  cfd_realistic: "CFD reality check",
  whole_contract_realistic: "Whole-lot reality check",
};

/** Map internal snake_case ids to human labels (`rv_standin` → "RV stand-in"). */
export function humanLabel(id: string): string {
  const k = id.trim();
  if (HUMAN[k]) return HUMAN[k]!;
  if (!/_/.test(k)) return k;
  const s = k.replace(/_/g, " ");
  return s.charAt(0).toUpperCase() + s.slice(1);
}

/** Internal news-cluster ids like `nc-0003` are not operator-facing. */
export const isInternalClusterId = (id: string) => /^nc-\d+$/i.test(id.trim());

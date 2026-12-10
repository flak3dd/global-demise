import type { UTCTimestamp } from "lightweight-charts";
import { priceDigitsForTick } from "./domain";

/** ISO-8601 → UTCTimestamp (whole seconds), the time unit lightweight-charts expects. */
export const toTime = (iso: string): UTCTimestamp => Math.floor(Date.parse(iso) / 1000) as UTCTimestamp;

const MINUS = "\u2212";
const TZ_ET = "America/New_York";

const etClock = new Intl.DateTimeFormat("en-US", {
  timeZone: TZ_ET,
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});
const utcClock = new Intl.DateTimeFormat("en-US", {
  timeZone: "UTC",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});
const etDate = new Intl.DateTimeFormat("en-US", {
  timeZone: TZ_ET,
  weekday: "short",
  day: "2-digit",
  month: "short",
  year: "numeric",
});
const etStampParts = new Intl.DateTimeFormat("en-US", {
  timeZone: TZ_ET,
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});
const etStampSecParts = new Intl.DateTimeFormat("en-US", {
  timeZone: TZ_ET,
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});
const etDayShort = new Intl.DateTimeFormat("en-US", { timeZone: TZ_ET, month: "short", day: "2-digit" });
const etHm = new Intl.DateTimeFormat("en-US", {
  timeZone: TZ_ET,
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

const valid = (d: Date) => !Number.isNaN(d.getTime());

export function fmtEtClock(iso: string | null | undefined): string {
  if (!iso) return "--:--:--";
  const d = new Date(iso);
  return valid(d) ? etClock.format(d) : "--:--:--";
}

export function fmtUtcHm(iso: string | null | undefined): string {
  if (!iso) return "--:--";
  const d = new Date(iso);
  return valid(d) ? utcClock.format(d) : "--:--";
}

export function fmtEtDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return valid(d) ? etDate.format(d) : "—";
}

/** Compact "MM-DD HH:MM" in ET, used for log rows, news items, and table cells. */
export function fmtEtStamp(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (!valid(d)) return "—";
  const p = Object.fromEntries(etStampParts.formatToParts(d).map((x) => [x.type, x.value]));
  return `${p.month ?? "--"}-${p.day ?? "--"} ${p.hour ?? "--"}:${p.minute ?? "--"}`;
}

export function fmtEpochEtDay(sec: number): string {
  return etDayShort.format(new Date(sec * 1000));
}
export function fmtEpochEtHm(sec: number): string {
  return etHm.format(new Date(sec * 1000));
}
export function fmtEpochEtClock(sec: number): string {
  return etClock.format(new Date(sec * 1000));
}
export function fmtEpochEtStamp(sec: number): string {
  return fmtEtStamp(new Date(sec * 1000).toISOString());
}
export function fmtEtStampSec(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (!valid(d)) return "—";
  const p = Object.fromEntries(etStampSecParts.formatToParts(d).map((x) => [x.type, x.value]));
  return `${p.month ?? "--"}-${p.day ?? "--"} ${p.hour ?? "--"}:${p.minute ?? "--"}:${p.second ?? "--"}`;
}
export function fmtEpochEtStampSec(sec: number): string {
  return fmtEtStampSec(new Date(sec * 1000).toISOString());
}

export function fmtNum(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  const s = Math.abs(v).toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
  return v < 0 && s.replace(/[0.,]/g, "") !== "" ? `${MINUS}${s}` : s;
}

export function fmtPrice(v: number | null | undefined, tick?: number): string {
  return fmtNum(v, priceDigitsForTick(tick));
}

export function fmtSigned(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  const s = fmtNum(Math.abs(v), digits);
  if (s.replace(/[0.,]/g, "") === "") return s;
  return `${v > 0 ? "+" : MINUS}${s}`;
}

export function fmtUsd(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  const s = fmtNum(Math.abs(v), digits);
  return v < 0 && s.replace(/[0.,]/g, "") !== "" ? `${MINUS}$${s}` : `$${s}`;
}

export function fmtSignedUsd(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  const s = fmtNum(Math.abs(v), digits);
  if (s.replace(/[0.,]/g, "") === "") return `$${s}`;
  return `${v > 0 ? "+" : MINUS}$${s}`;
}

/** Formats a decimal fraction (e.g. 0.2029 → "20.29%"). */
export function fmtPct(frac: number | null | undefined, digits = 2): string {
  if (frac === null || frac === undefined || !Number.isFinite(frac)) return "—";
  return `${fmtNum(frac * 100, digits)}%`;
}

/** Formats a signed decimal fraction (e.g. 0.2029 → "+20.29%"). */
export function fmtSignedPct(frac: number | null | undefined, digits = 2): string {
  if (frac === null || frac === undefined || !Number.isFinite(frac)) return "—";
  return `${fmtSigned(frac * 100, digits)}%`;
}

/** Formats a value already in percentage points (e.g. change_pct = 3.11 → "+3.11%"). */
export function fmtSignedPctDirect(pct: number | null | undefined, digits = 2): string {
  if (pct === null || pct === undefined || !Number.isFinite(pct)) return "—";
  return `${fmtSigned(pct, digits)}%`;
}

/** Formats a signed basis-points delta (e.g. +10.4 → "+10.4 bps"). */
export function fmtSignedBps(bps: number | null | undefined, digits = 1): string {
  if (bps === null || bps === undefined || !Number.isFinite(bps)) return "—";
  return `${fmtSigned(bps, digits)} bps`;
}

export function fmtInt(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return Math.round(v).toLocaleString("en-US");
}

/** Contract quantity: whole lots as integers ("3"), fractional lots with 2–3 decimals ("0.039", "0.50"). */
export function fmtQty(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  if (Number.isInteger(v)) return fmtInt(v);
  return fmtNum(v, Math.abs(v) >= 1 || Math.round(Math.abs(v) * 100) === Math.abs(v) * 100 ? 2 : 3);
}

/** Signed contract quantity ("+3", "−0.039"). */
export function fmtSignedQty(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  if (v === 0) return "0";
  return `${v > 0 ? "+" : MINUS}${fmtQty(Math.abs(v))}`;
}

/** Minutes → "6h 15m" / "45m" / "2d 3h". */
export function fmtDuration(min: number): string {
  if (!Number.isFinite(min) || min < 0) return "—";
  const m = Math.round(min);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 48) return `${h}h ${String(m % 60).padStart(2, "0")}m`;
  return `${Math.floor(h / 24)}d ${h % 24}h`;
}

export const signClass = (v: number | null | undefined, eps = 1e-9): "pos" | "neg" | "flat" =>
  v === null || v === undefined || !Number.isFinite(v) || Math.abs(v) < eps ? "flat" : v > 0 ? "pos" : "neg";

export const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v));

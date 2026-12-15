import type {
  BreakerName,
  CommoditySnapshot,
  EngineStatus,
  EventLevel,
  PanicKindName,
  RegimeName,
  SectorName,
  StateSnapshot,
} from "../api/types";

/** Fallback CME/CBOT 8-commodity universe order (Spec v3.2 §2.1) when snapshot has not loaded yet. */
export const UNIVERSE_ORDER: readonly string[] = ["CL", "GC", "NG", "SI", "HG", "ZC", "ZS", "ZW"];

/** Dynamic ordered universe from a live engine snapshot (supports core8, commodities17, financials14, cme31, all35). */
export function universeOrder(snap: StateSnapshot | null | undefined): readonly string[] {
  if (!snap) return UNIVERSE_ORDER;
  if (snap.engine.universe_order && snap.engine.universe_order.length > 0) {
    return snap.engine.universe_order;
  }
  const keys = Object.keys(snap.commodities);
  return keys.length > 0 ? keys : UNIVERSE_ORDER;
}

/** Dynamic ordered root keys when only a commodities map is available. */
export function universeOrderFromMap(
  commodities: Record<string, CommoditySnapshot> | undefined,
  explicit?: readonly string[],
): readonly string[] {
  if (explicit && explicit.length > 0) return explicit;
  if (commodities) {
    const keys = Object.keys(commodities);
    if (keys.length > 0) return keys;
  }
  return UNIVERSE_ORDER;
}

export const SECTOR_ORDER: readonly SectorName[] = [
  "energy",
  "metals",
  "grains",
  "livestock",
  "softs",
  "equities",
  "fx",
  "rates",
];

export const SECTOR_LABEL: Record<SectorName, string> = {
  energy: "Energy",
  metals: "Metals",
  grains: "Grains",
  livestock: "Livestock",
  softs: "Softs",
  equities: "Equities",
  fx: "FX",
  rates: "Rates",
};

export const SHORT_COMMODITY_NAME: Record<string, string> = {
  // Core 8 commodities
  CL: "WTI Crude",
  GC: "Gold",
  NG: "Nat Gas",
  SI: "Silver",
  HG: "Copper",
  ZC: "Corn",
  ZS: "Soybeans",
  ZW: "Wheat",
  // Expanded physical commodities
  RB: "RBOB Gas",
  HO: "ULSD Diesel",
  PL: "Platinum",
  ZM: "Soy Meal",
  ZL: "Soy Oil",
  KE: "KC Wheat",
  LE: "Live Cattle",
  GF: "Feeder Cattle",
  HE: "Lean Hogs",
  // Tier-2 ICE Softs
  SB: "Sugar #11",
  KC: "Coffee",
  CC: "Cocoa",
  CT: "Cotton #2",
  // Equities
  ES: "S&P 500",
  NQ: "Nasdaq 100",
  RTY: "Russell 2000",
  YM: "Dow 30",
  // G10 FX
  "6E": "Euro FX",
  "6J": "Jap. Yen",
  "6B": "Brit. Pound",
  "6A": "Aussie $",
  "6C": "Can. Dollar",
  "6S": "Swiss Franc",
  // US Treasury Rates
  ZT: "2Y T-Note",
  ZF: "5Y T-Note",
  ZN: "10Y T-Note",
  ZB: "30Y T-Bond",
};

export const REGIMES: readonly RegimeName[] = ["calm", "anxiety", "panic", "euphoria"];

/** Unified dark-terminal regime palette (matches tokens.css). */
export const REGIME_COLOR: Record<RegimeName, string> = {
  calm: "#2dd4bf",
  anxiety: "#f59e0b",
  panic: "#f43f5e",
  euphoria: "#c084fc",
};

/** Operator meaning of each per-commodity regime (Spec v3.2 §4–§5). */
export const REGIME_BLURB: Record<RegimeName, string> = {
  calm: "Normal volatility and curve structure — trading at 100% target position size.",
  anxiety: "Volatility or option skew is elevated — position size scaled down (Anxiety regime).",
  panic: "Sharp market stress — new entries restricted unless rebound rules confirm.",
  euphoria: "Crowded positioning and stretched price — open longs trimmed in 10% steps.",
};

export type Tone = "ok" | "warn" | "bad" | "neutral";

export const PANIC_KIND_META: Record<
  PanicKindName,
  { label: string; short: string; tone: Tone; note: string }
> = {
  supply_shock: {
    label: "Supply Shock",
    short: "SUPPLY SHOCK",
    tone: "warn",
    note: "Physical scarcity / backwardation spike — H1 fade blocked (do not fade shortages).",
  },
  demand_collapse: {
    label: "Demand Collapse",
    short: "DEMAND COLLAPSE",
    tone: "ok",
    note: "Growth / demand selloff with intact curve — H1 2nd-contract rebound eligible.",
  },
  macro_liquidation: {
    label: "Macro Liquidation",
    short: "MACRO LIQ",
    tone: "ok",
    note: "Cross-asset margin deleveraging — H1 2nd-contract rebound eligible once F̃ decelerates.",
  },
  unclassified: {
    label: "Unclassified",
    short: "UNCLASSIFIED",
    tone: "neutral",
    note: "Baseline state or mixed cross-signals; awaiting unambiguous Panic signature.",
  },
};

export const BREAKER_TONE: Record<BreakerName, "ok" | "warn" | "bad"> = {
  normal: "ok",
  risk_halved: "warn",
  probation: "warn",
  halted: "bad",
  locked: "bad",
};

export const BREAKER_LABEL: Record<BreakerName, string> = {
  normal: "Protected",
  risk_halved: "Risk Halved",
  probation: "Probation",
  halted: "Halted",
  locked: "Locked",
};

export const ENGINE_LABEL: Record<EngineStatus, string> = {
  warming: "Warming",
  running: "Running",
  paused: "Paused",
  killed: "Killed",
  stopped: "Stopped",
};

export const LEVELS: readonly EventLevel[] = ["info", "warn", "error", "trade"];

export const POS = "#2dd4bf";
export const NEG = "#fb7185";
export const INFO = "#60a5fa";

/**
 * Synthetic replay speed presets.
 * Backend `SpeedRequest` enforces `0.05 <= bar_interval_s <= 60.0` (default 0.5s = 5×).
 */
export const SPEED_PRESETS: readonly { label: string; intervalS: number; tip: string }[] = [
  { label: "1×", intervalS: 2.0, tip: "1× pace (2.0s per 5m bar)" },
  { label: "5×", intervalS: 0.5, tip: "5× pace (0.5s per 5m bar — default)" },
  { label: "20×", intervalS: 0.15, tip: "20× pace (0.15s per 5m bar)" },
  { label: "60×", intervalS: 0.05, tip: "60× max pace (0.05s per 5m bar)" },
];

/** Decimal places appropriate for a contract's minimum tick increment. */
export function priceDigitsForTick(tick: number | undefined): number {
  if (!tick || !Number.isFinite(tick) || tick <= 0) return 2;
  if (tick < 0.000001) return 7; // 6J: 0.0000005
  if (tick < 0.00001) return 6;
  if (tick < 0.0001) return 5; // 6E/6A/6C/6S: 0.00005
  if (tick < 0.001) return 4; // HG: 0.0005, RB/HO: 0.0001, 6B: 0.0001
  // US Treasury fractional ticks (1/128 = 0.0078125, 1/64 = 0.015625, 1/32 = 0.03125)
  if (tick < 0.05 && Math.abs(tick * 128 - Math.round(tick * 128)) < 1e-6 && tick * 100 !== Math.round(tick * 100)) {
    return 4;
  }
  if (tick < 0.01) return 3; // NG: 0.001, SI: 0.005
  return 2; // CL: 0.01, GC: 0.10, ZC/ZS/ZW/ES/NQ: 0.25
}

/** Authoritative IV30 source tag per Spec v3.2 §3.2. */
export function ivSourceLabel(root: string, standin: boolean): { text: string; standin: boolean } {
  if (standin) return { text: "RV STAND-IN", standin: true };
  if (root === "CL") return { text: "CBOE OVX", standin: false };
  if (root === "GC") return { text: "CBOE GVZ", standin: false };
  if (root === "ES") return { text: "CBOE VIX", standin: false };
  if (root === "SI") return { text: "SLV OPT IV", standin: false };
  if (root === "NG") return { text: "UNG OPT IV", standin: false };
  return { text: "IMPLIED VOL", standin: false };
}

/** Closed-schema news channel display label & accent hue (aligned with tokens.css). */
export function channelMeta(channel: string): { label: string; color: string } {
  switch (channel) {
    case "POLICY_OPEC":
      return { label: "OPEC / Policy", color: "#f59e0b" };
    case "SUPPLY_DISRUPTION":
      return { label: "Supply Disruption", color: "#fb7185" };
    case "INVENTORY_SURPRISE":
      return { label: "Inventory", color: "#2dd4bf" };
    case "WEATHER_CROP":
      return { label: "Weather / Crop", color: "#60a5fa" };
    case "MACRO_RATES_USD":
      return { label: "Macro / USD", color: "#c084fc" };
    case "GEOPOLITICAL":
      return { label: "Geopolitical", color: "#f97316" };
    default:
      return { label: channel.replace(/_/g, " "), color: "#8490a3" };
  }
}

export function hexA(hex: string, alpha: number): string {
  const h = hex.replace("#", "");
  const r = parseInt(h.slice(0, 2), 16);
  const g = parseInt(h.slice(2, 4), 16);
  const b = parseInt(h.slice(4, 6), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

/** Concise plain-language regime summary. */
export const REGIME_PLAIN: Record<RegimeName, string> = {
  calm: "Normal volatility — 100% position sizing.",
  anxiety: "Volatility elevated — position size scaled to 65%.",
  panic: "High market stress — new risk restricted.",
  euphoria: "Crowded rally — active longs trimmed in 10% steps.",
};

export const REGIME_LABEL: Record<RegimeName, string> = {
  calm: "Calm",
  anxiety: "Anxiety",
  panic: "Panic",
  euphoria: "Euphoria",
};

/** Plain-language circuit-breaker meaning. */
export const BREAKER_PLAIN: Record<BreakerName, string> = {
  normal: "Protected — trading normally at 100% risk budget",
  risk_halved: "Drawdown cushion active — position sizing cut to 50%",
  probation: "On 10-trade probation after manual reset (50% risk)",
  halted: "New trades paused after 20-day drawdown limit",
  locked: "Account locked — requires manual Reset to resume",
};

/** Friendly plain-English label for trade exit reasons. */
export function humanizeExitReason(raw: string): string {
  const k = raw.trim().toLowerCase();
  if (!k) return "Closed";
  const map: Record<string, string> = {
    rebalance: "Target Rebalance",
    target_rebalance: "Target Rebalance",
    signal_flip: "Signal Reversal",
    direction_flip: "Signal Reversal",
    stop: "Protective Stop",
    oco_stop: "Protective Stop",
    stop_loss: "Protective Stop",
    disaster_stop: "Protective Stop",
    target: "Profit Target",
    take_profit: "Profit Target",
    oco_target: "Profit Target",
    horizon: "Time Horizon",
    time_stop: "Time Horizon",
    roll: "Contract Roll",
    calendar_roll: "Contract Roll",
    flatten: "Manual Flatten",
    manual_flatten: "Manual Flatten",
    operator_flatten: "Manual Flatten",
    kill: "Kill Switch",
    kill_switch: "Kill Switch",
    breaker: "Circuit Breaker",
    circuit_breaker: "Circuit Breaker",
    daily_stop: "Daily Loss Stop",
    euphoria_trim: "Euphoria Trim",
    step_trim: "Euphoria Trim",
    watch_only: "Switched to Watch",
  };
  if (map[k]) return map[k]!;
  return k
    .split(/[_\s-]+/)
    .filter(Boolean)
    .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
    .join(" ");
}

/** Friendly plain-English label for strategy sleeve / hypothesis. */
export function humanizeSleeve(sleeve: string, hypothesis: string): string {
  const h = hypothesis.trim();
  const s = sleeve.trim().toLowerCase();
  if (h === "H5+H6" || s === "book") return "Carry + Trend";
  if (h.startsWith("H1")) return "Panic Rebound (H1)";
  if (h.startsWith("H2")) return "Euphoria Trim (H2)";
  if (h.startsWith("H3")) return "News Tactical (H3)";
  if (h.startsWith("H4")) return "Crowding Trim (H4)";
  return h || sleeve || "Core Strategy";
}

/** Friendly plain-English explanation of why a market has its current lot size. */
export function humanizeBindingCap(raw: string, activeTrading: boolean, fractional: number, held: number): string {
  if (!activeTrading && held === 0) return "Watching only (orders off)";
  const k = raw.trim().toLowerCase();
  if (held === 0 && Math.abs(fractional) > 0 && Math.abs(fractional) < 1 && k.startsWith("lot_rounding")) {
    return "Signal < 1 whole contract (Shadow book)";
  }
  if (k === "edge_below_cost") return "Suppressed — expected edge < execution friction";
  if (k === "cfd_mco_buffer_cap") return "Capped by 2× CFD MCO safety buffer";
  if (k.startsWith("lot_step")) return "Below the minimum fractional lot";
  if (k.includes("watch") || k.includes("inactive")) return "Watching only (orders off)";
  if (k.includes("round") || k.includes("zero") || k.includes("min_lot") || k.includes("floor")) {
    return "Below 1 whole contract";
  }
  if (k.includes("stop") || k.includes("risk")) return "Sized by stop-loss risk budget";
  if (k.includes("margin")) return "Capped by available margin";
  if (k.includes("20x")) return "Capped by 20× Gold leverage limit";
  if (k.includes("10x")) return "Capped by 10× commodity leverage limit";
  if (k.includes("5x")) return "Capped by 5× CFD portfolio leverage limit";
  if (k.includes("notional")) return "Capped by portfolio exposure limit";
  if (k.includes("vol")) return "Scaled by market volatility";
  if (k.includes("breaker") || k.includes("halt") || k.includes("lock")) return "Paused by circuit breaker";
  if (!k || k === "none" || k === "nominal") {
    return held !== 0 ? "Active target size" : "Neutral signal";
  }
  return raw
    .replace(/_/g, " ")
    .replace(/\b\w/g, (m) => m.toUpperCase());
}

/** Human-friendly directional bias label from D_c in [-1, 1]. */
export function signalSummary(direction: number): { label: string; cls: "pos" | "neg" | "muted" } {
  if (direction >= 0.35) return { label: "Bullish", cls: "pos" };
  if (direction >= 0.08) return { label: "Mildly Bullish", cls: "pos" };
  if (direction <= -0.35) return { label: "Bearish", cls: "neg" };
  if (direction <= -0.08) return { label: "Mildly Bearish", cls: "neg" };
  return { label: "Neutral", cls: "muted" };
}

/** Short operational flag for a commodity's live tradability. */
export function marketFlag(
  c: CommoditySnapshot,
): { text: string; short: string; tone: "warn" | "bad" | "muted"; tip: string } | null {
  if (c.limit_locked) {
    return {
      text: "Limit locked",
      short: "LIMIT",
      tone: "bad",
      tip: "Price is at the exchange daily limit; orders cannot fill.",
    };
  }
  if (c.stale) {
    return {
      text: "Stale quote",
      short: "STALE",
      tone: "warn",
      tip: "No fresh price recently; new entries are frozen.",
    };
  }
  if (c.event_blackout) {
    return {
      text: "Event blackout",
      short: "EVT BLK",
      tone: "warn",
      tip: `Scheduled-event blackout${c.active_event ? `: ${c.active_event}` : ""}. New entries paused.`,
    };
  }
  if (c.in_roll_window) {
    return {
      text: "Roll window",
      short: `ROLL ${c.days_to_roll}d`,
      tone: "warn",
      tip: `In active contract roll window (roll date ${c.roll_date}).`,
    };
  }
  if (!c.session_open) {
    return {
      text: "Maint. halt",
      short: "CLOSED",
      tone: "muted",
      tip: "Exchange session closed (daily maintenance halt).",
    };
  }
  return null;
}

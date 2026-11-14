import { useSyncExternalStore } from "react";

/** Unified workspace views (keyboard shortcuts 1–5). */
export type WorkspaceTab = "trading" | "positions" | "market" | "world" | "risk";
/** Alias retained for compatibility across components. */
export type AdvancedTab = WorkspaceTab;

export type RailFilter = "all" | "active" | "positions";
export type ActivityScope = "all" | "selected";

export interface WorkspaceTabMeta {
  id: WorkspaceTab;
  label: string;
  short: string;
  scope: "market" | "portfolio" | "hybrid";
  hint: string;
}

export const WORKSPACE_TABS: readonly WorkspaceTabMeta[] = [
  {
    id: "trading",
    label: "Trading",
    short: "Trading",
    scope: "market",
    hint: "Open positions, clean price chart, market summary & recent trades",
  },
  {
    id: "positions",
    label: "Positions & Trades",
    short: "Positions",
    scope: "portfolio",
    hint: "Open contracts, closed trade history, 8-market target sizing & rolls",
  },
  {
    id: "market",
    label: "Market Analysis",
    short: "Analysis",
    scope: "market",
    hint: "Futures curve, volatility, CFTC positioning, price range outlook & news",
  },
  {
    id: "world",
    label: "World Risks",
    short: "World",
    scope: "hybrid",
    hint: "CFR Global Conflict Map & geopolitical risk impact across all 8 markets",
  },
  {
    id: "risk",
    label: "Risk & Strategy",
    short: "Risk",
    scope: "portfolio",
    hint: "Margin & drawdown safety limits, strategy switches (H1–H6), benchmarks & audit log",
  },
];

const TAB_KEY = "msa.workspaceTab";
const LEGACY_TAB_KEY = "msa.advancedTab";
const RAIL_KEY = "msa.railCollapsed";
const ACTIVITY_SCOPE_KEY = "msa.activityScope";

function normalizeTab(raw: string | null): WorkspaceTab {
  if (!raw) return "trading";
  if (raw === "terminal" || raw === "overview") return "trading";
  if (raw === "activity") return "positions";
  if (raw === "curve") return "market";
  if (raw === "signals") return "risk";
  if (WORKSPACE_TABS.some((t) => t.id === raw)) return raw as WorkspaceTab;
  return "trading";
}

interface Prefs {
  tab: WorkspaceTab;
  railCollapsed: boolean;
  railFilter: RailFilter;
  activityScope: ActivityScope;
}

function read(): Prefs {
  let tab: WorkspaceTab = "trading";
  let railCollapsed = false;
  let activityScope: ActivityScope = "all";
  try {
    const storedTab = localStorage.getItem(TAB_KEY) ?? localStorage.getItem(LEGACY_TAB_KEY);
    tab = normalizeTab(storedTab);
    railCollapsed = localStorage.getItem(RAIL_KEY) === "1";
    activityScope = localStorage.getItem(ACTIVITY_SCOPE_KEY) === "selected" ? "selected" : "all";
  } catch {
    /* storage unavailable */
  }
  return { tab, railCollapsed, railFilter: "all", activityScope };
}

let prefs: Prefs = read();
const listeners = new Set<() => void>();

function set(patch: Partial<Prefs>): void {
  prefs = { ...prefs, ...patch };
  try {
    localStorage.setItem(TAB_KEY, prefs.tab);
    localStorage.setItem(RAIL_KEY, prefs.railCollapsed ? "1" : "0");
    localStorage.setItem(ACTIVITY_SCOPE_KEY, prefs.activityScope);
  } catch {
    /* storage unavailable */
  }
  for (const l of listeners) l();
}

const subscribe = (fn: () => void) => {
  listeners.add(fn);
  return () => listeners.delete(fn);
};

export const uiPrefs = {
  get: () => prefs,
  setTab: (tab: WorkspaceTab) => set({ tab }),
  /** Jump directly to a workspace view. */
  open: (tab: WorkspaceTab) => set({ tab }),
  setRailCollapsed: (railCollapsed: boolean) => set({ railCollapsed }),
  toggleRail: () => set({ railCollapsed: !prefs.railCollapsed }),
  setRailFilter: (railFilter: RailFilter) => set({ railFilter }),
  setActivityScope: (activityScope: ActivityScope) => set({ activityScope }),
};

export function useUiPrefs(): Prefs & typeof uiPrefs {
  const p = useSyncExternalStore(subscribe, uiPrefs.get, uiPrefs.get);
  return { ...p, ...uiPrefs };
}

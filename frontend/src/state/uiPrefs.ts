import { useSyncExternalStore } from "react";

/** Workspace pages (keyboard shortcuts 1–7), routed by URL hash (`#/overview`, `#/markets`, …). */
export type WorkspaceTab = "trading" | "positions" | "market" | "world" | "risk" | "ledgers" | "studio";
/** Alias retained for compatibility across components. */
export type AdvancedTab = WorkspaceTab;

export type RailFilter = "all" | "active" | "positions";
export type ActivityScope = "all" | "selected";

export interface WorkspaceTabMeta {
  id: WorkspaceTab;
  /** URL hash slug (`#/<slug>`). */
  slug: string;
  label: string;
  short: string;
  scope: "market" | "portfolio" | "hybrid";
  hint: string;
}

export const WORKSPACE_TABS: readonly WorkspaceTabMeta[] = [
  {
    id: "trading",
    slug: "overview",
    label: "Overview",
    short: "Overview",
    scope: "portfolio",
    hint: "Account equity, open positions, trade-entry signal check & recent trades",
  },
  {
    id: "positions",
    slug: "positions",
    label: "Positions & Trades",
    short: "Positions",
    scope: "portfolio",
    hint: "Open contracts, closed trade history, 8-market target sizing & rolls",
  },
  {
    id: "market",
    slug: "markets",
    label: "Markets",
    short: "Markets",
    scope: "market",
    hint: "Price chart, futures curve & sentiment, signal inputs, outlook & news for the selected market",
  },
  {
    id: "world",
    slug: "world",
    label: "World Risks",
    short: "World",
    scope: "hybrid",
    hint: "CFR Global Conflict Map & geopolitical risk impact across all 8 markets",
  },
  {
    id: "risk",
    slug: "risk",
    label: "Risk & Sizing",
    short: "Risk",
    scope: "portfolio",
    hint: "Margin & drawdown safety limits, target sizing, strategy switches (H1–H6) & audit log",
  },
  {
    id: "ledgers",
    slug: "ledgers",
    label: "Ledgers & Strategy",
    short: "Ledgers",
    scope: "portfolio",
    hint: "Validation books, strategy-profile shadow ledgers & the active profile's parameters",
  },
  {
    id: "studio",
    slug: "studio",
    label: "Strategy Studio",
    short: "Studio",
    scope: "portfolio",
    hint: "Declarative YAML strategy authoring, AST sandbox validation, 5y backtests & shadow leaderboard",
  },
];

function tabFromHash(): WorkspaceTab | null {
  if (typeof window === "undefined") return null;
  const slug = window.location.hash.replace(/^#\/?/, "").split(/[/?]/)[0] ?? "";
  const hit = WORKSPACE_TABS.find((t) => t.slug === slug || t.id === slug);
  return hit ? hit.id : null;
}

function writeHash(tab: WorkspaceTab): void {
  if (typeof window === "undefined") return;
  const slug = WORKSPACE_TABS.find((t) => t.id === tab)?.slug ?? tab;
  if (tabFromHash() === tab) return;
  if (window.location.hash) window.location.hash = `/${slug}`; // history entry → Back/Forward work
  else window.history.replaceState(null, "", `#/${slug}`);
}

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
    tab = tabFromHash() ?? normalizeTab(storedTab);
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
  writeHash(prefs.tab);
  for (const l of listeners) l();
}

if (typeof window !== "undefined") {
  writeHash(prefs.tab);
  window.addEventListener("hashchange", () => {
    const t = tabFromHash();
    if (t && t !== prefs.tab) set({ tab: t });
  });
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

import { useEffect, useState, useSyncExternalStore } from "react";
import { api } from "../api/client";
import type { ConflictsResponse, OutlookView } from "../api/types";
import type { ConsoleView } from "./store";

/** GROK World UI + data store (read-only view; the backend's conflict channel is what feeds trading). */
export type WorldFocus = "all" | "market";

interface WorldState {
  data: ConflictsResponse | null;
  error: string | null;
  loading: boolean;
  fetchedVersion: number;
  fetchedAt: number;
  focus: WorldFocus;
  selected: string | null;
  region: string;
  statuses: readonly string[];
  activeOnly: boolean;
}

const FOCUS_KEY = "msa.worldFocus";
const readFocus = (): WorldFocus => {
  try {
    return localStorage.getItem(FOCUS_KEY) === "all" ? "all" : "market";
  } catch {
    return "market";
  }
};

let state: WorldState = {
  data: null,
  error: null,
  loading: false,
  fetchedVersion: -1,
  fetchedAt: 0,
  focus: readFocus(),
  selected: null,
  region: "",
  statuses: [],
  activeOnly: false,
};
const listeners = new Set<() => void>();
const set = (patch: Partial<WorldState>) => {
  state = { ...state, ...patch };
  for (const l of listeners) l();
};
const subscribe = (fn: () => void) => {
  listeners.add(fn);
  return () => listeners.delete(fn);
};

let inflight: Promise<void> | null = null;
const REFRESH_MS = 30_000;

function fetchNow(version: number): Promise<void> {
  if (inflight) return inflight;
  set({ loading: true });
  inflight = api
    .conflicts()
    .then((data) => set({ data, error: null, fetchedVersion: version, fetchedAt: Date.now() }))
    .catch((e: unknown) => set({ error: e instanceof Error ? e.message : String(e) }))
    .finally(() => {
      inflight = null;
      set({ loading: false });
    });
  return inflight;
}

export const worldStore = {
  get: () => state,
  /** Refetch when the backend's world version changes, or every 30 s (live regimes / wire matches). */
  ensure(version: number | undefined) {
    if (version === undefined) return;
    const stale = Date.now() - state.fetchedAt > REFRESH_MS;
    if (version !== state.fetchedVersion || stale) void fetchNow(version);
  },
  setFocus(focus: WorldFocus) {
    try {
      localStorage.setItem(FOCUS_KEY, focus);
    } catch {
      /* storage unavailable */
    }
    set({ focus });
  },
  select: (slug: string | null) => set({ selected: slug }),
  setRegion: (region: string) => set({ region }),
  toggleStatus(s: string) {
    const has = state.statuses.includes(s);
    set({ statuses: has ? state.statuses.filter((x) => x !== s) : [...state.statuses, s] });
  },
  setActiveOnly: (activeOnly: boolean) => set({ activeOnly }),
  clearFilters: () => set({ region: "", statuses: [], activeOnly: false }),
};

/** Subscribe to the world store and keep it fresh against the snapshot's `world.version`. */
export function useWorld(version: number | undefined): WorldState {
  const s = useSyncExternalStore(subscribe, worldStore.get, worldStore.get);
  useEffect(() => {
    worldStore.ensure(version);
    const id = window.setInterval(() => worldStore.ensure(version), REFRESH_MS);
    return () => window.clearInterval(id);
  }, [version]);
  return s;
}

/**
 * GROK outlook for the selected market. The snapshot carries the engine-selected root's outlook; if this
 * console's selection differs (e.g. another tab changed it), fall back to polling `/api/outlook/{root}`.
 */
export function useOutlook(view: ConsoleView): OutlookView | null {
  const root = view.selectedRoot;
  const fromSnap = view.snapshot?.outlook?.root === root ? view.snapshot.outlook : null;
  const [fetched, setFetched] = useState<OutlookView | null>(null);
  useEffect(() => {
    if (fromSnap) return;
    let cancelled = false;
    const load = () =>
      api
        .outlook(root)
        .then((o) => !cancelled && setFetched(o))
        .catch(() => !cancelled && setFetched(null));
    void load();
    const id = window.setInterval(load, 10_000);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [root, Boolean(fromSnap)]);
  return fromSnap ?? (fetched?.root === root ? fetched : null);
}

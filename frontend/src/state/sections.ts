import { useSyncExternalStore } from "react";

/** Open/closed state of every expandable section, persisted in localStorage (`msa.sections`). */
const KEY = "msa.sections";

let state: Record<string, boolean> = (() => {
  try {
    const raw = localStorage.getItem(KEY);
    const parsed: unknown = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? (parsed as Record<string, boolean>) : {};
  } catch {
    return {};
  }
})();
const listeners = new Set<() => void>();

function commit(next: Record<string, boolean>): void {
  state = next;
  try {
    localStorage.setItem(KEY, JSON.stringify(state));
  } catch {
    /* storage unavailable */
  }
  for (const l of listeners) l();
}

const subscribe = (fn: () => void) => {
  listeners.add(fn);
  return () => listeners.delete(fn);
};
const get = () => state;

export const sections = {
  isOpen: (id: string, defaultOpen: boolean) => state[id] ?? defaultOpen,
  set: (id: string, open: boolean) => commit({ ...state, [id]: open }),
  setMany: (ids: readonly string[], open: boolean) =>
    commit({ ...state, ...Object.fromEntries(ids.map((id) => [id, open])) }),
  /** Forget saved choices for these ids (back to each section's default). */
  reset: (ids: readonly string[]) => {
    const next = { ...state };
    for (const id of ids) delete next[id];
    commit(next);
  },
};

export function useSectionOpen(id: string, defaultOpen: boolean): [boolean, (open: boolean) => void] {
  const s = useSyncExternalStore(subscribe, get, get);
  return [s[id] ?? defaultOpen, (open: boolean) => sections.set(id, open)];
}

import { useEffect, useState } from "react";
import type { ConsoleView } from "./store";

/**
 * Truthful connection state for the header & controls:
 * - `loading`: socket not yet delivered a first snapshot.
 * - `offline`: socket is not open (closed / reconnecting) — figures are the last received snapshot.
 * - `stale`:   socket open but no message for > max(3 × tick interval, 30 s) while the engine is running
 *              with at least one market in session (paused / closed sessions legitimately send nothing).
 * - `live`:    fresh.
 */
export type Liveness = "loading" | "live" | "stale" | "offline";

export const STALE_FLOOR_MS = 30_000;

export function staleAfterMs(view: ConsoleView): number {
  const tick = view.snapshot?.engine.bar_interval_s ?? 0;
  return Math.max(3 * tick * 1000, STALE_FLOOR_MS);
}

export function computeLiveness(view: ConsoleView, now: number): Liveness {
  if (view.conn !== "open") return view.snapshot ? "offline" : view.everConnected ? "offline" : "loading";
  if (!view.snapshot) return "loading";
  const eng = view.snapshot.engine;
  const expectsTraffic =
    eng.status === "running" && Object.values(view.snapshot.commodities).some((c) => c.session_open);
  if (expectsTraffic && view.lastMsgAt > 0 && now - view.lastMsgAt > staleAfterMs(view)) return "stale";
  return "live";
}

/** Re-evaluates once per second so a silent socket flips to STALE without needing a new message. */
export function useLiveness(view: ConsoleView): { state: Liveness; ageS: number | null } {
  const [now, setNow] = useState(() => performance.now());
  useEffect(() => {
    const id = window.setInterval(() => setNow(performance.now()), 1000);
    return () => window.clearInterval(id);
  }, []);
  const t = Math.max(now, view.lastMsgAt);
  return {
    state: computeLiveness(view, t),
    ageS: view.lastMsgAt > 0 ? Math.max(0, Math.round((t - view.lastMsgAt) / 1000)) : null,
  };
}

/** Controls need an open stream and a snapshot. STALE keeps them enabled (emergency Kill/Flatten must stay
 *  reachable when only the tick feed is quiet); the header makes the staleness explicit instead. */
export const controlsEnabled = (l: Liveness) => l === "live" || l === "stale";

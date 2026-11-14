import { useMemo, useRef, useState } from "react";
import type { EventLevel } from "../api/types";
import { LEVELS } from "../lib/domain";
import { fmtEtClock, fmtEtStamp } from "../lib/format";
import { consoleStore, type ConsoleView } from "../state/store";
import { LevelGlyph } from "./icons";
import { EmptyState, Panel, Skeleton } from "./Panel";

const MAX_ROWS = 300;
type Preset = "all" | "trade" | "alerts" | "custom";

export function EventLog({
  view,
  scopeRoot = null,
}: {
  view: ConsoleView;
  scopeRoot?: string | null;
}) {
  const [enabled, setEnabled] = useState<ReadonlySet<EventLevel>>(new Set(LEVELS));
  const [preset, setPreset] = useState<Preset>("all");

  // Only rows arriving after initial backfill animate in.
  const baseline = useRef<number | null>(null);
  if (baseline.current === null && view.events.length && !view.syncing) {
    baseline.current = view.events[view.events.length - 1]!.id;
  }

  const scopedEvents = useMemo(() => {
    if (!scopeRoot) return view.events;
    return view.events.filter((e) => {
      const r = typeof e.data?.root === "string" ? e.data.root : null;
      return r === scopeRoot;
    });
  }, [view.events, scopeRoot]);

  const counts = useMemo(() => {
    const c: Record<EventLevel, number> = { info: 0, warn: 0, error: 0, trade: 0 };
    for (const e of scopedEvents) c[e.level] += 1;
    return c;
  }, [scopedEvents]);

  const rows = useMemo(() => {
    const out = [];
    for (let i = scopedEvents.length - 1; i >= 0 && out.length < MAX_ROWS; i--) {
      const e = scopedEvents[i]!;
      if (enabled.has(e.level)) out.push(e);
    }
    return out;
  }, [scopedEvents, enabled]);

  const applyPreset = (p: Preset) => {
    setPreset(p);
    if (p === "all") setEnabled(new Set(LEVELS));
    else if (p === "trade") setEnabled(new Set<EventLevel>(["trade"]));
    else if (p === "alerts") setEnabled(new Set<EventLevel>(["warn", "error"]));
  };

  const toggle = (l: EventLevel) => {
    setPreset("custom");
    setEnabled((s) => {
      const n = new Set(s);
      if (n.has(l)) n.delete(l);
      else n.add(l);
      return n;
    });
  };

  return (
    <Panel
      id="log"
      title={scopeRoot ? `System Activity & Audit Log · ${scopeRoot}` : "System Activity & Audit Log"}
      scope={scopeRoot ? "market" : "portfolio"}
      className="log-panel"
      meta={
        <div className="log-filters">
          <div className="tab-seg" role="group" aria-label="Quick event filter">
            <button
              type="button"
              className="tab-btn"
              aria-pressed={preset === "all"}
              onClick={() => applyPreset("all")}
            >
              All
            </button>
            <button
              type="button"
              className="tab-btn"
              aria-pressed={preset === "trade"}
              onClick={() => applyPreset("trade")}
            >
              Trade
            </button>
            <button
              type="button"
              className="tab-btn"
              aria-pressed={preset === "alerts"}
              onClick={() => applyPreset("alerts")}
            >
              Warn+Err
            </button>
          </div>
          <div className="chips" role="group" aria-label="Filter by level">
            {LEVELS.map((l) => (
              <button
                key={l}
                type="button"
                className="chip"
                data-level={l}
                aria-pressed={enabled.has(l)}
                onClick={() => toggle(l)}
              >
                <LevelGlyph level={l} size={10} />
                {l}
                <span className="num chip-count">{counts[l]}</span>
              </button>
            ))}
          </div>
        </div>
      }
    >
      {!view.snapshot && !view.events.length ? (
        <div className="panel-pad">
          <Skeleton lines={7} />
        </div>
      ) : rows.length === 0 ? (
        <div className="panel-pad">
          <EmptyState
            title={
              scopedEvents.length
                ? "No audit events match level filter"
                : scopeRoot
                  ? `No audit events tagged ${scopeRoot}`
                  : "No audit events yet"
            }
          >
            {scopedEvents.length
              ? "Select All above or re-enable an event level."
              : scopeRoot
                ? "Switch scope above to All 8 Markets to view portfolio-wide events."
                : "Regime transitions, rolls, fills, and operator actions stream here in real time."}
          </EmptyState>
        </div>
      ) : (
        <ol className="log" aria-label="Audit events, newest first">
          {rows.map((e) => {
            const evtRoot = typeof e.data?.root === "string" ? e.data.root : null;
            return (
              <li
                key={e.id}
                className="log-row"
                data-level={e.level}
                data-new={baseline.current !== null && e.id > baseline.current ? "true" : undefined}
              >
                <LevelGlyph level={e.level} />
                <time className="num log-ts" dateTime={e.ts} title={`${fmtEtClock(e.ts)} ET`}>
                  {fmtEtStamp(e.ts)}
                </time>
                <span className="log-kind mono">{e.kind.replace(/_/g, " ")}</span>
                <span className="log-msg">
                  {evtRoot ? (
                    <button
                      type="button"
                      className="comm-pill comm-pill-inline mono"
                      onClick={() => void consoleStore.selectRoot(evtRoot)}
                      title={`Inspect ${evtRoot}`}
                    >
                      {evtRoot}
                    </button>
                  ) : null}
                  <span className="visually-hidden">{e.level}: </span>
                  {e.message}
                </span>
              </li>
            );
          })}
        </ol>
      )}
    </Panel>
  );
}

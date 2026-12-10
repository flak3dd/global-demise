import { useEffect, useRef } from "react";
import type { ConsoleView } from "../state/store";
import { WORKSPACE_TABS, useUiPrefs } from "../state/uiPrefs";

/**
 * Clean 5-view navigation bar inside `.workspace-stage` (`position: sticky; top: 0`).
 * Keyboard shortcuts 1–5 remain active globally via `useShortcuts` without visual kbd clutter.
 */
export function WorkspaceNav({ view }: { view: ConsoleView }) {
  const { tab, setTab } = useUiPrefs();
  const positions = view.snapshot?.portfolio.positions ?? [];
  const openCount = positions.length;
  const closedCount = view.trades.length;
  const openUpnl = positions.reduce((acc, p) => acc + p.unrealized_pnl, 0);
  const tabsRef = useRef<HTMLDivElement>(null);

  // Edge-fade cue: tell CSS which side still has hidden tabs.
  useEffect(() => {
    const el = tabsRef.current;
    if (!el) return;
    const update = () => {
      const left = el.scrollLeft > 2;
      const right = el.scrollLeft + el.clientWidth < el.scrollWidth - 2;
      const v = left && right ? "both" : left ? "left" : right ? "right" : "";
      if (v) el.dataset.fade = v;
      else delete el.dataset.fade;
    };
    update();
    el.addEventListener("scroll", update, { passive: true });
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(update) : null;
    ro?.observe(el);
    return () => {
      el.removeEventListener("scroll", update);
      ro?.disconnect();
    };
  }, []);

  // Keep the active tab visible inside the scrollable strip.
  useEffect(() => {
    const strip = tabsRef.current;
    const el = strip?.querySelector<HTMLElement>('[aria-current="page"]');
    if (!strip || !el) return;
    // Horizontal only (scrollIntoView could also move the window vertically).
    const l = el.offsetLeft - strip.offsetLeft;
    if (l < strip.scrollLeft) strip.scrollLeft = l - 8;
    else if (l + el.offsetWidth > strip.scrollLeft + strip.clientWidth)
      strip.scrollLeft = l + el.offsetWidth - strip.clientWidth + 8;
  }, [tab]);

  return (
    <nav className="ws-nav" aria-label="Workspace views">
      <div className="ws-tabs" ref={tabsRef}>
        {WORKSPACE_TABS.map((t, idx) => {
          const active = tab === t.id;
          const isPositionsTab = t.id === "positions";
          return (
            <button
              key={t.id}
              type="button"
              className="ws-tab"
              aria-current={active ? "page" : undefined}
              onClick={() => setTab(t.id)}
              title={`${t.hint} (Key: ${idx + 1})`}
            >
              <span className="ws-tab-label">{t.label}</span>
              <span className="ws-tab-short">{t.short}</span>
              {isPositionsTab ? (
                openCount > 0 ? (
                  <span
                    className={`ws-tab-badge num ${openUpnl >= -0.01 ? "ws-tab-badge-pos" : "ws-tab-badge-neg"}`}
                  >
                    {openCount} Open
                  </span>
                ) : closedCount > 0 ? (
                  <span className="ws-tab-badge ws-tab-badge-muted num">{closedCount}</span>
                ) : null
              ) : null}
            </button>
          );
        })}
      </div>
    </nav>
  );
}

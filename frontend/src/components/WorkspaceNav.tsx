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

  return (
    <nav className="ws-nav" aria-label="Workspace views">
      <div className="ws-tabs">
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

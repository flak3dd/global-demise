import { useState } from "react";
import { api } from "../api/client";
import type { CommoditySnapshot, SectorName } from "../api/types";
import {
  REGIME_COLOR,
  REGIME_LABEL,
  SECTOR_LABEL,
  SECTOR_ORDER,
  SHORT_COMMODITY_NAME,
  UNIVERSE_ORDER,
  universeOrder,
} from "../lib/domain";
import { fmtPrice, fmtQty, fmtSignedPctDirect, fmtSignedUsd } from "../lib/format";
import { useActions } from "../state/actions";
import { consoleStore, type ConsoleView } from "../state/store";
import { useUiPrefs, type RailFilter } from "../state/uiPrefs";
import { Flash } from "./Flash";
import { IconRailCollapse, IconRailExpand } from "./icons";

function matchesFilter(c: CommoditySnapshot, netHeld: number, filter: RailFilter): boolean {
  if (filter === "active") return c.active_trading || netHeld !== 0;
  if (filter === "positions") return netHeld !== 0;
  return true;
}

/**
 * Position-first, low-noise 8-Commodity Watchlist Rail:
 * - Open positions sort to the top with emerald/rose row tint + bold `▲ LONG` / `▼ SHORT` + live uP&L pill.
 * - Flat rows stay quiet: Name, subtle root ticker, live price, % change, tiny regime dot, and calm Active/Watch toggle.
 * - Strict a11y: each <li> contains two sibling <button> elements (never nested).
 */
export function CommodityRail({ view }: { view: ConsoleView }) {
  const { run, busy } = useActions();
  const { railCollapsed, toggleRail, railFilter, setRailFilter } = useUiPrefs();
  const [sectorFilter, setSectorFilter] = useState<SectorName | "all">("all");
  const snap = view.snapshot;
  const offline = view.conn !== "open" || !snap;
  const roots = universeOrder(snap);

  const upnlByRoot: Record<string, number> = {};
  const qtyByRoot: Record<string, number> = {};
  if (snap) {
    for (const p of snap.portfolio.positions) {
      upnlByRoot[p.root] = (upnlByRoot[p.root] ?? 0) + p.unrealized_pnl;
      const signed = p.side.toUpperCase() === "SHORT" || p.qty < 0 ? -Math.abs(p.qty) : Math.abs(p.qty);
      qtyByRoot[p.root] = (qtyByRoot[p.root] ?? 0) + signed;
    }
  }
  const heldFor = (c: CommoditySnapshot) => qtyByRoot[c.root] ?? c.held_contracts;

  const ordered: CommoditySnapshot[] = snap
    ? roots
        .map((r) => snap.commodities[r])
        .filter((c): c is CommoditySnapshot => Boolean(c))
        .sort((a, b) => {
          const aPos = heldFor(a) !== 0 ? 1 : 0;
          const bPos = heldFor(b) !== 0 ? 1 : 0;
          return bPos - aPos;
        })
    : [];

  const availableSectors = SECTOR_ORDER.filter((sec) => ordered.some((c) => c.sector === sec));
  const showSectorStrip = !railCollapsed && (availableSectors.length > 3 || ordered.length > 8);
  const effectiveSector: SectorName | "all" =
    sectorFilter !== "all" && availableSectors.includes(sectorFilter) ? sectorFilter : "all";

  const posCount = ordered.filter((c) => heldFor(c) !== 0).length;
  const effectiveFilter: RailFilter =
    railFilter === "positions" && posCount === 0 ? "all" : railFilter;
  const visible = ordered.filter(
    (c) =>
      matchesFilter(c, heldFor(c), effectiveFilter) &&
      (effectiveSector === "all" || c.sector === effectiveSector),
  );

  const filters: { id: RailFilter; label: string }[] = [
    { id: "all", label: "All" },
    { id: "active", label: "Active" },
    ...(posCount > 0 ? [{ id: "positions" as const, label: `Open (${posCount})` }] : []),
  ];

  return (
    <aside
      className="crail"
      data-collapsed={railCollapsed || undefined}
      aria-label="Commodity markets watchlist"
    >
      <div className="crail-head">
        <span className="crail-title">Markets</span>

        {!railCollapsed ? (
          <div className="crail-filters" role="group" aria-label="Filter markets">
            {filters.map((f) => (
              <button
                key={f.id}
                type="button"
                className="crail-filter-btn"
                aria-pressed={effectiveFilter === f.id}
                onClick={() => setRailFilter(f.id)}
              >
                {f.label}
              </button>
            ))}
          </div>
        ) : null}

        <button
          type="button"
          className="icon-btn crail-collapse-btn"
          onClick={toggleRail}
          aria-expanded={!railCollapsed}
          aria-label={railCollapsed ? "Expand markets watchlist (B)" : "Collapse markets watchlist (B)"}
          title={railCollapsed ? "Expand watchlist (B)" : "Collapse watchlist (B)"}
        >
          {railCollapsed ? <IconRailExpand size={14} /> : <IconRailCollapse size={14} />}
        </button>
      </div>

      {showSectorStrip ? (
        <div className="crail-sectors" role="group" aria-label="Filter by sector">
          <button
            type="button"
            className="crail-filter-btn"
            aria-pressed={effectiveSector === "all"}
            onClick={() => setSectorFilter("all")}
          >
            All ({ordered.length})
          </button>
          {availableSectors.map((sec) => (
            <button
              key={sec}
              type="button"
              className="crail-filter-btn"
              aria-pressed={effectiveSector === sec}
              onClick={() => setSectorFilter(sec)}
            >
              {SECTOR_LABEL[sec]}
            </button>
          ))}
        </div>
      ) : null}

      {!snap ? (
        <div className="crail-skeleton" aria-hidden="true">
          {UNIVERSE_ORDER.map((r) => (
            <div key={r} className="crail-skel-item">
              <span className="skeleton-line" style={{ width: "58%" }} />
              <span className="skeleton-line" style={{ width: "42%" }} />
            </div>
          ))}
        </div>
      ) : visible.length === 0 ? (
        <div className="crail-empty">
          <p className="muted">No markets match this filter.</p>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => {
              setRailFilter("all");
              setSectorFilter("all");
            }}
          >
            Show all {ordered.length} markets
          </button>
        </div>
      ) : (
        <ul className="crail-list">
          {visible.map((c) => {
            const selected = c.root === view.selectedRoot;
            const regimeColor = REGIME_COLOR[c.regime.state];
            const px = c.close || c.f1;
            const held = heldFor(c);
            const rootUpnl = upnlByRoot[c.root] ?? 0;
            const busyKey = `comm:${c.root}`;
            const friendlyName = SHORT_COMMODITY_NAME[c.root] ?? c.name;
            const posSide = held > 0 ? "long" : held < 0 ? "short" : undefined;

            return (
              <li
                key={c.root}
                className="rail-item"
                data-selected={selected || undefined}
                data-pos={posSide}
                data-inactive={!c.active_trading && held === 0 ? "true" : undefined}
                style={{ "--row-regime": regimeColor } as React.CSSProperties}
              >
                {/* Sibling Button 1: Select Commodity Market */}
                <button
                  type="button"
                  className="rail-select"
                  aria-current={selected ? "true" : undefined}
                  onClick={() => void consoleStore.selectRoot(c.root)}
                  title={`${friendlyName} (${c.root} · ${c.exec_symbol}) — ${REGIME_LABEL[c.regime.state]}`}
                >
                  {/* Collapsed 64px mini-rail face */}
                  <div className="rail-mini-face">
                    <div className="rail-mini-top">
                      <span className="rail-root mono">{c.root}</span>
                      <span className="rail-regime-dot" aria-hidden="true" />
                    </div>
                    {held !== 0 ? (
                      <span className={`rail-mini-pos num ${held > 0 ? "pos" : "neg"}`}>
                        {held > 0 ? `▲${fmtQty(held)}` : `▼${fmtQty(Math.abs(held))}`}
                      </span>
                    ) : (
                      <Flash
                        value={c.change_pct}
                        epsilon={0.001}
                        className={`rail-mini-chg ${c.change_pct >= 0 ? "pos" : "neg"}`}
                      >
                        {fmtSignedPctDirect(c.change_pct, 1)}
                      </Flash>
                    )}
                  </div>

                  {/* Expanded clean 2-line face */}
                  <div className="rail-full-face">
                    <div className="rail-row-top">
                      <div className="rail-ident">
                        <span
                          className="rail-regime-dot"
                          aria-hidden="true"
                          title={`Market mood: ${REGIME_LABEL[c.regime.state]}`}
                        />
                        <span className="rail-name">{friendlyName}</span>
                        <span className="rail-ticker mono">{c.root}</span>
                      </div>
                      <div className="rail-quote">
                        <Flash value={px} className="rail-px num">
                          {fmtPrice(px, c.tick)}
                        </Flash>
                        <Flash
                          value={c.change_pct}
                          epsilon={0.001}
                          className={`rail-chg ${Math.abs(c.change_pct) < 0.005 ? "muted" : c.change_pct > 0 ? "pos" : "neg"}`}
                        >
                          {fmtSignedPctDirect(c.change_pct, 2)}
                        </Flash>
                      </div>
                    </div>

                    <div className="rail-row-sub">
                      {held !== 0 ? (
                        <span
                          className={`rail-pos-pill num ${held > 0 ? "rail-pos-long" : "rail-pos-short"}`}
                        >
                          {held > 0 ? `▲ LONG ${fmtQty(held)}` : `▼ SHORT ${fmtQty(Math.abs(held))}`}
                          <span className="rail-pos-sep">·</span>
                          <Flash value={rootUpnl} epsilon={0.005}>
                            {fmtSignedUsd(rootUpnl, 2)}
                          </Flash>
                        </span>
                      ) : (
                        <span className="rail-mood-text">{REGIME_LABEL[c.regime.state]}</span>
                      )}
                    </div>
                  </div>
                </button>

                {/* Sibling Button 2: Quiet Active / Watch Toggle */}
                <button
                  type="button"
                  className={`rail-exec ${c.active_trading ? "rail-exec-on" : "rail-exec-off"}`}
                  aria-pressed={c.active_trading}
                  aria-label={`${friendlyName} trading mode: ${c.active_trading ? "Active" : "Watch"}. Click to toggle.`}
                  disabled={offline || busy.has(busyKey)}
                  onClick={() =>
                    void run(
                      busyKey,
                      `${friendlyName} → ${c.active_trading ? "Watch" : "Active"}`,
                      () => api.setCommodityActive(c.root, !c.active_trading),
                    )
                  }
                >
                  {c.active_trading ? "Active" : "Watch"}
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </aside>
  );
}

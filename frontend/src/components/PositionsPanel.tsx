import { useMemo, useState } from "react";
import { api } from "../api/client";
import type { CommoditySnapshot, PositionView, RollView, TradeView } from "../api/types";
import {
  SHORT_COMMODITY_NAME,
  UNIVERSE_ORDER,
  humanizeBindingCap,
  humanizeExitReason,
  humanizeSleeve,
  signalSummary,
} from "../lib/domain";
import {
  fmtEtStamp,
  fmtInt,
  fmtPct,
  fmtPrice,
  fmtSigned,
  fmtSignedPctDirect,
  fmtSignedUsd,
  fmtUsd,
  signClass,
} from "../lib/format";
import { useActions } from "../state/actions";
import { consoleStore, type ConsoleView } from "../state/store";
import { Flash } from "./Flash";
import { EmptyState, Panel, Skeleton } from "./Panel";
import { ScrollX } from "./ScrollX";

const MAX_ROWS = 100;
type FilterKey = "ALL" | "OPEN" | string;

function OpenPositionsTable({
  positions,
  commodities,
}: {
  positions: readonly PositionView[];
  commodities: Record<string, CommoditySnapshot>;
}) {
  return (
    <ScrollX className="table-scroll" label="Open futures positions">
      <table className="table blotter-table">
        <thead>
          <tr>
            <th scope="col">Market</th>
            <th scope="col">Direction</th>
            <th scope="col" className="r">
              Contracts
            </th>
            <th scope="col">Strategy</th>
            <th scope="col" className="r">
              Entry Price
            </th>
            <th scope="col" className="r">
              Current Price
            </th>
            <th scope="col" className="r">
              Stop-Loss
            </th>
            <th scope="col" className="r">
              Exposure
            </th>
            <th scope="col" className="r">
              Open Risk
            </th>
            <th scope="col" className="r">
              Unrealized P&amp;L
            </th>
          </tr>
        </thead>
        <tbody>
          {positions.map((p) => {
            const comm = commodities[p.root];
            const tick = comm?.tick;
            const friendly = SHORT_COMMODITY_NAME[p.root] ?? comm?.name ?? p.root;
            const isShort = p.side.toUpperCase() === "SHORT" || p.qty < 0;
            const qtyAbs = Math.abs(p.qty);
            const pnlPos = p.unrealized_pnl >= -0.005;

            return (
              <tr
                key={p.id}
                className="row-click blotter-row-open"
                data-side={isShort ? "short" : "long"}
                onClick={() => void consoleStore.selectRoot(p.root)}
              >
                <th scope="row">
                  <span className="blotter-market-name">{friendly}</span>{" "}
                  <span className="mono muted">
                    {p.exec_symbol} · {p.contract}
                  </span>
                </th>
                <td>
                  <span className={`dir-pill ${isShort ? "dir-pill-short" : "dir-pill-long"}`}>
                    {isShort ? "▼ SHORT" : "▲ LONG"}
                  </span>
                </td>
                <td className="num r">
                  <b>{fmtInt(qtyAbs)}</b>
                </td>
                <td>
                  <span className="reason-tag">{humanizeSleeve(p.sleeve, p.hypothesis)}</span>
                </td>
                <td className="num r">{fmtPrice(p.entry_price, tick)}</td>
                <td className="num r">
                  <Flash value={p.mark_price} className="text-strong">
                    {fmtPrice(p.mark_price, tick)}
                  </Flash>
                </td>
                <td className="num r">{fmtPrice(p.stop_price, tick)}</td>
                <td className="num r">
                  <Flash value={p.notional_usd} epsilon={0.5}>
                    {fmtUsd(p.notional_usd, 0)}
                  </Flash>
                </td>
                <td className="num r muted">
                  <Flash value={p.open_stop_risk_usd} epsilon={0.005}>
                    {fmtUsd(p.open_stop_risk_usd, 2)}
                  </Flash>
                </td>
                <td className="r">
                  <span className={`pnl-pill num ${pnlPos ? "pnl-pill-pos" : "pnl-pill-neg"}`}>
                    <Flash value={p.unrealized_pnl} epsilon={0.005}>
                      {fmtSignedUsd(p.unrealized_pnl, 2)}
                    </Flash>
                  </span>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </ScrollX>
  );
}

function TargetVsHeldTable({
  commodities,
  positions,
  filter,
  offline,
}: {
  commodities: Record<string, CommoditySnapshot>;
  positions: readonly PositionView[];
  filter: FilterKey;
  offline: boolean;
}) {
  const { run, busy } = useActions();
  const qtyByRoot: Record<string, number> = {};
  for (const p of positions) {
    const signed = p.side.toUpperCase() === "SHORT" || p.qty < 0 ? -Math.abs(p.qty) : Math.abs(p.qty);
    qtyByRoot[p.root] = (qtyByRoot[p.root] ?? 0) + signed;
  }

  const rows = UNIVERSE_ORDER.map((r) => commodities[r])
    .filter((c): c is CommoditySnapshot => Boolean(c))
    .filter((c) => {
      const held = qtyByRoot[c.root] ?? c.held_contracts;
      if (filter === "ALL") return true;
      if (filter === "OPEN") return held !== 0;
      return c.root === filter;
    });

  return (
    <ScrollX className="table-scroll" label="Target vs held contracts across markets">
      <table className="table blotter-table">
        <thead>
          <tr>
            <th scope="col">Market</th>
            <th scope="col" className="r">
              Live Price
            </th>
            <th scope="col">Mode</th>
            <th scope="col">Signal</th>
            <th scope="col" className="r">
              Ideal Size
            </th>
            <th scope="col" className="r">
              Target Whole Lots
            </th>
            <th scope="col">Currently Held</th>
            <th scope="col">Why / Sizing Note</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((c) => {
            const friendly = SHORT_COMMODITY_NAME[c.root] ?? c.name;
            const sig = signalSummary(c.direction);
            const held = qtyByRoot[c.root] ?? c.held_contracts;
            const px = c.close || c.f1;
            const busyKey = `comm:${c.root}`;
            const note = humanizeBindingCap(
              c.binding_cap,
              c.active_trading,
              c.fractional_target,
              held,
            );
            return (
              <tr key={c.root}>
                <th scope="row">
                  <button
                    type="button"
                    className="market-row-btn"
                    onClick={() => void consoleStore.selectRoot(c.root)}
                  >
                    <span className="blotter-market-name">{friendly}</span>{" "}
                    <span className="mono muted">
                      {c.exec_symbol} ({c.held_contract})
                    </span>
                  </button>
                </th>
                <td className="num r">
                  <Flash value={px} className="text-strong">
                    {fmtPrice(px, c.tick)}
                  </Flash>{" "}
                  <Flash value={c.change_pct} epsilon={0.001} className={signClass(c.change_pct, 0.005)}>
                    {fmtSignedPctDirect(c.change_pct, 2)}
                  </Flash>
                </td>
                <td>
                  <button
                    type="button"
                    className={`mode-pill ${c.active_trading ? "mode-pill-on" : "mode-pill-off"}`}
                    aria-pressed={c.active_trading}
                    disabled={offline || busy.has(busyKey)}
                    onClick={() =>
                      void run(
                        busyKey,
                        `${friendly} → ${c.active_trading ? "Watch" : "Active"}`,
                        () => api.setCommodityActive(c.root, !c.active_trading),
                      )
                    }
                    title="Click to toggle Active Trading vs Watch-Only"
                  >
                    {c.active_trading ? "Trading" : "Watch"}
                  </button>
                </td>
                <td>
                  <span className={`sig-text ${sig.cls}`}>{sig.label}</span>
                </td>
                <td className={`num r ${Math.abs(c.fractional_target) >= 0.05 ? sig.cls : "muted"}`}>
                  <Flash value={c.fractional_target} epsilon={0.001}>
                    {`${fmtSigned(c.fractional_target, 2)} ${c.exec_symbol}`}
                  </Flash>
                </td>
                <td className="num r">
                  {fmtSigned(c.target_contracts, 0)} {c.exec_symbol}
                </td>
                <td>
                  {held !== 0 ? (
                    <span className={`dir-pill ${held > 0 ? "dir-pill-long" : "dir-pill-short"}`}>
                      {held > 0 ? `▲ LONG ${fmtInt(held)}` : `▼ SHORT ${fmtInt(Math.abs(held))}`}
                    </span>
                  ) : (
                    <span className="muted">Flat (0)</span>
                  )}
                </td>
                <td className="muted">{note}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </ScrollX>
  );
}

function ClosedTradesTable({
  trades,
  commodities,
  filterLabel,
}: {
  trades: readonly TradeView[];
  commodities: Record<string, CommoditySnapshot>;
  filterLabel: string | null;
}) {
  const rows = trades.slice(-MAX_ROWS).reverse();
  if (rows.length === 0) {
    return (
      <div className="panel-pad">
        <EmptyState
          title={
            filterLabel
              ? `No closed trades for ${filterLabel}`
              : "No closed paper trades yet"
          }
        >
          Completed round-trip trades record here with entry &amp; exit prices, fees, net profit/loss, and exit reason.
        </EmptyState>
      </div>
    );
  }

  return (
    <ScrollX className="table-scroll table-scroll-closed" label="Closed futures trades">
      <table className="table blotter-table">
        <thead>
          <tr>
            <th scope="col">Closed Time (ET)</th>
            <th scope="col">Market</th>
            <th scope="col">Direction</th>
            <th scope="col" className="r">
              Contracts
            </th>
            <th scope="col">Strategy</th>
            <th scope="col" className="r">
              Entry → Exit
            </th>
            <th scope="col" className="r">
              Gross P&amp;L
            </th>
            <th scope="col" className="r">
              Fees
            </th>
            <th scope="col" className="r">
              Net P&amp;L
            </th>
            <th scope="col">Reason</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((t) => {
            const comm = commodities[t.root];
            const tick = comm?.tick;
            const friendly = SHORT_COMMODITY_NAME[t.root] ?? comm?.name ?? t.root;
            const isShort = t.side.toUpperCase() === "SHORT" || t.qty < 0;
            const qtyAbs = Math.abs(t.qty);
            const pnlPos = t.net_pnl >= -0.005;

            return (
              <tr
                key={t.id || `${t.exit_ts}-${t.root}`}
                className="row-click"
                onClick={() => void consoleStore.selectRoot(t.root)}
              >
                <td className="num muted">{fmtEtStamp(t.exit_ts)} ET</td>
                <th scope="row">
                  <span className="blotter-market-name">{friendly}</span>{" "}
                  <span className="mono muted">
                    {t.exec_symbol} · {t.contract}
                  </span>
                </th>
                <td>
                  <span className={`dir-pill ${isShort ? "dir-pill-short" : "dir-pill-long"}`}>
                    {isShort ? "▼ SHORT" : "▲ LONG"}
                  </span>
                </td>
                <td className="num r">{fmtInt(qtyAbs)}</td>
                <td>
                  <span className="reason-tag">{humanizeSleeve(t.sleeve, t.hypothesis)}</span>
                </td>
                <td className="num r">
                  {fmtPrice(t.entry_price, tick)} → {fmtPrice(t.exit_price, tick)}
                </td>
                <td className={`num r ${signClass(t.gross_pnl, 0.005)}`}>
                  {fmtSignedUsd(t.gross_pnl, 2)}
                </td>
                <td className="num r muted">{fmtUsd(t.fees, 2)}</td>
                <td className="r">
                  <span className={`pnl-pill num ${pnlPos ? "pnl-pill-pos" : "pnl-pill-neg"}`}>
                    {fmtSignedUsd(t.net_pnl, 2)}
                  </span>
                </td>
                <td>
                  <span className="reason-tag">{humanizeExitReason(t.exit_reason)}</span>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </ScrollX>
  );
}

function CalendarRollsTable({
  rolls,
  commodities,
  filterLabel,
}: {
  rolls: readonly RollView[];
  commodities: Record<string, CommoditySnapshot>;
  filterLabel: string | null;
}) {
  const rows = rolls.slice(-MAX_ROWS).reverse();
  if (rows.length === 0) {
    return (
      <div className="panel-pad">
        <EmptyState
          title={
            filterLabel
              ? `No contract rolls for ${filterLabel}`
              : "No contract rolls executed yet"
          }
        >
          Scheduled calendar rolls from expiring front-month contracts into the next active month record here with
          spread slippage cost.
        </EmptyState>
      </div>
    );
  }

  return (
    <ScrollX className="table-scroll table-scroll-closed" label="Contract rolls">
      <table className="table blotter-table">
        <thead>
          <tr>
            <th scope="col">Time (ET)</th>
            <th scope="col">Market</th>
            <th scope="col">Contract Roll</th>
            <th scope="col" className="r">
              Contracts
            </th>
            <th scope="col" className="r">
              Near Exit → Far Entry
            </th>
            <th scope="col" className="r">
              Realized P&amp;L
            </th>
            <th scope="col" className="r">
              Roll Cost
            </th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r, idx) => {
            const comm = commodities[r.root];
            const tick = comm?.tick;
            const friendly = SHORT_COMMODITY_NAME[r.root] ?? comm?.name ?? r.root;
            return (
              <tr
                key={`${r.ts}|${r.from_contract}|${idx}`}
                className="row-click"
                onClick={() => void consoleStore.selectRoot(r.root)}
              >
                <td className="num muted">{fmtEtStamp(r.ts)} ET</td>
                <th scope="row">
                  <span className="blotter-market-name">{friendly}</span>{" "}
                  <span className="mono muted">{r.exec_symbol}</span>
                </th>
                <td className="mono">
                  {r.from_contract} → <b>{r.to_contract}</b>
                </td>
                <td className="num r">{fmtInt(r.qty)}</td>
                <td className="num r">
                  {fmtPrice(r.near_exit_price, tick)} → {fmtPrice(r.far_entry_price, tick)}
                </td>
                <td className={`num r ${signClass(r.realized_pnl, 0.005)}`}>
                  {fmtSignedUsd(r.realized_pnl, 2)}
                </td>
                <td className="num r muted">{fmtUsd(r.roll_cost_usd, 2)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </ScrollX>
  );
}

/**
 * Dedicated `2 · Positions & Trades` Full Portfolio Blotter:
 * 1. 4 Clean Top KPI Cards (Open Positions, Closed Trades, Active Markets, Contract Rolls)
 * 2. Quick Market Filter Bar (All Markets | In Position | CL .. ZW)
 * 3. Open Positions + Target vs. Held Contracts across all 8 markets
 * 4. Closed Trade History & Contract Rolls
 */
export function PositionsPanel({ view }: { view: ConsoleView }) {
  const [filter, setFilter] = useState<FilterKey>("ALL");
  const [showSizing, setShowSizing] = useState(true);
  const [historyTab, setHistoryTab] = useState<"closed" | "rolls">("closed");

  const snap = view.snapshot;
  const offline = view.conn !== "open" || !snap;
  const portfolio = snap?.portfolio;
  const allPositions = portfolio?.positions ?? [];
  const allTrades = view.trades;
  const allRolls = portfolio?.rolls ?? [];

  const openRoots = useMemo(
    () => new Set(allPositions.map((p) => p.root)),
    [allPositions],
  );

  const effectiveFilter: FilterKey =
    filter === "OPEN" && openRoots.size === 0 ? "ALL" : filter;

  const positions = useMemo(() => {
    if (effectiveFilter === "ALL" || effectiveFilter === "OPEN") return allPositions;
    return allPositions.filter((p) => p.root === effectiveFilter);
  }, [allPositions, effectiveFilter]);

  const trades = useMemo(() => {
    if (effectiveFilter === "ALL") return allTrades;
    if (effectiveFilter === "OPEN") return allTrades.filter((t) => openRoots.has(t.root));
    return allTrades.filter((t) => t.root === effectiveFilter);
  }, [allTrades, effectiveFilter, openRoots]);

  const rolls = useMemo(() => {
    if (effectiveFilter === "ALL") return allRolls;
    if (effectiveFilter === "OPEN") return allRolls.filter((r) => openRoots.has(r.root));
    return allRolls.filter((r) => r.root === effectiveFilter);
  }, [allRolls, effectiveFilter, openRoots]);

  if (!snap || !portfolio) {
    return (
      <Panel id="positions" title="Positions & Trades" scope="portfolio">
        <div className="panel-pad">
          <Skeleton lines={6} />
        </div>
      </Panel>
    );
  }

  const wins = allTrades.filter((t) => t.net_pnl > 0).length;
  const winRate = allTrades.length > 0 ? wins / allTrades.length : null;
  const netClosedPnl = allTrades.reduce((acc, t) => acc + t.net_pnl, 0);
  const activeRoots = snap.engine.active_roots;
  const marginUtil = portfolio.equity > 0 ? portfolio.initial_margin_used / portfolio.equity : 0;

  const filterLabel =
    effectiveFilter === "ALL"
      ? null
      : effectiveFilter === "OPEN"
        ? "open markets"
        : SHORT_COMMODITY_NAME[effectiveFilter] ?? effectiveFilter;

  return (
    <div className="pos-hub">
      {/* 1. 4 Clean Summary KPI Cards */}
      <div className="pos-kpis" aria-label="Portfolio execution summary">
        <div className="pos-kpi">
          <span className="pos-kpi-label">Open Positions</span>
          <div className="pos-kpi-main">
            <strong className="pos-kpi-val num">
              {allPositions.length} {allPositions.length === 1 ? "Contract Set" : "Open"}
            </strong>
            <span className={`pos-kpi-badge num ${signClass(portfolio.unrealized_pnl, 0.005)}`}>
              <Flash value={portfolio.unrealized_pnl} epsilon={0.005}>
                {fmtSignedUsd(portfolio.unrealized_pnl, 2)}
              </Flash>{" "}
              uP&amp;L
            </span>
          </div>
          <span className="pos-kpi-sub num">
            Gross exposure{" "}
            <Flash value={portfolio.gross_notional} epsilon={0.5}>
              {fmtUsd(portfolio.gross_notional, 0)}
            </Flash>
          </span>
        </div>

        <div className="pos-kpi">
          <span className="pos-kpi-label">Closed Trades</span>
          <div className="pos-kpi-main">
            <strong className="pos-kpi-val num">{fmtInt(allTrades.length)} Trades</strong>
            <span className={`pos-kpi-badge num ${signClass(netClosedPnl, 0.01)}`}>
              {fmtSignedUsd(netClosedPnl, 2)}
            </span>
          </div>
          <span className="pos-kpi-sub num">
            {winRate !== null ? `Win rate ${fmtPct(winRate, 0)} (${wins}/${allTrades.length})` : "No closed trades yet"}
          </span>
        </div>

        <div className="pos-kpi">
          <span className="pos-kpi-label">Active Markets</span>
          <div className="pos-kpi-main">
            <strong className="pos-kpi-val num">{activeRoots.length} of 8 Trading</strong>
            <span className="pos-kpi-badge num muted">
              <Flash value={marginUtil} epsilon={0.0005}>
                {`${fmtPct(marginUtil, 1)} margin`}
              </Flash>
            </span>
          </div>
          <span className="pos-kpi-sub mono">
            {activeRoots.length > 0 ? activeRoots.join(", ") : "All 8 set to Watch"}
          </span>
        </div>

        <div className="pos-kpi">
          <span className="pos-kpi-label">Contract Rolls &amp; Carry</span>
          <div className="pos-kpi-main">
            <strong className="pos-kpi-val num">{fmtInt(allRolls.length)} Rolls</strong>
            <span className="pos-kpi-badge num muted">
              {fmtUsd(portfolio.cumulative_roll_costs, 0)} cost
            </span>
          </div>
          <span className="pos-kpi-sub num pos">
            +{fmtUsd(portfolio.cumulative_tbill_interest, 0)} T-Bill cash yield
          </span>
        </div>
      </div>

      {/* 2. Quick Market Filter Bar */}
      <div className="pos-filter-bar" role="toolbar" aria-label="Filter positions and trades by market">
        <span className="pos-filter-label">Filter Market:</span>
        <div className="pos-filter-pills">
          <button
            type="button"
            className="pos-filter-pill"
            aria-pressed={effectiveFilter === "ALL"}
            onClick={() => setFilter("ALL")}
          >
            All Markets
          </button>
          {openRoots.size > 0 ? (
            <button
              type="button"
              className="pos-filter-pill"
              aria-pressed={effectiveFilter === "OPEN"}
              onClick={() => setFilter("OPEN")}
            >
              In Position ({openRoots.size})
            </button>
          ) : null}
          {UNIVERSE_ORDER.map((r) => {
            const held = snap.commodities[r]?.held_contracts ?? 0;
            return (
              <button
                key={r}
                type="button"
                className="pos-filter-pill mono"
                aria-pressed={effectiveFilter === r}
                data-has-pos={held !== 0 || undefined}
                onClick={() => setFilter(r)}
                title={SHORT_COMMODITY_NAME[r] ?? r}
              >
                {r}
                {held !== 0 ? (
                  <span className={held > 0 ? "pos" : "neg"}>
                    {held > 0 ? `+${held}` : held}
                  </span>
                ) : null}
              </button>
            );
          })}
        </div>
      </div>

      {/* 3. Open Positions + Target vs. Held Sizing */}
      <Panel
        id="open-positions"
        title={filterLabel ? `Open Positions · ${filterLabel}` : "Open Positions"}
        scope="portfolio"
        stale={view.conn !== "open"}
        meta={
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            aria-expanded={showSizing}
            onClick={() => setShowSizing((v) => !v)}
          >
            {showSizing ? "Hide Target Sizing" : "Show 8-Market Target Sizing"}
          </button>
        }
      >
        {positions.length > 0 ? (
          <OpenPositionsTable positions={positions} commodities={snap.commodities} />
        ) : (
          <div className="blotter-flat-note">
            <span>
              {filterLabel
                ? `0 open contracts in ${filterLabel} right now.`
                : "0 open contracts right now — 100% of cash is earning T-Bill interest."}
            </span>
          </div>
        )}

        {showSizing || positions.length === 0 ? (
          <div className="sizing-subblock">
            <div className="sizing-subhead">
              <strong>Target vs. Held Contracts Across Markets</strong>
              <span className="muted">
                Whole futures contracts open once a market is set to Trading and its target size clears 1 lot.
              </span>
            </div>
            <TargetVsHeldTable
              commodities={snap.commodities}
              positions={allPositions}
              filter={effectiveFilter}
              offline={offline}
            />
          </div>
        ) : null}
      </Panel>

      {/* 4. Closed Trades & Contract Rolls */}
      <Panel
        id="trade-history"
        title={filterLabel ? `Trade History · ${filterLabel}` : "Closed Trade History & Contract Rolls"}
        scope="portfolio"
        stale={view.conn !== "open"}
        meta={
          <div className="tab-seg" role="group" aria-label="History view">
            <button
              type="button"
              className="tab-btn"
              aria-pressed={historyTab === "closed"}
              onClick={() => setHistoryTab("closed")}
            >
              Closed Trades <span className="num">({trades.length})</span>
            </button>
            <button
              type="button"
              className="tab-btn"
              aria-pressed={historyTab === "rolls"}
              onClick={() => setHistoryTab("rolls")}
            >
              Contract Rolls <span className="num">({rolls.length})</span>
            </button>
          </div>
        }
      >
        {historyTab === "closed" ? (
          <ClosedTradesTable
            trades={trades}
            commodities={snap.commodities}
            filterLabel={filterLabel}
          />
        ) : (
          <CalendarRollsTable
            rolls={rolls}
            commodities={snap.commodities}
            filterLabel={filterLabel}
          />
        )}
      </Panel>
    </div>
  );
}

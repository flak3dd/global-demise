import { Fragment, useMemo, useState } from "react";
import { api } from "../api/client";
import type { CommoditySnapshot, PositionView, RollView, TradeView } from "../api/types";
import {
  SHORT_COMMODITY_NAME,
  universeOrder,
  universeOrderFromMap,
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
  fmtQty,
  fmtSigned,
  fmtSignedPctDirect,
  fmtSignedQty,
  fmtSignedUsd,
  fmtUsd,
  signClass,
} from "../lib/format";
import { REALIZED_PNL_TIP, netPositions, netQtyByRoot, pnlClass, type NetPosition } from "../lib/metrics";
import { heldVsTarget, legsBreakdown, netSideLabel, useDisclosureSet } from "../lib/tables";
import { useActions } from "../state/actions";
import { consoleStore, type ConsoleView } from "../state/store";
import { Flash } from "./Flash";
import { EmptyState, Panel, Skeleton } from "./Panel";
import { ScrollX } from "./ScrollX";

const MAX_ROWS = 100;
type FilterKey = "ALL" | "OPEN" | string;

function PositionLegRow({
  p,
  commodities,
  leg,
}: {
  p: PositionView;
  commodities: Record<string, CommoditySnapshot>;
  /** Rendered as one leg under a multi-leg market roll-up. */
  leg?: { index: number; of: number };
}) {
  const comm = commodities[p.root];
  const tick = comm?.tick;
  const friendly = SHORT_COMMODITY_NAME[p.root] ?? comm?.name ?? p.root;
  const isShort = p.side.toUpperCase() === "SHORT" || p.qty < 0;
  const qtyAbs = Math.abs(p.qty);
  const pnlPos = p.unrealized_pnl >= -0.005;
  const sidePill = (
    <span className={`dir-pill ${isShort ? "dir-pill-short" : "dir-pill-long"}`}>{isShort ? "▼ SHORT" : "▲ LONG"}</span>
  );

  return (
    <tr
      className={`row-click blotter-row-open${leg ? " rt-leg" : ""}`}
      data-side={isShort ? "short" : "long"}
      onClick={() => void consoleStore.selectRoot(p.root)}
    >
      <th scope="row" className="rt-title">
        {leg ? (
          <span className="rt-leg-tag mono" title={`Leg ${leg.index} of ${leg.of} in ${friendly}`}>
            ↳ Leg {leg.index}/{leg.of}
          </span>
        ) : (
          <span className="blotter-market-name">{friendly}</span>
        )}{" "}
        <span className="mono muted">
          {p.exec_symbol} · {p.contract}
        </span>
        <span className="rt-m-only">{sidePill}</span>
      </th>
      <td className="rt-hide-m" data-label="Direction">
        {sidePill}
      </td>
      <td className="num r" data-label="Contracts">
        <b>{fmtQty(qtyAbs)}</b>
      </td>
      <td data-label="Strategy">
        <span className="reason-tag">{humanizeSleeve(p.sleeve, p.hypothesis)}</span>
      </td>
      <td className="num r" data-label="Entry">
        {fmtPrice(p.entry_price, tick)}
      </td>
      <td className="num r" data-label="Current">
        <Flash value={p.mark_price} className="text-strong">
          {fmtPrice(p.mark_price, tick)}
        </Flash>
      </td>
      <td className="num r" data-label="Stop-loss">
        {fmtPrice(p.stop_price, tick)}
      </td>
      <td className="num r" data-label="Exposure">
        <Flash value={p.notional_usd} epsilon={0.5}>
          {fmtUsd(p.notional_usd, 0)}
        </Flash>
      </td>
      <td className="num r muted" data-label="Open risk">
        <Flash value={p.open_stop_risk_usd} epsilon={0.005}>
          {fmtUsd(p.open_stop_risk_usd, 2)}
        </Flash>
      </td>
      <td className="r rt-end" data-label="uPnL">
        <span className={`pnl-pill num ${pnlPos ? "pnl-pill-pos" : "pnl-pill-neg"}`}>
          <Flash value={p.unrealized_pnl} epsilon={0.005}>
            {fmtSignedUsd(p.unrealized_pnl, 2)}
          </Flash>
        </span>
      </td>
    </tr>
  );
}

/** Market roll-up row: NET direction/contracts across legs, summed exposure, risk and uPnL. */
function NetSummaryRow({
  n,
  commodities,
  expanded,
  onToggle,
}: {
  n: NetPosition;
  commodities: Record<string, CommoditySnapshot>;
  expanded: boolean;
  onToggle: () => void;
}) {
  const comm = commodities[n.root];
  const tick = comm?.tick;
  const friendly = SHORT_COMMODITY_NAME[n.root] ?? comm?.name ?? n.root;
  const sameContract = n.legs.every((l) => l.contract === n.legs[0]!.contract);
  const mark = sameContract ? n.legs[0]!.mark_price : null;
  const pnlPos = n.upnl >= -0.005;
  const breakdown = legsBreakdown(n);
  const sleeves = [...new Set(n.legs.map((l) => humanizeSleeve(l.sleeve, l.hypothesis)))];
  const sidePill =
    n.side === "FLAT" ? (
      <span className="dir-pill dir-pill-flat">FLAT</span>
    ) : (
      <span className={`dir-pill ${n.side === "SHORT" ? "dir-pill-short" : "dir-pill-long"}`}>
        {n.side === "SHORT" ? "▼ SHORT" : "▲ LONG"}
      </span>
    );

  return (
    <tr
      className="row-click blotter-row-open rt-net"
      data-side={n.side.toLowerCase()}
      onClick={() => void consoleStore.selectRoot(n.root)}
    >
      <th scope="row" className="rt-title">
        <span className="blotter-market-name">{friendly}</span>{" "}
        <span className="mono muted">{n.exec_symbol} · net</span>
        <span className="rt-m-only">{sidePill}</span>
        <button
          type="button"
          className="legs-toggle"
          aria-expanded={expanded}
          title={breakdown}
          onClick={(e) => {
            e.stopPropagation();
            onToggle();
          }}
        >
          {n.legs.length} legs <span aria-hidden="true">{expanded ? "▾" : "▸"}</span>
        </button>
      </th>
      <td className="rt-hide-m" data-label="Direction">
        {sidePill}
      </td>
      <td className="num r" data-label="Net contracts" title={breakdown}>
        <b>{fmtQty(Math.abs(n.netQty))}</b>
      </td>
      <td data-label="Strategy">
        <span className="reason-tag" title={sleeves.join(" · ")}>
          {sleeves.length === 1 ? sleeves[0] : `${sleeves.length} strategies`}
        </span>
      </td>
      <td className="num r muted" data-label="Entry" title="Entry differs per leg — expand legs">
        per leg
      </td>
      <td className="num r" data-label="Current">
        {mark !== null ? (
          <Flash value={mark} className="text-strong">
            {fmtPrice(mark, tick)}
          </Flash>
        ) : (
          <span className="muted" title="Legs are in different contract months">
            per leg
          </span>
        )}
      </td>
      <td className="num r muted" data-label="Stop-loss" title="Stops are set per leg — expand legs">
        per leg
      </td>
      <td className="num r" data-label="Gross exposure" title="Gross exposure summed across legs">
        <Flash value={n.notional} epsilon={0.5}>
          {fmtUsd(n.notional, 0)}
        </Flash>
      </td>
      <td className="num r muted" data-label="Open risk">
        <Flash value={n.stopRisk} epsilon={0.005}>
          {fmtUsd(n.stopRisk, 2)}
        </Flash>
      </td>
      <td className="r rt-end" data-label="Net uPnL">
        <span className={`pnl-pill num ${pnlPos ? "pnl-pill-pos" : "pnl-pill-neg"}`}>
          <Flash value={n.upnl} epsilon={0.005}>
            {fmtSignedUsd(n.upnl, 2)}
          </Flash>
        </span>
      </td>
    </tr>
  );
}

function OpenPositionsTable({
  positions,
  commodities,
}: {
  positions: readonly PositionView[];
  commodities: Record<string, CommoditySnapshot>;
}) {
  const nets = useMemo(() => netPositions(positions), [positions]);
  // Detailed Positions view: legs shown by default, grouped under their market's NET row.
  const legs = useDisclosureSet(true);
  return (
    <ScrollX className="table-scroll" label="Open futures positions">
      <table className="table blotter-table rt-cards">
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
          {nets.map((n) =>
            n.legs.length === 1 ? (
              <PositionLegRow key={n.legs[0]!.id} p={n.legs[0]!} commodities={commodities} />
            ) : (
              <Fragment key={`net-${n.root}`}>
                <NetSummaryRow
                  n={n}
                  commodities={commodities}
                  expanded={legs.isOpen(n.root)}
                  onToggle={() => legs.toggle(n.root)}
                />
                {legs.isOpen(n.root)
                  ? n.legs.map((p, i) => (
                      <PositionLegRow
                        key={p.id}
                        p={p}
                        commodities={commodities}
                        leg={{ index: i + 1, of: n.legs.length }}
                      />
                    ))
                  : null}
              </Fragment>
            ),
          )}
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
  // Signed NET held contracts per market (all legs summed) — the single number compared with target.
  const netByRoot = netQtyByRoot(positions);

  const rows = universeOrderFromMap(commodities).map((r) => commodities[r])
    .filter((c): c is CommoditySnapshot => Boolean(c))
    .filter((c) => {
      const held = netByRoot[c.root] ?? 0;
      if (filter === "ALL") return true;
      if (filter === "OPEN") return held !== 0;
      return c.root === filter;
    });

  return (
    <ScrollX className="table-scroll" label="Target vs held contracts across markets">
      <table className="table blotter-table rt-cards">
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
            <th scope="col">Net Held vs Target</th>
            <th scope="col">Why / Sizing Note</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((c) => {
            const friendly = SHORT_COMMODITY_NAME[c.root] ?? c.name;
            const sig = signalSummary(c.direction);
            const held = netByRoot[c.root] ?? 0;
            const px = c.close || c.f1;
            const busyKey = `comm:${c.root}`;
            const note = humanizeBindingCap(
              c.binding_cap,
              c.active_trading,
              c.fractional_target,
              held,
            );
            const vs = heldVsTarget(held, c.target_contracts);
            return (
              <tr key={c.root}>
                <th scope="row" className="rt-title">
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
                <td className="num r rt-end" data-label="Live price">
                  <Flash value={px} className="text-strong">
                    {fmtPrice(px, c.tick)}
                  </Flash>{" "}
                  <Flash value={c.change_pct} epsilon={0.001} className={signClass(c.change_pct, 0.005)}>
                    {fmtSignedPctDirect(c.change_pct, 2)}
                  </Flash>
                </td>
                <td data-label="Mode">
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
                <td data-label="Signal">
                  <span className={`sig-text ${sig.cls}`}>{sig.label}</span>
                </td>
                <td
                  className={`num r ${Math.abs(c.fractional_target) >= 0.05 ? sig.cls : "muted"}`}
                  data-label="Ideal size"
                >
                  <Flash value={c.fractional_target} epsilon={0.001}>
                    {`${fmtSigned(c.fractional_target, 2)} ${c.exec_symbol}`}
                  </Flash>
                </td>
                <td className="num r" data-label="Target lots">
                  {fmtSignedQty(c.target_contracts)} {c.exec_symbol}
                </td>
                <td data-label="Net held vs target">
                  {held !== 0 ? (
                    <span className={`dir-pill ${held > 0 ? "dir-pill-long" : "dir-pill-short"}`}>
                      {netSideLabel(held)}
                    </span>
                  ) : (
                    <span className="muted">Flat (0)</span>
                  )}{" "}
                  <span
                    className={`held-vs-target mono ${vs.atTarget ? "muted" : "held-vs-target-off"}`}
                    title={`Net held ${fmtSignedQty(held)} vs target ${fmtSignedQty(c.target_contracts)}`}
                  >
                    {vs.text}
                  </span>
                </td>
                <td className="muted rt-wide" data-label="Why / sizing note">
                  {note}
                </td>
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
      <table className="table blotter-table rt-cards">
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
                <td className="num muted" data-label="Closed (ET)">
                  {fmtEtStamp(t.exit_ts)} ET
                </td>
                <th scope="row" className="rt-title">
                  <span className="blotter-market-name">{friendly}</span>{" "}
                  <span className="mono muted">
                    {t.exec_symbol} · {t.contract}
                  </span>
                  <span className="rt-m-only">
                    <span className={`dir-pill ${isShort ? "dir-pill-short" : "dir-pill-long"}`}>
                      {isShort ? "▼ SHORT" : "▲ LONG"}
                    </span>
                  </span>
                </th>
                <td className="rt-hide-m" data-label="Direction">
                  <span className={`dir-pill ${isShort ? "dir-pill-short" : "dir-pill-long"}`}>
                    {isShort ? "▼ SHORT" : "▲ LONG"}
                  </span>
                </td>
                <td className="num r" data-label="Contracts">
                  {fmtQty(qtyAbs)}
                </td>
                <td data-label="Strategy">
                  <span className="reason-tag">{humanizeSleeve(t.sleeve, t.hypothesis)}</span>
                </td>
                <td className="num r" data-label="Entry → exit">
                  {fmtPrice(t.entry_price, tick)} → {fmtPrice(t.exit_price, tick)}
                </td>
                <td className={`num r ${signClass(t.gross_pnl, 0.005)}`} data-label="Gross P&L">
                  {fmtSignedUsd(t.gross_pnl, 2)}
                </td>
                <td className="num r muted" data-label="Fees">
                  {fmtUsd(t.fees, 2)}
                </td>
                <td className="r rt-end" data-label="Net P&L">
                  <span className={`pnl-pill num ${pnlPos ? "pnl-pill-pos" : "pnl-pill-neg"}`}>
                    {fmtSignedUsd(t.net_pnl, 2)}
                  </span>
                </td>
                <td data-label="Reason">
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
      <table className="table blotter-table rt-cards">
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
                <td className="num muted" data-label="Time (ET)">
                  {fmtEtStamp(r.ts)} ET
                </td>
                <th scope="row" className="rt-title">
                  <span className="blotter-market-name">{friendly}</span>{" "}
                  <span className="mono muted">{r.exec_symbol}</span>
                </th>
                <td className="mono" data-label="Contract roll">
                  {r.from_contract} → <b>{r.to_contract}</b>
                </td>
                <td className="num r" data-label="Contracts">
                  {fmtQty(r.qty)}
                </td>
                <td className="num r" data-label="Near exit → far entry">
                  {fmtPrice(r.near_exit_price, tick)} → {fmtPrice(r.far_entry_price, tick)}
                </td>
                <td className={`num r rt-end ${signClass(r.realized_pnl, 0.005)}`} data-label="Realized P&L">
                  {fmtSignedUsd(r.realized_pnl, 2)}
                </td>
                <td className="num r muted" data-label="Roll cost">
                  {fmtUsd(r.roll_cost_usd, 2)}
                </td>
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
  const nets = netPositions(allPositions);
  const netByRoot = netQtyByRoot(allPositions);
  const legCount = allPositions.length;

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
            <strong
              className="pos-kpi-val num"
              title={
                legCount > nets.length
                  ? `${nets.length} markets net · ${legCount} legs (some markets hold more than one leg)`
                  : undefined
              }
            >
              {nets.length} {nets.length === 1 ? "Market" : "Markets"}
              {legCount > nets.length ? <span className="pos-kpi-legs"> · {legCount} legs</span> : null}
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
            </Flash>{" "}
            ({portfolio.equity > 0 ? (portfolio.gross_notional / portfolio.equity).toFixed(2) : "0.00"}×)
          </span>
        </div>

        <div className="pos-kpi">
          <span className="pos-kpi-label">Closed Trades</span>
          <div className="pos-kpi-main">
            <strong className="pos-kpi-val num">{fmtInt(allTrades.length)} Trades</strong>
            <span
              className={`pos-kpi-badge num ${pnlClass(netClosedPnl)}`}
              title="Closed-trade net P&L (after fees & slippage). Excludes roll P&L and T-bill interest."
            >
              {fmtSignedUsd(netClosedPnl, 2)}
            </span>
          </div>
          <span className="pos-kpi-sub num">
            {winRate !== null ? `Win rate ${fmtPct(winRate, 0)} (${wins}/${allTrades.length})` : "No closed trades yet"}
            {" · "}
            <span className="pos-kpi-realized" title={REALIZED_PNL_TIP}>
              Realized{" "}
              <span className={pnlClass(portfolio.realized_pnl)}>{fmtSignedUsd(portfolio.realized_pnl, 2)}</span>
              <span aria-hidden="true"> ⓘ</span>
            </span>
          </span>
        </div>

        <div className="pos-kpi">
          <span className="pos-kpi-label">Active Markets</span>
          <div className="pos-kpi-main">
            <strong className="pos-kpi-val num">
              {activeRoots.length} of {universeOrder(snap).length} Trading
            </strong>
            <span className="pos-kpi-badge num muted">
              <Flash value={marginUtil} epsilon={0.0005}>
                {`${fmtPct(marginUtil, 1)} margin`}
              </Flash>
            </span>
          </div>
          <span
            className="pos-kpi-sub mono"
            title={activeRoots.length > 0 ? activeRoots.join(", ") : `All ${universeOrder(snap).length} set to Watch`}
          >
            {activeRoots.length > 0 ? activeRoots.join(", ") : `All ${universeOrder(snap).length} set to Watch`}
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
          <span className="pos-kpi-sub num pos" title="T-bill interest earned on idle cash (included in realized P&L)">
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
          {universeOrder(snap).map((r) => {
            // NET held across legs (same number as the rail chips and the sizing table).
            const held = netByRoot[r] ?? 0;
            return (
              <button
                key={r}
                type="button"
                className="pos-filter-pill mono"
                aria-pressed={effectiveFilter === r}
                data-has-pos={held !== 0 || undefined}
                onClick={() => setFilter(r)}
                title={
                  held !== 0
                    ? `${SHORT_COMMODITY_NAME[r] ?? r} · net ${held > 0 ? "long" : "short"} ${fmtQty(Math.abs(held))}`
                    : SHORT_COMMODITY_NAME[r] ?? r
                }
              >
                {r}
                {held !== 0 ? (
                  <span className={held > 0 ? "dir-txt-long" : "dir-txt-short"}>{fmtSignedQty(held)}</span>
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

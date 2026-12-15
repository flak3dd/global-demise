import { Fragment, useMemo, useState } from "react";
import type { CommoditySnapshot, FillView, PositionView, TradeView } from "../api/types";
import {
  SHORT_COMMODITY_NAME,
  universeOrderFromMap,
  humanizeBindingCap,
  humanizeExitReason,
  signalSummary,
} from "../lib/domain";
import {
  fmtEtStamp,
  fmtEtStampSec,
  fmtPrice,
  fmtQty,
  fmtSigned,
  fmtSignedPctDirect,
  fmtSignedQty,
  fmtSignedUsd,
  fmtUsd,
  signClass,
} from "../lib/format";
import { netPositions, netQtyByRoot, type NetPosition } from "../lib/metrics";
import { heldVsTarget, legsBreakdown, netSideLabel, useDisclosureSet } from "../lib/tables";
import { consoleStore, type ConsoleView } from "../state/store";
import { uiPrefs } from "../state/uiPrefs";
import { describeFill } from "./EquityHistoryChart";
import { Flash } from "./Flash";
import { Panel, Skeleton } from "./Panel";
import { ScrollX } from "./ScrollX";

const RECENT_LIMIT = 8;
const FILL_ROW_LIMIT = 16;

function TargetSizingTable({
  commodities,
  positions,
  selectedRoot,
}: {
  commodities: Record<string, CommoditySnapshot>;
  positions: readonly PositionView[];
  selectedRoot: string;
}) {
  const list = universeOrderFromMap(commodities).map((r) => commodities[r]).filter(
    (c): c is CommoditySnapshot => Boolean(c),
  );
  // Signed NET held per market (all legs summed), compared against the net target below.
  const netByRoot = netQtyByRoot(positions);

  return (
    <ScrollX className="table-scroll" label="Market target sizing table">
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
              Target Size
            </th>
            <th scope="col">Net Held vs Target</th>
            <th scope="col">Status / Reason</th>
          </tr>
        </thead>
        <tbody>
          {list.map((c) => {
            const friendly = SHORT_COMMODITY_NAME[c.root] ?? c.name;
            const sig = signalSummary(c.direction);
            const held = netByRoot[c.root] ?? 0;
            const vs = heldVsTarget(held, c.target_contracts);
            const px = c.close || c.f1;
            const note = humanizeBindingCap(
              c.binding_cap,
              c.active_trading,
              c.fractional_target,
              held,
            );
            return (
              <tr
                key={c.root}
                className="row-click"
                data-selected={c.root === selectedRoot || undefined}
                onClick={() => void consoleStore.selectRoot(c.root)}
              >
                <th scope="row" className="rt-title">
                  <span className="blotter-market-name">{friendly}</span>{" "}
                  <span className="mono muted">{c.exec_symbol}</span>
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
                  <span className={`mode-pill ${c.active_trading ? "mode-pill-on" : "mode-pill-off"}`}>
                    {c.active_trading ? "Active" : "Watch"}
                  </span>
                </td>
                <td data-label="Signal">
                  <span className={`sig-text ${sig.cls}`}>{sig.label}</span>
                </td>
                <td
                  className={`num r ${Math.abs(c.fractional_target) >= 0.05 ? sig.cls : "muted"}`}
                  data-label="Target size"
                  title={`Whole-lot target ${fmtSignedQty(c.target_contracts)} ${c.exec_symbol}`}
                >
                  <Flash value={c.fractional_target} epsilon={0.001}>
                    {`${fmtSigned(c.fractional_target, 2)} ${c.exec_symbol}`}
                  </Flash>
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
                    title={`Net held ${fmtSignedQty(held)} vs whole-lot target ${fmtSignedQty(c.target_contracts)}`}
                  >
                    {vs.text}
                  </span>
                </td>
                <td className="muted rt-wide" data-label="Status / reason">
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

function OrderFillsTable({
  fills,
  commodities,
  selectedRoot,
}: {
  fills: readonly FillView[];
  commodities: Record<string, CommoditySnapshot>;
  selectedRoot: string;
}) {
  return (
    <ScrollX className="table-scroll" label="Recent order execution fills">
      <table className="table blotter-table rt-cards">
        <thead>
          <tr>
            <th scope="col">Time (ET)</th>
            <th scope="col">Market</th>
            <th scope="col">Order Action</th>
            <th scope="col" className="r">
              Qty · Contract
            </th>
            <th scope="col" className="r">
              Fill Price · Fee
            </th>
            <th scope="col">Pos After · Reason</th>
          </tr>
        </thead>
        <tbody>
          {fills.map((f) => {
            const comm = commodities[f.root];
            const tick = comm?.tick;
            const friendly = SHORT_COMMODITY_NAME[f.root] ?? comm?.name ?? f.root;
            const d = describeFill(f, tick);
            const afterStr =
              f.pos_qty_after === 0
                ? "Flat (0)"
                : f.pos_qty_after > 0
                  ? `Long +${fmtQty(f.pos_qty_after)}`
                  : `Short −${fmtQty(Math.abs(f.pos_qty_after))}`;

            return (
              <tr
                key={`fill-${f.id}-${f.ts}`}
                className="row-click"
                data-selected={f.root === selectedRoot || undefined}
                onClick={() => void consoleStore.selectRoot(f.root)}
              >
                <td className="num muted" data-label="Time (ET)">
                  {fmtEtStampSec(f.ts)} ET
                </td>
                <th scope="row" className="rt-title">
                  <span className="blotter-market-name">{friendly}</span>{" "}
                  <span className="mono muted">{f.exec_symbol}</span>
                </th>
                <td className="rt-end" data-label="Action">
                  <span
                    className={`dir-pill ${
                      d.isRoll
                        ? "dir-pill-roll"
                        : d.isBuyOrder
                          ? "dir-pill-long"
                          : "dir-pill-short"
                    }`}
                  >
                    {d.isRoll ? `↻ ${d.verb}` : d.isBuyOrder ? `▲ ${d.verb}` : `▼ ${d.verb}`}
                  </span>
                </td>
                <td className="num r" data-label="Qty · contract">
                  <b>{d.signedQtyLabel}</b> <span className="muted">{f.contract || f.exec_symbol}</span>
                </td>
                <td className="num r" data-label="Fill price · fee">
                  <b>{fmtPrice(f.price, tick)}</b>
                  {f.commission > 0.005 ? (
                    <span className="muted"> · {fmtUsd(f.commission, 2)}</span>
                  ) : null}
                </td>
                <td className="rt-wide" data-label="Position after · reason">
                  <span className="mono">{afterStr}</span>{" "}
                  {d.isClosing && Math.abs(f.realized_pnl) >= 0.01 ? (
                    <span className={`pnl-pill num ${f.realized_pnl >= 0 ? "pnl-pill-pos" : "pnl-pill-neg"}`}>
                      {fmtSignedUsd(f.realized_pnl, 2)}
                    </span>
                  ) : f.reason && f.reason !== "entry" && f.reason !== "open_position" ? (
                    <span className="reason-tag">
                      {humanizeExitReason(f.reason).replace(/^Daily Settlement$/i, "Settlement")}
                    </span>
                  ) : null}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </ScrollX>
  );
}

function OpenLegRow({
  p,
  commodities,
  selectedRoot,
  leg,
}: {
  p: PositionView;
  commodities: Record<string, CommoditySnapshot>;
  selectedRoot: string;
  leg?: { index: number; of: number };
}) {
  const comm = commodities[p.root];
  const tick = comm?.tick;
  const friendly = SHORT_COMMODITY_NAME[p.root] ?? comm?.name ?? p.root;
  const isShort = p.side.toUpperCase() === "SHORT" || p.qty < 0;
  const qtyAbs = Math.abs(p.qty) || 1;
  const pnlPos = p.unrealized_pnl >= -0.005;
  const pill = (
    <span className={`dir-pill ${isShort ? "dir-pill-short" : "dir-pill-long"}`}>{isShort ? "▼ SHORT" : "▲ LONG"}</span>
  );

  return (
    <tr
      className={`row-click blotter-row-open${leg ? " rt-leg" : ""}`}
      data-side={isShort ? "short" : "long"}
      data-selected={(!leg && p.root === selectedRoot) || undefined}
      onClick={() => void consoleStore.selectRoot(p.root)}
    >
      <td data-label="Status">
        <span className="open-now-pill">{leg ? `LEG ${leg.index}/${leg.of}` : "OPEN NOW"}</span>
      </td>
      <th scope="row" className="rt-title">
        {leg ? (
          <span className="rt-leg-tag mono">↳ {p.contract}</span>
        ) : (
          <>
            <span className="blotter-market-name">{friendly}</span>{" "}
            <span className="mono muted">{p.exec_symbol}</span>
          </>
        )}
        <span className="rt-m-only">{pill}</span>
      </th>
      <td className="rt-hide-m" data-label="Side">
        {pill}
      </td>
      <td className="num r" data-label="Size">
        <b>{fmtQty(qtyAbs)}</b> <span className="muted">{p.contract}</span>
      </td>
      <td className="num blt-px" data-label="Entry → mark">
        <span className="blt-px-main">
          {fmtPrice(p.entry_price, tick)} →{" "}
          <Flash value={p.mark_price} className="text-strong">
            {fmtPrice(p.mark_price, tick)}
          </Flash>
        </span>
        <span className="blt-px-sub muted">Stop {fmtPrice(p.stop_price, tick)}</span>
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

/** Overview roll-up: one NET row per market; a "N legs ▸" disclosure reveals the individual legs. */
function OpenNetRow({
  n,
  commodities,
  selectedRoot,
  expanded,
  onToggle,
}: {
  n: NetPosition;
  commodities: Record<string, CommoditySnapshot>;
  selectedRoot: string;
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
  const pill =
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
      data-selected={n.root === selectedRoot || undefined}
      onClick={() => void consoleStore.selectRoot(n.root)}
    >
      <td data-label="Status">
        <span className="open-now-pill">OPEN NOW</span>
      </td>
      <th scope="row" className="rt-title">
        <span className="blotter-market-name">{friendly}</span>{" "}
        <span className="mono muted">{n.exec_symbol}</span>
        <span className="rt-m-only">{pill}</span>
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
      <td className="rt-hide-m" data-label="Side">
        {pill}
      </td>
      <td className="num r" data-label="Net size" title={breakdown}>
        <b>{fmtQty(Math.abs(n.netQty))}</b> <span className="muted">net</span>
      </td>
      <td className="num blt-px" data-label="Mark">
        <span className="blt-px-main">
          {mark !== null ? (
            <Flash value={mark} className="text-strong">
              {fmtPrice(mark, tick)}
            </Flash>
          ) : (
            <span className="muted">per leg</span>
          )}
        </span>
        <span className="blt-px-sub muted">Entry &amp; stop per leg</span>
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

function UnifiedActivityTable({
  positions,
  recentTrades,
  commodities,
  selectedRoot,
}: {
  positions: readonly PositionView[];
  recentTrades: readonly TradeView[];
  commodities: Record<string, CommoditySnapshot>;
  selectedRoot: string;
}) {
  const nets = useMemo(() => netPositions(positions), [positions]);
  // Overview is a summary: NET per market, legs collapsed until requested.
  const legs = useDisclosureSet(false);
  return (
    <ScrollX className="table-scroll" label="Open positions and recent trades">
      <table className="table blotter-table blt-overview rt-cards">
        <thead>
          <tr>
            <th scope="col">Time / Status</th>
            <th scope="col">Market</th>
            <th scope="col">Side</th>
            <th scope="col" className="r">
              Size
            </th>
            <th scope="col">Entry → Mark / Exit</th>
            <th scope="col" className="r">
              P&amp;L
            </th>
          </tr>
        </thead>
        <tbody>
          {nets.map((n) =>
            n.legs.length === 1 ? (
              <OpenLegRow key={`open-${n.legs[0]!.id}`} p={n.legs[0]!} commodities={commodities} selectedRoot={selectedRoot} />
            ) : (
              <Fragment key={`net-${n.root}`}>
                <OpenNetRow
                  n={n}
                  commodities={commodities}
                  selectedRoot={selectedRoot}
                  expanded={legs.isOpen(n.root)}
                  onToggle={() => legs.toggle(n.root)}
                />
                {legs.isOpen(n.root)
                  ? n.legs.map((p, i) => (
                      <OpenLegRow
                        key={`open-${p.id}`}
                        p={p}
                        commodities={commodities}
                        selectedRoot={selectedRoot}
                        leg={{ index: i + 1, of: n.legs.length }}
                      />
                    ))
                  : null}
              </Fragment>
            ),
          )}

          {recentTrades.map((t) => {
            const comm = commodities[t.root];
            const tick = comm?.tick;
            const friendly = SHORT_COMMODITY_NAME[t.root] ?? comm?.name ?? t.root;
            const isShort = t.side.toUpperCase() === "SHORT" || t.qty < 0;
            const qtyAbs = Math.abs(t.qty) || 1;
            const pnlPos = t.net_pnl >= -0.005;
            const pill = (
              <span className={`dir-pill ${isShort ? "dir-pill-short" : "dir-pill-long"}`}>
                {isShort ? "▼ SHORT" : "▲ LONG"}
              </span>
            );

            return (
              <tr
                key={`closed-${t.id || `${t.exit_ts}-${t.root}`}`}
                className="row-click"
                data-selected={t.root === selectedRoot || undefined}
                onClick={() => void consoleStore.selectRoot(t.root)}
              >
                <td className="num muted" data-label="Closed (ET)">
                  {fmtEtStamp(t.exit_ts)} ET
                </td>
                <th scope="row" className="rt-title">
                  <span className="blotter-market-name">{friendly}</span>{" "}
                  <span className="mono muted">{t.exec_symbol}</span>
                  <span className="rt-m-only">{pill}</span>
                </th>
                <td className="rt-hide-m" data-label="Side">
                  {pill}
                </td>
                <td className="num r" data-label="Size">
                  {fmtQty(qtyAbs)} <span className="muted">{t.contract}</span>
                </td>
                <td className="num blt-px" data-label="Entry → exit">
                  <span className="blt-px-main">
                    {fmtPrice(t.entry_price, tick)} → {fmtPrice(t.exit_price, tick)}
                  </span>
                  <span className="blt-px-sub">
                    <span className="reason-tag">{humanizeExitReason(t.exit_reason)}</span>
                  </span>
                </td>
                <td className="r rt-end" data-label="Net P&L">
                  <span className={`pnl-pill num ${pnlPos ? "pnl-pill-pos" : "pnl-pill-neg"}`}>
                    {fmtSignedUsd(t.net_pnl, 2)}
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

/**
 * Blotter on `1 · Trading`: Open Positions + Recent Closed Trades, live Order Execution Fills,
 * and 8-Market Target Sizing.
 */
export function TradingBlotter({ view }: { view: ConsoleView }) {
  const [mode, setMode] = useState<"activity" | "fills" | "targets">("activity");
  const snap = view.snapshot;
  const positions = snap?.portfolio.positions ?? [];
  const recentTrades = view.trades.slice(-RECENT_LIMIT).reverse();
  const recentFills = view.fills.slice(-FILL_ROW_LIMIT).reverse();
  const hasActivity = positions.length > 0 || recentTrades.length > 0;
  const netMarkets = new Set(positions.map((p) => p.root)).size;

  return (
    <Panel
      id="trading-blotter"
      title="Positions, Executions & Trades"
      scope="portfolio"
      className="tblotter-panel"
      stale={view.conn !== "open"}
      meta={
        <div className="blotter-head-controls">
          <div className="tab-seg" role="group" aria-label="Blotter view">
            <button
              type="button"
              className="tab-btn"
              aria-pressed={mode === "activity"}
              onClick={() => setMode("activity")}
            >
              Trades &amp; Positions{" "}
              <span className="num">({netMarkets + view.trades.length})</span>
            </button>
            <button
              type="button"
              className="tab-btn"
              aria-pressed={mode === "fills"}
              onClick={() => setMode("fills")}
            >
              Order Fills <span className="num">({view.fills.length})</span>
            </button>
            <button
              type="button"
              className="tab-btn"
              aria-pressed={mode === "targets"}
              onClick={() => setMode("targets")}
            >
              Target Sizing <span className="num">(8)</span>
            </button>
          </div>

          <button
            type="button"
            className="panel-link"
            onClick={() => uiPrefs.setTab("positions")}
          >
            All Positions &amp; Trades →
          </button>
        </div>
      }
    >
      {!snap ? (
        <div className="panel-pad">
          <Skeleton lines={4} />
        </div>
      ) : mode === "targets" ? (
        <TargetSizingTable
          commodities={snap.commodities}
          positions={positions}
          selectedRoot={view.selectedRoot}
        />
      ) : mode === "fills" ? (
        recentFills.length > 0 ? (
          <OrderFillsTable
            fills={recentFills}
            commodities={snap.commodities}
            selectedRoot={view.selectedRoot}
          />
        ) : (
          <>
            <div className="blotter-flat-note">
              <span>No order fills recorded yet in this session — live target sizes shown below.</span>
            </div>
            <TargetSizingTable
              commodities={snap.commodities}
              positions={positions}
              selectedRoot={view.selectedRoot}
            />
          </>
        )
      ) : hasActivity ? (
        <>
          {positions.length === 0 ? (
            <div className="blotter-flat-note">
              <span>0 open contracts right now — showing your most recent closed paper trades below.</span>
              <button
                type="button"
                className="pstrip-inline-link"
                onClick={() => setMode("targets")}
              >
                Inspect 8-market target sizes →
              </button>
            </div>
          ) : null}
          <UnifiedActivityTable
            positions={positions}
            recentTrades={recentTrades}
            commodities={snap.commodities}
            selectedRoot={view.selectedRoot}
          />
        </>
      ) : recentFills.length > 0 ? (
        <>
          <div className="blotter-flat-note">
            <span>0 open contracts right now — showing recent order executions across all markets.</span>
            <button
              type="button"
              className="pstrip-inline-link"
              onClick={() => setMode("targets")}
            >
              Inspect 8-market target sizes →
            </button>
          </div>
          <OrderFillsTable
            fills={recentFills}
            commodities={snap.commodities}
            selectedRoot={view.selectedRoot}
          />
        </>
      ) : (
        <>
          <div className="blotter-flat-note">
            <span>
              No open contracts or order executions yet — live strategy signals and target sizes across all 8 markets
              are shown below.
            </span>
          </div>
          <TargetSizingTable
            commodities={snap.commodities}
            positions={positions}
            selectedRoot={view.selectedRoot}
          />
        </>
      )}
    </Panel>
  );
}

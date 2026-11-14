import { useState } from "react";
import type { CommoditySnapshot, FillView, PositionView, TradeView } from "../api/types";
import {
  SHORT_COMMODITY_NAME,
  UNIVERSE_ORDER,
  humanizeBindingCap,
  humanizeExitReason,
  signalSummary,
} from "../lib/domain";
import {
  fmtEtStamp,
  fmtEtStampSec,
  fmtInt,
  fmtPrice,
  fmtSigned,
  fmtSignedPctDirect,
  fmtSignedUsd,
  fmtUsd,
  signClass,
} from "../lib/format";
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
  const list = UNIVERSE_ORDER.map((r) => commodities[r]).filter(
    (c): c is CommoditySnapshot => Boolean(c),
  );
  const qtyByRoot: Record<string, number> = {};
  for (const p of positions) {
    const signed = p.side.toUpperCase() === "SHORT" || p.qty < 0 ? -Math.abs(p.qty) : Math.abs(p.qty);
    qtyByRoot[p.root] = (qtyByRoot[p.root] ?? 0) + signed;
  }

  return (
    <ScrollX className="table-scroll" label="8-market target sizing table">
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
              Target Size
            </th>
            <th scope="col">Held Now</th>
            <th scope="col">Status / Reason</th>
          </tr>
        </thead>
        <tbody>
          {list.map((c) => {
            const friendly = SHORT_COMMODITY_NAME[c.root] ?? c.name;
            const sig = signalSummary(c.direction);
            const held = qtyByRoot[c.root] ?? c.held_contracts;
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
                <th scope="row">
                  <span className="blotter-market-name">{friendly}</span>{" "}
                  <span className="mono muted">{c.exec_symbol}</span>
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
                  <span className={`mode-pill ${c.active_trading ? "mode-pill-on" : "mode-pill-off"}`}>
                    {c.active_trading ? "Active" : "Watch"}
                  </span>
                </td>
                <td>
                  <span className={`sig-text ${sig.cls}`}>{sig.label}</span>
                </td>
                <td className={`num r ${Math.abs(c.fractional_target) >= 0.05 ? sig.cls : "muted"}`}>
                  <Flash value={c.fractional_target} epsilon={0.001}>
                    {`${fmtSigned(c.fractional_target, 2)} ${c.exec_symbol}`}
                  </Flash>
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
      <table className="table blotter-table">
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
                  ? `Long +${fmtInt(f.pos_qty_after)}`
                  : `Short −${fmtInt(Math.abs(f.pos_qty_after))}`;

            return (
              <tr
                key={`fill-${f.id}-${f.ts}`}
                className="row-click"
                data-selected={f.root === selectedRoot || undefined}
                onClick={() => void consoleStore.selectRoot(f.root)}
              >
                <td className="num muted">{fmtEtStampSec(f.ts)} ET</td>
                <th scope="row">
                  <span className="blotter-market-name">{friendly}</span>{" "}
                  <span className="mono muted">{f.exec_symbol}</span>
                </th>
                <td>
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
                <td className="num r">
                  <b>{d.signedQtyLabel}</b> <span className="muted">{f.contract || f.exec_symbol}</span>
                </td>
                <td className="num r">
                  <b>{fmtPrice(f.price, tick)}</b>
                  {f.commission > 0.005 ? (
                    <span className="muted"> · {fmtUsd(f.commission, 2)}</span>
                  ) : null}
                </td>
                <td>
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
  return (
    <ScrollX className="table-scroll" label="Open positions and recent trades">
      <table className="table blotter-table">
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
              Profit / Loss
            </th>
          </tr>
        </thead>
        <tbody>
          {positions.map((p) => {
            const comm = commodities[p.root];
            const tick = comm?.tick;
            const friendly = SHORT_COMMODITY_NAME[p.root] ?? comm?.name ?? p.root;
            const isShort = p.side.toUpperCase() === "SHORT" || p.qty < 0;
            const qtyAbs = Math.max(1, Math.abs(p.qty));
            const pnlPos = p.unrealized_pnl >= -0.005;

            return (
              <tr
                key={`open-${p.id}`}
                className="row-click blotter-row-open"
                data-side={isShort ? "short" : "long"}
                data-selected={p.root === selectedRoot || undefined}
                onClick={() => void consoleStore.selectRoot(p.root)}
              >
                <td>
                  <span className="open-now-pill">OPEN NOW</span>
                </td>
                <th scope="row">
                  <span className="blotter-market-name">{friendly}</span>{" "}
                  <span className="mono muted">{p.exec_symbol}</span>
                </th>
                <td>
                  <span className={`dir-pill ${isShort ? "dir-pill-short" : "dir-pill-long"}`}>
                    {isShort ? "▼ SHORT" : "▲ LONG"}
                  </span>
                </td>
                <td className="num r">
                  <b>{fmtInt(qtyAbs)}</b> <span className="muted">{p.contract}</span>
                </td>
                <td className="num">
                  {fmtPrice(p.entry_price, tick)} →{" "}
                  <Flash value={p.mark_price} className="text-strong">
                    {fmtPrice(p.mark_price, tick)}
                  </Flash>{" "}
                  <span className="muted">· Stop {fmtPrice(p.stop_price, tick)}</span>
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

          {recentTrades.map((t) => {
            const comm = commodities[t.root];
            const tick = comm?.tick;
            const friendly = SHORT_COMMODITY_NAME[t.root] ?? comm?.name ?? t.root;
            const isShort = t.side.toUpperCase() === "SHORT" || t.qty < 0;
            const qtyAbs = Math.max(1, Math.abs(t.qty));
            const pnlPos = t.net_pnl >= -0.005;

            return (
              <tr
                key={`closed-${t.id || `${t.exit_ts}-${t.root}`}`}
                className="row-click"
                data-selected={t.root === selectedRoot || undefined}
                onClick={() => void consoleStore.selectRoot(t.root)}
              >
                <td className="num muted">{fmtEtStamp(t.exit_ts)} ET</td>
                <th scope="row">
                  <span className="blotter-market-name">{friendly}</span>{" "}
                  <span className="mono muted">{t.exec_symbol}</span>
                </th>
                <td>
                  <span className={`dir-pill ${isShort ? "dir-pill-short" : "dir-pill-long"}`}>
                    {isShort ? "▼ SHORT" : "▲ LONG"}
                  </span>
                </td>
                <td className="num r">
                  {fmtInt(qtyAbs)} <span className="muted">{t.contract}</span>
                </td>
                <td className="num">
                  {fmtPrice(t.entry_price, tick)} → {fmtPrice(t.exit_price, tick)}{" "}
                  <span className="reason-tag">{humanizeExitReason(t.exit_reason)}</span>
                </td>
                <td className="r">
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
              <span className="num">({positions.length + view.trades.length})</span>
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

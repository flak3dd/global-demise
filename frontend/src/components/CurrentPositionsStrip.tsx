import type { CommoditySnapshot, PositionView } from "../api/types";
import { SHORT_COMMODITY_NAME, universeOrder } from "../lib/domain";
import { fmtPrice, fmtQty, fmtSigned, fmtSignedUsd } from "../lib/format";
import { consoleStore, type ConsoleView } from "../state/store";
import { uiPrefs } from "../state/uiPrefs";
import { Flash } from "./Flash";

function PositionHeroCard({
  pos,
  comm,
  selected,
}: {
  pos: PositionView;
  comm: CommoditySnapshot | undefined;
  selected: boolean;
}) {
  const isShort = pos.side.toUpperCase() === "SHORT" || pos.qty < 0;
  const qtyAbs = Math.abs(pos.qty);
  const tick = comm?.tick;
  const friendlyName = SHORT_COMMODITY_NAME[pos.root] ?? comm?.name ?? pos.root;
  const pnlPos = pos.unrealized_pnl >= -0.005;

  return (
    <button
      type="button"
      className="pstrip-card"
      data-side={isShort ? "short" : "long"}
      data-selected={selected || undefined}
      onClick={() => void consoleStore.selectRoot(pos.root)}
      title={`Focus ${friendlyName} (${pos.exec_symbol}) on chart`}
    >
      <div className="pstrip-card-top">
        <div className="pstrip-ident">
          <span className="pstrip-market">{friendlyName}</span>
          <span className="pstrip-sym mono">
            {pos.exec_symbol} · {pos.contract}
          </span>
        </div>

        <span className={`dir-pill ${isShort ? "dir-pill-short" : "dir-pill-long"}`}>
          {isShort ? `▼ SHORT ${fmtQty(qtyAbs)}` : `▲ LONG ${fmtQty(qtyAbs)}`}
        </span>
      </div>

      <div className="pstrip-card-bot">
        <div className="pstrip-levels num">
          <span>
            Entry <b>{fmtPrice(pos.entry_price, tick)}</b> → Mark{" "}
            <Flash value={pos.mark_price} className="text-strong">
              {fmtPrice(pos.mark_price, tick)}
            </Flash>
          </span>
          <span className="pstrip-stop">Stop {fmtPrice(pos.stop_price, tick)}</span>
        </div>

        <Flash
          value={pos.unrealized_pnl}
          epsilon={0.005}
          className={`pstrip-pnl num ${pnlPos ? "pos" : "neg"}`}
        >
          {fmtSignedUsd(pos.unrealized_pnl, 2)}
        </Flash>
      </div>
    </button>
  );
}

/**
 * Block 1 at the very top of `1 · Trading`:
 * Makes open positions unmistakable within 0.2s — or states clearly when the account is Flat.
 */
export function CurrentPositionsStrip({ view }: { view: ConsoleView }) {
  const snap = view.snapshot;
  if (!snap) {
    return (
      <section className="pstrip pstrip-loading" aria-label="Current open positions">
        <span className="skeleton-line" style={{ width: 260, height: 18 }} />
      </section>
    );
  }

  const positions = snap.portfolio.positions;
  const tradesCount = view.trades.length;

  if (positions.length === 0) {
    // Find the closest fractional signal among active markets so flat state still shows live intent
    const closest = universeOrder(snap).map((r) => snap.commodities[r])
      .filter((c): c is CommoditySnapshot => Boolean(c && c.active_trading && Math.abs(c.fractional_target) >= 0.02))
      .sort((a, b) => Math.abs(b.fractional_target) - Math.abs(a.fractional_target))[0];

    return (
      <section className="pstrip pstrip-flat" aria-label="Current open positions">
        <div className="pstrip-flat-main">
          <span className="pstrip-flat-dot" aria-hidden="true" />
          <strong className="pstrip-flat-title">Current Positions: Flat (0 open contracts)</strong>
          <span className="pstrip-flat-sub">
            100% cash earning T-Bill yield
            {closest ? (
              <>
                {" "}
                · Closest signal:{" "}
                <button
                  type="button"
                  className="pstrip-inline-link"
                  onClick={() => void consoleStore.selectRoot(closest.root)}
                >
                  {SHORT_COMMODITY_NAME[closest.root] ?? closest.root}{" "}
                  <Flash value={closest.fractional_target} epsilon={0.001}>
                    {`${fmtSigned(closest.fractional_target, 2)} lots`}
                  </Flash>
                </button>
              </>
            ) : null}
          </span>
        </div>

        <button
          type="button"
          className="pstrip-action"
          onClick={() => uiPrefs.setTab("positions")}
        >
          {tradesCount > 0 ? `Trade history (${tradesCount}) →` : "Target sizing →"}
        </button>
      </section>
    );
  }

  const totalUpnl = positions.reduce((acc, p) => acc + p.unrealized_pnl, 0);

  return (
    <section className="pstrip pstrip-open" aria-label="Current open positions">
      <div className="pstrip-open-head">
        <div className="pstrip-open-title-group">
          <span className="pstrip-live-dot" aria-hidden="true" />
          <h2 className="pstrip-open-title">
            Current Positions <span className="num">({positions.length} open)</span>
          </h2>
          <span className={`pstrip-total-upnl num ${totalUpnl >= -0.005 ? "pos" : "neg"}`}>
            <Flash value={totalUpnl} epsilon={0.005}>
              {fmtSignedUsd(totalUpnl, 2)}
            </Flash>{" "}
            live P&amp;L
          </span>
        </div>

        <button
          type="button"
          className="pstrip-action"
          onClick={() => uiPrefs.setTab("positions")}
        >
          Manage all positions →
        </button>
      </div>

      <div className="pstrip-cards">
        {positions.map((pos) => (
          <PositionHeroCard
            key={pos.id}
            pos={pos}
            comm={snap.commodities[pos.root]}
            selected={pos.root === view.selectedRoot}
          />
        ))}
      </div>
    </section>
  );
}

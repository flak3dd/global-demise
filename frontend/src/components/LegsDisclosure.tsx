import { useId, useState } from "react";
import type { PositionView } from "../api/types";
import { fmtPrice, fmtQty, fmtSignedUsd, signClass } from "../lib/format";
import { humanizeSleeve } from "../lib/domain";
import { signedQty } from "../lib/metrics";

/**
 * "N legs ▸" disclosure for a market whose NET position is made of several legs (e.g. core book + tactical).
 * Summary surfaces show the net; this lists the legs on demand. Renders nothing for a single leg.
 */
export function LegsDisclosure({ legs, tick }: { legs: readonly PositionView[]; tick?: number }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  if (legs.length < 2) return null;
  return (
    <div className="legs">
      <button
        type="button"
        className="legs-toggle"
        aria-expanded={open}
        aria-controls={id}
        onClick={(e) => {
          e.stopPropagation();
          setOpen((v) => !v);
        }}
        title="This market's net position is made of several legs"
      >
        {legs.length} legs {open ? "▾" : "▸"}
      </button>
      {open ? (
        <div id={id} className="legs-list num">
          {legs.map((l) => {
            const q = signedQty(l);
            return (
              <div key={l.id} className="legs-row">
                <span>
                  <span className={q < 0 ? "dir-txt-short" : "dir-txt-long"}>
                    {q < 0 ? "▼" : "▲"} {fmtQty(Math.abs(q))}
                  </span>{" "}
                  {l.contract} · {humanizeSleeve(l.sleeve, l.hypothesis)} · entry {fmtPrice(l.entry_price, tick)}
                </span>
                <span className={signClass(l.unrealized_pnl, 0.005)}>{fmtSignedUsd(l.unrealized_pnl, 2)}</span>
              </div>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

import type { ConflictView, NewsItemView } from "../../api/types";
import { fmtEtStamp } from "../../lib/format";
import { shortName, statusColor } from "../../lib/geo";
import { worldStore } from "../../state/world";

const ext = { target: "_blank", rel: "noopener noreferrer" } as const;

const SOURCE_LABEL: Record<string, string> = {
  aljazeera: "Al Jazeera",
  france24: "France 24",
  un_news: "UN News",
  us_state_dept: "U.S. State Dept",
  eia_press: "EIA",
  fed_press: "Federal Reserve",
  oilprice: "OilPrice",
  cnbc_top: "CNBC",
  cnbc_econ: "CNBC Economy",
  mw_pulse: "MarketWatch",
  google_commodities: "Google News",
};

export const sourceLabel = (s: string) => SOURCE_LABEL[s] ?? s;

/**
 * Live wire headlines for one market: items tagged with the commodity, or naming an actor in a conflict exposed
 * to it. Each headline links to the original article; linked conflicts open in the side panel.
 */
export function LiveHeadlines({
  root,
  items,
  conflicts,
  feed,
  nWire,
}: {
  root: string;
  items: readonly NewsItemView[];
  conflicts: readonly ConflictView[];
  feed: string | undefined;
  nWire: number;
}) {
  const bySlug = new Map(conflicts.map((c) => [c.slug, c]));
  if (items.length === 0) {
    return (
      <p className="muted small lh-empty">
        {feed === "live"
          ? nWire
            ? `None of the ${nWire} recent wire headlines mention ${root} or a conflict linked to it.`
            : "Waiting for the first poll of the live news wires (every 60 s)…"
          : "Synthetic replay — start the live feed (make run) for real headlines."}
      </p>
    );
  }
  return (
    <ol className="lh-list" aria-label={`Live headlines for ${root}`}>
      {items.map((n) => {
        const linked = (n.conflicts ?? []).map((s) => bySlug.get(s)).filter((c): c is ConflictView => Boolean(c));
        return (
          <li key={n.item_id} className="lh-item">
            <div className="lh-meta small">
              <span className="lh-src" data-tier1={n.tier1 || undefined}>
                {sourceLabel(n.source)}
              </span>
              <time className="muted num" dateTime={n.publish_ts}>
                {fmtEtStamp(n.publish_ts)} ET
              </time>
              {n.channel && n.channel !== "IDIOSYNCRATIC" ? <span className="muted">· {n.channel.toLowerCase().replace(/_/g, " ")}</span> : null}
            </div>
            {n.url ? (
              <a className="lh-head" href={n.url} {...ext}>
                {n.headline} <span aria-hidden="true">↗</span>
              </a>
            ) : (
              <span className="lh-head">{n.headline}</span>
            )}
            {linked.length ? (
              <div className="lh-links">
                {linked.slice(0, 3).map((c) => (
                  <button
                    key={c.slug}
                    type="button"
                    className="lh-conf"
                    style={{ ["--st" as string]: statusColor(c.status) }}
                    onClick={() => worldStore.select(c.slug)}
                    title={`Open ${c.name} (${c.status || "status n/a"}) on the map`}
                  >
                    {shortName(c.name)}
                  </button>
                ))}
              </div>
            ) : null}
          </li>
        );
      })}
    </ol>
  );
}

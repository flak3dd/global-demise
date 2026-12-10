import { useMemo, useState } from "react";
import type { ClusterView, NewsItemView } from "../api/types";
import { INFO, NEG, POS, REGIME_COLOR, SHORT_COMMODITY_NAME, channelMeta, hexA } from "../lib/domain";
import { clamp, fmtEtStamp, fmtNum } from "../lib/format";
import { isInternalClusterId } from "../lib/metrics";
import { consoleStore, type ConsoleView } from "../state/store";
import { EmptyState, Panel, Skeleton } from "./Panel";

function CommodityPills({
  roots,
  priceDir,
  selectedRoot,
}: {
  roots: readonly string[];
  priceDir: Record<string, number>;
  selectedRoot: string;
}) {
  if (!roots.length) return null;
  return (
    <div className="news-comm-pills">
      {roots.map((r) => {
        const dir = priceDir[r] ?? 0;
        const arrow = dir > 0 ? "↑" : dir < 0 ? "↓" : "";
        const active = r === selectedRoot;
        return (
          <button
            key={r}
            type="button"
            className="comm-pill mono"
            data-selected={active || undefined}
            title={`Inspect ${r} telemetry & chart`}
            onClick={() => void consoleStore.selectRoot(r)}
          >
            <span>{r}</span>
            {arrow ? (
              <span style={{ color: dir > 0 ? POS : NEG }} aria-hidden="true">
                {arrow}
              </span>
            ) : null}
          </button>
        );
      })}
    </div>
  );
}

function UrgencyMeter({ u }: { u: number }) {
  const pct = clamp(u * 100, 0, 100);
  const color = u >= 0.7 ? NEG : u >= 0.45 ? REGIME_COLOR.anxiety : INFO;
  return (
    <span className="urg" title={`Urgency score: ${fmtNum(u, 2)}`}>
      <span className="urg-track" aria-hidden="true">
        <span className="urg-fill" style={{ width: `${pct}%`, background: color }} />
      </span>
      <span className="num urg-num">{Math.round(pct)}%</span>
    </span>
  );
}

/** Operator-facing story reference: internal ids (`nc-0003`) only ever appear inside a tooltip. */
function clusterTip(id: string, size: number): string {
  const n = size > 1 ? `${size} related headlines` : size === 1 ? "single headline" : "headlines no longer in the live buffer";
  return isInternalClusterId(id) ? `Story cluster ${id} · ${n}` : `${id} · ${n}`;
}

function HeadlineItem({
  item,
  selectedRoot,
  clusterSize,
}: {
  item: NewsItemView;
  selectedRoot: string;
  clusterSize: number;
}) {
  const ch = channelMeta(item.channel);
  const internal = !item.cluster_id || isInternalClusterId(item.cluster_id);
  return (
    <li className="news-item" data-retracted={item.is_retraction || undefined}>
      <div className="news-top">
        <span className="news-src mono">{item.source.replace(/^wire_/, "")}</span>
        {item.tier1 ? <span className="mini-badge mini-badge-ok mono">TIER-1</span> : null}
        <span
          className="news-chan mono"
          style={{ color: ch.color, borderColor: hexA(ch.color, 0.5), background: hexA(ch.color, 0.1) }}
        >
          {ch.label}
        </span>
        {item.is_rumor ? <span className="mini-badge mini-badge-warn mono">RUMOR</span> : null}
        {item.is_retraction ? <span className="mini-badge mini-badge-bad mono">RETRACTED</span> : null}
        <time className="num news-ts" dateTime={item.publish_ts}>
          {fmtEtStamp(item.publish_ts)} ET
        </time>
      </div>

      <p className="news-headline">
        {item.url ? (
          <a href={item.url} target="_blank" rel="noreferrer" className="news-link">
            {item.headline}
          </a>
        ) : (
          item.headline
        )}
      </p>

      <div className="news-foot">
        <CommodityPills
          roots={item.commodities}
          priceDir={item.price_direction}
          selectedRoot={selectedRoot}
        />
        <div className="news-foot-right">
          <UrgencyMeter u={item.urgency} />
          {item.cluster_id && (!internal || clusterSize > 1) ? (
            <span className="news-cluster muted" title={clusterTip(item.cluster_id, clusterSize)}>
              {internal ? `+${clusterSize - 1} related` : item.cluster_id}
            </span>
          ) : null}
        </div>
      </div>
    </li>
  );
}

function ClusterRow({
  cl,
  selectedRoot,
  lead,
  size,
}: {
  cl: ClusterView;
  selectedRoot: string;
  /** Most recent headline in this cluster (if still in the wire buffer). */
  lead: NewsItemView | undefined;
  size: number;
}) {
  const ch = channelMeta(cl.channel);
  const internal = isInternalClusterId(cl.cluster_id);
  return (
    <li className="news-item cluster-item" data-retracted={cl.retracted || undefined}>
      <div className="news-top">
        <span className={`cluster-id${internal ? " muted" : " mono"}`} title={clusterTip(cl.cluster_id, size)}>
          {internal ? (size > 1 ? `Story · ${size} headlines` : "Story") : cl.cluster_id}
        </span>
        <span
          className="news-chan mono"
          style={{ color: ch.color, borderColor: hexA(ch.color, 0.5), background: hexA(ch.color, 0.1) }}
        >
          {ch.label}
        </span>
        {cl.rumor_only ? <span className="mini-badge mini-badge-warn mono">RUMOR ONLY</span> : null}
        {cl.retracted ? <span className="mini-badge mini-badge-bad mono">RETRACTED</span> : null}
        <time className="num news-ts" dateTime={cl.latest_ts}>
          {fmtEtStamp(cl.latest_ts)} ET
        </time>
      </div>
      {lead ? (
        <p className="news-headline" title={lead.headline}>
          {lead.headline}
        </p>
      ) : null}
      <div className="news-foot">
        <CommodityPills
          roots={cl.commodities}
          priceDir={cl.price_direction}
          selectedRoot={selectedRoot}
        />
        <UrgencyMeter u={cl.urgency} />
      </div>
    </li>
  );
}

export function NewsPanel({ view }: { view: ConsoleView }) {
  const [tab, setTab] = useState<"headlines" | "clusters">("headlines");
  const [onlySelected, setOnlySelected] = useState(false);

  const snap = view.snapshot;
  const news = snap?.news ?? [];
  const clusters = snap?.clusters ?? [];

  const filteredNews = useMemo(
    () => (onlySelected ? news.filter((n) => n.commodities.includes(view.selectedRoot)) : news),
    [news, onlySelected, view.selectedRoot],
  );
  const filteredClusters = useMemo(
    () => (onlySelected ? clusters.filter((c) => c.commodities.includes(view.selectedRoot)) : clusters),
    [clusters, onlySelected, view.selectedRoot],
  );

  // Cluster sizes and lead (latest) headline per cluster, so raw cluster ids never need to be shown.
  const byCluster = useMemo(() => {
    const m = new Map<string, { size: number; lead: NewsItemView }>();
    for (const n of news) {
      if (!n.cluster_id) continue;
      const cur = m.get(n.cluster_id);
      if (!cur) m.set(n.cluster_id, { size: 1, lead: n });
      else {
        cur.size += 1;
        if (n.publish_ts > cur.lead.publish_ts) cur.lead = n;
      }
    }
    return m;
  }, [news]);

  const friendlyRoot = SHORT_COMMODITY_NAME[view.selectedRoot] ?? view.selectedRoot;

  return (
    <Panel
      id="news"
      title="Commodity News & Story Clusters"
      scope={onlySelected ? "market" : "portfolio"}
      className="news-panel"
      stale={view.conn !== "open"}
      meta={
        <div className="news-controls">
          <div className="tab-seg" role="group" aria-label="News market scope">
            <button
              type="button"
              className="tab-btn"
              aria-pressed={!onlySelected}
              onClick={() => setOnlySelected(false)}
            >
              All 8 Markets
            </button>
            <button
              type="button"
              className="tab-btn"
              aria-pressed={onlySelected}
              onClick={() => setOnlySelected(true)}
            >
              {friendlyRoot} Only
            </button>
          </div>
          <div className="tab-seg" role="group" aria-label="News display mode">
            <button
              type="button"
              aria-pressed={tab === "headlines"}
              className="tab-btn"
              onClick={() => setTab("headlines")}
            >
              Headlines <span className="num">({filteredNews.length})</span>
            </button>
            <button
              type="button"
              aria-pressed={tab === "clusters"}
              className="tab-btn"
              onClick={() => setTab("clusters")}
              title="Deduplicated multi-source story clusters"
            >
              Story Clusters <span className="num">({filteredClusters.length})</span>
            </button>
          </div>
        </div>
      }
    >
      {!snap ? (
        <div className="panel-pad">
          <Skeleton lines={5} />
        </div>
      ) : tab === "headlines" ? (
        filteredNews.length === 0 ? (
          <div className="panel-pad">
            <EmptyState
              title={onlySelected ? `No wire items tagged ${view.selectedRoot}` : "No commodity headlines yet"}
            >
              {onlySelected
                ? "Switch scope back to ALL 8 to inspect multi-wire commodity headlines."
                : "EIA, Federal Reserve, CNBC, MarketWatch, OilPrice & Ag wires stream here."}
            </EmptyState>
          </div>
        ) : (
          <ol className="news-list" aria-label="Live commodity headlines">
            {filteredNews.map((n) => (
              <HeadlineItem
                key={n.item_id}
                item={n}
                selectedRoot={view.selectedRoot}
                clusterSize={byCluster.get(n.cluster_id)?.size ?? 1}
              />
            ))}
          </ol>
        )
      ) : filteredClusters.length === 0 ? (
        <div className="panel-pad">
          <EmptyState title="No active narrative clusters">
            MinHash shingle clusters populate as multi-source commodity headlines arrive.
          </EmptyState>
        </div>
      ) : (
        <ol className="news-list" aria-label="Deduplicated narrative clusters">
          {filteredClusters.map((c) => (
            <ClusterRow
              key={c.cluster_id}
              cl={c}
              selectedRoot={view.selectedRoot}
              lead={byCluster.get(c.cluster_id)?.lead}
              size={byCluster.get(c.cluster_id)?.size ?? 0}
            />
          ))}
        </ol>
      )}
    </Panel>
  );
}

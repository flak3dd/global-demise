import type { CommoditySnapshot, ConflictView } from "../../api/types";
import { REGIME_LABEL } from "../../lib/domain";
import { fmtEtDate, fmtSigned } from "../../lib/format";
import { STATUS_LABEL, statusColor } from "../../lib/geo";
import { consoleStore } from "../../state/store";
import { worldStore } from "../../state/world";
import { IconClose } from "../icons";
import { sourceLabel } from "./LiveHeadlines";

const ext = { target: "_blank", rel: "noopener noreferrer" } as const;

function host(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return "";
  }
}

/** Inspector dossier for one CFR conflict: status, exposed commodities, CFR alerts, and matched live wire. */
export function ConflictDetail({
  c,
  live,
  focusRoot,
  channelOn = false,
}: {
  c: ConflictView;
  live: Record<string, CommoditySnapshot> | undefined;
  focusRoot: string | null;
  channelOn?: boolean;
}) {
  const parts = c.severity_parts;
  const stKey = c.status.toLowerCase();

  return (
    <article className="cdet" aria-label={`${c.name} dossier`}>
      <header className="cdet-head">
        <div className="cdet-title-row">
          <h3 className="cdet-title">{c.name}</h3>
          <button
            type="button"
            className="icon-btn"
            onClick={() => worldStore.select(null)}
            aria-label="Back to hotspots list"
            title="Back to hotspots list"
          >
            <IconClose size={13} />
          </button>
        </div>

        <div className="cdet-chips">
          <span className="st-chip mono" style={{ ["--st" as string]: statusColor(c.status) }}>
            {STATUS_LABEL[stKey] ?? (c.status || "Status n/a")}
          </span>
          <span className="chip-soft mono">US Impact: {c.us_impact || "n/a"}</span>
          <span className="chip-soft mono">{c.region}</span>
          {c.types.map((t) => (
            <span key={t} className="chip-soft">
              {t}
            </span>
          ))}
          {c.stale ? <span className="mini-badge mini-badge-warn mono">STALE</span> : null}
        </div>

        <div
          className="cdet-sev"
          title="Illustrative severity blend: 45% CFR status · 30% U.S. impact · 25% 7-day CFR update velocity"
        >
          <span className="kicker">Severity</span>
          <span className="sev-bar" aria-hidden="true">
            <i style={{ width: `${c.severity}%`, background: statusColor(c.status) }} />
          </span>
          <b className="num">{Math.round(c.severity)}</b>
          <span className="muted mono small">
            {parts.news_7d ?? 0} upd/7d
          </span>
        </div>

        {c.overview_snippet ? <p className="cdet-ov">{c.overview_snippet}</p> : null}
      </header>

      <section className="cdet-sec">
        <h4 className="kicker">Exposed Commodity Curves</h4>
        {c.affected.length === 0 ? (
          <p className="muted small">No tracked commodity exposure in the mapping.</p>
        ) : (
          <table className="table table-compact cdet-mk">
            <thead>
              <tr>
                <th scope="col">Root</th>
                <th scope="col" className="r" title="Illustrative exposure weight (0–1)">
                  Weight
                </th>
                <th scope="col">Regime</th>
                <th scope="col" className="r" title="Fear composite F & conflict ΔF">
                  Fear F
                </th>
              </tr>
            </thead>
            <tbody>
              {c.affected.map((a) => {
                const s = live?.[a.root];
                const reg = s?.regime.state ?? a.regime;
                const f = s?.f ?? a.f;
                const df = s?.conflict_df ?? a.conflict_df;
                return (
                  <tr
                    key={a.root}
                    className="row-click"
                    data-selected={a.root === focusRoot || undefined}
                    onClick={() => void consoleStore.selectRoot(a.root)}
                  >
                    <th scope="row" className="mono">
                      <span>{a.root}</span>{" "}
                      {a.active_trading ? <span className="tag-active">Trading</span> : null}
                    </th>
                    <td className="num r">
                      {a.weight.toFixed(2)}{" "}
                      <span
                        className="muted"
                        title={
                          a.side > 0
                            ? "Supply/haven: escalation tends to lift price"
                            : "Demand: escalation tends to weigh on price"
                        }
                      >
                        {a.side > 0 ? "↑" : "↓"}
                      </span>
                    </td>
                    <td>
                      <span className="rail-regime-pill" data-regime={reg}>
                        <i aria-hidden="true" />
                        {REGIME_LABEL[reg]}
                      </span>
                    </td>
                    <td className="num r">
                      <span className={f > 0 ? "neg" : "pos"}>{fmtSigned(f, 2)}</span>
                      {channelOn && df >= 0.005 ? (
                        <span className="geo-txt"> (+{df.toFixed(2)})</span>
                      ) : null}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
        <p className="cdet-note small muted">
          {channelOn
            ? "Conflict risk adjustment active: conflict pressure adds up to +0.15 Fear on exposed markets, scaling down position size without setting trade direction."
            : "Conflict risk adjustment off: conflict mapping is displayed for context only."}
        </p>
      </section>

      <section className="cdet-sec">
        <div className="cdet-sec-head">
          <h4 className="kicker">CFR Tracker Updates</h4>
          <a className="panel-link mono" href={`${c.url}/alerts`} {...ext}>
            CFR Alerts ↗
          </a>
        </div>
        {c.latest_news.length === 0 ? (
          <p className="muted small">No recent CFR updates parsed.</p>
        ) : (
          <ol className="cdet-news">
            {c.latest_news.map((n, i) => (
              <li key={`${n.date}-${i}`}>
                <div className="cdet-news-h">
                  {n.date ? <time className="num muted small">{fmtEtDate(n.date)}</time> : null}
                  <a href={n.url} {...ext}>
                    {n.title}
                  </a>
                </div>
                {n.bullets.length ? (
                  <ul>
                    {n.bullets.slice(0, 2).map((b) => (
                      <li key={b}>{b}</li>
                    ))}
                  </ul>
                ) : null}
                {n.source_urls.length ? (
                  <div className="src-links">
                    {n.source_urls.slice(0, 4).map((u, j) => (
                      <a key={u} href={u} {...ext} className="src-link mono">
                        {n.source_names[j] || host(u)} ↗
                      </a>
                    ))}
                  </div>
                ) : null}
              </li>
            ))}
          </ol>
        )}
      </section>

      <section className="cdet-sec">
        <h4 className="kicker">Matched Live Wire</h4>
        {c.live_wire.length === 0 ? (
          <p className="muted small">No live-wire headlines currently name actors in this conflict.</p>
        ) : (
          <ul className="cdet-wire">
            {c.live_wire.map((n) => (
              <li key={n.item_id}>
                <span className="muted small num">{fmtEtDate(n.publish_ts)}</span>{" "}
                {n.url ? (
                  <a href={n.url} {...ext}>
                    {n.headline} ↗
                  </a>
                ) : (
                  <span>{n.headline}</span>
                )}{" "}
                <span className="muted small" title={n.source}>
                  ({sourceLabel(n.source)})
                </span>
              </li>
            ))}
          </ul>
        )}
      </section>

      <footer className="cdet-foot small muted">
        Source:{" "}
        <a href={c.url} {...ext}>
          CFR Global Conflict Tracker ↗
        </a>
        {c.date_modified ? ` · modified ${fmtEtDate(c.date_modified)}` : ""}.
      </footer>
    </article>
  );
}

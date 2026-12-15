import { Section } from "../Section";
import { useMemo } from "react";
import type {
  CommoditySnapshot,
  ConflictChannelView,
  ConflictView,
} from "../../api/types";
import { REGIME_LABEL, SHORT_COMMODITY_NAME, universeOrderFromMap } from "../../lib/domain";
import { fmtEtStamp, fmtNum, fmtSigned } from "../../lib/format";
import {
  STATUS_LABEL,
  STATUS_ORDER,
  shortName,
  stabilityLabel,
  statusColor,
} from "../../lib/geo";
import { consoleStore, type ConsoleView } from "../../state/store";
import { useWorld, worldStore } from "../../state/world";
import { EmptyState, Panel } from "../Panel";
import { ScrollX } from "../ScrollX";
import { ConflictDetail } from "./ConflictDetail";
import { LiveHeadlines } from "./LiveHeadlines";
import { SentimentScale } from "./SentimentScale";
import { WorldMap, toMarkers } from "./WorldMap";

const ext = { target: "_blank", rel: "noopener noreferrer" } as const;

function ConflictRow({
  c,
  root,
  onPick,
}: {
  c: ConflictView;
  root: string | null;
  onPick: () => void;
}) {
  const w = root ? (c.exposure[root] ?? 0) : 0;
  const a = root ? c.affected.find((x) => x.root === root) : undefined;
  const latest = c.latest_news[0];
  return (
    <li className="crow">
      <button type="button" className="crow-btn" onClick={onPick}>
        <span className="crow-top">
          <i className="dot" style={{ background: statusColor(c.status) }} aria-hidden="true" />
          <b className="crow-name">{c.name}</b>
          <span className="crow-sev num" title="Illustrative severity 0–100">
            {Math.round(c.severity)}
          </span>
        </span>
        <span className="crow-meta mono muted">
          {STATUS_LABEL[c.status.toLowerCase()] ?? (c.status || "n/a")} · US {c.us_impact || "n/a"}
          {root && w > 0 ? (
            <>
              {" "}
              · exp <b>{w.toFixed(2)}</b> {a && a.side < 0 ? "↓" : "↑"}
            </>
          ) : c.affected.length ? (
            <> · {c.affected.map((x) => x.root).join(" ")}</>
          ) : null}
        </span>
        {latest ? <span className="crow-news">{latest.title}</span> : null}
      </button>
    </li>
  );
}

/**
 * Integrated MarketsPressure + ConflictChannelPanel across all 8 commodities:
 * Shows live regime, F̃, exposure-weighted pressure, worsening bump, capped ΔF fear addition,
 * M_fear vs M_fear_ex_conflict, and top linked conflicts. Highlights selectedRoot and switches root on click.
 */
function GeoChannelMatrix({
  live,
  selectedRoot,
  pressure,
  channel,
  conflicts,
}: {
  live: Record<string, CommoditySnapshot> | undefined;
  selectedRoot: string;
  pressure: Record<string, number>;
  channel: ConflictChannelView | null;
  conflicts: readonly ConflictView[];
}) {
  const channelOn = Boolean(channel?.enabled);
  const cap = channel?.cap || 0.15;

  return (
    <Panel
      id="world-markets"
      title="Commodity Geopolitical Impact Across All 8 Markets"
      scope="geo"
      meta={
        <span
          className={`mini-badge ${channelOn ? "mini-badge-geo" : "mini-badge-neutral"}`}
          title={
            channelOn
              ? `MSA_CONFLICT_TRADING=1: conflict pressure adds up to +${cap.toFixed(2)} Fear`
              : "MSA_CONFLICT_TRADING=0: analytical context only"
          }
        >
          {channelOn
            ? `Conflict Risk Adjustment Active · Max +${cap.toFixed(2)} Fear`
            : "Conflict Risk Adjustment Off"}
        </span>
      }
    >
      <ScrollX className="table-scroll" label="Geopolitical exposure and conflict fear channel matrix">
        <table className="table wpress-table">
          <thead>
            <tr>
              <th scope="col">Market</th>
              <th scope="col">Regime</th>
              <th scope="col" className="r">
                Fear F̃
              </th>
              <th scope="col" title="Exposure-weighted CFR conflict severity (0–1)">
                Geo Pressure
              </th>
              <th scope="col" className="r" title="Decaying bump after a linked conflict turns Worsening">
                Worsen
              </th>
              <th
                scope="col"
                title={
                  channel
                    ? `ΔF = min(${cap}, ${channel.weight} × pressure + worsening)`
                    : "Capped ΔF added to fear F"
                }
              >
                Added ΔF
              </th>
              <th scope="col" className="r" title="Fear sizing scalar M_fear (ex-conflict scalar in brackets)">
                M<sub>fear</sub>
              </th>
              <th scope="col">Primary Linked Conflicts</th>
            </tr>
          </thead>
          <tbody>
            {universeOrderFromMap(live).map((r) => {
              const s = live?.[r];
              const chRoot = channel?.roots[r];
              const p = chRoot?.pressure ?? pressure[r] ?? 0;
              const worsen = chRoot?.worsening ?? 0;
              const df = s?.conflict_df ?? chRoot?.delta_f ?? 0;
              const top = conflicts
                .filter((c) => (c.exposure[r] ?? 0) > 0)
                .sort(
                  (a, b) =>
                    b.severity * (b.exposure[r] ?? 0) - a.severity * (a.exposure[r] ?? 0),
                )
                .slice(0, 2);

              return (
                <tr
                  key={r}
                  className="row-click"
                  data-selected={r === selectedRoot || undefined}
                  onClick={() => void consoleStore.selectRoot(r)}
                >
                  <th scope="row">
                    <b>{SHORT_COMMODITY_NAME[r] ?? s?.name ?? r}</b>{" "}
                    <span className="mono muted">{r}</span>
                    {s?.active_trading ? <span className="tag-active">Trading</span> : null}
                  </th>
                  <td>
                    {s ? (
                      <span className="rail-regime-pill" data-regime={s.regime.state}>
                        <i aria-hidden="true" />
                        {REGIME_LABEL[s.regime.state]}
                      </span>
                    ) : (
                      "—"
                    )}
                  </td>
                  <td className="num r">{s ? fmtSigned(s.f_tilde, 2) : "—"}</td>
                  <td>
                    <div className="wpress-meter">
                      <span className="cp-bar" aria-hidden="true">
                        <i style={{ width: `${Math.min(100, p * 100)}%` }} />
                      </span>
                      <span className="num">{fmtNum(p, 2)}</span>
                    </div>
                  </td>
                  <td className="num r muted">
                    {worsen > 0 ? `+${worsen.toFixed(3)}` : "—"}
                  </td>
                  <td>
                    {!channelOn ? (
                      <span className="mono muted">OFF</span>
                    ) : (
                      <div className="wpress-meter">
                        <span className="cp-bar chan-bar" aria-hidden="true">
                          <i style={{ width: `${Math.min(100, (df / cap) * 100)}%` }} />
                        </span>
                        <b className={`num ${df >= 0.005 ? "geo-txt" : "muted"}`}>
                          {df > 0 ? `+${df.toFixed(3)}` : "0.000"}
                        </b>
                        {chRoot?.capped ? <span className="mini-badge mini-badge-warn mono">CAP</span> : null}
                      </div>
                    )}
                  </td>
                  <td className="num r">
                    {s ? (
                      <>
                        ×{fmtNum(s.m_fear, 2)}
                        {Math.abs(s.m_fear - s.m_fear_ex_conflict) >= 0.005 ? (
                          <span className="muted"> (×{fmtNum(s.m_fear_ex_conflict, 2)})</span>
                        ) : null}
                      </>
                    ) : (
                      "—"
                    )}
                  </td>
                  <td className="wpress-links">
                    {top.length ? (
                      top.map((c) => shortName(c.name)).join(", ")
                    ) : (
                      <span className="muted">—</span>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </ScrollX>

      <p className="chan-note muted">
        {channelOn
          ? `Active risk input: live CFR conflict pressure adds up to +${cap.toFixed(2)} to exposed markets' Fear score, scaling down contract size during flare-ups without setting trade direction.`
          : "Conflict risk adjustment is currently off — geopolitical conflict exposure is displayed for context only and does not alter position sizes."}
      </p>
    </Panel>
  );
}

/**
 * `3 · World & Geo` — Dedicated CFR Global Conflict Tracker & Capped ΔF Fear Channel Console.
 * Zero duplicate MainChart; 100% unified dark tokens & accurate MSA_CONFLICT_TRADING copy.
 */
export function WorldView({ view }: { view: ConsoleView }) {
  const snap = view.snapshot;
  const summary = snap?.world ?? null;
  const w = useWorld(summary?.version);
  const live = snap?.commodities;
  const root = view.selectedRoot;
  const focusRoot = w.focus === "market" ? root : null;
  const sel = live?.[root];
  const conflicts = w.data?.conflicts ?? [];
  const active = new Set(snap?.engine.active_roots ?? []);

  const regions = useMemo(
    () => [...new Set(conflicts.map((c) => c.region).filter(Boolean))].sort(),
    [conflicts],
  );
  const passes = (c: ConflictView) =>
    (!w.region || c.region === w.region) &&
    (w.statuses.length === 0 || w.statuses.includes(c.status.toLowerCase())) &&
    (!w.activeOnly || c.affected.some((a) => active.has(a.root)));
  const isLit = (c: ConflictView) =>
    passes(c) && (!focusRoot || (c.exposure[focusRoot] ?? 0) > 0);
  const regimeKey = universeOrderFromMap(live).map((r) => live?.[r]?.regime.state ?? "").join(",");
  const markers = useMemo(
    () => toMarkers(conflicts, (r) => live?.[r]?.regime.state, isLit, focusRoot),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [conflicts, regimeKey, focusRoot, w.region, w.statuses, w.activeOnly, [...active].join()],
  );

  const relatedForSelected = useMemo(
    () =>
      conflicts
        .filter((c) => (c.exposure[root] ?? 0) > 0 && passes(c))
        .sort(
          (a, b) =>
            b.severity * (b.exposure[root] ?? 0) - a.severity * (a.exposure[root] ?? 0),
        ),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [conflicts, root, w.region, w.statuses, w.activeOnly, [...active].join()],
  );
  const hot = [...conflicts].filter(passes).sort((a, b) => b.severity - a.severity);
  const selected = conflicts.find((c) => c.slug === w.selected) ?? null;
  const filtersOn = Boolean(w.region || w.statuses.length || w.activeOnly);
  const pressure = summary?.pressure ?? {};
  const channel = summary?.channel ?? null;
  const channelOn = Boolean(channel?.enabled);
  const headlines = w.data?.headlines?.[root] ?? [];

  if (!summary || (summary.n_conflicts === 0 && !w.loading)) {
    return (
      <Panel id="world-empty" title="World & Geopolitical Fear Channel" scope="geo">
        <EmptyState title="No conflict tracker snapshot yet">
          The CFR Global Conflict Tracker is polled up to every 6 hours (<code>MSA_CONFLICTS=1</code>). Once fetched,
          the offline map and commodity exposure matrix populate automatically.
        </EmptyState>
      </Panel>
    );
  }

  return (
    <div className="world">
      {/* Filter & Channel Status Toolbar */}
      <div className="wbar" role="toolbar" aria-label="Geopolitical map filters and channel status">
        <div
          className="wstab"
          title="World Stability Index (0–100, 100 = calm): blend of the 5 most severe conflicts and global mean."
        >
          <span className="wstab-k mono">STABILITY</span>
          <span className="wstab-v num">{Math.round(summary.stability)}</span>
          <span className="wstab-l">{stabilityLabel(summary.stability)}</span>
          <span className="mono muted small">
            {summary.n_worsening}/{summary.n_conflicts} worsening
          </span>
        </div>

        <div className="tab-seg" role="group" aria-label="Map exposure scope">
          <button
            type="button"
            className="tab-btn"
            aria-pressed={w.focus === "all"}
            onClick={() => worldStore.setFocus("all")}
          >
            All Conflicts
          </button>
          <button
            type="button"
            className="tab-btn mono"
            aria-pressed={w.focus === "market"}
            onClick={() => worldStore.setFocus("market")}
          >
            {root} Exposure
          </button>
        </div>

        <label className="wsel">
          <span className="mono muted">Region</span>
          <select value={w.region} onChange={(e) => worldStore.setRegion(e.target.value)}>
            <option value="">All regions</option>
            {regions.map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))}
          </select>
        </label>

        <div className="wstatus" role="group" aria-label="Conflict status filter">
          {STATUS_ORDER.map((s) => (
            <button
              key={s}
              type="button"
              className="st-toggle mono"
              aria-pressed={w.statuses.includes(s)}
              style={{ ["--st" as string]: statusColor(s) }}
              onClick={() => worldStore.toggleStatus(s)}
            >
              <i className="dot" style={{ background: statusColor(s) }} aria-hidden="true" />
              {STATUS_LABEL[s] ?? s}
            </button>
          ))}
        </div>

        <label className="wchk">
          <input
            type="checkbox"
            checked={w.activeOnly}
            onChange={(e) => worldStore.setActiveOnly(e.target.checked)}
          />
          <span>Trading markets only</span>
        </label>

        {filtersOn ? (
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => worldStore.clearFilters()}
          >
            Reset
          </button>
        ) : null}

        <div className="wbar-spacer" />

        <span
          className={`wdisp ${channelOn ? "wdisp-on" : ""}`}
          title={
            channelOn
              ? `MSA_CONFLICT_TRADING=1 (${channel?.version}): adds capped ΔF ≤ +${channel?.cap.toFixed(2)} to exposed commodities' fear composite F.`
              : "MSA_CONFLICT_TRADING=0: conflict data is rendered for analytical context only."
          }
        >
          {channelOn
            ? `Conflict Risk Active · Max +${(channel?.cap ?? 0.15).toFixed(2)} Fear`
            : "Conflict Risk Off"}
        </span>
      </div>

      {/* Row 1: Map (minmax(0, 1fr)) | Inspector (380px) */}
      <Section
        id="wd-map"
        title="Conflict map & hotspots"
        defaultOpen
        hideInnerTitle={false}
        tone={summary.n_worsening ? "warn" : "ok"}
        summary={`Stability ${Math.round(summary.stability)} (${stabilityLabel(summary.stability)}) · ${summary.n_worsening}/${summary.n_conflicts} worsening`}
      >
      <div className="world-row-top">
        <Panel
          id="world-map"
          title={
            focusRoot
              ? `CFR Global Conflict Map · ${sel?.name ?? focusRoot} Exposure`
              : "CFR Global Conflict Map · All Tracked Flashpoints"
          }
          scope="geo"
          className="wmap-panel"
          stale={summary.stale}
          meta={
            <span className="wlegend mono">
              {STATUS_ORDER.map((s) => (
                <span key={s}>
                  <i className="dot" style={{ background: statusColor(s) }} />
                  {STATUS_LABEL[s] ?? s}
                </span>
              ))}
              <span title="Outer ring color reflects the most stressed live regime among exposed commodities">
                <i className="ring" /> regime ring
              </span>
            </span>
          }
        >
          <WorldMap
            markers={markers}
            selected={w.selected}
            onSelect={(s) => worldStore.select(s)}
            zoom={Boolean(focusRoot)}
            label={
              focusRoot
                ? `World map of conflicts linked to ${focusRoot}`
                : "World map of tracked global conflicts"
            }
          />
          <p className="wmap-foot muted">
            Source:{" "}
            <a href={summary.source_url} {...ext}>
              {summary.source} ↗
            </a>{" "}
            · updated {summary.updated_at ? `${fmtEtStamp(summary.updated_at)} ET` : "—"} ·{" "}
            <span className="mono">{summary.health}</span>
            {summary.stale ? " · cached offline copy" : ""} · mapping{" "}
            <span className="mono">{summary.model_version}</span>.
          </p>
        </Panel>

        <Panel
          id="world-inspector"
          title={
            selected
              ? "Conflict Dossier"
              : focusRoot
                ? `Linked to ${focusRoot} (${relatedForSelected.length})`
                : `Ranked Hotspots (${hot.length})`
          }
          scope="geo"
          className="world-side"
          meta={
            selected ? (
              <button
                type="button"
                className="panel-link mono"
                onClick={() => worldStore.select(null)}
              >
                ← All hotspots
              </button>
            ) : (
              <span className="mono muted">Select marker or row</span>
            )
          }
        >
          {selected ? (
            <ConflictDetail
              c={selected}
              live={live}
              focusRoot={focusRoot}
              channelOn={channelOn}
            />
          ) : (
            <div className="wlist">
              <ul className="wlist-ul">
                {(focusRoot ? relatedForSelected : hot.slice(0, 12)).map((c) => (
                  <ConflictRow
                    key={c.slug}
                    c={c}
                    root={focusRoot}
                    onPick={() => worldStore.select(c.slug)}
                  />
                ))}
              </ul>
              {focusRoot && relatedForSelected.length === 0 ? (
                <p className="muted small panel-pad">
                  No tracked conflict maps onto {focusRoot} under the active filters.
                </p>
              ) : null}
              {w.data?.status_changes.length ? (
                <div className="wchanges">
                  <h4 className="kicker">Recent CFR Status Transitions</h4>
                  <ul>
                    {w.data.status_changes.slice(0, 5).map((ch) => (
                      <li key={`${ch.slug}-${ch.available_ts}`} className="small">
                        <span className="muted num">{fmtEtStamp(ch.available_ts)}</span>{" "}
                        {shortName(ch.name)}: {ch.old_status} →{" "}
                        <b style={{ color: statusColor(ch.new_status) }}>{ch.new_status}</b>
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}
            </div>
          )}
        </Panel>
      </div>

      </Section>

      {/* Selected commodity scale + live wire, then the full commodity exposure matrix */}
      <Section
        id="wd-wire"
        title={`Conflict scale & headlines · ${root}`}
        defaultOpen
        hideInnerTitle={false}
        summary={`${headlines.length} headlines · conflict pressure ${(pressure[root] ?? 0).toFixed(2)}`}
      >
        <div className="world-wire-grid">
          {sel ? (
            <Panel
              id="world-sentiment"
              title={`Fear / Greed & Conflict Scale · ${root}`}
              scope="geo"
              meta={<span className="mono muted">{sel.held_contract}</span>}
            >
              <SentimentScale
                c={sel}
                pressure={pressure[root] ?? 0}
                related={relatedForSelected}
                channelOn={channelOn}
              />
            </Panel>
          ) : null}

          <Panel
            id="world-headlines"
            title={`Conflict & Wire Headlines · ${root}`}
            scope="geo"
            meta={
              <span className="mono muted">
                {snap?.engine.feed === "live" ? "LIVE WIRES" : `${(snap?.engine.feed ?? "SIM").toUpperCase()} FEED`}
              </span>
            }
          >
            <LiveHeadlines
              root={root}
              items={headlines}
              conflicts={conflicts}
              feed={snap?.engine.feed}
              nWire={w.data?.n_wire_items ?? 0}
            />
          </Panel>
        </div>
      </Section>

      <Section
        id="wd-matrix"
        title="Commodity exposure matrix"
        hideInnerTitle={false}
        summary={channelOn ? `Conflict channel trading · cap +${(channel?.cap ?? 0.15).toFixed(2)} fear` : "Conflict channel display-only"}
      >
        <GeoChannelMatrix
          live={live}
          selectedRoot={root}
          pressure={pressure}
          channel={channel}
          conflicts={conflicts}
        />
      </Section>
    </div>
  );
}

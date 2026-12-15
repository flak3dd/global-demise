import { Suspense, lazy, useEffect, useRef, useState } from "react";
import { api, getToken } from "./api/client";
import { AttentionPanel } from "./components/AttentionPanel";
import { BreakerBanner, CommandBar } from "./components/CommandBar";
import { CommodityRail } from "./components/CommodityRail";
import { CurrentPositionsStrip } from "./components/CurrentPositionsStrip";
import { CurveAndSentimentPanel } from "./components/CurveAndSentimentPanel";
import { EngineStats } from "./components/EngineStats";
import { EquityHistoryChart } from "./components/EquityHistoryChart";
import { EventLog } from "./components/EventLog";
import { Toasts, TokenPrompt } from "./components/Feedback";
import { HypothesesPanel } from "./components/HypothesesPanel";
import { LedgersPanel } from "./components/LedgersPanel";
import { MarketSummaryCard } from "./components/MarketSummaryCard";
import { NewsPanel } from "./components/NewsPanel";
import { Panel, Skeleton } from "./components/Panel";
import { PositionsPanel } from "./components/PositionsPanel";
import { RegimePathPanel } from "./components/RegimePathPanel";
import { RiskPanel } from "./components/RiskPanel";
import { SizingPanel } from "./components/SizingPanel";
import { TradingBlotter } from "./components/TradingBlotter";
import { PageHead, Section } from "./components/Section";
import { ProfilePanel } from "./components/ProfilePanel";
import { SignalsPanel, gateSummary } from "./components/SignalsPanel";
import { WorkspaceNav } from "./components/WorkspaceNav";
import { OutlookPanel } from "./components/world/OutlookPanel";
import { cssVars } from "./lib/css";
import type { CommoditySnapshot } from "./api/types";
import {
  BREAKER_LABEL,
  BREAKER_TONE,
  REGIME_COLOR,
  REGIME_LABEL,
  SHORT_COMMODITY_NAME,
  universeOrder,
} from "./lib/domain";
import {
  fmtDuration,
  fmtNum,
  fmtPrice,
  fmtSigned,
  fmtSignedPctDirect,
  fmtSignedQty,
  fmtSignedUsd,
  fmtUsd,
} from "./lib/format";
import { installTruncationTitles } from "./lib/truncTitles";
import { REALIZED_PNL_TIP, fmtVsTbill, netPositions, netQtyByRoot, portfolioMetrics } from "./lib/metrics";
import { useLiveness } from "./state/liveness";
import { ActionsProvider, useActions } from "./state/actions";
import { consoleStore, type ConsoleView } from "./state/store";
import { WORKSPACE_TABS, type WorkspaceTab, uiPrefs, useUiPrefs } from "./state/uiPrefs";
import { useConsoleStream } from "./state/useConsole";
import { useOutlook } from "./state/world";

// Lazy-load the ~150 kB static Natural Earth basemap until World Risks is visited.
const WorldView = lazy(() =>
  import("./components/world/WorldView").then((m) => ({ default: m.WorldView })),
);
const StrategyStudio = lazy(() =>
  import("./components/StrategyStudio").then((m) => ({ default: m.StrategyStudio })),
);

type Probe = "unknown" | "down" | "auth";

/** When the socket keeps failing, identify why: backend down vs. operator token rejected. */
function useStreamProbe(view: ConsoleView): Probe {
  const [probe, setProbe] = useState<Probe>("unknown");
  const { requestToken } = useActions();
  const failing = view.conn === "closed" && view.retries >= 2;

  useEffect(() => {
    if (view.conn === "open") setProbe("unknown");
  }, [view.conn]);

  useEffect(() => {
    if (!failing) return;
    let cancelled = false;
    api
      .state()
      .then((s) => {
        if (cancelled) return;
        if (s.engine.auth_required) {
          setProbe("auth");
          if (!getToken()) requestToken("the live stream");
        } else {
          setProbe("unknown");
        }
      })
      .catch(() => !cancelled && setProbe("down"));
    return () => {
      cancelled = true;
    };
  }, [failing, view.retries, requestToken]);

  return probe;
}

function ConnectionBanner({ view, probe }: { view: ConsoleView; probe: Probe }) {
  const { requestToken } = useActions();
  if (view.conn === "open") return null;
  const first = !view.everConnected;
  let title: string;
  let detail: string;
  if (view.conn === "connecting" && first) {
    title = "Connecting to MacroSentiment α…";
    detail = "Opening live multi-commodity market stream.";
  } else if (probe === "auth") {
    title = "Stream paused — API token required";
    detail = "This server requires an operator API token for live data and controls.";
  } else {
    title = "Connection interrupted — reconnecting";
    detail =
      probe === "down"
        ? first
          ? "Backend unreachable on :8000. Retrying automatically — no snapshot loaded yet."
          : "Backend unreachable. Retrying automatically; figures below show the last received snapshot."
        : `Stream interrupted${view.retries ? ` (attempt ${view.retries})` : ""}. Reconnecting…`;
  }
  return (
    <div className="banner banner-conn" data-conn={view.conn} role="alert">
      <div className="banner-copy">
        <span className="conn-banner-dot" aria-hidden="true" />
        <strong>{title}</strong>
        <span className="banner-detail">{detail}</span>
      </div>
      {probe === "auth" ? (
        <div className="banner-actions">
          <button
            type="button"
            className="btn btn-primary btn-sm"
            onClick={() => requestToken("the live stream")}
          >
            Enter API Token
          </button>
        </div>
      ) : null}
    </div>
  );
}

/**
 * Global keyboard shortcuts:
 * - `1`–`6`: switch workspace page
 * - `[` / `]`: cycle commodity root in UNIVERSE_ORDER
 * - `B`: collapse / expand desktop CommodityRail
 */
function useShortcuts() {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey) return;
      const t = e.target as HTMLElement | null;
      if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
      if (document.querySelector("dialog[open], [role='dialog'][aria-modal='true']")) return;

      if (e.key === "b" || e.key === "B") {
        uiPrefs.toggleRail();
        e.preventDefault();
        return;
      }

      if (e.key === "[" || e.key === "]") {
        const view = consoleStore.getView();
        const order = universeOrder(view.snapshot);
        const cur = view.selectedRoot;
        const idx = order.indexOf(cur);
        const base = idx >= 0 ? idx : 0;
        const next =
          e.key === "]"
            ? (base + 1) % order.length
            : (base - 1 + order.length) % order.length;
        const targetRoot = order[next];
        if (targetRoot) void consoleStore.selectRoot(targetRoot);
        e.preventDefault();
        return;
      }

      const n = Number(e.key);
      if (Number.isInteger(n) && n >= 1 && n <= WORKSPACE_TABS.length) {
        uiPrefs.setTab(WORKSPACE_TABS[n - 1]!.id);
        e.preventDefault();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
}

const PAGE_SECTIONS: Record<WorkspaceTab, readonly string[]> = {
  trading: ["ov-equity", "ov-positions", "ov-trades", "ov-signals"],
  positions: ["ps-book"],
  market: ["mk-curve", "mk-signals", "mk-outlook", "mk-news"],
  world: ["wd-map", "wd-matrix", "wd-wire"],
  risk: ["rk-stats", "rk-limits", "rk-sizing", "rk-strategies", "rk-activity"],
  ledgers: ["lg-books", "lg-profile"],
  studio: ["st-editor", "st-backtest", "st-leaderboard"],
};

function activeComms(view: ConsoleView): CommoditySnapshot[] {
  const snap = view.snapshot;
  if (!snap) return [];
  return universeOrder(snap).map((r) => snap.commodities[r]).filter(
    (c): c is CommoditySnapshot => Boolean(c?.active_trading),
  );
}

/** "2 markets (3 legs)" — net per market first, legs disclosed only when they differ. */
function netSummary(nets: ReturnType<typeof netPositions>): string {
  const legs = nets.reduce((a, n) => a + n.legs.length, 0);
  const mk = `${nets.length} market${nets.length === 1 ? "" : "s"}`;
  return legs > nets.length ? `${mk} (${legs} legs)` : `${nets.length} open`;
}

function OverviewPage({ view }: { view: ConsoleView }) {
  const p = view.snapshot?.portfolio;
  const m = portfolioMetrics(p);
  const positions = p?.positions ?? [];
  const nets = netPositions(positions);
  const upnl = m.openUpnl;
  const gate = gateSummary(activeComms(view));
  const sel = view.snapshot?.commodities[view.selectedRoot];
  const selSummary = sel ? `${sel.exec_symbol} ${fmtPrice(sel.close, sel.tick)} ${fmtSignedPctDirect(sel.change_pct, 2)}` : "";
  return (
    <div className="ws-view ws-view-trading">
      <PageHead
        title="Overview"
        desc="Account value, open positions, trading activity, and whether new trades may open."
        ids={PAGE_SECTIONS.trading}
      />
      <Section
        id="ov-equity"
        title="Account equity"
        defaultOpen
        summary={
          p
            ? `${fmtUsd(p.equity, 2)} · ${fmtSignedPctDirect(m.totalRetPct, 2)}${
                m.vsTbillUsd !== null ? ` · vs T-bill ${fmtVsTbill(m.vsTbillUsd, m.vsTbillBps)}` : ""
              }`
            : "—"
        }
      >
        <EquityHistoryChart view={view} />
      </Section>
      <Section
        id="ov-positions"
        title="Open positions"
        defaultOpen
        tone={positions.length ? (upnl >= 0 ? "ok" : "bad") : "muted"}
        summary={positions.length ? `${netSummary(nets)} · uPnL ${fmtSignedUsd(upnl, 2)}` : "Flat — no open contracts"}
      >
        <CurrentPositionsStrip view={view} />
      </Section>
      <Section
        id="ov-trades"
        title="Trading activity & selected market"
        defaultOpen
        summary={`${view.trades.length ? `${view.trades.length} closed trades` : "No closed trades yet"}${
          selSummary ? ` · ${selSummary}` : ""
        }`}
        hideInnerTitle={false}
      >
        <div className="ws-grid ws-grid-trading">
          <TradingBlotter view={view} />
          <MarketSummaryCard view={view} />
        </div>
      </Section>
      <Section id="ov-signals" title="Trade-entry signal check" defaultOpen tone={gate.tone} summary={gate.text}>
        <SignalsPanel view={view} />
      </Section>
    </div>
  );
}

function MarketsPage({ view }: { view: ConsoleView }) {
  const outlook = useOutlook(view);
  const snap = view.snapshot;
  const sel = snap?.commodities[view.selectedRoot];
  const gate = gateSummary(sel ? [sel] : []);
  const name = sel ? (SHORT_COMMODITY_NAME[sel.root] ?? sel.name) : view.selectedRoot;
  return (
    <div className="ws-view ws-view-market">
      <PageHead
        title={`Markets · ${name}`}
        desc="Everything about the selected market. Pick another in the market list or press [ and ]."
        ids={PAGE_SECTIONS.market}
      />
      <Section
        id="mk-curve"
        title="Futures curve & sentiment"
        defaultOpen
        summary={
          sel
            ? `${sel.exec_symbol} ${fmtPrice(sel.close, sel.tick)} ${fmtSignedPctDirect(sel.change_pct, 2)} · ${
                REGIME_LABEL[sel.regime.state]
              } · F̃ ${fmtSigned(sel.f_tilde, 2)} · G̃ ${fmtSigned(sel.g_tilde, 2)} · D ${fmtSigned(sel.direction, 2)}`
            : "—"
        }
      >
        <CurveAndSentimentPanel view={view} />
      </Section>
      <Section id="mk-signals" title={`Sentiment signal inputs · ${view.selectedRoot}`} tone={gate.tone} summary={gate.text}>
        <SignalsPanel view={view} roots={[view.selectedRoot]} />
      </Section>
      <Section
        id="mk-outlook"
        title="Outlook & regime path"
        hideInnerTitle={false}
        summary={
          sel ? `${REGIME_LABEL[sel.regime.state]} for ${fmtDuration(sel.regime.active_in_state_min)}` : "—"
        }
      >
        <div className="ws-grid ws-grid-market-pair">
          <RegimePathPanel view={view} />
          <OutlookPanel
            o={outlook}
            tick={sel?.tick}
            name={sel ? sel.name : view.selectedRoot}
            stale={view.conn !== "open"}
          />
        </div>
      </Section>
      <Section
        id="mk-news"
        title="News & narrative clusters"
        summary={snap ? `${snap.news.length} headlines · ${snap.clusters.length} clusters` : "—"}
      >
        <NewsPanel view={view} />
      </Section>
    </div>
  );
}

function RiskPage({ view }: { view: ConsoleView }) {
  const snap = view.snapshot;
  const b = snap?.breaker;
  const p = snap?.portfolio;
  const comms = activeComms(view);
  const netHeld = netQtyByRoot(p?.positions ?? []);
  const hyps = snap?.hypotheses ?? [];
  const warn = view.events.filter((e) => e.level === "warn" || e.level === "error").length;
  return (
    <div className="ws-view ws-view-risk">
      <PageHead
        title="Risk & Sizing"
        desc="Safety limits, how big each position should be and why, strategy switches and the audit log."
        ids={PAGE_SECTIONS.risk}
      />
      <Section
        id="rk-stats"
        title="Engine summary"
        defaultOpen
        summary={`${comms.map((c) => c.exec_symbol).join(", ") || "Watching only"} · profile ${
          snap?.engine.strategy_profile ?? "balanced"
        }`}
      >
        <EngineStats view={view} />
      </Section>
      <Section
        id="rk-limits"
        title="Safety limits & margin"
        defaultOpen
        tone={b ? (BREAKER_TONE[b.state] === "ok" ? "ok" : BREAKER_TONE[b.state] === "warn" ? "warn" : "bad") : "muted"}
        summary={
          b && p
            ? `Breaker ${BREAKER_LABEL[b.state]} · risk ×${fmtNum(b.risk_scale, 2)} · margin ${fmtUsd(p.initial_margin_used, 0)} used${
                p.equity > 0 ? ` (${fmtNum((p.initial_margin_used / p.equity) * 100, 1)}%)` : ""
              }`
            : "—"
        }
      >
        <RiskPanel view={view} />
      </Section>
      <Section
        id="rk-sizing"
        title="Target sizing"
        defaultOpen
        summary={
          comms.length
            ? comms
                .map((c) => `${c.exec_symbol} ${fmtSignedQty(netHeld[c.root] ?? 0)}/${fmtSignedQty(c.target_contracts)}`)
                .join(" · ") + " net held/target"
            : "—"
        }
      >
        <SizingPanel view={view} />
      </Section>
      <Section
        id="rk-strategies"
        title="Strategy switches (H1–H6)"
        summary={hyps.length ? `${hyps.filter((h) => h.enabled).length} of ${hyps.length} on` : "—"}
      >
        <HypothesesPanel view={view} />
      </Section>
      <Section
        id="rk-activity"
        title="System activity & alerts"
        hideInnerTitle={false}
        tone={warn ? "warn" : "muted"}
        summary={`${view.events.length} events · ${warn} warnings`}
      >
        <div className="ws-col-stack">
          <AttentionPanel view={view} />
          <EventLog view={view} />
        </div>
      </Section>
    </div>
  );
}

function LedgersPage({ view }: { view: ConsoleView }) {
  const snap = view.snapshot;
  const led = snap?.portfolio.ledgers ?? [];
  const pick = (id: string) => led.find((l) => l.id === id);
  const parts = (
    [
      ["Primary", pick("full_v32")],
      ["Active", pick("profile_active")],
      ["Patient", pick("profile_patient")],
    ] as const
  )
    .filter(([, l]) => l)
    .map(([n, l]) => `${n} ${fmtSignedPctDirect(l!.return_pct, 2)}`);
  const size = snap?.engine.profile?.size_mult;
  const w = snap?.engine.profile_schema === "groups-v1" ? snap.engine.profile_weights : undefined;
  return (
    <div className="ws-view ws-view-ledgers">
      <PageHead
        title="Ledgers & Strategy"
        desc="Side-by-side validation books, including the Active and Patient profile shadows, and the running profile."
        ids={PAGE_SECTIONS.ledgers}
      />
      <Section id="lg-books" title="Validation & profile books" defaultOpen summary={parts.join(" · ") || "—"}>
        <LedgersPanel view={view} />
      </Section>
      <Section
        id="lg-profile"
        title="Strategy profile"
        defaultOpen
        summary={`${snap?.engine.strategy_profile ?? "balanced"} preset${
          typeof size === "number" ? ` · base vol-size ×${fmtNum(size, 2)}` : ""
        }${
          w ? ` · weights ${fmtNum(w.margin ?? 0, 0)}/${fmtNum(w.risk ?? 0, 0)}/${fmtNum(w.tempo ?? 0, 0)}` : ""
        }`}
      >
        <ProfilePanel view={view} />
      </Section>
    </div>
  );
}

function WorkspaceContent({ view }: { view: ConsoleView }) {
  const { tab } = useUiPrefs();

  if (tab === "trading") return <OverviewPage view={view} />;
  if (tab === "market") return <MarketsPage view={view} />;
  if (tab === "risk") return <RiskPage view={view} />;
  if (tab === "ledgers") return <LedgersPage view={view} />;
  if (tab === "studio") {
    return (
      <div className="ws-view ws-view-studio">
        <PageHead
          title="Strategy Studio"
          desc="Author, validate, 5y-backtest, and shadow-deploy declarative strategies without touching engine code."
          ids={PAGE_SECTIONS.studio}
        />
        <Suspense
          fallback={
            <Panel id="studio-loading" title="Declarative Strategy Studio" scope="portfolio">
              <div className="panel-pad">
                <Skeleton lines={6} />
              </div>
            </Panel>
          }
        >
          <StrategyStudio view={view} />
        </Suspense>
      </div>
    );
  }

  if (tab === "positions") {
    const p = view.snapshot?.portfolio;
    const positions = p?.positions ?? [];
    const upnl = positions.reduce((a, x) => a + x.unrealized_pnl, 0);
    const nets = netPositions(positions);
    return (
      <div className="ws-view ws-view-positions">
        <PageHead
          title="Positions & Trades"
          desc="Open contracts, closed-trade history, target sizing across all 8 markets and rolls."
          ids={PAGE_SECTIONS.positions}
        />
        <Section
          id="ps-book"
          title="Positions, trades & rolls"
          defaultOpen
          hideInnerTitle={false}
          summary={
            p ? (
              <span title={REALIZED_PNL_TIP}>
                {`${positions.length ? netSummary(nets) : "Flat"} · uPnL ${fmtSignedUsd(upnl, 2)} · realized ${fmtSignedUsd(
                  p.realized_pnl,
                  2,
                )} ⓘ`}
              </span>
            ) : (
              "—"
            )
          }
        >
          <PositionsPanel view={view} />
        </Section>
      </div>
    );
  }

  // `tab === "world"`
  return (
    <div className="ws-view ws-view-world">
      <PageHead
        title="World Risks"
        desc="CFR conflict map, how exposed each market is, and the latest conflict & wire headlines."
        ids={PAGE_SECTIONS.world}
      />
      <Suspense
        fallback={
          <Panel id="world-loading" title="Global Conflict & Supply Risks" scope="geo">
            <div className="panel-pad">
              <Skeleton lines={6} />
            </div>
          </Panel>
        }
      >
        <WorldView view={view} />
      </Suspense>
    </div>
  );
}

function Console() {
  const view = useConsoleStream();
  const probe = useStreamProbe(view);
  const live = useLiveness(view);
  const { tab } = useUiPrefs();
  const selectedComm = view.snapshot?.commodities[view.selectedRoot];
  const regime = selectedComm?.regime.state;
  const accent = regime ? REGIME_COLOR[regime] : "#2dd4bf";
  const isLiveFeed = view.snapshot?.engine.feed === "live";

  useShortcuts();
  useEffect(() => installTruncationTitles(), []);

  // New view → start at the top (the window scrolls; keep the previous view's offset out of it).
  const firstTab = useRef(true);
  useEffect(() => {
    if (firstTab.current) {
      firstTab.current = false;
      return;
    }
    window.scrollTo({ top: 0, left: 0, behavior: "auto" });
  }, [tab]);

  useEffect(() => {
    const friendly = selectedComm ? SHORT_COMMODITY_NAME[selectedComm.root] ?? selectedComm.name : "";
    const prefix =
      friendly && regime ? `${friendly} (${REGIME_LABEL[regime]}) · ` : "";
    document.title = `${prefix}MacroSentiment α — Paper`;
  }, [selectedComm, regime]);

  return (
    <div
      className="app"
      data-regime={regime ?? "unknown"}
      data-liveness={live.state}
      style={cssVars({ "--accent": accent })}
    >
      <a className="skip-link" href="#main">
        Skip to workspace
      </a>

      <CommandBar view={view} live={live} />
      <ConnectionBanner view={view} probe={probe} />
      <BreakerBanner view={view} />

      <div className="console-shell">
        <CommodityRail view={view} />

        <main id="main" className="workspace-stage">
          <WorkspaceNav view={view} />

          <div className="workspace-body">
            <WorkspaceContent view={view} />
          </div>

          <footer className="footer">
            <span>
              {isLiveFeed
                ? "Paper trading simulation — not financial advice. Live CME/CBOT, Cboe, CFTC, RSS & CFR data; simulated execution."
                : "Paper trading simulation — not financial advice. Deterministic multi-commodity replay; simulated execution."}
            </span>
            <span className="footer-right">
              {isLiveFeed ? "Market clock in ET & UTC." : "Simulated market clock (ET & UTC)."} Charts by{" "}
              <a href="https://www.tradingview.com/" target="_blank" rel="noreferrer">
                TradingView Lightweight Charts
              </a>
              .
            </span>
          </footer>
        </main>
      </div>

      <Toasts />
      <TokenPrompt />
    </div>
  );
}

export function App() {
  return (
    <ActionsProvider>
      <Console />
    </ActionsProvider>
  );
}

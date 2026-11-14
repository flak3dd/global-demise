import { Suspense, lazy, useEffect, useState } from "react";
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
import { WorkspaceNav } from "./components/WorkspaceNav";
import { OutlookPanel } from "./components/world/OutlookPanel";
import { cssVars } from "./lib/css";
import { REGIME_COLOR, REGIME_LABEL, SHORT_COMMODITY_NAME, UNIVERSE_ORDER } from "./lib/domain";
import { installTruncationTitles } from "./lib/truncTitles";
import { ActionsProvider, useActions } from "./state/actions";
import { consoleStore, type ConsoleView } from "./state/store";
import { WORKSPACE_TABS, uiPrefs, useUiPrefs } from "./state/uiPrefs";
import { useConsoleStream } from "./state/useConsole";
import { useOutlook } from "./state/world";

// Lazy-load the ~150 kB static Natural Earth basemap until World Risks is visited.
const WorldView = lazy(() =>
  import("./components/world/WorldView").then((m) => ({ default: m.WorldView })),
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
 * - `1`–`5`: switch workspace view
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
        const cur = consoleStore.getView().selectedRoot;
        const idx = UNIVERSE_ORDER.indexOf(cur);
        const base = idx >= 0 ? idx : 0;
        const next =
          e.key === "]"
            ? (base + 1) % UNIVERSE_ORDER.length
            : (base - 1 + UNIVERSE_ORDER.length) % UNIVERSE_ORDER.length;
        const targetRoot = UNIVERSE_ORDER[next];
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

function WorkspaceContent({ view }: { view: ConsoleView }) {
  const { tab } = useUiPrefs();
  const outlook = useOutlook(view);
  const selectedComm = view.snapshot?.commodities[view.selectedRoot];

  if (tab === "trading") {
    return (
      <div className="ws-view ws-view-trading">
        <EquityHistoryChart view={view} />
        <CurrentPositionsStrip view={view} />
        <div className="ws-grid ws-grid-trading">
          <TradingBlotter view={view} />
          <MarketSummaryCard view={view} />
        </div>
      </div>
    );
  }

  if (tab === "positions") {
    return (
      <div className="ws-view ws-view-positions">
        <PositionsPanel view={view} />
      </div>
    );
  }

  if (tab === "market") {
    return (
      <div className="ws-view ws-view-market">
        <div className="ws-grid ws-grid-market">
          <CurveAndSentimentPanel view={view} />
          <div className="ws-col-stack">
            <RegimePathPanel view={view} />
            <OutlookPanel
              o={outlook}
              tick={selectedComm?.tick}
              name={selectedComm ? selectedComm.name : view.selectedRoot}
              stale={view.conn !== "open"}
            />
          </div>
        </div>
        <NewsPanel view={view} />
      </div>
    );
  }

  if (tab === "world") {
    return (
      <div className="ws-view ws-view-world">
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

  // `tab === "risk"` (`5 · Risk & Strategy`)
  return (
    <div className="ws-view ws-view-risk">
      <EngineStats view={view} />
      <div className="ws-grid ws-grid-risk">
        <RiskPanel view={view} />
        <LedgersPanel view={view} />
      </div>
      <div className="ws-grid ws-grid-strategy">
        <HypothesesPanel view={view} />
        <SizingPanel view={view} />
      </div>
      <details className="audit-disclosure">
        <summary className="audit-disclosure-summary">
          <span className="audit-disclosure-title">System Activity &amp; Operational Alerts</span>
          <span className="muted small">
            Click to inspect live alerts &amp; audit stream ({view.events.length} events)
          </span>
        </summary>
        <div className="audit-disclosure-body">
          <AttentionPanel view={view} />
          <EventLog view={view} />
        </div>
      </details>
    </div>
  );
}

function Console() {
  const view = useConsoleStream();
  const probe = useStreamProbe(view);
  const selectedComm = view.snapshot?.commodities[view.selectedRoot];
  const regime = selectedComm?.regime.state;
  const accent = regime ? REGIME_COLOR[regime] : "#2dd4bf";
  const isLiveFeed = view.snapshot?.engine.feed === "live";

  useShortcuts();
  useEffect(() => installTruncationTitles(), []);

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
      style={cssVars({ "--accent": accent })}
    >
      <a className="skip-link" href="#main">
        Skip to workspace
      </a>

      <CommandBar view={view} />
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

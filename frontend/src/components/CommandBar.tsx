import { useState } from "react";
import { api } from "../api/client";
import {
  BREAKER_LABEL,
  BREAKER_PLAIN,
  ENGINE_LABEL,
  SPEED_PRESETS,
} from "../lib/domain";
import {
  fmtEtClock,
  fmtEtDate,
  fmtPct,
  fmtSignedBps,
  fmtSignedPctDirect,
  fmtSignedUsd,
  fmtUsd,
  fmtUtcHm,
  signClass,
} from "../lib/format";
import { useActions } from "../state/actions";
import type { ConsoleView } from "../state/store";
import { uiPrefs } from "../state/uiPrefs";
import { BreakerResetDialog } from "./BreakerResetDialog";
import { ConfirmDialog, Dialog } from "./Dialog";
import { Flash } from "./Flash";
import {
  IconFlatten,
  IconHazard,
  IconPause,
  IconPlay,
  IconShield,
} from "./icons";
import { Tip } from "./Tip";

function Mark() {
  return (
    <div className="mark">
      <svg viewBox="0 0 36 20" width="28" height="16" aria-hidden="true" className="mark-trace">
        <path d="M1 12h6l2.8-8 3.8 13.5 3-8.5 2.2 4 2.6-2H35" />
      </svg>
      <span className="mark-word">
        MacroSentiment <span className="mark-alpha">α</span>
      </span>
    </div>
  );
}

export function SpeedControl({ view }: { view: ConsoleView }) {
  const { run, busy } = useActions();
  const engine = view.snapshot?.engine;
  const offline = view.conn !== "open" || !engine;
  if (!engine || engine.feed === "live") return null;

  return (
    <div className="speed" role="radiogroup" aria-label="Replay speed">
      {SPEED_PRESETS.map((preset) => {
        const active = Math.abs(engine.bar_interval_s - preset.intervalS) < 0.025;
        return (
          <button
            key={preset.label}
            type="button"
            role="radio"
            aria-checked={active}
            className="speed-opt mono"
            disabled={offline || busy.has("speed")}
            title={preset.tip}
            onClick={() =>
              !active &&
              void run("speed", `Replay ${preset.label}`, () => api.setSpeed(preset.intervalS))
            }
          >
            {preset.label}
          </button>
        );
      })}
    </div>
  );
}

export function CommandBar({ view }: { view: ConsoleView }) {
  const { run, busy } = useActions();
  const [confirm, setConfirm] = useState<"flatten" | "kill" | null>(null);
  const [resetOpen, setResetOpen] = useState(false);
  const [statusOpen, setStatusOpen] = useState(false);

  const snap = view.snapshot;
  const engine = snap?.engine ?? null;
  const portfolio = snap?.portfolio ?? null;
  const breaker = snap?.breaker ?? null;
  const world = snap?.world ?? null;

  const status = engine?.status ?? null;
  const running = status === "running";
  const offline = view.conn !== "open" || !engine;
  const positions = portfolio?.positions ?? [];
  const positionsCount = positions.length;
  const openUpnl = positions.reduce((acc, p) => acc + p.unrealized_pnl, 0);
  const isLiveFeed = engine?.feed === "live";

  // Portfolio KPI metrics
  const startEq = portfolio?.starting_equity || 250_000;
  const equity = portfolio?.equity ?? null;
  const totalPnl = equity !== null ? equity - startEq : null;
  const totalRetPct = totalPnl !== null ? (totalPnl / startEq) * 100 : null;
  const marginUtil =
    portfolio && portfolio.equity > 0 ? portfolio.initial_margin_used / portfolio.equity : null;

  const ledgersById = portfolio
    ? Object.fromEntries(portfolio.ledgers.map((l) => [l.id, l]))
    : {};
  const tbill = ledgersById.tbill_cash;
  const passive = ledgersById.passive_roll;
  const vsCashUsd = equity !== null && tbill ? equity - tbill.equity : null;
  const vsCashBps = vsCashUsd !== null ? (vsCashUsd / startEq) * 10_000 : null;
  const vsPassiveUsd = equity !== null && passive ? equity - passive.equity : null;
  const vsPassiveBps = vsPassiveUsd !== null ? (vsPassiveUsd / startEq) * 10_000 : null;

  // Feed & safety health for quiet right-hand status pill
  const healthEntries = Object.entries(engine?.provider_health ?? {});
  const okWires = healthEntries.filter(([, v]) => v.toLowerCase().startsWith("ok")).length;
  const totalWires = healthEntries.length;
  const feedDegraded = Boolean(engine?.data_fault) || (totalWires > 0 && okWires < totalWires);

  const breakerHaltedOrLocked =
    breaker?.state === "halted" || breaker?.state === "locked" || status === "killed";
  const breakerNonNormal = Boolean(breaker && breaker.state !== "normal");

  const statusTone: "calm" | "warn" | "bad" =
    view.conn !== "open" || breakerHaltedOrLocked || engine?.data_fault
      ? "bad"
      : breakerNonNormal || feedDegraded || status === "paused"
        ? "warn"
        : "calm";

  const activeSpeed = engine
    ? SPEED_PRESETS.find((p) => Math.abs(engine.bar_interval_s - p.intervalS) < 0.025)?.label ?? "Sim"
    : "Sim";

  const feedLabel =
    view.conn !== "open"
      ? "Reconnecting"
      : isLiveFeed
        ? "Live"
        : `Replay ${activeSpeed}`;

  const safetyWord = breaker ? BREAKER_LABEL[breaker.state] : "Connecting";
  const statusPillText =
    engine?.data_fault
      ? "Feed Fault"
      : status === "paused"
        ? `Paused · ${feedLabel}`
        : `${safetyWord} · ${feedLabel}`;

  const channelOn = Boolean(world?.channel?.enabled);

  const pnlTooltip = (
    <div className="tip-bench">
      <div className="tip-bench-title">Performance vs Benchmarks ($250k Paper Account)</div>
      <div className="tip-bench-row">
        <span>vs T-Bill Cash Yield</span>
        <span className={`mono ${signClass(vsCashUsd, 0.005)}`}>
          {fmtSignedUsd(vsCashUsd, 2)} ({fmtSignedBps(vsCashBps, 1)})
        </span>
      </div>
      <div className="tip-bench-row">
        <span>vs Passive Commodity Index</span>
        <span className={`mono ${signClass(vsPassiveUsd, 0.005)}`}>
          {fmtSignedUsd(vsPassiveUsd, 2)} ({fmtSignedBps(vsPassiveBps, 1)})
        </span>
      </div>
      {portfolio ? (
        <div className="tip-bench-foot mono">
          Fees {fmtUsd(portfolio.cumulative_fees, 2)} · T-Bill Interest +
          {fmtUsd(portfolio.cumulative_tbill_interest, 2)}
        </div>
      ) : null}
    </div>
  );

  return (
    <header className="cmdbar">
      {/* Left: Clean Brand + Paper Tag */}
      <div className="cmd-left">
        <Mark />
        <span className="paper-badge" title="Paper trading simulation — no real capital at risk">
          Paper
        </span>
      </div>

      {/* Center: 3 Clean, High-Clarity KPIs */}
      <div className="cmd-hud" aria-label="Account summary and open positions">
        <div className="hud-cell">
          <span className="hud-label">Account Value</span>
          <div className="hud-val-row">
            <Flash value={equity} epsilon={0.005} className="hud-val num">
              {equity !== null ? fmtUsd(equity, 2) : "—"}
            </Flash>
            <Flash value={totalRetPct} epsilon={0.0005} className={`hud-sub ${signClass(totalRetPct, 0.001)}`}>
              {fmtSignedPctDirect(totalRetPct, 2)}
            </Flash>
          </div>
        </div>

        <div className="hud-cell">
          <span className="hud-label">Total P&amp;L</span>
          <Tip tip={pnlTooltip} className="hud-tip-trigger">
            <span className="hud-val-row">
              <Flash value={totalPnl} epsilon={0.005} className={`hud-val num ${signClass(totalPnl, 0.005)}`}>
                {totalPnl !== null ? fmtSignedUsd(totalPnl, 2) : "—"}
              </Flash>
            </span>
          </Tip>
        </div>

        <button
          type="button"
          className="hud-cell hud-cell-btn hud-cell-positions"
          data-open={positionsCount > 0 ? (openUpnl >= -0.005 ? "pos" : "neg") : "flat"}
          onClick={() => uiPrefs.setTab("positions")}
          title="Open full Positions & Trades view"
        >
          <span className="hud-label">Current Positions</span>
          <span className="hud-val-row">
            {positionsCount > 0 ? (
              <span
                className={`hud-pos-pill num ${openUpnl >= -0.005 ? "hud-pos-pill-long" : "hud-pos-pill-short"}`}
              >
                {positionsCount} Open ·{" "}
                <Flash value={openUpnl} epsilon={0.005}>
                  {fmtSignedUsd(openUpnl, 2)}
                </Flash>
              </span>
            ) : (
              <span className="hud-pos-flat">
                0 Open <span className="muted">(Flat)</span>
              </span>
            )}
          </span>
        </button>
      </div>

      {/* Right: Quiet System Status Pill + Execution Controls */}
      <div className="cmd-right">
        <button
          type="button"
          className={`sys-pill sys-pill-${statusTone}`}
          aria-haspopup="dialog"
          aria-expanded={statusOpen}
          onClick={() => setStatusOpen(true)}
          title="System safety, replay speed, margin & data feed status"
        >
          <span className="sys-pill-dot" aria-hidden="true" />
          <span>{statusPillText}</span>
        </button>

        <div className="cmd-controls" role="toolbar" aria-label="Trading engine controls">
          <button
            type="button"
            className={`btn ${running ? "btn-ghost" : "btn-primary"} btn-run`}
            disabled={offline || busy.has("run") || status === "warming"}
            aria-busy={busy.has("run") || undefined}
            onClick={() =>
              void run("run", running ? "Pause engine" : "Start engine", running ? api.pause : api.start)
            }
            title={status === "warming" ? "Engine is warming up" : undefined}
          >
            {running ? <IconPause size={13} /> : <IconPlay size={13} />}
            <span>{running ? "Pause" : "Start"}</span>
          </button>

          <button
            type="button"
            className="btn btn-ghost"
            disabled={offline || busy.has("flatten")}
            onClick={() => setConfirm("flatten")}
            title="Close all open paper positions at market"
          >
            <IconFlatten size={13} />
            <span>Flatten</span>
          </button>

          <button
            type="button"
            className="btn btn-kill"
            disabled={offline || busy.has("kill") || status === "killed"}
            onClick={() => setConfirm("kill")}
            aria-describedby="kill-hint"
          >
            <IconHazard size={13} />
            <span>{status === "killed" ? "Killed" : "Kill"}</span>
          </button>
          <span id="kill-hint" className="visually-hidden">
            Closes all open futures contracts immediately and locks the circuit breaker.
          </span>
        </div>
      </div>

      {/* System Status, Replay Speed, Margin & Feed Health Dialog */}
      <Dialog
        open={statusOpen}
        onClose={() => setStatusOpen(false)}
        title="System Status, Replay Speed & Data Feeds"
        footer={
          <>
            {breakerHaltedOrLocked ? (
              <button
                type="button"
                className="btn btn-danger"
                onClick={() => {
                  setStatusOpen(false);
                  setResetOpen(true);
                }}
              >
                Reset Circuit Breaker…
              </button>
            ) : (
              <button
                type="button"
                className="btn btn-ghost"
                onClick={() => {
                  setStatusOpen(false);
                  uiPrefs.setTab("risk");
                }}
              >
                Open Risk &amp; Strategy →
              </button>
            )}
            <button type="button" className="btn btn-primary" onClick={() => setStatusOpen(false)}>
              Done
            </button>
          </>
        }
      >
        <div className="sys-dialog-grid">
          <div className="dialog-fact">
            <div className="field-label">Engine &amp; Market Clock</div>
            <div className="sys-dialog-row">
              <span>
                {status ? ENGINE_LABEL[status] : "Connecting"} ({isLiveFeed ? "Live Globex" : "Simulated Replay"})
              </span>
              <span className="num">
                {fmtEtClock(engine?.market_time)} ET · {fmtUtcHm(engine?.market_time)} UTC
              </span>
            </div>
            <div className="small muted">{fmtEtDate(engine?.market_time)}</div>
          </div>

          {engine && !isLiveFeed ? (
            <div className="dialog-fact">
              <div className="sys-dialog-row">
                <span className="field-label">Simulation Replay Speed</span>
                <SpeedControl view={view} />
              </div>
            </div>
          ) : null}

          <div className="dialog-fact">
            <div className="field-label">Safety &amp; Margin</div>
            <div className="sys-dialog-row">
              <span className="inline-icon-text">
                <IconShield size={13} />
                <strong>{breaker ? BREAKER_PLAIN[breaker.state] : "—"}</strong>
              </span>
              <span className="num">
                {marginUtil !== null ? `${fmtPct(marginUtil, 1)} margin used` : "—"}
              </span>
            </div>
            <div className="small muted">
              {engine ? `${engine.active_roots.length} of 8 markets enabled for trading` : "—"}
              {channelOn ? " · Geopolitical risk adjustment active" : ""}
            </div>
          </div>

          {healthEntries.length > 0 ? (
            <div>
              <div className="field-label" style={{ marginBottom: 6 }}>
                Data Feeds ({okWires}/{totalWires} healthy)
              </div>
              <ul className="health-list mono">
                {healthEntries.map(([k, v]) => {
                  const isOk = v.toLowerCase().startsWith("ok");
                  return (
                    <li key={k} className="health-row" data-ok={isOk || undefined}>
                      <span className="health-key">{k}</span>
                      <span className={`health-val ${isOk ? "pos" : "neg"}`}>{v}</span>
                    </li>
                  );
                })}
              </ul>
            </div>
          ) : null}
        </div>
      </Dialog>

      <ConfirmDialog
        open={confirm === "flatten"}
        title="Flatten all open futures positions?"
        confirmLabel={`Flatten ${positionsCount} position${positionsCount === 1 ? "" : "s"}`}
        busy={busy.has("flatten")}
        onCancel={() => setConfirm(null)}
        onConfirm={async () => {
          if (await run("flatten", "Flatten all", api.flatten)) setConfirm(null);
        }}
      >
        <p>
          Closes every open paper futures position at market across all 8 commodities. Active markets may enter new
          positions on later bars if signals qualify.
        </p>
        <p className="dialog-fact">
          Open positions right now: <span className="num">{positionsCount}</span>
        </p>
      </ConfirmDialog>

      <ConfirmDialog
        open={confirm === "kill"}
        tone="danger"
        title="Engage portfolio kill switch?"
        confirmLabel="Engage kill switch"
        busy={busy.has("kill")}
        onCancel={() => setConfirm(null)}
        onConfirm={async () => {
          if (await run("kill", "Kill switch", api.kill)) setConfirm(null);
        }}
      >
        <ul className="kill-list">
          <li>
            <strong>Closes</strong>{" "}
            {positionsCount === 0
              ? "any open futures contracts immediately (0 open right now)."
              : `all ${positionsCount} open futures position${positionsCount === 1 ? "" : "s"} immediately.`}
          </li>
          <li>
            Sets the engine to <strong>killed</strong> and <strong>locks</strong> the portfolio circuit breaker.
          </li>
          <li>
            Trading remains paused until you confirm <kbd>RESET</kbd>, resuming on 10-trade{" "}
            <strong>probation</strong> (50% risk).
          </li>
        </ul>
      </ConfirmDialog>

      <BreakerResetDialog
        open={resetOpen}
        breaker={breaker}
        onClose={() => setResetOpen(false)}
      />
    </header>
  );
}

/** High-visibility alert banner rendered below CommandBar only when circuit breaker is halted/locked. */
export function BreakerBanner({ view }: { view: ConsoleView }) {
  const [resetOpen, setResetOpen] = useState(false);
  const breaker = view.snapshot?.breaker ?? null;
  const engine = view.snapshot?.engine ?? null;

  if (!breaker) return null;
  const isLockedOrHalted =
    breaker.state === "halted" || breaker.state === "locked" || engine?.status === "killed";
  if (!isLockedOrHalted) return null;

  return (
    <div className="banner banner-bad" role="alert">
      <div className="banner-copy">
        <IconHazard size={15} />
        <strong>
          Safety Circuit Breaker: {BREAKER_LABEL[breaker.state]}
          {engine?.status === "killed" ? " · Kill Switch Engaged" : ""}
        </strong>
        <span className="banner-detail">
          {BREAKER_PLAIN[breaker.state]} (20-day drawdown {fmtPct(breaker.dd_20d)} · peak drawdown{" "}
          {fmtPct(breaker.dd_hwm)}).
        </span>
      </div>
      <div className="banner-actions">
        <button
          type="button"
          className="btn btn-ghost btn-sm"
          onClick={() => uiPrefs.setTab("risk")}
        >
          Risk &amp; Strategy →
        </button>
        <button
          type="button"
          className="btn btn-primary btn-sm"
          disabled={view.conn !== "open"}
          onClick={() => setResetOpen(true)}
        >
          Reset Breaker…
        </button>
      </div>
      <BreakerResetDialog
        open={resetOpen}
        breaker={breaker}
        onClose={() => setResetOpen(false)}
      />
    </div>
  );
}

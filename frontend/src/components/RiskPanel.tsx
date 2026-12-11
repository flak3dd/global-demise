import { useEffect, useState } from "react";
import { api } from "../api/client";
import type {
  AlertsStatusResponse,
  BreakerName,
  BurnInStatusResponse,
  PilotStatusResponse,
} from "../api/types";
import { BREAKER_LABEL, BREAKER_TONE, NEG, POS, REGIME_COLOR } from "../lib/domain";
import {
  clamp,
  fmtDuration,
  fmtEtStamp,
  fmtInt,
  fmtPct,
  fmtSignedUsd,
  fmtUsd,
} from "../lib/format";
import { useActions } from "../state/actions";
import type { ConsoleView } from "../state/store";
import { BreakerResetDialog } from "./BreakerResetDialog";
import { Flash } from "./Flash";
import { Panel, Skeleton } from "./Panel";

const TONE_COLOR: Record<"ok" | "warn" | "bad", string> = {
  ok: POS,
  warn: REGIME_COLOR.anxiety,
  bad: REGIME_COLOR.panic,
};
const RESETTABLE: readonly BreakerName[] = ["locked", "halted", "probation"];

interface LimitBarProps {
  label: string;
  value: number;
  max: number;
  marks: { at: number; label: string; tone: "warn" | "bad" }[];
}

function LimitBar({ label, value, max, marks }: LimitBarProps) {
  const pct = (v: number) => clamp((v / max) * 100, 0, 100);
  const breached = [...marks].reverse().find((m) => value >= m.at);
  const color = breached ? TONE_COLOR[breached.tone] : "#c5ccd8";
  return (
    <div className="limit">
      <div className="limit-head">
        <span className="limit-label">{label}</span>
        <span className="num limit-value" style={breached ? { color } : undefined}>
          <Flash value={value} epsilon={0.0001}>
            {fmtPct(value, 2)}
          </Flash>
        </span>
      </div>
      <div
        className="limit-track"
        role="meter"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={max * 100}
        aria-valuenow={Number((value * 100).toFixed(2))}
        aria-valuetext={`${fmtPct(value)}${breached ? `, beyond ${breached.label}` : ""}`}
      >
        <span className="limit-fill" style={{ width: `${pct(value)}%`, background: color }} />
        {marks.map((m) => (
          <span
            key={m.label}
            className="limit-mark"
            style={{ left: `${pct(m.at)}%`, background: TONE_COLOR[m.tone] }}
          />
        ))}
      </div>
      <div className="limit-scale num" aria-hidden="true">
        {marks.map((m) => (
          <span key={m.label} style={{ left: `${pct(m.at)}%` }}>
            {fmtPct(m.at, 1)} {m.label}
          </span>
        ))}
      </div>
    </div>
  );
}

export function RiskPanel({ view }: { view: ConsoleView }) {
  const { busy } = useActions();
  const [confirm, setConfirm] = useState(false);
  const [alertStatus, setAlertStatus] = useState<AlertsStatusResponse | null>(null);
  const [pilotStatus, setPilotStatus] = useState<PilotStatusResponse | null>(null);
  const [burninStatus, setBurninStatus] = useState<BurnInStatusResponse | null>(null);
  const [burninBusy, setBurninBusy] = useState(false);
  const [burninNote, setBurninNote] = useState<string | null>(null);
  const [testNote, setTestNote] = useState<string | null>(null);
  const [testingAlert, setTestingAlert] = useState(false);
  const snap = view.snapshot;

  const refreshGovernance = async () => {
    const [pRes, bRes] = await Promise.allSettled([api.pilotStatus(), api.burninStatus()]);
    if (pRes.status === "fulfilled") setPilotStatus(pRes.value);
    if (bRes.status === "fulfilled") setBurninStatus(bRes.value);
  };

  useEffect(() => {
    let alive = true;
    api
      .alertsStatus()
      .then((res) => {
        if (alive) setAlertStatus(res);
      })
      .catch(() => {
        /* older server without /api/alerts/status */
      });
    api
      .pilotStatus()
      .then((res) => {
        if (alive) setPilotStatus(res);
      })
      .catch(() => {
        /* older server without /api/pilot */
      });
    api
      .burninStatus()
      .then((res) => {
        if (alive) setBurninStatus(res);
      })
      .catch(() => {
        /* older server without /api/burnin */
      });
    return () => {
      alive = false;
    };
  }, []);

  const handleBurnInStart = async () => {
    setBurninBusy(true);
    setBurninNote(null);
    try {
      const res = await api.burninStart("console_operator", "ibkr_paper");
      setBurninNote(`Started run ${res.run_id ?? ""} (thresholds frozen: ${(res.thresholds_digest ?? "").slice(0, 12)})`);
      await refreshGovernance();
    } catch (err) {
      setBurninNote(err instanceof Error ? err.message : "Failed to start burn-in");
    } finally {
      setBurninBusy(false);
    }
  };

  const handleBurnInPremarket = async () => {
    setBurninBusy(true);
    setBurninNote(null);
    try {
      const today = new Date().toISOString().slice(0, 10);
      const res = await api.burninPremarket(today);
      setBurninNote(
        res.ok
          ? `Pre-market PASS for ${res.session_date} (${res.realtime_detail ?? "verified"})`
          : `Pre-market BLOCKED (${res.session_date}): ${res.fails.join("; ")}`,
      );
      await refreshGovernance();
    } catch (err) {
      setBurninNote(err instanceof Error ? err.message : "Pre-market check failed");
    } finally {
      setBurninBusy(false);
    }
  };

  const handleBurnInReport = async () => {
    setBurninBusy(true);
    setBurninNote(null);
    try {
      const res = await api.burninReport("console_operator");
      setBurninNote(`Signed report written to audit_log (${res.signature_mode}, sha256=${res.sha256.slice(0, 12)}…)`);
      await refreshGovernance();
    } catch (err) {
      setBurninNote(err instanceof Error ? err.message : "Report generation failed");
    } finally {
      setBurninBusy(false);
    }
  };

  const handleTestAlert = async () => {
    setTestingAlert(true);
    setTestNote(null);
    try {
      const res = await api.sendTestAlert();
      setTestNote(res.note);
      const refreshed = await api.alertsStatus();
      setAlertStatus(refreshed);
    } catch (err) {
      setTestNote(err instanceof Error ? err.message : "Test alert failed");
    } finally {
      setTestingAlert(false);
    }
  };

  if (!snap) {
    return (
      <Panel id="risk" title="Margin, Drawdown Limits & Circuit Breaker" scope="portfolio">
        <div className="panel-pad">
          <Skeleton lines={8} />
        </div>
      </Panel>
    );
  }

  const { breaker, portfolio, engine, commodities } = snap;
  const tone = BREAKER_TONE[breaker.state];
  const canReset = RESETTABLE.includes(breaker.state);

  const anyStressed = Object.values(commodities).some(
    (c) => c.regime.state === "anxiety" || c.regime.state === "panic",
  );

  const marginModel = engine.margin_model ?? "cfd";
  const cfdCapX = engine.cfd_max_portfolio_leverage ?? 5;
  const cfdMcoBuf = engine.cfd_min_mco_buffer ?? 2;
  const cfdDated = Boolean(engine.cfd_dated);
  const grossLev = portfolio.equity > 0 ? portfolio.gross_notional / portfolio.equity : 0;
  const grossCapMult =
    portfolio.equity > 0 ? portfolio.gross_notional_cap / portfolio.equity : marginModel === "cfd" ? cfdCapX : 3;
  const grossRatio =
    portfolio.gross_notional_cap > 0 ? portfolio.gross_notional / portfolio.gross_notional_cap : 0;
  const mcoMarginCapUsd = cfdMcoBuf > 0 ? portfolio.equity / cfdMcoBuf : portfolio.equity;
  const mcoRatio = mcoMarginCapUsd > 0 ? portfolio.initial_margin_used / mcoMarginCapUsd : 0;
  const marginLevelX =
    portfolio.initial_margin_used > 0 ? portfolio.equity / portfolio.initial_margin_used : null;
  const tacCapUsd = portfolio.tactical_open_risk_cap * portfolio.equity;
  const tacRatio = tacCapUsd > 0 ? portfolio.tactical_open_risk / tacCapUsd : 0;

  const cooldownLeftMin =
    breaker.cooldown_until && engine.market_time
      ? (Date.parse(breaker.cooldown_until) - Date.parse(engine.market_time)) / 60000
      : null;

  return (
    <Panel
      id="risk"
      title="Margin, Drawdown Limits & Circuit Breaker"
      scope="portfolio"
      stale={view.conn !== "open"}
      meta={
        <span className="num muted">
          Peak{" "}
          <Flash value={breaker.hwm} epsilon={0.005}>
            {fmtUsd(breaker.hwm, 2)}
          </Flash>
        </span>
      }
    >
      <div className="risk-body">
        {/* 1. Futures Collateral & Margin Stack */}
        <div className="mgn-grid">
          <div className="mgn-cell">
            <span className="mgn-lbl">Cash Collateral</span>
            <Flash value={portfolio.cash} epsilon={0.005} className="mgn-val">
              {fmtUsd(portfolio.cash, 2)}
            </Flash>
            <span className="mgn-sub num pos">
              +{fmtUsd(portfolio.cumulative_tbill_interest, 2)} T-Bill
            </span>
          </div>
          <div className="mgn-cell">
            <span className="mgn-lbl">
              Init Margin{" "}
              {marginModel === "cfd" ? (
                <em
                  className="mgn-stress"
                  title={`Broker margin: Gold 5% (20:1) · Others 10% (10:1) · Portfolio capped at ${cfdCapX.toFixed(1)}× & ${cfdMcoBuf.toFixed(1)}× MCO buffer (${cfdDated ? "dated" : "undated"} CFDs)`}
                >
                  CFD{cfdDated ? " · Dated" : ""}
                </em>
              ) : anyStressed ? (
                <em className="mgn-stress">1.5×</em>
              ) : null}
            </span>
            <span className="num mgn-val">{fmtUsd(portfolio.initial_margin_used, 0)}</span>
            <span className="mgn-sub num muted">
              Excess{" "}
              <Flash value={portfolio.excess_margin} epsilon={0.005}>
                {fmtUsd(portfolio.excess_margin, 2)}
              </Flash>
            </span>
          </div>
          <div className="mgn-cell">
            <span className="mgn-lbl">10% Tactical Resv</span>
            <Flash value={portfolio.tactical_reserve} epsilon={0.5} className="mgn-val">
              {fmtUsd(portfolio.tactical_reserve, 0)}
            </Flash>
            <span className="mgn-sub num muted">
              Book Free{" "}
              <Flash value={portfolio.margin_free_book} epsilon={0.5}>
                {fmtUsd(portfolio.margin_free_book, 0)}
              </Flash>
            </span>
          </div>
        </div>

        {/* Notional & Tactical Open Risk Utilization + Friction */}
        <div className="mgn-bars">
          <div className="mgn-bar-item">
            <div className="mgn-bar-head num">
              <span
                className="muted"
                title={
                  marginModel === "cfd"
                    ? `Decoupled CFD portfolio cap (${cfdCapX.toFixed(1)}× max gross notional vs broker 20:1 Gold / 10:1 others margin schedule)`
                    : "Portfolio gross notional limit"
                }
              >
                Gross Notional / {grossCapMult.toFixed(1)}× Cap ({grossLev.toFixed(2)}× live)
              </span>
              <span>
                <Flash value={portfolio.gross_notional} epsilon={0.5}>
                  {fmtUsd(portfolio.gross_notional, 0)}
                </Flash>{" "}
                / {fmtUsd(portfolio.gross_notional_cap, 0)}
              </span>
            </div>
            <span className="risk-track">
              <span
                style={{
                  width: `${clamp(grossRatio * 100, 0, 100)}%`,
                  background: grossRatio > 0.9 ? REGIME_COLOR.anxiety : "#c5ccd8",
                }}
              />
            </span>
          </div>

          {marginModel === "cfd" ? (
            <div className="mgn-bar-item">
              <div className="mgn-bar-head num">
                <span
                  className="muted"
                  title={`Internal Margin Close-Out buffer keeps equity / initial margin ≥ ${cfdMcoBuf.toFixed(1)}× (${(cfdMcoBuf * 100).toFixed(0)}%) — ${(cfdMcoBuf / 0.5).toFixed(0)}× above the 50% statutory CFD stop-out`}
                >
                  CFD MCO Buffer ({cfdMcoBuf.toFixed(1)}× floor · 50% stop-out)
                </span>
                <span>
                  <b
                    style={{
                      color:
                        marginLevelX === null
                          ? undefined
                          : marginLevelX < cfdMcoBuf
                            ? NEG
                            : marginLevelX < cfdMcoBuf * 1.25
                              ? REGIME_COLOR.anxiety
                              : POS,
                    }}
                  >
                    {marginLevelX !== null
                      ? `${marginLevelX.toFixed(1)}× (${Math.round(marginLevelX * 100)}%)`
                      : "Flat (∞)"}
                  </b>{" "}
                  · {fmtUsd(portfolio.initial_margin_used, 0)} / {fmtUsd(mcoMarginCapUsd, 0)}
                </span>
              </div>
              <span className="risk-track">
                <span
                  style={{
                    width: `${clamp(mcoRatio * 100, 0, 100)}%`,
                    background: mcoRatio > 1 ? NEG : mcoRatio > 0.8 ? REGIME_COLOR.anxiety : POS,
                  }}
                />
              </span>
            </div>
          ) : null}

          <div className="mgn-bar-item">
            <div className="mgn-bar-head num">
              <span className="muted">
                Tactical Open Risk / {fmtPct(portfolio.tactical_open_risk_cap, 2)} Cap
              </span>
              <span>
                {fmtUsd(portfolio.tactical_open_risk, 0)} / {fmtUsd(tacCapUsd, 0)}
              </span>
            </div>
            <span className="risk-track">
              <span
                style={{
                  width: `${clamp(tacRatio * 100, 0, 100)}%`,
                  background: tacRatio > 1 ? NEG : tacRatio > 0.8 ? REGIME_COLOR.anxiety : POS,
                }}
              />
            </span>
          </div>

          <div className="mgn-friction num">
            <span>
              T-Bill Accrued: <b className="pos">{fmtSignedUsd(portfolio.cumulative_tbill_interest, 2)}</b>
            </span>
            <span>
              Fees: <b>{fmtUsd(portfolio.cumulative_fees, 2)}</b>
            </span>
            <span>
              Roll Costs: <b>{fmtUsd(portfolio.cumulative_roll_costs, 2)}</b>
            </span>
          </div>
        </div>

        {/* 2. Portfolio Circuit Breaker */}
        <div className="breaker" data-tone={tone}>
          <div className="breaker-state">
            <span className="breaker-label">Circuit Breaker</span>
            <span className="breaker-value" style={{ color: TONE_COLOR[tone] }}>
              <span className="breaker-dot" aria-hidden="true" style={{ background: TONE_COLOR[tone] }} />
              {BREAKER_LABEL[breaker.state]}
              {breaker.daily_stopped ? <span className="sbadge sbadge-bad">DAILY STOP</span> : null}
            </span>
          </div>
          <div className="breaker-scale">
            <span className="breaker-label">
              Risk Scale (M<sub>cb</sub>)
            </span>
            <span className="num breaker-mult">×{breaker.risk_scale.toFixed(2)}</span>
          </div>
        </div>

        <LimitBar
          label="CME Intraday Loss Stop"
          value={breaker.dd_daily}
          max={breaker.daily_loss_stop * 1.25}
          marks={[{ at: breaker.daily_loss_stop, label: "stop", tone: "bad" }]}
        />
        <LimitBar
          label="Rolling 20-Day Drawdown"
          value={breaker.dd_20d}
          max={breaker.halt_dd_20d * 1.2}
          marks={[
            { at: breaker.halve_dd_20d, label: "halve", tone: "warn" },
            { at: breaker.halt_dd_20d, label: "halt", tone: "bad" },
          ]}
        />
        <LimitBar
          label="High-Water Mark Drawdown"
          value={breaker.dd_hwm}
          max={breaker.lock_dd_hwm * 1.2}
          marks={[
            { at: breaker.halve_dd_hwm, label: "halve", tone: "warn" },
            { at: breaker.lock_dd_hwm, label: "lock", tone: "bad" },
          ]}
        />

        <dl className="risk-facts">
          <div>
            <dt>Probation Graduation ({breaker.probation_clean_trades} clean)</dt>
            <dd>
              {breaker.state === "probation" ? (
                <span
                  className="pips"
                  aria-label={`${breaker.probation_trades} of ${breaker.probation_clean_trades} clean trades`}
                >
                  {Array.from({ length: Math.max(0, breaker.probation_clean_trades) }, (_, i) => (
                    <i key={i} data-on={i < breaker.probation_trades || undefined} />
                  ))}
                  <span className="num">
                    {breaker.probation_trades}/{breaker.probation_clean_trades}
                  </span>
                </span>
              ) : cooldownLeftMin !== null && cooldownLeftMin > 0 ? (
                <span className="num">
                  Cooldown {fmtDuration(cooldownLeftMin)} · {fmtEtStamp(breaker.cooldown_until)}
                </span>
              ) : (
                <span className="muted num">
                  0/{breaker.probation_clean_trades} (inactive)
                </span>
              )}
            </dd>
          </div>
          <div>
            <dt>Starvation Share</dt>
            <dd className="num">
              <b>{fmtPct(breaker.starvation_share, 1)}</b>{" "}
              <span className="muted">
                ({fmtInt(breaker.opportunities_starved)}/{fmtInt(breaker.opportunities_total)} opps)
              </span>
            </dd>
          </div>
        </dl>

        <div className="risk-actions">
          <button
            type="button"
            className="btn btn-ghost btn-block"
            disabled={!canReset || busy.has("reset")}
            onClick={() => setConfirm(true)}
          >
            Reset Breaker…
          </button>
          <span className="risk-hint">
            {canReset
              ? `Breaker is ${BREAKER_LABEL[breaker.state].toLowerCase()} — manual reset re-enters on 10-trade probation.`
              : "Guarded RESET arms when breaker is Halted, Locked, or on Probation."}
          </span>
        </div>

        {/* 3. Mobile & Push Alert Channels (Webhooks / Telegram / APNs) */}
        {alertStatus ? (
          <div className="alert-strip">
            <div className="sig-head">
              <span className="kicker">Mobile & Push Alerting</span>
              <button
                type="button"
                className="btn btn-ghost btn-xs"
                disabled={testingAlert}
                onClick={() => void handleTestAlert()}
                title="Send an end-to-end test alert across configured webhooks, Telegram, and APNs"
              >
                {testingAlert ? "Sending…" : "Test Push"}
              </button>
            </div>
            <div className="alert-pills mono">
              <span className={`mini-badge ${alertStatus.channels.webhooks.configured ? "mini-badge-ok" : "mini-badge-neutral"}`}>
                Webhooks {alertStatus.channels.webhooks.configured ? `(${alertStatus.channels.webhooks.count})` : "off"}
              </span>
              <span className={`mini-badge ${alertStatus.channels.telegram.configured ? "mini-badge-ok" : "mini-badge-neutral"}`}>
                Telegram {alertStatus.channels.telegram.configured ? "armed" : "off"}
              </span>
              <span className={`mini-badge ${alertStatus.channels.apns.configured ? "mini-badge-ok" : "mini-badge-neutral"}`}>
                APNs {alertStatus.channels.apns.configured ? `(${alertStatus.channels.apns.registered_devices} dev)` : "off"}
              </span>
            </div>
            <p className="small muted">
              Triggers: stale feed · breaker transitions · rolls ≤{alertStatus.roll_alert_days}d · disaster stops ·
              CUSUM drift.
              {alertStatus.stats.sent > 0 ? ` (${alertStatus.stats.sent} delivered)` : ""}
            </p>
            {testNote ? <p className="small info-txt">{testNote}</p> : null}
          </div>
        ) : null}

        {/* 4. Stage 1 Infrastructure Scope & 20-Session IBKR Paper Burn-In */}
        {pilotStatus || burninStatus ? (
          (() => {
            const lim = pilotStatus?.active_limits;
            const bi = burninStatus ?? pilotStatus?.burnin;
            const stageNum = lim?.stage ?? bi?.pilot_stage ?? 1;
            const stageName = lim?.name ?? bi?.pilot_name ?? "STAGE_1_MICRO_PILOT";
            const purpose = lim?.purpose ?? pilotStatus?.stage_purpose ?? bi?.pilot_purpose ?? "";
            const isInfraOnly = purpose.toUpperCase().includes("INFRASTRUCTURE_ONLY");
            const biState = bi?.status ?? "NOT_STARTED";
            const credited = bi?.sessions_credited ?? 0;
            const target = bi?.sessions_target ?? 20;
            const pct = target > 0 ? clamp((credited / target) * 100, 0, 100) : 0;
            const statusCls =
              biState === "PASSED"
                ? "mini-badge-ok"
                : biState === "FAILED" || biState === "HALTED_PENDING_RCA"
                  ? "mini-badge-bad"
                  : biState === "IN_PROGRESS"
                    ? "mini-badge-info"
                    : "mini-badge-neutral";
            const rootsTxt = lim?.allowed_roots?.length ? lim.allowed_roots.join(" / ") : "All 8";
            return (
              <div className="alert-strip">
                <div className="sig-head">
                  <span className="kicker">
                    Stage {stageNum} Pilot &amp; 20-Session IBKR Burn-In
                  </span>
                  <div className="alert-pills mono">
                    {isInfraOnly ? (
                      <span
                        className="mini-badge mini-badge-warn"
                        title="Validates broker order routing, reconciliation, drop-copy audit & kill-switch — NOT strategy alpha or diversification"
                      >
                        INFRASTRUCTURE ONLY
                      </span>
                    ) : null}
                    <span className={`mini-badge ${statusCls}`}>{biState.replace(/_/g, " ")}</span>
                  </div>
                </div>

                <p className="small muted">
                  <b>{stageName}</b> · {rootsTxt} ·{" "}
                  {lim?.max_contracts_per_root != null ? `${lim.max_contracts_per_root}/root` : "uncapped"} ·{" "}
                  {lim?.max_total_open_contracts != null ? `${lim.max_total_open_contracts} total lots` : "uncapped"} ·{" "}
                  {lim?.max_effective_equity_usd != null ? fmtUsd(lim.max_effective_equity_usd, 0) : "uncapped"} cap.
                  {isInfraOnly
                    ? " Infrastructure test only (not alpha/diversification; MHG requires reviewed lot-cap change)."
                    : ""}
                </p>

                {bi && biState !== "NOT_STARTED" ? (
                  <>
                    <div className="mgn-bar-head num">
                      <span className="muted">
                        Progress ({bi.sandbox ?? "ibkr_paper"} · digest {(bi.thresholds_digest ?? "").slice(0, 10)})
                      </span>
                      <span>
                        <b>
                          {credited}/{target}
                        </b>{" "}
                        sessions ({bi.sessions_passed ?? 0} pass · {bi.sessions_excused ?? 0} exc) · Drills{" "}
                        <b>
                          {bi.kill_drills_passed ?? 0}/{bi.kill_drills_required ?? 4}
                        </b>{" "}
                        · Halts{" "}
                        <b className={(bi.halts ?? 0) > 0 ? "neg" : ""}>
                          {bi.halts ?? 0}/{bi.max_halts ?? 3}
                        </b>
                      </span>
                    </div>
                    <span className="risk-track">
                      <span
                        style={{
                          width: `${pct}%`,
                          background:
                            biState === "PASSED"
                              ? POS
                              : biState === "FAILED" || biState === "HALTED_PENDING_RCA"
                                ? NEG
                                : "#60a5fa",
                        }}
                      />
                    </span>
                  </>
                ) : (
                  <p className="small muted">
                    Primary: IBKR Paper (requires paid CME non-pro L1 real-time data) · 0 recon breaches · ≤1.5× slip ·
                    &lt;2s weekly kill drill · 3 halts = FAIL.
                  </p>
                )}

                <div className="alert-pills">
                  {biState === "NOT_STARTED" || biState === "FAILED" ? (
                    <button
                      type="button"
                      className="btn btn-ghost btn-xs"
                      disabled={burninBusy}
                      onClick={() => void handleBurnInStart()}
                    >
                      {burninBusy ? "Starting…" : "Start 20-Session Run"}
                    </button>
                  ) : null}
                  {biState === "IN_PROGRESS" ? (
                    <button
                      type="button"
                      className="btn btn-ghost btn-xs"
                      disabled={burninBusy}
                      onClick={() => void handleBurnInPremarket()}
                    >
                      {burninBusy ? "Checking…" : "Run Pre-Market Check"}
                    </button>
                  ) : null}
                  {biState === "PASSED" || biState === "FAILED" ? (
                    <button
                      type="button"
                      className="btn btn-ghost btn-xs"
                      disabled={burninBusy}
                      onClick={() => void handleBurnInReport()}
                    >
                      Signed Audit Report
                    </button>
                  ) : null}
                  <button
                    type="button"
                    className="btn btn-ghost btn-xs"
                    disabled={burninBusy}
                    onClick={() => void refreshGovernance()}
                  >
                    Refresh
                  </button>
                </div>
                {burninNote ? <p className="small info-txt">{burninNote}</p> : null}
              </div>
            );
          })()
        ) : null}
      </div>

      <BreakerResetDialog
        open={confirm}
        breaker={breaker}
        onClose={() => setConfirm(false)}
      />
    </Panel>
  );
}

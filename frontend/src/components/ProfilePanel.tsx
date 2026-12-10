import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { ProfileUpdates } from "../api/types";
import { cssVars } from "../lib/css";
import { useActions } from "../state/actions";
import { IconLock, IconUnlock } from "./icons";
import type { ConsoleView } from "../state/store";

export type WeightGroupKey = "margin" | "risk" | "tempo";

/** Slider spec per backend StrategyProfile field (config.py PROFILE_BOUNDS / PROFILE_AXIS). */
interface FieldSpec {
  label: string;
  group: WeightGroupKey;
  min: number;
  max: number;
  step: number;
  neutral: number;
  pZero: number;
  dActive: number;
  nullable?: boolean;
  onDefault?: number;
}

const FIELD_SPEC: Record<string, FieldSpec> = {
  max_margin_frac: { label: "Margin cap (of equity)", group: "margin", min: 0.05, max: 0.95, step: 0.01, neutral: 0.4, pZero: 0.2, dActive: 0.3 },
  size_mult: { label: "Size × (vol target)", group: "margin", min: 0.25, max: 3, step: 0.05, neutral: 1, pZero: 0.5, dActive: 0.75 },
  tactical_reserve_frac: { label: "Tactical margin reserve", group: "margin", min: 0, max: 0.5, step: 0.01, neutral: 0.1, pZero: 0.05, dActive: 0.075 },
  min_lot_frac: { label: "Hold 1 lot when fractional ≥", group: "margin", min: 0, max: 1, step: 0.05, neutral: 0.6, pZero: 0.85, dActive: -0.15, nullable: true, onDefault: 0.5 },

  risk_mult: { label: "Stop-risk × (hard cap)", group: "risk", min: 0.25, max: 3, step: 0.05, neutral: 1, pZero: 0.5, dActive: 0.75 },
  dir_k_stop: { label: "Direction stop (daily ATRs)", group: "risk", min: 1, max: 8, step: 0.25, neutral: 4, pZero: 5, dActive: -1.75 },
  max_gap_loss_frac: { label: "Gap-loss cap per position", group: "risk", min: 0, max: 0.1, step: 0.005, neutral: 0.02, pZero: 0.01, dActive: 0.015 },
  tactical_risk_cap_mult: { label: "Tactical open-risk cap ×", group: "risk", min: 0.25, max: 3, step: 0.05, neutral: 1, pZero: 0.5, dActive: 0.75 },
  tactical_k_stop_mult: { label: "Tactical stop ×", group: "risk", min: 0.25, max: 3, step: 0.05, neutral: 1.2, pZero: 1.5, dActive: -0.4 },
  trail_atr_mult: { label: "Trailing stop (stop-ATRs)", group: "risk", min: 0.5, max: 5, step: 0.1, neutral: 2, pZero: 2.75, dActive: -1 },
  trim_frac: { label: "Overlay trim step", group: "risk", min: 0, max: 0.5, step: 0.01, neutral: 0.08, pZero: 0.05, dActive: 0.07 },
  trim_max_cum: { label: "Overlay trim cap", group: "risk", min: 0, max: 1, step: 0.01, neutral: 0.25, pZero: 0.2, dActive: 0.15 },

  rebalance_band: { label: "Rebalance no-trade band", group: "tempo", min: 0, max: 0.5, step: 0.01, neutral: 0.25, pZero: 0.35, dActive: -0.19 },
  entry_threshold: { label: "Entry threshold |D| (open/add)", group: "tempo", min: 0, max: 0.5, step: 0.01, neutral: 0.06, pZero: 0.12, dActive: -0.06 },
  h3_min_urgency: { label: "H3 narrative urgency to enter", group: "tempo", min: 0, max: 1, step: 0.01, neutral: 0.65, pZero: 0.75, dActive: -0.15 },
  tactical_horizon_mult: { label: "Tactical horizon ×", group: "tempo", min: 0.25, max: 4, step: 0.05, neutral: 1.25, pZero: 2.5, dActive: -0.75 },
  tactical_target_r: { label: "Tactical profit target (R)", group: "tempo", min: 0.5, max: 5, step: 0.1, neutral: 2.5, pZero: 3, dActive: -1 },
  hold_frac: { label: "Exit hysteresis (lots)", group: "tempo", min: 0, max: 5, step: 0.05, neutral: 0.5, pZero: 0.75, dActive: -0.5, nullable: true, onDefault: 0.5 },
};

interface WeightSliderGroup {
  key: WeightGroupKey;
  title: string;
  subtitle: string;
  accent: string;
  metrics: { field: string; label: string; format: (v: number | null) => string }[];
}

const pct = (v: number | null) => (v === null ? "off" : `${(v * 100).toFixed(v < 0.1 ? 1 : 0)}%`);
const mult = (v: number | null) => (v === null ? "off" : `${v.toFixed(2)}×`);
const atr = (v: number | null) => (v === null ? "off" : `${v.toFixed(2)} ATR`);
const rMult = (v: number | null) => (v === null ? "off" : `${v.toFixed(1)}R`);

const WEIGHT_GROUPS: WeightSliderGroup[] = [
  {
    key: "margin",
    title: "Margin Level & Sizing",
    subtitle: "Equity initial-margin ceiling, vol-target position sizing & tactical reserve",
    accent: "var(--w-margin)",
    metrics: [
      { field: "max_margin_frac", label: "Margin Cap", format: pct },
      { field: "size_mult", label: "Vol Size", format: mult },
      { field: "tactical_reserve_frac", label: "Tac Reserve", format: pct },
    ],
  },
  {
    key: "risk",
    title: "Risk & Stop Cushion",
    subtitle: "Per-trade stop-risk allowance, disaster/trailing ATR stops & gap-loss cap",
    accent: "var(--w-risk)",
    metrics: [
      { field: "risk_mult", label: "Risk Cap", format: mult },
      { field: "dir_k_stop", label: "Dir Stop", format: atr },
      { field: "max_gap_loss_frac", label: "Gap Cap", format: pct },
    ],
  },
  {
    key: "tempo",
    title: "Execution Tempo",
    subtitle: "Rebalance no-trade band, narrative urgency gate, hold horizon & R-target",
    accent: "var(--w-tempo)",
    metrics: [
      { field: "rebalance_band", label: "Rebal Band", format: pct },
      { field: "tactical_horizon_mult", label: "Horizon", format: mult },
      { field: "tactical_target_r", label: "Target", format: rMult },
    ],
  },
];

const GROUP_KEYS: WeightGroupKey[] = ["margin", "risk", "tempo"];
const BUDGET = 100;
const UNIFORM = BUDGET / GROUP_KEYS.length; // 33.3333...
const COMMIT_DEBOUNCE_MS = 250;

const FOCUS_PRESETS: { id: string; label: string; weights: Record<WeightGroupKey, number> }[] = [
  { id: "margin", label: "High Margin (60/20/20)", weights: { margin: 60, risk: 20, tempo: 20 } },
  { id: "risk", label: "Fortress Risk (20/60/20)", weights: { margin: 20, risk: 60, tempo: 20 } },
  { id: "tempo", label: "Fast Tempo (20/20/60)", weights: { margin: 20, risk: 20, tempo: 60 } },
];

function fmt(v: number | string | null | undefined): string {
  if (v === null || v === undefined) return "off";
  if (typeof v === "number") return Number.isInteger(v) ? v.toFixed(1) : String(+v.toFixed(4));
  return v;
}

/** Mirrors backend config.weighted_profile monotonically across all presets (33.33 pts = ×1.0). */
function effValue(spec: FieldSpec, baseVal: number | null, groupWeight: number): number | null {
  if (baseVal === null) return null;
  const f = groupWeight / UNIFORM;
  let eff: number;
  if (Math.abs(f - 1) <= 1e-9) {
    eff = baseVal;
  } else if (f > 1) {
    eff = baseVal + spec.dActive * (f - 1);
  } else {
    const anchor =
      spec.dActive >= 0
        ? Math.min(spec.pZero, baseVal - 0.5 * spec.dActive)
        : Math.max(spec.pZero, baseVal - 0.5 * spec.dActive);
    eff = anchor + (baseVal - anchor) * f;
  }
  return Math.min(spec.max, Math.max(spec.min, eff));
}

function normalizeServerWeights(raw?: Record<string, number>): Record<WeightGroupKey, number> | null {
  if (!raw || !Object.keys(raw).length) return null;
  if ("margin" in raw || "risk" in raw || "tempo" in raw) {
    return {
      margin: Math.max(0, raw.margin ?? UNIFORM),
      risk: Math.max(0, raw.risk ?? UNIFORM),
      tempo: Math.max(0, raw.tempo ?? UNIFORM),
    };
  }
  // Graceful fallback if connected to an older 18-key server snapshot
  const sums: Record<WeightGroupKey, { sum: number; n: number }> = {
    margin: { sum: 0, n: 0 },
    risk: { sum: 0, n: 0 },
    tempo: { sum: 0, n: 0 },
  };
  for (const [k, spec] of Object.entries(FIELD_SPEC)) {
    if (typeof raw[k] === "number") {
      sums[spec.group].sum += raw[k];
      sums[spec.group].n += 1;
    }
  }
  const avgM = sums.margin.n ? sums.margin.sum / sums.margin.n : 1;
  const avgR = sums.risk.n ? sums.risk.sum / sums.risk.n : 1;
  const avgT = sums.tempo.n ? sums.tempo.sum / sums.tempo.n : 1;
  const tot = avgM + avgR + avgT;
  if (tot <= 1e-9) return { margin: UNIFORM, risk: UNIFORM, tempo: UNIFORM };
  return { margin: (avgM / tot) * BUDGET, risk: (avgR / tot) * BUDGET, tempo: (avgT / tot) * BUDGET };
}

/** Proportional zero-sum redistribution across the 3 macro sliders respecting a pinned slider. */
function rebalanceGroupWeights(
  current: Record<WeightGroupKey, number>,
  updates: Partial<Record<WeightGroupKey, number>>,
  locked: ReadonlySet<WeightGroupKey>,
  autoBalance: boolean,
): Record<WeightGroupKey, number> {
  const base: Record<WeightGroupKey, number> = {
    margin: Math.max(0, current.margin ?? UNIFORM),
    risk: Math.max(0, current.risk ?? UNIFORM),
    tempo: Math.max(0, current.tempo ?? UNIFORM),
  };

  const pinned = new Set([...locked].filter((k) => !(k in updates)));
  let pinnedSum = 0;
  for (const k of pinned) pinnedSum += base[k];
  pinnedSum = Math.min(BUDGET, pinnedSum);
  const pool = Math.max(0, BUDGET - pinnedSum);

  const cleanUpd: Partial<Record<WeightGroupKey, number>> = {};
  let updSum = 0;
  for (const k of GROUP_KEYS) {
    const raw = updates[k];
    if (raw === undefined) continue;
    const clamped = Math.max(0, Math.min(pool, raw));
    cleanUpd[k] = clamped;
    updSum += clamped;
  }
  if (updSum > pool && updSum > 0) {
    const s = pool / updSum;
    for (const k of GROUP_KEYS) {
      if (cleanUpd[k] !== undefined) cleanUpd[k] = (cleanUpd[k] ?? 0) * s;
    }
    updSum = pool;
  }

  const peers = GROUP_KEYS.filter((k) => cleanUpd[k] === undefined && !pinned.has(k));
  let peerSum = 0;
  for (const k of peers) peerSum += base[k];

  const out: Record<WeightGroupKey, number> = { ...base, ...cleanUpd };
  const rem = Math.max(0, pool - updSum);

  if (!autoBalance) {
    if (peerSum > rem && peerSum > 1e-9) {
      const factor = rem / peerSum;
      for (const k of peers) out[k] = base[k] * factor;
    }
  } else if (peers.length > 0) {
    if (peerSum > 1e-9) {
      const factor = rem / peerSum;
      for (const k of peers) out[k] = base[k] * factor;
    } else {
      const even = rem / peers.length;
      for (const k of peers) out[k] = even;
    }
  }

  const total = out.margin + out.risk + out.tempo;
  if (total > BUDGET) {
    const candidates = peers.length ? peers : (Object.keys(cleanUpd) as WeightGroupKey[]);
    const top = candidates.sort((a, b) => out[b] - out[a])[0];
    if (top) out[top] = Math.max(0, out[top] - (total - BUDGET));
  }
  return out;
}

function sameWeights(a: Record<WeightGroupKey, number>, b: Record<WeightGroupKey, number>): boolean {
  return GROUP_KEYS.every((k) => Math.abs((a[k] ?? 0) - (b[k] ?? 0)) < 1e-6);
}

export function ProfilePanel({ view }: { view: ConsoleView }) {
  const { run, busy } = useActions();
  const e = view.snapshot?.engine;
  const p = view.snapshot?.portfolio;
  const offline = view.conn !== "open";

  const [mode, setMode] = useState<"weights" | "values">("weights");
  const [autoBalance, setAutoBalance] = useState(true);
  const [locked, setLocked] = useState<Set<WeightGroupKey>>(() => new Set());
  const [pts, setPts] = useState<Record<WeightGroupKey, number>>({
    margin: UNIFORM,
    risk: UNIFORM,
    tempo: UNIFORM,
  });
  const [vals, setVals] = useState<Record<string, number>>({});
  const pendingRef = useRef(false);
  const [pending, setPending] = useState(false);
  const timer = useRef<number | undefined>(undefined);
  const ptsRef = useRef(pts);
  ptsRef.current = pts;
  const lockedRef = useRef(locked);
  lockedRef.current = locked;
  const autoBalanceRef = useRef(autoBalance);
  autoBalanceRef.current = autoBalance;

  const serverWeights = e?.profile_weights;
  const serverProfile = e?.profile;
  /** Only a groups-v1 server understands {margin, risk, tempo} weights and POST /api/profile/preset. */
  const groupsV1 = e?.profile_schema === "groups-v1";
  const weightsLocked = offline || !groupsV1;
  // Last server-confirmed weights (ref, so a failed debounced commit never rolls back to a stale closure).
  const serverWeightsRef = useRef(serverWeights);
  serverWeightsRef.current = serverWeights;
  const rollbackToServer = () => {
    window.clearTimeout(timer.current);
    pendingRef.current = false;
    setPending(false);
    setPts(normalizeServerWeights(serverWeightsRef.current) ?? { margin: UNIFORM, risk: UNIFORM, tempo: UNIFORM });
  };

  useEffect(() => {
    if (pendingRef.current) return;
    const norm = normalizeServerWeights(serverWeights);
    if (!norm) return;
    setPts((prev) => (sameWeights(prev, norm) ? prev : norm));
  }, [serverWeights]);

  useEffect(() => {
    if (!serverProfile) return;
    const next: Record<string, number> = {};
    for (const [k, v] of Object.entries(serverProfile)) {
      if (typeof v === "number") next[k] = v;
    }
    setVals(next);
  }, [serverProfile]);

  useEffect(() => () => window.clearTimeout(timer.current), []);

  const scheduleWeightCommit = (nextPts: Record<WeightGroupKey, number>) => {
    ptsRef.current = nextPts;
    pendingRef.current = true;
    setPending(true);
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => {
      void run("profile:weights", "3-slider weights", () =>
        api.setProfileWeights(ptsRef.current, autoBalanceRef.current, [...lockedRef.current]),
      ).then((ok) => {
        pendingRef.current = false;
        setPending(false);
        // Failure (4xx/5xx/unreachable): run() already toasted the server `detail`; snap back to server state.
        if (!ok) rollbackToServer();
      });
    }, COMMIT_DEBOUNCE_MS);
  };

  const onDragGroupWeight = (grp: WeightGroupKey, w: number) => {
    if (weightsLocked) return;
    setPts((prev) => {
      const next = rebalanceGroupWeights(prev, { [grp]: w }, locked, autoBalance);
      scheduleWeightCommit(next);
      return next;
    });
  };

  const applyFocusPreset = (weights: Record<WeightGroupKey, number>) => {
    if (weightsLocked) return;
    setLocked(new Set());
    setAutoBalance(true);
    setPts(weights);
    scheduleWeightCommit(weights);
  };

  const togglePin = (grp: WeightGroupKey) => {
    setLocked((prev) => {
      if (prev.has(grp)) {
        const next = new Set(prev);
        next.delete(grp);
        return next;
      }
      // In a 3-slider zero-sum budget, pinning 1 slider keeps the other 2 trading 1-for-1 cleanly.
      return autoBalance ? new Set([grp]) : new Set([...prev, grp]);
    });
  };

  const onDragValue = (field: string, val: number) => {
    setVals((prev) => ({ ...prev, [field]: val }));
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => {
      void run(`profile:${field}`, `${field} = ${val}`, () => api.setProfile({ [field]: val } as ProfileUpdates));
    }, COMMIT_DEBOUNCE_MS);
  };

  const toggleNullable = (field: string, spec: FieldSpec, on: boolean) => {
    void run(`profile:${field}`, `${field} ${on ? "on" : "off"}`, () =>
      api.setProfile({ [field]: on ? (spec.onDefault ?? spec.min) : null } as ProfileUpdates),
    );
  };

  if (!e) return <p className="muted panel-pad">Waiting for the first engine snapshot…</p>;

  const prof = e.profile ?? {};
  const activePreset = (e.strategy_profile ?? "balanced") as "balanced" | "active" | "patient";
  const rows = Object.entries(FIELD_SPEC).filter(([k]) => k in prof);
  const allocated = pts.margin + pts.risk + pts.tempo;
  const free = Math.max(0, BUDGET - allocated);
  const liveMarginUsedPct = p && p.equity > 0 ? (p.initial_margin_used / p.equity) * 100 : null;

  return (
    <div className="panel-pad prof-panel">
      <div className="prof-toolbar">
        <div className="prof-seg" role="group" aria-label="Base strategy profile preset">
          {(["balanced", "active", "patient"] as const).map((preset) => (
            <button
              key={preset}
              type="button"
              className="prof-pill"
              aria-pressed={activePreset === preset}
              disabled={weightsLocked || busy.has("profile:preset")}
              title={!groupsV1 ? "Requires the updated backend (profile_schema groups-v1)" : undefined}
              onClick={() => void run("profile:preset", `Preset → ${preset}`, () => api.setProfilePreset(preset))}
            >
              {preset}
            </button>
          ))}
        </div>

        <div className="prof-seg" role="group" aria-label="Slider mode">
          <button
            type="button"
            className="prof-pill"
            aria-pressed={mode === "weights"}
            onClick={() => setMode("weights")}
          >
            3-Slider Weights
          </button>
          <button
            type="button"
            className="prof-pill"
            aria-pressed={mode === "values"}
            onClick={() => setMode("values")}
          >
            Technical Overrides
          </button>
        </div>

        {mode === "weights" ? (
          <button
            type="button"
            className="prof-pill"
            aria-pressed={autoBalance}
            disabled={weightsLocked}
            onClick={() => setAutoBalance((v) => !v)}
            title="When enabled, unlocked sliders automatically redistribute points so total stays at 100.0 pts"
          >
            {autoBalance ? "Auto-Balance: ON" : "Slack Mode"}
          </button>
        ) : null}
      </div>

      {!groupsV1 ? (
        <div className="prof-schema-banner" role="status">
          <strong>Read-only:</strong> Server runs an older weight engine — update/restart the backend to adjust
          Margin/Risk/Tempo.
          <span className="muted small">
            {" "}
            (snapshot reports {e.profile_schema ? `schema “${e.profile_schema}”` : "no profile_schema"}
            {serverWeights ? ` · ${Object.keys(serverWeights).length} weight keys` : " · no weights"}; presets, focus
            splits and the 3 sliders are locked.)
          </span>
        </div>
      ) : null}

      {mode === "weights" ? (
        <>
          <div className="prof-presets-row">
            <span className="muted small">Focus splits:</span>
            {FOCUS_PRESETS.map((fp) => (
              <button
                key={fp.id}
                type="button"
                className="prof-chip"
                disabled={weightsLocked}
                onClick={() => applyFocusPreset(fp.weights)}
              >
                {fp.label}
              </button>
            ))}
          </div>

          <div
            className="prof-budget"
            data-free={free > 0.05 || undefined}
            data-pending={pending || undefined}
            aria-live="polite"
          >
            <div className="prof-budget-top">
              <div>
                <span className="mono num">{allocated.toFixed(1)}</span> / 100 pts
                <span className="prof-budget-note">
                  {" · "}neutral = 33.3 pts each (×1.0)
                  {locked.size > 0 ? ` · ${[...locked].join(", ")} pinned` : ""}
                  {free > 0.05 ? ` · ${free.toFixed(1)} pts free` : ""}
                </span>
              </div>
              {liveMarginUsedPct !== null ? (
                <span className="mono small muted">Live Margin Used: {liveMarginUsedPct.toFixed(1)}%</span>
              ) : null}
            </div>
            <div className="prof-split-bar" aria-hidden="true">
              <span style={{ width: `${pts.margin}%`, background: "var(--w-margin)" }} />
              <span style={{ width: `${pts.risk}%`, background: "var(--w-risk)" }} />
              <span style={{ width: `${pts.tempo}%`, background: "var(--w-tempo)" }} />
            </div>
          </div>

          <div className="prof-macro-grid">
            {WEIGHT_GROUPS.map((grp) => {
              const w = pts[grp.key] ?? UNIFORM;
              const isPinned = locked.has(grp.key);
              const pinnedOthers = [...locked]
                .filter((x) => x !== grp.key)
                .reduce((acc, x) => acc + (pts[x] ?? UNIFORM), 0);
              const maxDrag = Math.max(0, BUDGET - pinnedOthers);
              const factor = w / UNIFORM;
              const shifted = Math.abs(factor - 1) > 0.015;
              const sliderOff = weightsLocked || isPinned;
              const step = (d: number) => onDragGroupWeight(grp.key, Math.max(0, Math.min(maxDrag, Math.round(w) + d)));

              return (
                <div
                  key={grp.key}
                  className="prof-macro-card"
                  data-pinned={isPinned || undefined}
                  style={cssVars({ "--prof-color": grp.accent })}
                >
                  <div className="prof-macro-head">
                    <div>
                      <div className="prof-macro-title">{grp.title}</div>
                      <div className="muted small">{grp.subtitle}</div>
                    </div>
                    <div className="prof-macro-right">
                      <button
                        type="button"
                        className="prof-pin"
                        aria-pressed={isPinned}
                        disabled={weightsLocked}
                        title={
                          isPinned
                            ? "Unlock: let this slider move again when others change"
                            : "Lock this slider at its current share while you adjust the others"
                        }
                        onClick={() => togglePin(grp.key)}
                      >
                        {isPinned ? <IconLock size={13} /> : <IconUnlock size={13} />}
                        <span>{isPinned ? "Locked" : "Lock"}</span>
                      </button>
                      <span className="prof-pts" data-shifted={shifted || undefined}>
                        {w.toFixed(1)} pts{" "}
                        <small
                          className="muted"
                          title="Influence factor vs neutral (33.3 pts = weight ×1.00). Not the technical size multiplier."
                        >
                          weight ×{factor.toFixed(2)}
                        </small>
                      </span>
                    </div>
                  </div>

                  <div className="prof-slider-row">
                    <button
                      type="button"
                      className="prof-step"
                      aria-label={`${grp.title}: minus 1 point`}
                      disabled={sliderOff || w <= 0.05}
                      onClick={() => step(-1)}
                    >
                      −1
                    </button>
                    <input
                      type="range"
                      className="prof-slider prof-slider-weight"
                      style={cssVars({ "--prof-fill": `${Math.min(100, Math.max(0, w))}%` })}
                      min={0}
                      max={100}
                      step={0.5}
                      value={w}
                      disabled={sliderOff}
                      aria-label={`${grp.title} weight`}
                      aria-valuetext={`${w.toFixed(1)} points`}
                      onChange={(ev) => onDragGroupWeight(grp.key, Math.min(maxDrag, Number(ev.currentTarget.value)))}
                    />
                    <button
                      type="button"
                      className="prof-step"
                      aria-label={`${grp.title}: plus 1 point`}
                      disabled={sliderOff || w >= maxDrag - 0.05}
                      onClick={() => step(1)}
                    >
                      +1
                    </button>
                  </div>

                  <div className="prof-macro-metrics">
                    {grp.metrics.map((m) => {
                      const spec = FIELD_SPEC[m.field];
                      if (!spec) return null;
                      const rawBase = prof[m.field];
                      const baseNum = typeof rawBase === "number" ? rawBase : spec.neutral;
                      const eff = effValue(spec, baseNum, w);
                      const metricShifted = eff !== null && Math.abs(eff - baseNum) > 1e-4;
                      return (
                        <div
                          key={m.field}
                          className="prof-metric-pill"
                          data-shifted={metricShifted || undefined}
                          title={
                            metricShifted
                              ? `${m.label}: base ${m.format(baseNum)} → effective ${m.format(eff)}`
                              : `${m.label}: ${m.format(baseNum)} (unchanged at this weight)`
                          }
                        >
                          <span className="muted">{m.label}:</span>{" "}
                          {metricShifted ? (
                            <span className="mono">
                              <span className="prof-base">{m.format(baseNum)}</span> → <strong>{m.format(eff)}</strong>
                            </span>
                          ) : (
                            <span className="mono prof-same">{m.format(baseNum)}</span>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </div>
              );
            })}
          </div>

          <div className="prof-actions">
            <button
              type="button"
              className="btn btn-ghost"
              disabled={weightsLocked || busy.has("profile:weights-reset")}
              onClick={() => {
                setLocked(new Set());
                window.clearTimeout(timer.current);
                setPts({ margin: UNIFORM, risk: UNIFORM, tempo: UNIFORM });
                void run("profile:weights-reset", "Weights reset to 33.3 / 33.3 / 33.3", () =>
                  api.resetProfileWeights(),
                ).then((ok) => {
                  if (!ok) rollbackToServer();
                });
              }}
            >
              Reset 3 Sliders (33.3 pts each)
            </button>
          </div>
        </>
      ) : rows.length ? (
        <>
          <div className="table-scroll">
            <table className="table prof-table">
              <thead>
                <tr>
                  <th scope="col">Parameter</th>
                  <th scope="col">Technical Value</th>
                  <th scope="col" className="r">
                    Base → Effective
                  </th>
                </tr>
              </thead>
              <tbody>
                {rows.map(([k, spec]) => {
                  const baseVal = prof[k];
                  const baseNum = typeof baseVal === "number" ? baseVal : null;
                  const w = pts[spec.group] ?? UNIFORM;
                  const eff = effValue(spec, baseNum, w);
                  const shifted = baseNum !== null && eff !== null && Math.abs(eff - baseNum) > 1e-4;
                  const curVal = vals[k] ?? baseNum ?? spec.neutral;
                  const valPct = ((curVal - spec.min) / Math.max(1e-9, spec.max - spec.min)) * 100;

                  return (
                    <tr key={k}>
                      <th scope="row">
                        {spec.label} <span className="muted mono small">{k}</span>
                      </th>
                      <td className="prof-adj">
                        <div className="prof-adj-inner">
                          {spec.nullable ? (
                            <button
                              type="button"
                              className="prof-onoff"
                              role="switch"
                              aria-checked={baseNum !== null}
                              disabled={offline || busy.has(`profile:${k}`)}
                              onClick={() => toggleNullable(k, spec, baseNum === null)}
                            >
                              {baseNum === null ? "off" : "on"}
                            </button>
                          ) : null}
                          <input
                            type="range"
                            className="prof-slider"
                            style={cssVars({ "--prof-fill": `${Math.min(100, Math.max(0, valPct))}%` })}
                            min={spec.min}
                            max={spec.max}
                            step={spec.step}
                            value={curVal}
                            disabled={offline || baseNum === null}
                            aria-label={`${spec.label} (${k}) value`}
                            onChange={(ev) => onDragValue(k, Number(ev.currentTarget.value))}
                          />
                          <span className="prof-pts">{baseNum === null ? "off" : fmt(curVal)}</span>
                        </div>
                      </td>
                      <td className="num r prof-val" data-shifted={shifted || undefined}>
                        {shifted ? (
                          <>
                            {fmt(baseNum)}
                            <span className="prof-arrow" aria-hidden="true">
                              {" → "}
                            </span>
                            <span className="prof-eff">{fmt(eff)}</span>
                          </>
                        ) : (
                          <span className="prof-same" title="Effective value equals the base value at the current weights">
                            {fmt(baseNum)}
                          </span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <div className="prof-actions">
            <button
              type="button"
              className="btn btn-ghost"
              disabled={offline || busy.has("profile:reset")}
              onClick={() => void run("profile:reset", "Profile reset to preset", () => api.resetProfile())}
            >
              Reset technical overrides
            </button>
          </div>
        </>
      ) : (
        <p className="muted small">This backend does not report profile parameters.</p>
      )}
    </div>
  );
}

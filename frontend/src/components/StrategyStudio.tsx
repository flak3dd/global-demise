import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, api, createPublicArmClient } from "../api/client";
import type {
  PublicLeaderboardResponse,
  ShadowSleeveView,
  StrategyBacktestResponse,
  StrategySchemaBundle,
  StrategySummaryItem,
  StrategyValidateResponse,
} from "../api/types";
import { fmtNum, fmtSignedPctDirect } from "../lib/format";
import { useActions } from "../state/actions";
import type { ConsoleView } from "../state/store";
import { EmptyState, Panel, Skeleton } from "./Panel";
import { ScrollX } from "./ScrollX";
import { Section } from "./Section";

type BacktestTier = "10k_cfd" | "10k_cme" | "250k_cme_whole";
type RefTab = "features" | "bounds" | "guards";

const TIER_PRESETS: Record<
  BacktestTier,
  { label: string; starting_equity: number; margin_model: "cfd" | "cme"; fractional: boolean; hint: string }
> = {
  "10k_cfd": {
    label: "$10k CFD (Fractional)",
    starting_equity: 10_000,
    margin_model: "cfd",
    fractional: true,
    hint: "Fractional CFD margin (5% Gold / 10% others), 5× portfolio leverage cap, 2× MCO buffer",
  },
  "10k_cme": {
    label: "$10k CME (Fractional)",
    starting_equity: 10_000,
    margin_model: "cme",
    fractional: true,
    hint: "Continuous signal benchmark with CME friction & T-bill collateral yield",
  },
  "250k_cme_whole": {
    label: "$250k CME (Whole Lots)",
    starting_equity: 250_000,
    margin_model: "cme",
    fractional: false,
    hint: "Institutional whole-contract CME/CBOT execution with OOSGate calibration",
  },
};

const STARTER_MANIFEST_YAML = `schema_version: msa.strategy.v1
id: custom_strategy_draft
name: Custom Strategy Draft
version: "0.1.0"
author: studio-author
description: Declarative strategy draft authored in Strategy Studio (zero engine code access).
universe: [CL, NG, GC, SI, HG, ZC, ZS, ZW]

hypotheses:
  H5: true
  H6: true
  H1: true
  H2a: true
  H2a-S: true
  H4a: true
  H3: true

direction_model:
  enabled: true
  carry_weight: 0.50
  trend_weight: 0.50
  deadband: 0.00
  entry_threshold: 0.06
  rebalance_band: 0.25

fear_sizing:
  fear_kappa: 0.50
  fear_floor: 0.35
  regime_mult:
    calm: 1.00
    anxiety: 0.90
    euphoria: 0.50
    panic: 0.35

world_risk:
  mode: velocity_surprise
  conflict_weight: 0.15
  adverse_cut_mult: 0.50
  adverse_window_days: 5
  whole_lot_safe_adverse: true
  relief_decay_mult: 0.50
  require_explicit_match_for_shock: true

risk_envelope:
  base_preset: balanced
  size_mult: 1.00
  risk_mult: 1.00
  h3_min_urgency: 0.65
  dir_k_stop: 4.00
  tactical_horizon_mult: 1.25
  tactical_k_stop_mult: 1.20
  tactical_target_r: 2.50
  trail_atr_mult: 2.00
  trim_frac: 0.08
  trim_max_cum: 0.25
  max_margin_frac: 0.40
  tactical_reserve_frac: 0.10
  max_gap_loss_frac: 0.020
  tactical_risk_cap_mult: 1.00
  min_lot_frac: 0.60
  hold_frac: 0.50

tactical_rules:
  - id: H3_GEO_OPPOSED
    enabled: true
    description: Tier-1 explicit geopolitical escalation opposing core trend
    when: >-
      cluster.present
      and cluster.channel == 'GEOPOLITICAL'
      and cluster.tier1
      and cluster.explicit_match
      and cluster.urgency >= 0.80
      and not cluster.retracted
      and not cluster.rumor_only
      and cluster.age_hours <= 24.0
      and (direction * cluster.side) < -0.05
    action: FOLLOW_CLUSTER_SIDE
    contract: held
    risk_frac: 0.0030
    stop_atr_source: atr_1h
    k_stop: 2.5
    target_r: 2.0
    horizon_days: 4.0
    cooldown_days: 5.0
    require_post_shock_hold: true
`;

const PUBLIC_ARM_URL_KEY = "msa.publicArmUrl";
const PUBLIC_ARM_KEY = "msa.publicArmApiKey";

function fmtOptNum(v: number | null | undefined, digits = 2, suffix = ""): string {
  if (typeof v !== "number" || !Number.isFinite(v)) return "—";
  return `${fmtNum(v, digits)}${suffix}`;
}

export function StrategyStudio({ view }: { view: ConsoleView }) {
  const { run, busy } = useActions();
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  // Catalog + schema from /api/strategies*
  const [schema, setSchema] = useState<StrategySchemaBundle | null>(null);
  const [catalog, setCatalog] = useState<StrategySummaryItem[]>([]);
  const [catalogLoading, setCatalogLoading] = useState(true);
  const [catalogErr, setCatalogErr] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);

  // Editor state
  const [yamlText, setYamlText] = useState<string>(STARTER_MANIFEST_YAML);
  const [editorDirty, setEditorDirty] = useState(false);

  // Validation / Backtest / Shadow deploy results
  const [validating, setValidating] = useState(false);
  const [validation, setValidation] = useState<StrategyValidateResponse | null>(null);
  const [validationErr, setValidationErr] = useState<string | null>(null);

  const [tier, setTier] = useState<BacktestTier>("10k_cfd");
  const [walkForward, setWalkForward] = useState(false);
  const [btRunning, setBtRunning] = useState(false);
  const [btResult, setBtResult] = useState<StrategyBacktestResponse | null>(null);
  const [btErr, setBtErr] = useState<string | null>(null);

  const [riskScale, setRiskScale] = useState(1.0);
  const [deployMsg, setDeployMsg] = useState<string | null>(null);
  const [deployErr, setDeployErr] = useState<string | null>(null);

  // Reference drawer tabs
  const [refTab, setRefTab] = useState<RefTab>("features");
  const [featureQuery, setFeatureQuery] = useState("");

  // Live shadow sleeves (prefer snapshot stream + explicit refresh)
  const [fetchedSleeves, setFetchedSleeves] = useState<ShadowSleeveView[] | null>(null);

  // Optional remote Public Strategy Arm bridge
  const [showPublicArm, setShowPublicArm] = useState(false);
  const [publicArmUrl, setPublicArmUrl] = useState<string>(() => {
    try {
      return localStorage.getItem(PUBLIC_ARM_URL_KEY) ?? "http://127.0.0.1:8010";
    } catch {
      return "http://127.0.0.1:8010";
    }
  });
  const [publicArmKey, setPublicArmKey] = useState<string>(() => {
    try {
      return localStorage.getItem(PUBLIC_ARM_KEY) ?? "";
    } catch {
      return "";
    }
  });
  const [pubLeaderboard, setPubLeaderboard] = useState<PublicLeaderboardResponse | null>(null);
  const [pubStatus, setPubStatus] = useState<string | null>(null);
  const [pubErr, setPubErr] = useState<string | null>(null);
  const [pubBusy, setPubBusy] = useState(false);

  const loadStrategyYaml = useCallback(async (id: string) => {
    setValidation(null);
    setValidationErr(null);
    setBtResult(null);
    setBtErr(null);
    setDeployMsg(null);
    setDeployErr(null);
    try {
      const detail = await api.strategyDetail(id);
      setSelectedId(id);
      setYamlText(detail.manifest_yaml);
      setEditorDirty(false);
      setValidation({
        ok: true,
        strategy_id: detail.id,
        strategy_hash: detail.strategy_hash,
        manifest: detail.manifest,
        compiled_profile: detail.compiled_profile,
        hypotheses: detail.hypotheses,
        tactical_rules: detail.tactical_rules,
      });
    } catch (err) {
      setValidationErr(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const refreshSleeves = useCallback(async () => {
    try {
      const res = await api.sleeves();
      setFetchedSleeves(res.sleeves);
    } catch {
      /* ignore if stream is offline */
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    setCatalogLoading(true);
    Promise.all([api.strategySchema(), api.strategies(), api.sleeves().catch(() => null)])
      .then(([schemaRes, listRes, sleevesRes]) => {
        if (cancelled) return;
        setSchema(schemaRes);
        setCatalog(listRes.strategies);
        setCatalogErr(null);
        if (sleevesRes) setFetchedSleeves(sleevesRes.sleeves);
        const first =
          listRes.strategies.find((s) => s.id === "world_risk_v2_catalyst") ?? listRes.strategies[0];
        if (first) {
          void loadStrategyYaml(first.id);
        }
      })
      .catch((err) => {
        if (cancelled) return;
        setCatalogErr(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (!cancelled) setCatalogLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [loadStrategyYaml]);

  // Combine streamed sleeves from WebSocket snapshot with refreshed sleeves
  const manifestSleeves = useMemo<ShadowSleeveView[]>(() => {
    const snapSleeves = view.snapshot?.engine.shadow_sleeves as ShadowSleeveView[] | undefined;
    const raw = snapSleeves && snapSleeves.length > 0 ? snapSleeves : fetchedSleeves ?? [];
    return raw.filter((s) => {
      const meta = s.metadata as Record<string, unknown> | undefined;
      return meta?.source === "strategy_manifest" || Boolean(s.strategy_runtime);
    });
  }, [view.snapshot?.engine.shadow_sleeves, fetchedSleeves]);

  const handleValidate = async () => {
    setValidating(true);
    setValidationErr(null);
    setDeployMsg(null);
    setDeployErr(null);
    try {
      const res = await api.validateStrategy(yamlText, "auto");
      setValidation(res);
    } catch (err) {
      setValidation(null);
      setValidationErr(err instanceof ApiError ? `HTTP ${err.status}: ${err.message}` : String(err));
    } finally {
      setValidating(false);
    }
  };

  const handleBacktest = async () => {
    setBtRunning(true);
    setBtErr(null);
    const preset = TIER_PRESETS[tier];
    try {
      const res = await api.backtestStrategy({
        manifest: yamlText,
        format: "auto",
        starting_equity: preset.starting_equity,
        margin_model: preset.margin_model,
        fractional: preset.fractional,
        walk_forward: walkForward,
        n_folds: 5,
      });
      setBtResult(res);
    } catch (err) {
      setBtResult(null);
      setBtErr(err instanceof ApiError ? `HTTP ${err.status}: ${err.message}` : String(err));
    } finally {
      setBtRunning(false);
    }
  };

  const handleMountShadow = () => {
    setDeployMsg(null);
    setDeployErr(null);
    void run("studio:shadow", "Mount strategy to isolated shadow sleeve", async () => {
      try {
        const res = await api.deployStrategyShadow(yamlText, riskScale, "auto");
        setDeployMsg(
          `Mounted ${res.strategy_id} (${res.strategy_hash.slice(0, 10)}) → isolated shadow sleeve ${res.sleeve_id} ($0 live capital)`,
        );
        await refreshSleeves();
        return { ok: true, message: `Shadow sleeve ${res.sleeve_id} active` };
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        setDeployErr(msg);
        throw err;
      }
    });
  };

  const handleRetireSleeve = (sleeveId: string) => {
    void run(`studio:retire:${sleeveId}`, `Retire shadow sleeve ${sleeveId}`, async () => {
      await api.retireSleeve(sleeveId, "studio_retire");
      await refreshSleeves();
      return { ok: true, message: `Retired ${sleeveId}` };
    });
  };

  const handleNewDraft = () => {
    const suffix = Math.floor(Date.now() / 1000)
      .toString(36)
      .slice(-4);
    setSelectedId(null);
    setYamlText(STARTER_MANIFEST_YAML.replace("custom_strategy_draft", `custom_draft_${suffix}`));
    setEditorDirty(true);
    setValidation(null);
    setValidationErr(null);
    setBtResult(null);
    setBtErr(null);
    setDeployMsg(null);
    setDeployErr(null);
  };

  const insertFeatureAtCursor = (featureName: string) => {
    const el = textareaRef.current;
    if (!el) {
      setYamlText((prev) => `${prev}\n# ${featureName}`);
      setEditorDirty(true);
      return;
    }
    const start = el.selectionStart ?? yamlText.length;
    const end = el.selectionEnd ?? yamlText.length;
    const next = yamlText.slice(0, start) + featureName + yamlText.slice(end);
    setYamlText(next);
    setEditorDirty(true);
    requestAnimationFrame(() => {
      el.focus();
      const pos = start + featureName.length;
      el.setSelectionRange(pos, pos);
    });
  };

  const savePublicArmPrefs = (url: string, key: string) => {
    setPublicArmUrl(url);
    setPublicArmKey(key);
    try {
      localStorage.setItem(PUBLIC_ARM_URL_KEY, url);
      if (key) localStorage.setItem(PUBLIC_ARM_KEY, key);
      else localStorage.removeItem(PUBLIC_ARM_KEY);
    } catch {
      /* ignore */
    }
  };

  const fetchPublicLeaderboard = async () => {
    setPubBusy(true);
    setPubErr(null);
    setPubStatus(null);
    try {
      const client = createPublicArmClient(publicArmUrl, publicArmKey);
      const lb = await client.leaderboard();
      setPubLeaderboard(lb);
      setPubStatus(
        `Connected · ${lb.count} public strategies · shadow bridge: ${lb.bridge_status} · sanitized (${lb.sanitized ? "0 USD leaked" : "raw"})`,
      );
    } catch (err) {
      setPubErr(err instanceof Error ? err.message : String(err));
    } finally {
      setPubBusy(false);
    }
  };

  const publishToPublicArm = async () => {
    setPubBusy(true);
    setPubErr(null);
    setPubStatus(null);
    try {
      const client = createPublicArmClient(publicArmUrl, publicArmKey);
      const res = await client.publish(yamlText, "Published from Strategy Studio");
      const sid = String((res.strategy as { strategy_id?: string })?.strategy_id ?? "");
      setPubStatus(`Published '${sid}' to Public Arm (${publicArmUrl})`);
      await fetchPublicLeaderboard();
    } catch (err) {
      setPubErr(err instanceof Error ? err.message : String(err));
    } finally {
      setPubBusy(false);
    }
  };

  const filteredFeatures = useMemo(() => {
    if (!schema) return [];
    const q = featureQuery.trim().toLowerCase();
    const entries = Object.entries(schema.feature_dictionary);
    if (!q) return entries;
    return entries.filter(
      ([k, meta]) =>
        k.toLowerCase().includes(q) || meta.description.toLowerCase().includes(q) || meta.type.toLowerCase().includes(q),
    );
  }, [schema, featureQuery]);

  const lineCount = useMemo(() => yamlText.split("\n").length, [yamlText]);
  const deploying = busy.has("studio:shadow");

  return (
    <div className="studio-root">
      {/* Section 1: Strategy Library + Editor + Schema Guardrails */}
      <Section
        id="st-editor"
        title="Declarative Strategy Editor & Sandbox Compiler"
        defaultOpen
        summary={
          validation
            ? `${validation.strategy_id} · ${validation.strategy_hash.slice(0, 10)} · ${validation.tactical_rules.length} tactical rule${validation.tactical_rules.length === 1 ? "" : "s"}`
            : `${catalog.length} bundled manifests · AST sandboxed · zero engine code`
        }
        tone={validationErr ? "bad" : validation ? "ok" : "muted"}
      >
        {/* Strategy library strip */}
        <Panel
          id="studio-library"
          title="Strategy Manifests"
          scope="portfolio"
          meta={
            <div className="studio-head-actions">
              <span className="lbadge lbadge-shadow">Schema {schema?.schema_version ?? "msa.strategy.v1"}</span>
              <button type="button" className="btn btn-ghost btn-xs" onClick={handleNewDraft}>
                + New Draft
              </button>
              <button
                type="button"
                className="btn btn-ghost btn-xs"
                aria-expanded={showPublicArm}
                onClick={() => setShowPublicArm((v) => !v)}
              >
                {showPublicArm ? "Hide Public Arm" : "Public Arm Bridge"}
              </button>
            </div>
          }
        >
          <div className="panel-pad">
            {catalogLoading ? (
              <Skeleton lines={2} />
            ) : catalogErr ? (
              <div className="studio-alert studio-alert-err">{catalogErr}</div>
            ) : (
              <div className="studio-cards">
                {catalog.map((item) => {
                  const active = selectedId === item.id;
                  return (
                    <button
                      key={item.id}
                      type="button"
                      className={`studio-card${active ? " is-active" : ""}`}
                      onClick={() => void loadStrategyYaml(item.id)}
                    >
                      <div className="studio-card-top">
                        <span className="studio-card-id mono">{item.id}</span>
                        <span className="badge badge-core">v{item.version}</span>
                      </div>
                      <div className="studio-card-name">{item.name}</div>
                      <div className="studio-card-meta mono">
                        <span>wr:{item.world_risk_mode}</span>
                        <span>·</span>
                        <span>{item.n_tactical_rules} rules</span>
                        <span>·</span>
                        <span>{item.universe.length} mkts</span>
                      </div>
                    </button>
                  );
                })}
              </div>
            )}

            {showPublicArm ? (
              <div className="studio-pub-bar">
                <div className="studio-pub-copy">
                  <span className="kicker">Standalone Public Strategy Arm (Air-Gapped Plane 1)</span>
                  <span className="muted small">
                    Connect to a decoupled <code>python -m macrosentiment.public_arm</code> server (default{" "}
                    <code>:8010</code>) to publish revisions or view the sanitized leaderboard.
                  </span>
                </div>
                <div className="studio-pub-inputs">
                  <input
                    type="url"
                    className="studio-input mono"
                    value={publicArmUrl}
                    onChange={(e) => savePublicArmPrefs(e.target.value, publicArmKey)}
                    placeholder="http://127.0.0.1:8010"
                    aria-label="Public Arm URL"
                  />
                  <input
                    type="password"
                    className="studio-input mono"
                    value={publicArmKey}
                    onChange={(e) => savePublicArmPrefs(publicArmUrl, e.target.value)}
                    placeholder="Author API Key (msa_pub_…)"
                    aria-label="Public Arm API key"
                  />
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    disabled={pubBusy}
                    onClick={() => void fetchPublicLeaderboard()}
                  >
                    Load Leaderboard
                  </button>
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    disabled={pubBusy || !publicArmKey.trim()}
                    onClick={() => void publishToPublicArm()}
                  >
                    Publish Revision
                  </button>
                </div>
                {pubStatus ? <div className="studio-alert studio-alert-ok">{pubStatus}</div> : null}
                {pubErr ? <div className="studio-alert studio-alert-err">{pubErr}</div> : null}
              </div>
            ) : null}
          </div>
        </Panel>

        {/* Two-column workspace: YAML Editor (left) + Feature Dictionary / Guardrails (right) */}
        <div className="studio-grid">
          <Panel
            id="studio-yaml-editor"
            title="Manifest Specification (YAML / JSON)"
            scope="market"
            meta={
              <span className="muted mono small">
                {lineCount} lines{editorDirty ? " · modified" : ""}
              </span>
            }
          >
            <div className="studio-editor-wrap">
              <textarea
                ref={textareaRef}
                className="studio-textarea mono"
                value={yamlText}
                spellCheck={false}
                autoCorrect="off"
                autoCapitalize="off"
                aria-label="Strategy manifest YAML editor"
                onChange={(e) => {
                  setYamlText(e.target.value);
                  setEditorDirty(true);
                }}
                onKeyDown={(e) => {
                  if (e.key === "Tab") {
                    e.preventDefault();
                    const el = e.currentTarget;
                    const start = el.selectionStart;
                    const end = el.selectionEnd;
                    const next = yamlText.slice(0, start) + "  " + yamlText.slice(end);
                    setYamlText(next);
                    setEditorDirty(true);
                    requestAnimationFrame(() => el.setSelectionRange(start + 2, start + 2));
                  }
                }}
              />

              {/* Action bar: Validate, Backtest, Mount Shadow */}
              <div className="studio-actions">
                <div className="studio-action-row">
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    disabled={validating}
                    onClick={() => void handleValidate()}
                  >
                    {validating ? "Compiling…" : "Validate & Compile"}
                  </button>

                  <select
                    className="studio-select mono"
                    value={tier}
                    aria-label="Backtest evaluation tier"
                    title={TIER_PRESETS[tier].hint}
                    onChange={(e) => setTier(e.target.value as BacktestTier)}
                  >
                    {(Object.keys(TIER_PRESETS) as BacktestTier[]).map((t) => (
                      <option key={t} value={t}>
                        {TIER_PRESETS[t].label}
                      </option>
                    ))}
                  </select>

                  <label className="studio-check">
                    <input
                      type="checkbox"
                      checked={walkForward}
                      onChange={(e) => setWalkForward(e.target.checked)}
                    />
                    <span>Purged Walk-Forward</span>
                  </label>

                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    disabled={btRunning}
                    onClick={() => void handleBacktest()}
                  >
                    {btRunning ? "Simulating 5y…" : "Run 5y Backtest"}
                  </button>
                </div>

                <div className="studio-action-row studio-shadow-row">
                  <label className="studio-scale-lbl mono">
                    Shadow Scale: <strong>{riskScale.toFixed(2)}×</strong>
                    <input
                      type="range"
                      min={0.1}
                      max={1.0}
                      step={0.05}
                      value={riskScale}
                      onChange={(e) => setRiskScale(Number(e.target.value))}
                    />
                  </label>
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    disabled={deploying || view.conn !== "open"}
                    title="Mounts into an isolated $0-capital shadow sleeve; live engine is never modified."
                    onClick={handleMountShadow}
                  >
                    {deploying ? "Mounting…" : "Mount to Isolated Shadow Sleeve ($0 Capital)"}
                  </button>
                </div>
              </div>

              {/* Validation & Deploy feedback banners */}
              {validationErr ? (
                <div className="studio-alert studio-alert-err" role="alert">
                  <strong>Manifest Rejected:</strong> {validationErr}
                </div>
              ) : null}

              {validation ? (
                <div className="studio-alert studio-alert-ok">
                  <div className="studio-val-head">
                    <strong>Compiled OK:</strong>{" "}
                    <code className="mono">{validation.strategy_id}</code>{" "}
                    <span className="muted mono">sha256:{validation.strategy_hash.slice(0, 12)}</span>
                  </div>
                  <div className="studio-val-chips">
                    {Object.entries(validation.hypotheses).map(([h, on]) => (
                      <span key={h} className={`badge ${on ? "badge-core" : "lbadge-muted"}`}>
                        {h}:{on ? "ON" : "OFF"}
                      </span>
                    ))}
                    {validation.tactical_rules.map((r) => (
                      <span key={r.id} className="badge badge-tactical" title={`AST nodes: ${r.node_count}`}>
                        RULE:{r.id} ({r.action}, {r.node_count} AST)
                      </span>
                    ))}
                  </div>
                </div>
              ) : null}

              {deployMsg ? <div className="studio-alert studio-alert-ok">{deployMsg}</div> : null}
              {deployErr ? <div className="studio-alert studio-alert-err">{deployErr}</div> : null}
            </div>
          </Panel>

          {/* Right column: Read-Only Feature Dictionary, Hard Bounds, Immutable Engine Guards */}
          <Panel
            id="studio-schema-ref"
            title="Sandbox Contract & Feature Dictionary"
            scope="geo"
            meta={
              <div className="prof-seg" role="tablist" aria-label="Schema reference tabs">
                <button
                  type="button"
                  role="tab"
                  className="prof-pill"
                  aria-selected={refTab === "features"}
                  aria-pressed={refTab === "features"}
                  onClick={() => setRefTab("features")}
                >
                  Features ({schema ? Object.keys(schema.feature_dictionary).length : 0})
                </button>
                <button
                  type="button"
                  role="tab"
                  className="prof-pill"
                  aria-selected={refTab === "bounds"}
                  aria-pressed={refTab === "bounds"}
                  onClick={() => setRefTab("bounds")}
                >
                  Bounds
                </button>
                <button
                  type="button"
                  role="tab"
                  className="prof-pill"
                  aria-selected={refTab === "guards"}
                  aria-pressed={refTab === "guards"}
                  onClick={() => setRefTab("guards")}
                >
                  Guards
                </button>
              </div>
            }
          >
            {!schema ? (
              <div className="panel-pad">
                <Skeleton lines={8} />
              </div>
            ) : refTab === "features" ? (
              <div className="studio-ref-pane">
                <div className="studio-ref-search">
                  <input
                    type="search"
                    className="studio-input mono"
                    placeholder="Filter 46 read-only features (click to insert)…"
                    value={featureQuery}
                    onChange={(e) => setFeatureQuery(e.target.value)}
                  />
                </div>
                <div className="studio-ref-list">
                  {filteredFeatures.map(([fname, meta]) => (
                    <button
                      key={fname}
                      type="button"
                      className="studio-feat-row"
                      title={`Click to insert "${fname}" at cursor`}
                      onClick={() => insertFeatureAtCursor(fname)}
                    >
                      <div className="studio-feat-top">
                        <code className="mono">{fname}</code>
                        <span className="muted mono small">{meta.type}</span>
                      </div>
                      <div className="studio-feat-desc muted">{meta.description}</div>
                    </button>
                  ))}
                </div>
              </div>
            ) : refTab === "bounds" ? (
              <div className="studio-ref-pane">
                <div className="studio-ref-note muted small">
                  Every parameter is hard-clamped by Pydantic before compilation. Out-of-range manifests are rejected
                  with HTTP 422.
                </div>
                <div className="studio-ref-list">
                  {Object.entries(schema.hard_bounds).map(([param, [lo, hi]]) => (
                    <div key={param} className="studio-bound-row mono">
                      <span>{param}</span>
                      <span className="accent-txt">
                        [{lo}, {hi}]
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            ) : (
              <div className="studio-ref-pane">
                <div className="studio-ref-note muted small">
                  These execution invariants live in the private engine plane and cannot be altered or bypassed by any
                  declarative manifest.
                </div>
                <div className="studio-ref-list">
                  {schema.immutable_engine_guards.map((guard) => {
                    const splitIdx = guard.indexOf(" (");
                    const title = splitIdx > 0 ? guard.slice(0, splitIdx) : guard;
                    const desc = splitIdx > 0 ? guard.slice(splitIdx + 2, guard.endsWith(")") ? -1 : undefined) : "";
                    return (
                      <div key={guard} className="studio-guard-row">
                        <div className="mono text-strong">{title}</div>
                        {desc ? <div className="muted small">{desc}</div> : null}
                      </div>
                    );
                  })}
                  <div className="studio-guard-row">
                    <div className="mono text-strong">AST Whitelist & Universe</div>
                    <div className="muted small mono">
                      Funcs: {schema.allowed_functions.join(", ")} · Universe: {schema.allowed_universe.join(", ")}
                    </div>
                  </div>
                </div>
              </div>
            )}
          </Panel>
        </div>
      </Section>

      {/* Section 2: 5-Year Causal Backtest & Walk-Forward Results */}
      <Section
        id="st-backtest"
        title="5-Year Causal Backtest & Purged Walk-Forward"
        defaultOpen
        summary={
          btResult
            ? `${btResult.strategy_id} · Ret ${fmtSignedPctDirect(btResult.result.total_return_pct ?? 0, 2)} · Sharpe ${fmtOptNum(btResult.result.sharpe, 2)} · MaxDD ${fmtOptNum(btResult.result.max_dd_pct, 2, "%")}`
            : btRunning
              ? "Running causal simulation…"
              : "Run a 5y backtest from the editor above"
        }
        tone={btErr ? "bad" : btResult ? "ok" : "muted"}
      >
        <Panel
          id="studio-backtest-panel"
          title="Causal Backtest Attribution"
          scope="market"
          meta={
            btResult ? (
              <span className="muted mono small">
                {btResult.result.dataset ?? "stitched_5y"} · {btResult.result.margin_model?.toUpperCase()} ·{" "}
                {btResult.result.fractional ? "fractional" : "whole lots"} · {btResult.result.n_days ?? 0} days
              </span>
            ) : null
          }
        >
          <div className="panel-pad">
            {btErr ? <div className="studio-alert studio-alert-err">{btErr}</div> : null}
            {btRunning ? (
              <Skeleton lines={4} />
            ) : !btResult ? (
              <EmptyState title="No backtest executed yet">
                Select a manifest or edit rules above, choose an evaluation tier ($10k CFD, $10k CME, or $250k CME
                Whole), and click <strong>Run 5y Backtest</strong>.
              </EmptyState>
            ) : (
              <div className="studio-bt-results">
                <div className="studio-kpi-strip">
                  <div className="studio-kpi">
                    <span className="kicker">Total Return</span>
                    <span
                      className={`studio-kpi-val num ${
                        (btResult.result.total_return_pct ?? 0) >= 0 ? "pos" : "neg"
                      }`}
                    >
                      {fmtSignedPctDirect(btResult.result.total_return_pct ?? 0, 2)}
                    </span>
                  </div>
                  <div className="studio-kpi">
                    <span className="kicker">CAGR</span>
                    <span className="studio-kpi-val num">{fmtOptNum(btResult.result.cagr_pct, 2, "%")}</span>
                  </div>
                  <div className="studio-kpi">
                    <span className="kicker">Sharpe</span>
                    <span className="studio-kpi-val num">{fmtOptNum(btResult.result.sharpe, 2)}</span>
                  </div>
                  <div className="studio-kpi">
                    <span className="kicker">Sortino</span>
                    <span className="studio-kpi-val num">{fmtOptNum(btResult.result.sortino, 2)}</span>
                  </div>
                  <div className="studio-kpi">
                    <span className="kicker">Max DD</span>
                    <span className="studio-kpi-val num neg">{fmtOptNum(btResult.result.max_dd_pct, 2, "%")}</span>
                  </div>
                  <div className="studio-kpi">
                    <span className="kicker">Trades</span>
                    <span className="studio-kpi-val num">{btResult.result.trades ?? 0}</span>
                  </div>
                  <div className="studio-kpi">
                    <span className="kicker">Win Rate</span>
                    <span className="studio-kpi-val num">
                      {typeof btResult.result.win_rate === "number"
                        ? `${fmtNum(btResult.result.win_rate * 100, 1)}%`
                        : "—"}
                    </span>
                  </div>
                  <div className="studio-kpi">
                    <span className="kicker">Profit Factor</span>
                    <span className="studio-kpi-val num">{fmtOptNum(btResult.result.profit_factor, 2)}</span>
                  </div>
                </div>

                {btResult.walk_forward ? (
                  <div className="studio-wf-box">
                    <div className="studio-wf-head">
                      <span className="kicker">Purged Walk-Forward OOS Gate ({btResult.walk_forward.n_folds} folds)</span>
                      <span
                        className={`lbadge ${
                          btResult.walk_forward.oos_gate?.passed ? "lbadge-primary" : "lbadge-muted"
                        }`}
                      >
                        {btResult.walk_forward.oos_gate?.passed ? "OOS GATE PASSED" : "OOS GATE FAILED"}
                      </span>
                      <span className="muted mono small">
                        Median Sharpe {fmtOptNum(btResult.walk_forward.median_test_sharpe, 2)} · Min Sharpe{" "}
                        {fmtOptNum(btResult.walk_forward.min_test_sharpe, 2)}
                      </span>
                    </div>
                    {btResult.walk_forward.folds && btResult.walk_forward.folds.length > 0 ? (
                      <ScrollX label="Walk-forward folds">
                        <table className="studio-tbl mono">
                          <thead>
                            <tr>
                              <th>Fold</th>
                              <th className="r">Test Return</th>
                              <th className="r">Test Sharpe</th>
                              <th className="r">Test Max DD</th>
                              <th className="r">Trades</th>
                            </tr>
                          </thead>
                          <tbody>
                            {btResult.walk_forward.folds.map((f) => (
                              <tr key={f.fold}>
                                <td>Fold {f.fold}</td>
                                <td className={`r ${(f.test_return_pct ?? 0) >= 0 ? "pos" : "neg"}`}>
                                  {fmtSignedPctDirect(f.test_return_pct ?? 0, 2)}
                                </td>
                                <td className="r">{fmtOptNum(f.test_sharpe, 2)}</td>
                                <td className="r neg">{fmtOptNum(f.test_max_dd_pct, 2, "%")}</td>
                                <td className="r">{f.test_trades ?? 0}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </ScrollX>
                    ) : null}
                  </div>
                ) : null}

                {btResult.result.hypotheses && Object.keys(btResult.result.hypotheses).length > 0 ? (
                  <ScrollX label="Hypothesis and rule attribution">
                    <table className="studio-tbl mono">
                      <thead>
                        <tr>
                          <th>Hypothesis / Rule</th>
                          <th className="r">Trades</th>
                          <th className="r">Win Rate</th>
                          <th className="r">Avg R</th>
                        </tr>
                      </thead>
                      <tbody>
                        {Object.entries(btResult.result.hypotheses).map(([hid, stats]) => (
                          <tr key={hid}>
                            <td>
                              <code>{hid}</code>
                            </td>
                            <td className="r">{stats.trades ?? 0}</td>
                            <td className="r">
                              {typeof stats.win_rate === "number" ? `${fmtNum(stats.win_rate * 100, 1)}%` : "—"}
                            </td>
                            <td className="r">{fmtOptNum(stats.avg_r, 2)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </ScrollX>
                ) : null}
              </div>
            )}
          </div>
        </Panel>
      </Section>

      {/* Section 3: Live Isolated Shadow Leaderboard (+ optional Public Arm Sanitized Leaderboard) */}
      <Section
        id="st-leaderboard"
        title="Isolated Shadow Sleeve Leaderboard"
        defaultOpen
        summary={`${manifestSleeves.length} active manifest sleeve${manifestSleeves.length === 1 ? "" : "s"} · $0 live capital`}
      >
        <Panel
          id="studio-shadow-lb"
          title="Live Paper Shadow Sleeves (Declarative Manifests)"
          scope="portfolio"
          meta={
            <button type="button" className="btn btn-ghost btn-xs" onClick={() => void refreshSleeves()}>
              Refresh
            </button>
          }
        >
          <div className="panel-pad">
            {manifestSleeves.length === 0 ? (
              <EmptyState title="No declarative strategy shadow sleeves mounted">
                Click <strong>Mount to Isolated Shadow Sleeve ($0 Capital)</strong> in the editor above to run any
                validated YAML strategy live in parallel alongside the engine without touching live positions.
              </EmptyState>
            ) : (
              <ScrollX label="Isolated manifest shadow sleeves">
                <table className="studio-tbl mono">
                  <thead>
                    <tr>
                      <th>Strategy / Sleeve</th>
                      <th>Status</th>
                      <th>World-Risk</th>
                      <th className="r">Return %</th>
                      <th className="r">Max DD %</th>
                      <th className="r">Trades</th>
                      <th className="r">Tactical</th>
                      <th className="r">Scale</th>
                      <th className="r">Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {manifestSleeves.map((s) => {
                      const rt = s.strategy_runtime;
                      const sid = rt?.strategy_id ?? String(s.metadata?.strategy_id ?? s.label);
                      return (
                        <tr key={s.sleeve_id}>
                          <td>
                            <div className="text-strong">{sid}</div>
                            <div className="muted small">{s.sleeve_id}</div>
                          </td>
                          <td>
                            <span className={`lbadge ${s.status === "active" ? "lbadge-shadow" : "lbadge-muted"}`}>
                              {s.status}
                            </span>
                          </td>
                          <td>{rt?.world_risk_mode ?? "—"}</td>
                          <td className={`r ${s.return_pct >= 0 ? "pos" : "neg"}`}>
                            {fmtSignedPctDirect(s.return_pct, 3)}
                          </td>
                          <td className="r neg">{fmtOptNum(s.max_dd_pct, 3, "%")}</td>
                          <td className="r">{s.trades}</td>
                          <td className="r">
                            {rt ? `${rt.tactical_trades} (${rt.open_tactical.length} open)` : "—"}
                          </td>
                          <td className="r">{fmtOptNum(s.risk_scale ?? 1.0, 2, "×")}</td>
                          <td className="r">
                            {s.status === "active" ? (
                              <button
                                type="button"
                                className="btn btn-ghost btn-xs"
                                disabled={busy.has(`studio:retire:${s.sleeve_id}`)}
                                onClick={() => handleRetireSleeve(s.sleeve_id)}
                              >
                                Retire
                              </button>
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
            )}
          </div>
        </Panel>

        {pubLeaderboard ? (
          <Panel
            id="studio-public-arm-lb"
            title="Public Strategy Arm — Sanitized Leaderboard"
            scope="geo"
            meta={
              <span className="lbadge lbadge-primary">
                Sanitized · $0 Capital · Bridge: {pubLeaderboard.bridge_status}
              </span>
            }
          >
            <div className="panel-pad">
              <ScrollX label="Public Strategy Arm sanitized leaderboard">
                <table className="studio-tbl mono">
                  <thead>
                    <tr>
                      <th>Strategy</th>
                      <th>Author</th>
                      <th>Rev</th>
                      <th>World-Risk</th>
                      <th className="r">5y Sharpe</th>
                      <th className="r">5y CAGR</th>
                      <th className="r">5y Max DD</th>
                      <th className="r">OOS Gate</th>
                      <th className="r">Live Shadow %</th>
                    </tr>
                  </thead>
                  <tbody>
                    {pubLeaderboard.entries.map((row) => (
                      <tr key={row.strategy_id}>
                        <td>
                          <div className="text-strong">{row.strategy_id}</div>
                          <div className="muted small">{row.name}</div>
                        </td>
                        <td>@{row.author_handle}</td>
                        <td>r{row.latest_revision}</td>
                        <td>{row.world_risk_mode}</td>
                        <td className="r">{fmtOptNum(row.backtest?.sharpe, 2)}</td>
                        <td className="r">{fmtOptNum(row.backtest?.cagr_pct, 2, "%")}</td>
                        <td className="r neg">{fmtOptNum(row.backtest?.max_dd_pct, 2, "%")}</td>
                        <td className="r">
                          {row.backtest?.oos_passed === true ? (
                            <span className="pos">PASS</span>
                          ) : row.backtest?.oos_passed === false ? (
                            <span className="neg">FAIL</span>
                          ) : (
                            <span className="muted">—</span>
                          )}
                        </td>
                        <td
                          className={`r ${
                            typeof row.shadow_live?.return_pct === "number"
                              ? row.shadow_live.return_pct >= 0
                                ? "pos"
                                : "neg"
                              : "muted"
                          }`}
                        >
                          {typeof row.shadow_live?.return_pct === "number"
                            ? fmtSignedPctDirect(row.shadow_live.return_pct, 2)
                            : "—"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </ScrollX>
            </div>
          </Panel>
        ) : null}
      </Section>
    </div>
  );
}

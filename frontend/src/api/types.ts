// Wire contract — mirrors backend/src/macrosentiment/api/schemas.py (Spec v3.2 Commodities Edition) 1:1.
// Datetimes arrive over JSON/WebSocket as ISO-8601 UTC strings.

export type EngineStatus = "warming" | "running" | "paused" | "killed" | "stopped";
export type RegimeName = "calm" | "anxiety" | "panic" | "euphoria";
export type PanicKindName = "supply_shock" | "demand_collapse" | "macro_liquidation" | "unclassified";
export type BreakerName = "normal" | "risk_halved" | "halted" | "probation" | "locked";
export type EventLevel = "info" | "warn" | "error" | "trade";
export type SectorName =
  | "energy"
  | "metals"
  | "grains"
  | "livestock"
  | "softs"
  | "equities"
  | "fx"
  | "rates";

export interface EngineView {
  status: EngineStatus;
  mode: "paper" | "live";
  spec_version: string;
  selected_root: string;
  active_roots: string[];
  universe_order?: string[];
  prefer_micro: boolean;
  bar_interval_s: number;
  bars_processed: number;
  market_time: string | null;
  data_fault: boolean;
  feed: string;
  auth_required: boolean;
  n_eff: number;
  declustered_panic_episodes: number;
  trials_count: number;
  provider_health: Record<string, string>;
  /** Strategy profile (MSA_STRATEGY_PROFILE): balanced | active | patient. */
  strategy_profile?: string;
  /** Technical parameter values (preset + value overrides) — untouched by the weight sliders. */
  profile?: Record<string, number | string | null>;
  /** 100-point influence budget per parameter (console weight sliders); uniform split = profile as configured. */
  profile_weights?: Record<string, number>;
  /** What the engine actually trades: technical values blended by the weights (balanced = neutral). */
  profile_effective?: Record<string, number | string | null>;
  /** Weight-engine schema. "groups-v1" ⇒ profile_weights = {margin, risk, tempo} (budget 100) and
   *  POST /api/profile/preset exists. Absent on older servers (18 per-parameter keys or no weights). */
  profile_schema?: string;
  /** Out-of-sample excess-Sharpe promotion gate verdict (enforced in live mode, read-only in paper). */
  oos_gate?: Record<string, unknown> | null;
  /** True when live runs lock out mid-session manual parameter churn (routing edits to shadow sleeves). */
  live_config_locked?: boolean;
  /** Isolated manual & canary shadow paper sleeves running alongside the live book. */
  shadow_sleeves?: Record<string, unknown>[];
  /** Currently active Sentinel canary sleeve (if any). */
  active_canary?: Record<string, unknown> | null;
  /** Active margin/leverage schedule ("cfd" = 5% Gold / 10% others broker margin, "cme" = legacy fixed USD). */
  margin_model?: "cfd" | "cme" | string;
  /** Hard risk-driven portfolio gross-notional leverage ceiling in CFD mode (default 5.0×). */
  cfd_max_portfolio_leverage?: number;
  /** Internal CFD Margin Close-Out buffer: equity / initial_margin >= buffer (default 2.0×, 4× above 50% MCO). */
  cfd_min_mco_buffer?: number;
  /** True for dated futures CFDs (0% overnight swap, roll spread on expiry); False for undated CFDs. */
  cfd_dated?: boolean;
}

export interface RegimeDetailView {
  state: RegimeName;
  active_in_state_min: number;
  pending_target: RegimeName | null;
  pending_elapsed_min: number;
  pending_required_min: number | null;
  panic_episode_id: string;
  euphoria_episode_id: string;
  panic_kind: PanicKindName;
  panic_conflict: boolean;
  h1_eligible: boolean;
  thresholds: Record<string, number>;
}

/** One sentiment input as checked by the backend pre-trade gate (`core/sentiment_gate.py`). */
export interface SignalCheckView {
  status: "ok" | "stale" | "missing" | "n/a";
  value: number | string | null;
  age_min: number | null;
  limit_min: number | null;
  required: boolean;
}

/** Pre-trade expected edge vs execution friction (CME comm+slip or CFD spread+swap+slip). */
export interface EdgeCostView {
  sleeve: string;
  action: "OPEN" | "ADD" | "FLIP" | "REDUCE" | "HOLD" | string;
  root: string;
  regime: string;
  delta_qty: number;
  notional_usd: number;
  expected_edge_usd: number;
  expected_edge_ticks: number;
  expected_edge_bps: number;
  commission_usd: number;
  commission_ticks: number;
  slippage_usd: number;
  slippage_ticks: number;
  total_cost_usd: number;
  total_cost_ticks: number;
  total_cost_bps: number;
  net_edge_usd: number;
  net_edge_ticks: number;
  net_edge_bps: number;
  edge_to_cost_ratio: number | null;
  clears_friction: boolean;
  suppressed: boolean;
  reason: string;
  margin_model?: string;
  spread_usd?: number;
  spread_ticks?: number;
  financing_usd?: number;
  financing_ticks?: number;
}

export interface CommoditySnapshot {
  /** Pre-trade sentiment gate: per-input status; new entries need every required input fresh. */
  signals?: Record<string, SignalCheckView>;
  signals_ok?: boolean;
  signals_blocking?: string[];
  /** Pre-trade edge-vs-cost meter (expected net edge minus commission + slippage ticks). */
  edge_cost?: EdgeCostView | null;
  edge_suppressed_count?: number;
  root: string;
  name: string;
  sector: SectorName;
  asset_class?: string;
  signal_mode?: string;
  exec_symbol: string;
  active_trading: boolean;
  session_open: boolean;
  stale: boolean;
  limit_locked: boolean;
  in_roll_window: boolean;
  event_blackout: boolean;
  active_event: string | null;

  held_contract: string;
  second_contract: string;
  third_contract: string;
  roll_date: string;
  days_to_roll: number;
  point_value: number;
  tick: number;
  margin_per_contract: number;
  margin_rate?: number;
  max_leverage?: number;

  close: number;
  panama_close: number;
  change_pct: number;
  f1: number;
  f2: number;
  f3: number;
  roll_yield_ann: number;
  roll_yield_sa: number;
  z_carry: number;
  carry_comp: number;
  trend_comp: number;
  direction: number;

  m_fear: number;
  m_regime: number;
  m_corr: number;
  m_event: number;
  target_contracts: number;
  fractional_target: number;
  held_contracts: number;
  binding_cap: string;
  book_tradeable: boolean;
  h1_tradeable: boolean;
  book_min_equity: number;
  h1_min_equity: number;
  /** Lot units: sizing is in the exec contract (micro when listed). Optional for older backends. */
  full_symbol?: string;
  full_point_value?: number;
  lot_ratio?: number;
  exec_contract?: string;
  fractional_target_full?: number;
  min_equity_one_lot?: number | null;

  iv30_pct: number;
  iv30_standin: boolean;
  iv_term_ratio: number | null;
  rr25: number | null;
  signed_rr25_z: number;
  skew_sign: number;
  cot_mm_net_pct_oi: number | null;
  cot_pct_rank: number | null;
  crack_321_usd: number | null;
  implied_lease: number | null;

  f_slow: number;
  f_fast: number;
  f: number;
  f_tilde: number;
  f_vel: number;
  g_tilde: number;
  news_shock: number;
  /** ΔF the conflict channel added to fear on the latest bar (0 when off / no data). */
  conflict_df: number;
  /** What M_fear would be without the conflict channel. */
  m_fear_ex_conflict: number;
  stretch: number;
  atr_1d: number | null;
  rv_ewma_ann: number;
  vol_fc_ann: number;
  structural_stress: boolean;
  stress_reasons: string[];
  fear_rising: boolean;
  crowded_short: boolean;
  curve_not_breaking: boolean;
  weight_mode: string;
  iv_var_share: number;
  regime: RegimeDetailView;
}

export interface BreakerView {
  state: BreakerName;
  risk_scale: number;
  hwm: number;
  dd_20d: number;
  dd_hwm: number;
  dd_daily: number;
  daily_loss_stop: number;
  daily_stopped: boolean;
  cooldown_until: string | null;
  probation_trades: number;
  halve_dd_20d: number;
  halt_dd_20d: number;
  halve_dd_hwm: number;
  lock_dd_hwm: number;
  probation_clean_trades: number;
  starvation_share: number;
  opportunities_starved: number;
  opportunities_total: number;
}

export interface PositionView {
  id: string;
  root: string;
  exec_symbol: string;
  contract: string;
  sleeve: string;
  hypothesis: string;
  side: string;
  qty: number;
  point_value: number;
  entry_price: number;
  mark_price: number;
  notional_usd: number;
  unrealized_pnl: number;
  stop_price: number;
  target_price: number | null;
  horizon_ts: string | null;
  opened_at: string;
  open_stop_risk_usd: number;
  trimmed_qty: number;
  limit_locked: boolean;
}

export interface RollView {
  ts: string;
  root: string;
  exec_symbol: string;
  from_contract: string;
  to_contract: string;
  qty: number;
  state: string;
  near_exit_price: number;
  far_entry_price: number;
  realized_pnl: number;
  roll_cost_usd: number;
}

export interface LedgerView {
  id: string;
  label: string;
  equity: number;
  return_pct: number;
  max_dd_pct: number;
  trades: number;
  swap_cost?: number;
  spread_cost?: number;
  mco_liquidations?: number;
}

export interface PortfolioView {
  equity: number;
  cash: number;
  starting_equity: number;
  realized_pnl: number;
  unrealized_pnl: number;
  gross_notional: number;
  gross_notional_cap: number;
  initial_margin_used: number;
  tactical_reserve: number;
  margin_free_book: number;
  margin_free_tactical: number;
  excess_margin: number;
  tactical_open_risk: number;
  tactical_open_risk_cap: number;
  cumulative_fees: number;
  cumulative_roll_costs: number;
  cumulative_tbill_interest: number;
  positions: PositionView[];
  rolls: RollView[];
  ledgers: LedgerView[];
  // Manual-intervention telemetry: `operator_flatten` exits are an overlay on the strategy, not evidence about it.
  intervention_rate?: number;
  operator_flatten_trades?: number;
  operator_net_pnl?: number;
  system_net_pnl?: number;
  // Daily utilisation & entry gate-block telemetry.
  realised_vol_ann?: number;
  target_vol_ann?: number;
  vol_utilization_ratio?: number;
  gross_notional_utilization_ratio?: number;
  underutilized?: boolean;
  entry_gate_blocks?: Record<string, number>;
  pre_event_trims?: number;
}

export interface HypothesisView {
  id: string;
  name: string;
  action: string;
  track: string;
  description: string;
  enabled: boolean;
  implemented: boolean;
  research_only: boolean;
}

export interface NewsItemView {
  item_id: string;
  source: string;
  tier1: boolean;
  publish_ts: string;
  headline: string;
  channel: string;
  commodities: string[];
  fear_pressure: Record<string, number>;
  price_direction: Record<string, number>;
  urgency: number;
  is_rumor: boolean;
  is_retraction: boolean;
  cluster_id: string;
  /** Original article link when the wire provides one ("" otherwise). */
  url?: string;
  /** CFR conflict slugs whose actors the headline names (World tab). */
  conflicts?: string[];
}

export interface ClusterView {
  cluster_id: string;
  channel: string;
  commodities: string[];
  urgency: number;
  price_direction: Record<string, number>;
  latest_ts: string;
  retracted: boolean;
  rumor_only: boolean;
}

export interface EventView {
  id: number;
  ts: string;
  kind: string;
  level: EventLevel;
  message: string;
  data: Record<string, unknown>;
}

export interface TradeView {
  id: string;
  root: string;
  exec_symbol: string;
  contract: string;
  sleeve: string;
  hypothesis: string;
  side: string;
  qty: number;
  entry_ts: string;
  exit_ts: string;
  entry_price: number;
  exit_price: number;
  gross_pnl: number;
  fees: number;
  net_pnl: number;
  exit_reason: string;
}

export interface FillView {
  id: number;
  ts: string;
  root: string;
  exec_symbol: string;
  contract: string;
  sleeve: string;
  hypothesis: string;
  side: string;
  qty: number;
  pos_qty_after: number;
  price: number;
  commission: number;
  slippage_pts: number;
  realized_pnl: number;
  reason: string;
}

export interface TickPoint {
  ts: string;
  root: string;
  contract: string;
  price: number;
  volume: number;
  equity: number;
}

export interface BarPoint {
  ts: string;
  root: string;
  contract: string;
  open: number;
  high: number;
  low: number;
  close: number;
  panama_close: number;
  f_tilde: number;
  g_tilde: number;
  f_vel: number;
  iv30_pct: number;
  roll_yield_sa: number;
  direction: number;
  equity: number;
  regime: RegimeName;
  structural_stress: boolean;
}

export interface EquityPoint {
  ts: string;
  equity: number;
  /** Parallel twin-ledger equities at the same mark (`full_v32`, `tbill_cash`, `passive_roll`, ...). */
  ledgers: Record<string, number>;
}

/** Whole-run account equity curve (`GET /api/equity`): daily marks during warm-up, then one per live bar. */
export interface EquityHistory {
  starting_equity: number;
  /** Market time when warm-up replay ended and the streaming paper run began (null while warming). */
  live_since: string | null;
  total_points: number;
  downsampled: boolean;
  ledger_labels: Record<string, string>;
  points: EquityPoint[];
}

export interface StateSnapshot {
  engine: EngineView;
  commodities: Record<string, CommoditySnapshot>;
  breaker: BreakerView;
  portfolio: PortfolioView;
  hypotheses: HypothesisView[];
  news: NewsItemView[];
  clusters: ClusterView[];
  last_bar: BarPoint | null;
  /** GROK World summary incl. the conflict channel's per-market ΔF on fear. */
  world?: WorldSummaryView | null;
  /** GROK outlook for the selected market (analysis; not an order input). */
  outlook?: OutlookView | null;
}

// ---- GROK World: CFR Global Conflict Tracker ⨝ live sentiment + conflict channel ----------------

export interface ConflictNewsView {
  date: string;
  title: string;
  bullets: string[];
  source_names: string[];
  source_urls: string[];
  url: string;
}

export interface ConflictAffectedView {
  root: string;
  name: string;
  weight: number;
  /** +1: escalation pushes price up (supply / haven); -1: demand-side (escalation pushes price down). */
  side: number;
  regime: RegimeName;
  f: number;
  f_tilde: number;
  f_fast: number;
  f_slow: number;
  news_shock: number;
  active_trading: boolean;
  conflict_df: number;
}

export interface ConflictView {
  slug: string;
  name: string;
  url: string;
  region: string;
  types: string[];
  us_impact: string;
  status: string;
  overview_snippet: string;
  date_modified: string | null;
  lat: number | null;
  lon: number | null;
  severity: number;
  severity_parts: Record<string, number>;
  stale: boolean;
  latest_news: ConflictNewsView[];
  exposure: Record<string, number>;
  affected: ConflictAffectedView[];
  worst_regime: RegimeName | null;
  live_wire: NewsItemView[];
  sentiment_note: string;
}

export interface WorldTopView {
  slug: string;
  name: string;
  status: string;
  severity: number;
  roots: string[];
}

export interface ConflictChannelRootView {
  pressure: number;
  worsening: number;
  delta_f: number;
  capped: boolean;
  as_of: string | null;
}

/** Conflict trading channel: capped, point-in-time ΔF added to fear F for exposed markets. */
export interface ConflictChannelView {
  enabled: boolean;
  version: string;
  weight: number;
  cap: number;
  n_observations: number;
  evaluated_at: string;
  roots: Record<string, ConflictChannelRootView>;
}

export interface WorldSummaryView {
  /** False once the conflict channel feeds fear (trading). */
  display_only: boolean;
  model_version: string;
  source: string;
  source_url: string;
  stability: number;
  n_conflicts: number;
  n_worsening: number;
  updated_at: string | null;
  health: string;
  stale: boolean;
  version: number;
  pressure: Record<string, number>;
  top: WorldTopView[];
  channel?: ConflictChannelView | null;
}

export interface StatusChangeView {
  available_ts: string;
  slug: string;
  name: string;
  old_status: string;
  new_status: string;
}

export interface ConflictsResponse {
  summary: WorldSummaryView;
  conflicts: ConflictView[];
  status_changes: StatusChangeView[];
  /** Live wire headlines per market root (tagged with the root or naming an actor of an exposed conflict). */
  headlines: Record<string, NewsItemView[]>;
  n_wire_items: number;
}

export interface DriverView {
  key: string;
  label: string;
  value: number;
}

export interface OutlookHorizonView {
  horizon: string;
  days: number;
  sd_pct: number;
  mid: number;
  lo68: number;
  hi68: number;
  lo95: number;
  hi95: number;
}

export interface ReliabilityBinView {
  bin_lo: number;
  bin_hi: number;
  mean_pred: number;
  obs_freq: number;
  count: number;
}

export interface CalibrationView {
  status: "calibrated" | "insufficient_data" | "stripped_no_skill" | string;
  method: "isotonic" | "platt" | "vol_scaled" | "none" | string;
  probability_trusted: boolean;
  stripped: boolean;
  strip_reason: string;
  n_scored: number;
  raw_brier: number | null;
  calibrated_brier: number | null;
  brier_coin: number;
  brier_climatology: number | null;
  raw_bss_vs_coin: number | null;
  raw_bss_vs_climatology: number | null;
  bss_vs_coin: number | null;
  bss_vs_climatology: number | null;
  base_rate_up: number | null;
  reliability: number | null;
  resolution: number | null;
  uncertainty: number | null;
  ece: number | null;
  vol_scale: number;
  cover68_raw: number | null;
  cover95_raw: number | null;
  cover68_calibrated: number | null;
  cover95_calibrated: number | null;
  reliability_bins: ReliabilityBinView[];
  raw_reliability_bins: ReliabilityBinView[];
}

export interface TrackRecordHorizon {
  horizon: string;
  n: number;
  n_forward: number;
  cover68: number | null;
  cover95: number | null;
  dir_n: number;
  dir_hit: number | null;
  brier?: number | null;
  bss_vs_coin?: number | null;
  bss_vs_climatology?: number | null;
}

export interface TrackRecordView {
  scope: string;
  feed: string;
  pending: number;
  horizons: TrackRecordHorizon[];
  persistent: boolean;
  n_sessions: number;
  since: string | null;
}

export interface OutlookView {
  display_only: boolean;
  root: string;
  model_version: string;
  made_ts: string | null;
  price: number;
  vol_ann_pct: number;
  base_vol_ann_pct: number;
  vol_scale?: number;
  iv_standin: boolean;
  conflict_pressure: number;
  vol_drivers: DriverView[];
  lean: number;
  p_up: number;
  p_up_raw?: number | null;
  p_up_calibrated?: number | null;
  direction_drivers: DriverView[];
  horizons: OutlookHorizonView[];
  track_record: TrackRecordView;
  track_record_all: TrackRecordView;
  calibration?: CalibrationView | null;
}

export interface AlertsStatusResponse {
  enabled: boolean;
  source: string;
  cooldown_s: number;
  roll_alert_days: number;
  enabled_kinds: string[];
  channels: {
    webhooks: { configured: boolean; count: number; targets: string[]; signed: boolean };
    telegram: { configured: boolean; chat: string | null };
    apns: {
      configured: boolean;
      mode: string;
      bundle_id: string;
      sandbox: boolean;
      registered_devices: number;
    };
  };
  stats: { sent: number; failed: number; deduped: number; recent_count: number };
}

export interface AlertTestResponse {
  ok: boolean;
  channels_attempted: number;
  deliveries: { channel: string; target: string; ok: boolean; status_code: number | null; error: string | null }[];
  note: string;
}

export interface PilotStageLimitsView {
  stage: number;
  name: string;
  max_effective_equity_usd: number | null;
  max_contracts_per_root: number | null;
  max_total_open_contracts: number | null;
  allowed_roots: string[] | null;
  max_gross_leverage: number;
  max_daily_loss_stop: number;
  max_hwm_lock_dd: number;
  name_cap_frac: number;
  sector_cap_frac: number;
  allow_live_orders: boolean;
  purpose?: string;
  validates?: string[];
  does_not_validate?: string[];
}

export interface BurnInStatusResponse {
  status: "NOT_STARTED" | "IN_PROGRESS" | "HALTED_PENDING_RCA" | "PASSED" | "FAILED" | string;
  run_id?: string;
  sandbox?: string;
  stage_purpose?: string;
  thresholds_digest?: string;
  sessions_passed?: number;
  sessions_excused?: number;
  sessions_credited?: number;
  sessions_target?: number;
  kill_drills_passed?: number;
  kill_drills_required?: number;
  halts?: number;
  max_halts?: number;
  pending_root_cause?: boolean;
  exit_criteria_met?: boolean;
  pilot_stage?: number;
  pilot_name?: string;
  pilot_purpose?: string;
  thresholds?: Record<string, unknown>;
}

export interface PilotStatusResponse {
  execution_adapter: string;
  is_live: boolean;
  requested_stage: number;
  stage_purpose?: string;
  active_limits: PilotStageLimitsView;
  stage_notes: string[];
  has_uncertain_orders: boolean;
  security_findings: string[];
  burnin?: BurnInStatusResponse;
}

export interface BurnInPreMarketResponse {
  ok: boolean;
  session_date: string;
  realtime_detail?: string;
  fails: string[];
}

export type ServerMessage =
  | { type: "hello"; state: StateSnapshot }
  | {
      type: "tick";
      state: StateSnapshot;
      bars: Record<string, BarPoint>;
      ticks?: Record<string, TickPoint>;
      events: EventView[];
      trades: TradeView[];
      fills?: FillView[];
    }
  | {
      type: "status";
      state: StateSnapshot;
      events: EventView[];
      trades?: TradeView[];
      fills?: FillView[];
    };

export interface HealthResponse {
  ok: boolean;
  version: string;
  spec: string;
  status: EngineStatus;
  mode: "paper";
  feed: string;
  active_roots: string[];
}

export interface ActionResult {
  ok: boolean;
  message: string;
  routed_to_shadow?: boolean;
  sleeve_id?: string | null;
  live_locked?: boolean;
}

/** Partial runtime StrategyProfile adjustment (POST /api/profile): only set fields are applied;
 *  null switches a nullable helper (min_lot_frac / hold_frac) off. Bounds mirror config.PROFILE_BOUNDS. */
export type ProfileUpdates = Partial<Record<string, number | null>>;

// ---- Declarative Strategy Arm & Strategy Studio types -------------------------------------
export interface StrategyFeatureMeta {
  type: string;
  description: string;
}

export interface StrategySchemaBundle {
  schema_version: string;
  json_schema: Record<string, unknown>;
  feature_dictionary: Record<string, StrategyFeatureMeta>;
  hard_bounds: Record<string, [number, number]>;
  allowed_functions: string[];
  allowed_universe: string[];
  immutable_engine_guards: string[];
}

export interface StrategySummaryItem {
  id: string;
  name: string;
  version: string;
  author: string;
  description: string;
  strategy_hash: string;
  universe: string[];
  world_risk_mode: string;
  n_tactical_rules: number;
  file?: string;
}

export interface StrategyListResponse {
  strategies_dir: string;
  count: number;
  strategies: StrategySummaryItem[];
}

export interface StrategyCompiledRuleMeta {
  id: string;
  action: string;
  node_count: number;
}

export interface StrategyDetailResponse extends StrategySummaryItem {
  manifest_yaml: string;
  manifest: Record<string, unknown>;
  compiled_profile: Record<string, unknown>;
  hypotheses: Record<string, boolean>;
  tactical_rules: StrategyCompiledRuleMeta[];
}

export interface StrategyValidateResponse {
  ok: boolean;
  strategy_id: string;
  strategy_hash: string;
  manifest: Record<string, unknown>;
  compiled_profile: Record<string, unknown>;
  hypotheses: Record<string, boolean>;
  tactical_rules: StrategyCompiledRuleMeta[];
}

export interface StrategyShadowRuntimeView {
  strategy_id: string;
  strategy_hash: string;
  world_risk_mode: string;
  tactical_rules: string[];
  tactical_trades: number;
  tactical_realized_pnl?: number;
  tactical_unrealized_pnl?: number;
  open_tactical: Record<string, unknown>[];
}

export interface ShadowSleeveView {
  sleeve_id: string;
  label: string;
  kind: string;
  status: string;
  created_ts: string;
  config_hash: string;
  starting_equity?: number;
  equity?: number;
  return_pct: number;
  max_dd_pct: number;
  trades: number;
  positions?: Record<string, number>;
  profile_name?: string;
  risk_scale?: number;
  metadata?: Record<string, unknown>;
  strategy_runtime?: StrategyShadowRuntimeView;
}

export interface SleevesResponse {
  live_config_locked: boolean;
  active_count: number;
  sleeves: ShadowSleeveView[];
}

export interface StrategyShadowDeployResponse {
  ok: boolean;
  sleeve_id: string;
  strategy_id: string;
  strategy_hash: string;
  live_untouched: boolean;
  sleeve: ShadowSleeveView;
}

export interface StrategyBacktestResultView {
  dataset?: string;
  margin_model?: string;
  fractional?: boolean;
  n_days?: number;
  total_return_pct?: number;
  cagr_pct?: number;
  sharpe?: number;
  sortino?: number;
  calmar?: number;
  max_dd_pct?: number;
  ann_vol_pct?: number;
  trades?: number;
  win_rate?: number;
  profit_factor?: number;
  hypotheses?: Record<string, Record<string, number>>;
}

export interface StrategyWalkForwardView {
  n_folds?: number;
  median_test_sharpe?: number;
  min_test_sharpe?: number;
  mean_test_return_pct?: number;
  oos_gate?: { passed?: boolean; reasons?: string[] };
  folds?: Array<{
    fold: number;
    test_return_pct?: number;
    test_sharpe?: number;
    test_max_dd_pct?: number;
    test_trades?: number;
  }>;
}

export interface StrategyBacktestResponse {
  ok: boolean;
  strategy_id: string;
  strategy_hash: string;
  result: StrategyBacktestResultView;
  walk_forward: StrategyWalkForwardView | null;
}

export interface PublicLeaderboardEntry {
  strategy_id: string;
  name: string;
  version: string;
  author_handle: string;
  world_risk_mode: string;
  n_tactical_rules: number;
  universe_size: number;
  strategy_hash: string;
  latest_revision: number;
  backtest: {
    tier: string;
    sharpe: number | null;
    cagr_pct: number | null;
    total_return_pct: number | null;
    max_dd_pct: number | null;
    trades: number | null;
    win_rate: number | null;
    oos_passed: boolean | null;
    finished_ts: string | null;
  } | null;
  shadow_live: {
    sleeve_id: string;
    status: string;
    return_pct: number | null;
    max_dd_pct: number | null;
    trades: number;
    open_positions_count: number;
    world_risk_mode: string | null;
    tactical_trades: number;
    open_tactical_count: number;
    capital_at_risk_usd: number;
  } | null;
}

export interface PublicLeaderboardResponse {
  ok: boolean;
  sanitized: boolean;
  bridge_status: string;
  count: number;
  entries: PublicLeaderboardEntry[];
}

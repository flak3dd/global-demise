"""Wire schemas for MacroSentiment Alpha v3.2 Commodities Edition (REST + WebSocket).

Mirrored in ``frontend/src/api/types.ts``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

EngineStatus = Literal["warming", "running", "paused", "killed", "stopped"]
RegimeName = Literal["calm", "anxiety", "panic", "euphoria"]
PanicKindName = Literal["supply_shock", "demand_collapse", "macro_liquidation", "unclassified"]
BreakerName = Literal["normal", "risk_halved", "halted", "probation", "locked"]
EventLevel = Literal["info", "warn", "error", "trade"]
SectorName = Literal[
    "energy", "metals", "grains", "livestock", "softs", "equities", "fx", "rates"
]


class EngineView(BaseModel):
    status: EngineStatus
    mode: Literal["paper", "live"] = "paper"
    spec_version: str = "3.2"
    selected_root: str
    active_roots: list[str]
    universe_order: list[str] = Field(default_factory=list)
    prefer_micro: bool
    bar_interval_s: float
    bars_processed: int
    market_time: datetime | None
    data_fault: bool
    feed: str
    auth_required: bool
    n_eff: float
    declustered_panic_episodes: int
    trials_count: int
    provider_health: dict[str, str] = Field(default_factory=dict)
    strategy_profile: str = "balanced"
    profile: dict[str, Any] = Field(default_factory=dict)  # technical values (preset + value overrides)
    # 100-point influence budget per parameter (console weight sliders); uniform split = profile as configured
    profile_weights: dict[str, float] = Field(default_factory=dict)
    # what the engine actually trades: technical values blended by the weights (balanced = neutral)
    profile_effective: dict[str, Any] = Field(default_factory=dict)
    # Weight-control capability: "groups-v1" = 3 sliders (margin/risk/tempo) + POST /api/profile/preset.
    # Absent/empty on older servers, which clients must treat as read-only for the weight panel.
    profile_schema: str = ""
    # Digest of the behaviour-relevant effective config (changes on any runtime profile edit); "" on old servers
    config_hash: str = ""
    code_version: dict[str, Any] = Field(default_factory=dict)  # {git_sha, git_dirty} of the running checkout
    oos_gate: dict[str, Any] | None = None  # OOS excess-Sharpe promotion gate verdict (enforced in live mode)
    # Live-run parameter lock + isolated manual/canary paper sleeves
    live_config_locked: bool = False
    shadow_sleeves: list[dict[str, Any]] = Field(default_factory=list)
    active_canary: dict[str, Any] | None = None
    margin_model: str = "cfd"
    cfd_max_portfolio_leverage: float = 5.0
    cfd_min_mco_buffer: float = 2.0
    cfd_dated: bool = False


class RegimeDetailView(BaseModel):
    state: RegimeName
    active_in_state_min: float
    pending_target: RegimeName | None
    pending_elapsed_min: float
    pending_required_min: float | None = None
    panic_episode_id: str
    euphoria_episode_id: str
    panic_kind: PanicKindName
    panic_conflict: bool
    h1_eligible: bool
    thresholds: dict[str, float] = Field(default_factory=dict)


class EdgeCostView(BaseModel):
    sleeve: str
    action: str
    root: str
    regime: str
    delta_qty: float
    notional_usd: float
    expected_edge_usd: float
    expected_edge_ticks: float
    expected_edge_bps: float
    commission_usd: float
    commission_ticks: float
    slippage_usd: float
    slippage_ticks: float
    total_cost_usd: float
    total_cost_ticks: float
    total_cost_bps: float
    net_edge_usd: float
    net_edge_ticks: float
    net_edge_bps: float
    edge_to_cost_ratio: float | None = None
    clears_friction: bool
    suppressed: bool
    reason: str = ""
    margin_model: str = "cme"
    spread_usd: float = 0.0
    spread_ticks: float = 0.0
    financing_usd: float = 0.0
    financing_ticks: float = 0.0


class CommoditySnapshot(BaseModel):
    root: str
    name: str
    sector: SectorName
    asset_class: str = "commodity"
    signal_mode: str = "carry_trend"
    exec_symbol: str
    active_trading: bool
    session_open: bool
    stale: bool
    limit_locked: bool
    in_roll_window: bool
    event_blackout: bool
    active_event: str | None = None

    held_contract: str
    second_contract: str
    third_contract: str
    roll_date: str
    days_to_roll: int
    point_value: float
    tick: float
    margin_per_contract: float
    margin_rate: float = 0.10
    max_leverage: float = 10.0

    close: float
    panama_close: float
    change_pct: float
    f1: float
    f2: float
    f3: float
    roll_yield_ann: float
    roll_yield_sa: float
    z_carry: float
    carry_comp: float
    trend_comp: float
    direction: float  # D_c in [-1, 1] (H5 carry + H6 trend)

    m_fear: float
    m_regime: float
    m_corr: float
    m_event: float
    target_contracts: int | float  # whole lots, or lot-step fractions in fractional mode
    fractional_target: float
    held_contracts: int | float
    binding_cap: str
    # Pre-trade sentiment gate: per-signal {status: ok|stale|missing|n/a, value, age_min, limit_min, required}
    signals: dict[str, dict[str, Any]] = Field(default_factory=dict)
    signals_ok: bool = True
    signals_blocking: list[str] = Field(default_factory=list)
    # Pre-trade edge-vs-cost meter: expected gross edge vs commission + slippage ticks before rebalance/entry
    edge_cost: EdgeCostView | None = None
    edge_suppressed_count: int = 0
    book_tradeable: bool
    h1_tradeable: bool
    book_min_equity: float
    h1_min_equity: float
    # Lot units (additive, v3.2.1): sizing is denominated in the EXEC contract (micro when listed).
    full_symbol: str = ""  # full-size root, e.g. CL
    full_point_value: float = 0.0  # USD per 1.0 move for the full-size contract
    lot_ratio: float = 1.0  # exec point value / full point value (MCL = 0.1)
    exec_contract: str = ""  # held month in exec symbol, e.g. MCLF27
    fractional_target_full: float = 0.0  # fractional_target expressed in full-size contracts
    min_equity_one_lot: float | None = None  # equity at which today's caps give >= 1 exec lot

    iv30_pct: float
    iv30_standin: bool
    iv_term_ratio: float | None = None
    rr25: float | None = None
    signed_rr25_z: float
    skew_sign: int
    cot_mm_net_pct_oi: float | None = None
    cot_pct_rank: float | None = None
    crack_321_usd: float | None = None
    implied_lease: float | None = None

    f_slow: float
    f_fast: float
    f: float
    f_tilde: float
    f_vel: float
    g_tilde: float
    news_shock: float
    conflict_df: float = 0.0  # ΔF added by the conflict channel on the latest bar (0 when off / no data)
    m_fear_ex_conflict: float = 1.0  # what M_fear would be without the conflict channel
    stretch: float
    atr_1d: float | None = None
    rv_ewma_ann: float
    vol_fc_ann: float
    structural_stress: bool
    stress_reasons: list[str] = Field(default_factory=list)
    fear_rising: bool
    crowded_short: bool
    curve_not_breaking: bool
    weight_mode: str
    iv_var_share: float
    regime: RegimeDetailView


class BreakerView(BaseModel):
    state: BreakerName
    risk_scale: float
    hwm: float
    dd_20d: float
    dd_hwm: float
    dd_daily: float
    daily_loss_stop: float
    daily_stopped: bool
    cooldown_until: datetime | None
    probation_trades: int
    halve_dd_20d: float
    halt_dd_20d: float
    halve_dd_hwm: float
    lock_dd_hwm: float
    probation_clean_trades: int
    starvation_share: float
    opportunities_starved: int
    opportunities_total: int


class PositionView(BaseModel):
    id: str
    root: str
    exec_symbol: str
    contract: str
    sleeve: str
    hypothesis: str
    side: str
    qty: int | float
    point_value: float
    entry_price: float
    mark_price: float
    notional_usd: float
    unrealized_pnl: float
    stop_price: float
    target_price: float | None = None
    horizon_ts: datetime | None = None
    opened_at: datetime
    open_stop_risk_usd: float
    trimmed_qty: int | float = 0
    limit_locked: bool = False


class RollView(BaseModel):
    ts: datetime
    root: str
    exec_symbol: str
    from_contract: str
    to_contract: str
    qty: int | float
    state: str
    near_exit_price: float
    far_entry_price: float
    realized_pnl: float
    roll_cost_usd: float


class LedgerView(BaseModel):
    id: str
    label: str
    equity: float
    return_pct: float
    max_dd_pct: float
    trades: int
    swap_cost: float = 0.0
    spread_cost: float = 0.0
    mco_liquidations: int = 0


class PortfolioView(BaseModel):
    equity: float
    cash: float
    starting_equity: float
    realized_pnl: float
    unrealized_pnl: float
    gross_notional: float
    gross_notional_cap: float
    initial_margin_used: float
    tactical_reserve: float
    margin_free_book: float
    margin_free_tactical: float
    excess_margin: float
    tactical_open_risk: float
    tactical_open_risk_cap: float
    cumulative_fees: float
    cumulative_roll_costs: float
    cumulative_tbill_interest: float
    positions: list[PositionView]
    rolls: list[RollView] = Field(default_factory=list)
    ledgers: list[LedgerView] = Field(default_factory=list)
    # Manual-intervention telemetry (review §4.4): `operator_flatten` exits are an overlay on the strategy, not
    # evidence about it, so the rate and the two P&L totals are reported separately.
    intervention_rate: float = 0.0
    operator_flatten_trades: int = 0
    operator_net_pnl: float = 0.0
    system_net_pnl: float = 0.0
    # Daily utilisation & gate-block telemetry (fix utilisation before adding risk).
    realised_vol_ann: float = 0.0
    target_vol_ann: float = 0.10
    vol_utilization_ratio: float = 0.0
    gross_notional_utilization_ratio: float = 0.0
    underutilized: bool = False
    entry_gate_blocks: dict[str, int] = Field(default_factory=dict)
    pre_event_trims: int = 0


class HypothesisView(BaseModel):
    id: str
    name: str
    action: str
    track: str
    description: str
    enabled: bool
    implemented: bool
    research_only: bool


class NewsItemView(BaseModel):
    item_id: str
    source: str
    tier1: bool
    publish_ts: datetime
    headline: str
    channel: str
    commodities: list[str]
    fear_pressure: dict[str, float]
    price_direction: dict[str, int]
    urgency: float
    is_rumor: bool
    is_retraction: bool
    cluster_id: str
    url: str = ""
    conflicts: list[str] = Field(default_factory=list)  # CFR conflict slugs whose actors the headline names


class ClusterView(BaseModel):
    cluster_id: str
    channel: str
    commodities: list[str]
    urgency: float
    price_direction: dict[str, int]
    latest_ts: datetime
    retracted: bool
    rumor_only: bool


class EventView(BaseModel):
    id: int
    ts: datetime
    kind: str
    level: EventLevel
    message: str
    data: dict[str, Any] = Field(default_factory=dict)


class TradeView(BaseModel):
    id: str
    root: str
    exec_symbol: str
    contract: str
    sleeve: str
    hypothesis: str
    side: str
    qty: int | float
    entry_ts: datetime
    exit_ts: datetime
    entry_price: float
    exit_price: float
    gross_pnl: float
    fees: float
    net_pnl: float
    exit_reason: str


class FillView(BaseModel):
    id: int
    ts: datetime
    root: str
    exec_symbol: str
    contract: str
    sleeve: str
    hypothesis: str
    side: str
    qty: int | float
    pos_qty_after: int | float = 0
    price: float
    commission: float
    slippage_pts: float = 0.0
    realized_pnl: float = 0.0
    reason: str


class TickPoint(BaseModel):
    ts: datetime
    root: str
    contract: str
    price: float
    volume: float = 0.0
    equity: float


class BarPoint(BaseModel):
    ts: datetime
    root: str
    contract: str
    open: float
    high: float
    low: float
    close: float
    panama_close: float
    f_tilde: float
    g_tilde: float
    f_vel: float
    iv30_pct: float
    roll_yield_sa: float
    direction: float
    equity: float
    regime: RegimeName
    structural_stress: bool


class EquityPoint(BaseModel):
    ts: datetime
    equity: float
    # Parallel twin-ledger equities at the same mark (`full_v32`, `tbill_cash`, `passive_roll`, ...).
    ledgers: dict[str, float] = Field(default_factory=dict)


class EquityHistory(BaseModel):
    """Whole-run account equity curve (daily marks during warm-up replay, then one mark per live bar)."""

    starting_equity: float
    # Market time at which warm-up replay ended and the live / streaming paper run began (None while warming).
    live_since: datetime | None = None
    total_points: int
    downsampled: bool
    ledger_labels: dict[str, str] = Field(default_factory=dict)
    points: list[EquityPoint]


# ---- GROK World: CFR conflict tracker, conflict trading channel + outlook ---------------------------


class ConflictNewsView(BaseModel):
    date: str
    title: str
    bullets: list[str]
    source_names: list[str]
    source_urls: list[str]
    url: str


class ConflictAffectedView(BaseModel):
    root: str
    name: str
    weight: float
    side: int  # +1 supply/haven (escalation → up), -1 demand (escalation → down)
    regime: str
    f: float
    f_tilde: float
    f_fast: float
    f_slow: float
    news_shock: float
    active_trading: bool
    conflict_df: float = 0.0


class ConflictView(BaseModel):
    slug: str
    name: str
    url: str
    region: str
    types: list[str]
    us_impact: str
    status: str
    overview_snippet: str
    date_modified: str | None
    lat: float | None
    lon: float | None
    severity: float
    severity_parts: dict[str, float]
    stale: bool
    latest_news: list[ConflictNewsView]
    exposure: dict[str, float]
    affected: list[ConflictAffectedView]
    worst_regime: str | None
    live_wire: list[NewsItemView]
    sentiment_note: str


class WorldTopView(BaseModel):
    slug: str
    name: str
    status: str
    severity: float
    roots: list[str]


class ConflictChannelRootView(BaseModel):
    pressure: float  # 0–1 fear pressure of the observation in force
    worsening: float  # summed decaying "status → Worsening" bump
    delta_f: float  # capped ΔF added to fear F
    capped: bool
    as_of: str | None  # available_ts of the conflict observation used (point-in-time)


class ConflictChannelView(BaseModel):
    enabled: bool
    version: str
    weight: float
    cap: float
    n_observations: int
    evaluated_at: str
    roots: dict[str, ConflictChannelRootView]


class WorldSummaryView(BaseModel):
    display_only: bool = True  # False once the conflict trading channel is enabled
    model_version: str
    source: str = "CFR Global Conflict Tracker"
    source_url: str
    stability: float
    n_conflicts: int
    n_worsening: int
    updated_at: str | None
    health: str
    stale: bool
    version: int
    pressure: dict[str, float]
    top: list[WorldTopView]
    channel: ConflictChannelView | None = None


class StatusChangeView(BaseModel):
    available_ts: str
    slug: str
    name: str
    old_status: str
    new_status: str


class ConflictsResponse(BaseModel):
    summary: WorldSummaryView
    conflicts: list[ConflictView]
    status_changes: list[StatusChangeView]
    headlines: dict[str, list[NewsItemView]] = Field(default_factory=dict)  # live wire per market root
    n_wire_items: int = 0


class DriverView(BaseModel):
    key: str
    label: str
    value: float


class OutlookHorizonView(BaseModel):
    horizon: str
    days: int
    sd_pct: float
    mid: float
    lo68: float
    hi68: float
    lo95: float
    hi95: float


class ReliabilityBinView(BaseModel):
    bin_lo: float
    bin_hi: float
    mean_pred: float
    obs_freq: float
    count: int


class CalibrationView(BaseModel):
    status: str = "insufficient_data"  # calibrated | insufficient_data | stripped_no_skill
    method: str = "none"  # isotonic | platt | vol_scaled | none
    probability_trusted: bool = False
    stripped: bool = True
    strip_reason: str = ""
    n_scored: int = 0
    raw_brier: float | None = None
    calibrated_brier: float | None = None
    brier_coin: float = 0.25
    brier_climatology: float | None = None
    raw_bss_vs_coin: float | None = None
    raw_bss_vs_climatology: float | None = None
    bss_vs_coin: float | None = None
    bss_vs_climatology: float | None = None
    base_rate_up: float | None = None
    reliability: float | None = None
    resolution: float | None = None
    uncertainty: float | None = None
    ece: float | None = None
    vol_scale: float = 1.0
    cover68_raw: float | None = None
    cover95_raw: float | None = None
    cover68_calibrated: float | None = None
    cover95_calibrated: float | None = None
    reliability_bins: list[ReliabilityBinView] = Field(default_factory=list)
    raw_reliability_bins: list[ReliabilityBinView] = Field(default_factory=list)


class TrackRecordHorizon(BaseModel):
    horizon: str
    n: int
    n_forward: int  # scored forecasts made after warm-up (the rest replay point-in-time history)
    cover68: float | None
    cover95: float | None
    dir_n: int
    dir_hit: float | None
    brier: float | None = None
    bss_vs_coin: float | None = None
    bss_vs_climatology: float | None = None


class TrackRecordView(BaseModel):
    scope: str
    feed: str
    pending: int
    horizons: list[TrackRecordHorizon]
    persistent: bool = True
    n_sessions: int = 0
    since: str | None = None


class OutlookView(BaseModel):
    display_only: bool = True
    root: str
    model_version: str
    made_ts: datetime | None
    price: float
    vol_ann_pct: float
    base_vol_ann_pct: float
    vol_scale: float = 1.0
    iv_standin: bool
    conflict_pressure: float
    vol_drivers: list[DriverView]
    lean: float
    p_up: float
    p_up_raw: float | None = None
    p_up_calibrated: float | None = None
    direction_drivers: list[DriverView]
    horizons: list[OutlookHorizonView]
    track_record: TrackRecordView
    track_record_all: TrackRecordView
    calibration: CalibrationView | None = None


class StateSnapshot(BaseModel):
    engine: EngineView
    commodities: dict[str, CommoditySnapshot]
    breaker: BreakerView
    portfolio: PortfolioView
    hypotheses: list[HypothesisView]
    news: list[NewsItemView] = Field(default_factory=list)
    clusters: list[ClusterView] = Field(default_factory=list)
    last_bar: BarPoint | None = None
    world: WorldSummaryView | None = None
    outlook: OutlookView | None = None


class TickMessage(BaseModel):
    type: Literal["tick"] = "tick"
    state: StateSnapshot
    bars: dict[str, BarPoint]
    ticks: dict[str, TickPoint] = Field(default_factory=dict)
    events: list[EventView]
    trades: list[TradeView]
    fills: list[FillView] = Field(default_factory=list)


class StatusMessage(BaseModel):
    type: Literal["status"] = "status"
    state: StateSnapshot
    events: list[EventView]
    trades: list[TradeView] = Field(default_factory=list)
    fills: list[FillView] = Field(default_factory=list)


# ---- Control Requests ---------------------------------------------------------------------


class SpeedRequest(BaseModel):
    bar_interval_s: float = Field(ge=0.05, le=60.0)


class HypothesisToggle(BaseModel):
    enabled: bool


class CommodityToggleRequest(BaseModel):
    active: bool


class SelectCommodityRequest(BaseModel):
    root: str


class ProfileUpdateRequest(BaseModel):
    """Partial runtime adjustment of StrategyProfile parameters (console profile sliders).

    Only fields explicitly set are applied (``model_dump(exclude_unset=True)``). Bounds mirror
    ``config.PROFILE_BOUNDS``; ``min_lot_frac`` / ``hold_frac`` also accept ``null`` to switch the
    helper off. Unknown fields are rejected (extra="forbid").
    """

    model_config = ConfigDict(extra="forbid")

    size_mult: float | None = Field(default=None, ge=0.25, le=3.0)
    risk_mult: float | None = Field(default=None, ge=0.25, le=3.0)
    rebalance_band: float | None = Field(default=None, ge=0.0, le=0.5)
    entry_threshold: float | None = Field(default=None, ge=0.0, le=0.5)
    h3_min_urgency: float | None = Field(default=None, ge=0.0, le=1.0)
    dir_k_stop: float | None = Field(default=None, ge=1.0, le=8.0)
    tactical_horizon_mult: float | None = Field(default=None, ge=0.25, le=4.0)
    tactical_k_stop_mult: float | None = Field(default=None, ge=0.25, le=3.0)
    tactical_target_r: float | None = Field(default=None, ge=0.5, le=5.0)
    trail_atr_mult: float | None = Field(default=None, ge=0.5, le=5.0)
    trim_frac: float | None = Field(default=None, ge=0.0, le=0.5)
    trim_max_cum: float | None = Field(default=None, ge=0.0, le=1.0)
    max_margin_frac: float | None = Field(default=None, ge=0.05, le=0.95)
    tactical_reserve_frac: float | None = Field(default=None, ge=0.0, le=0.5)
    max_gap_loss_frac: float | None = Field(default=None, ge=0.0, le=0.10)
    tactical_risk_cap_mult: float | None = Field(default=None, ge=0.25, le=3.0)
    min_lot_frac: float | None = Field(default=None, ge=0.0, le=1.0)
    hold_frac: float | None = Field(default=None, ge=0.0, le=5.0)


class ProfileWeightsRequest(BaseModel):
    """3-slider 100-point influence weights (``margin``, ``risk``, ``tempo``).

    Each slider weight is 0–100 pts (uniform neutral = 33.33 pts each). When ``rebalance`` is True,
    unlocked peer sliders automatically absorb/donate points proportionally so the total remains 100 pts.
    """

    weights: dict[str, float] = Field(min_length=1)
    rebalance: bool = False
    locked: list[str] = Field(default_factory=list)


class ProfilePresetRequest(BaseModel):
    """Switch the active StrategyProfile preset at runtime (`balanced`, `active`, or `patient`)."""

    profile: Literal["balanced", "active", "patient"]


class BreakerResetRequest(BaseModel):
    confirm: Literal["RESET"]
    reviewer: str = Field(default="operator", max_length=80)
    note: str = Field(default="", max_length=500)


class AlertDeviceRequest(BaseModel):
    device_token: str = Field(min_length=32, max_length=256)
    bundle_id: str | None = Field(default=None, max_length=120)
    sandbox: bool | None = None
    device_name: str = Field(default="", max_length=80)
    enabled_kinds: list[str] | None = None


class AlertTestRequest(BaseModel):
    message: str = Field(default="End-to-end alert channel test from MacroSentiment α.", max_length=300)


class CanaryApplyRequest(BaseModel):
    canary_id: str = Field(min_length=1, max_length=40)
    proposal_id: str = Field(min_length=1, max_length=80)
    decision_id: str = Field(min_length=1, max_length=120)
    hyp_id: str = Field(min_length=1, max_length=80)
    spec_hash: str = Field(default="", max_length=80)
    mutation: dict[str, Any] = Field(min_length=1)
    risk_budget: dict[str, Any] = Field(default_factory=dict)
    rollback_triggers: dict[str, Any] = Field(default_factory=dict)


class CanaryRollbackRequest(BaseModel):
    canary_id: str | None = Field(default=None, max_length=40)
    reason: str = Field(default="auto_rollback", max_length=300)
    trigger: str = Field(default="auto_rollback", max_length=80)
    details: dict[str, Any] = Field(default_factory=dict)


class CanaryPromoteRequest(BaseModel):
    canary_id: str = Field(min_length=1, max_length=40)
    decision_id: str = Field(min_length=1, max_length=120)
    rationale: str = Field(default="", max_length=300)
    apply_to_live: bool = False


class SleeveRetireRequest(BaseModel):
    reason: str = Field(default="operator_retire", max_length=200)


class StrategyValidateRequest(BaseModel):
    manifest: str | dict[str, Any] = Field(
        description="Raw YAML/JSON manifest string (<= 64 KiB) or structured manifest JSON object."
    )
    format: Literal["auto", "json", "yaml"] = "auto"


class StrategyShadowRequest(BaseModel):
    manifest: str | dict[str, Any] = Field(
        description="Raw YAML/JSON manifest string (<= 64 KiB) or structured manifest JSON object."
    )
    format: Literal["auto", "json", "yaml"] = "auto"
    risk_scale: float = Field(default=1.0, ge=0.05, le=1.0)


class StrategyBacktestRequest(BaseModel):
    manifest: str | dict[str, Any] = Field(
        description="Raw YAML/JSON manifest string (<= 64 KiB) or structured manifest JSON object."
    )
    format: Literal["auto", "json", "yaml"] = "auto"
    starting_equity: float = Field(default=10_000.0, ge=1_000.0, le=10_000_000.0)
    fractional: bool = True
    margin_model: Literal["cfd", "cme"] = "cfd"
    walk_forward: bool = False
    n_folds: int = Field(default=5, ge=2, le=8)


class BurnInStartRequest(BaseModel):
    operator: str = Field(min_length=1, max_length=80)
    sandbox: str = Field(default="ibkr_paper", max_length=60)
    target_sessions: int = Field(default=20, ge=1, le=100)
    min_passed_sessions: int = Field(default=18, ge=1, le=100)
    max_excused_sessions: int = Field(default=2, ge=0, le=20)
    max_halts: int = Field(default=3, ge=1, le=10)
    slippage_tolerance_mult: float = Field(default=1.5, ge=1.0, le=5.0)
    kill_switch_max_ms: float = Field(default=2_000.0, ge=100.0, le=30_000.0)
    kill_drill_every_n_sessions: int = Field(default=5, ge=1, le=20)
    ack_latency_p95_max_ms: float = Field(default=500.0, ge=50.0, le=10_000.0)
    require_realtime_data: bool = True


class BurnInPreMarketRequest(BaseModel):
    session_date: str = Field(min_length=10, max_length=10)
    broker_connected: bool | None = None
    data_realtime: bool | None = None
    feed_age_min: float | None = Field(default=None, ge=0.0)
    clock_skew_ms: float | None = None


class BurnInCloseSessionRequest(BaseModel):
    session_date: str = Field(min_length=10, max_length=10)
    since_iso: str | None = None
    kill_drill_latency_ms: float | None = Field(default=None, ge=0.0)
    kill_drill_flat_verified: bool = True
    excused_reason: str | None = Field(default=None, max_length=200)
    reconciliation_runs: int | None = Field(default=None, ge=0)
    reconciliation_hard_breaches: int | None = Field(default=None, ge=0)
    restart_order_state_losses: int = Field(default=0, ge=0)


class BurnInResolveHaltRequest(BaseModel):
    root_cause: str = Field(min_length=20, max_length=1000)
    fixed_by: str = Field(min_length=1, max_length=80)


class BurnInReportRequest(BaseModel):
    signer: str = Field(min_length=1, max_length=80)
    out_path: str | None = Field(default=None, max_length=260)


class ActionResult(BaseModel):
    ok: bool = True
    message: str = ""
    routed_to_shadow: bool = False
    sleeve_id: str | None = None
    live_locked: bool = False

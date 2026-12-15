"""Async multi-commodity runtime engine for MacroSentiment Alpha v3.2."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from bisect import bisect_right
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from macrosentiment import engine_state
from macrosentiment.alerts import AlertDispatcher
from macrosentiment.api.schemas import (
    BarPoint,
    BreakerView,
    ClusterView,
    CommoditySnapshot,
    ConflictsResponse,
    EdgeCostView,
    EngineStatus,
    EngineView,
    EquityHistory,
    EquityPoint,
    EventLevel,
    EventView,
    FillView,
    HypothesisView,
    LedgerView,
    NewsItemView,
    OutlookView,
    PortfolioView,
    PositionView,
    RegimeDetailView,
    RollView,
    StateSnapshot,
    StatusMessage,
    TickMessage,
    TickPoint,
    TradeView,
    WorldSummaryView,
)
from macrosentiment.broker.execution_adapter import (
    CalendarSpreadRollRequest,
    ExecutionAdapter,
    OrderSide,
    ReconciliationReport,
    create_execution_adapter,
)
from macrosentiment.broker.futures_paper import (
    ClosedFuturesTrade,
    FuturesFill,
    FuturesPaperBroker,
    ParallelLedgerSuite,
    RollRecord,
    gate_increase,
    stressed_margin,
)
from macrosentiment.broker.order_router import (
    KillSwitchLatencyReport,
    OrderRouter,
    make_client_order_id,
)
from macrosentiment.broker.parity import ParityTracker
from macrosentiment.config import (
    DEFAULT_FEAR_KAPPA,
    PROFILE_BOUNDS,
    PROFILE_NULLABLE,
    PROFILE_SCHEMA,
    PROFILE_WEIGHT_GROUPS,
    STRATEGY_PROFILES,
    Settings,
    StrategyProfile,
    _git_describe,
    config_diff,
    config_hash,
    effective_config,
    max_gross_leverage,
    profile_from_env,
    rebalance_profile_weights,
    uniform_profile_weights,
    weighted_profile,
)
from macrosentiment.core.burnin import (
    BurnInLedger,
    BurnInThresholds,
    PreMarketCheck,
    SessionEvidence,
    evidence_from_engine,
)
from macrosentiment.core.capital_tier import CapitalTierPlan, RootCandidate, optimize_capital_tiers
from macrosentiment.core.commodity import (
    CORE_8_ROOTS,
    SPECS,
    ContractSpec,
    exec_contract_code,
    globex_session_active,
    held_contract,
    holidays_for_range,
    in_roll_window,
    roll_date,
    round_to_tick,
)
from macrosentiment.core.commodity import UNIVERSE_ORDER as UNIVERSE_ORDER
from macrosentiment.core.edge_cost import (
    EdgeCostEstimate,
    estimate_direction_edge_cost,
    estimate_tactical_edge_cost,
)
from macrosentiment.core.features import (
    CommodityBar,
    CommodityFeatureEngine,
    CommodityFeatureParams,
    CommodityFeatures,
    validate_commodity_bar,
)
from macrosentiment.core.gates import EntryGate, normalize_binding_gate
from macrosentiment.core.oos_gate import (
    OOSGateReport,
    check_live_trading_allowed,
    current_code_commit,
    is_ibkr_paper_account,
)
from macrosentiment.core.ops_resilience import (
    ClockSyncStatus,
    audit_runtime_security,
    check_clock_sync,
    check_market_sanity,
)
from macrosentiment.core.outlook import OutlookInputs
from macrosentiment.core.panic_kind import PanicKind, PanicKindTracker, classify
from macrosentiment.core.pit import next_tier_a_event_after_close, scheduled_event_state
from macrosentiment.core.redesign_bc import RedesignRootSignal, RedesignSleeveController
from macrosentiment.core.regime import (
    Regime,
    RegimeMachine,
    RegimeParams,
    calibrate_regime_params,
    quantile_remap_params,
)
from macrosentiment.core.risk import (
    REGIME_MULTIPLIER,
    BreakerState,
    CircuitBreaker,
    book_risk_budget_roots,
    concentration_cap,
    concentration_cap_fracs,
    position_size,
)
from macrosentiment.core.sentiment_gate import GateReport, evaluate_sentiment
from macrosentiment.core.signals import (
    Action,
    Candidate,
    Episode,
    EpisodeLocks,
    EpisodeTracker,
    HourlyAggregator,
    Hypothesis,
    SignalContext,
    crowded_short,
    decluster,
    default_hypotheses,
    fear_rising,
)
from macrosentiment.core.sizing_c import (
    apply_timing,
    causal_shrunk_effective_n,
    check_min_account,
    effective_n,
    grain_gap_sigma,
    m_fear,
    min_equity_for_one_lot,
    resolve_direction_fear_controls,
    sector_corr_multiplier,
    target_contracts_detailed,
)
from macrosentiment.core.staged_pilot import (
    PilotStageLimits,
    StageReviewApproval,
    apply_staged_pilot_cap,
    resolve_pilot_limits,
)
from macrosentiment.core.strategy_runner import (
    SHOCK_CATALYST_MIN_REGIME_MULT,
    CausalWorldRiskTracker,
    DeclarativeShadowRuntime,
    ManifestRuleHypothesis,
)
from macrosentiment.core.strategy_spec import CompiledStrategy
from macrosentiment.data.commodities_feed import LiveCommodityFeed, RawPriceTick, SyntheticCommodityFeed
from macrosentiment.data.sentiment_live import GEO_CLASSIFIER_VERSION, NarrativeClusterTracker, ScoredNewsItem
from macrosentiment.provenance import ProvenanceArchive, decision_id
from macrosentiment.store import Store
from macrosentiment.world import WorldIntel

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")


class EngineError(RuntimeError):
    """Operator control error surfaced as HTTP 409."""


class Hub:
    """Fan-out pub/sub for WebSocket clients; slow consumers drop oldest frames."""

    def __init__(self, queue_size: int = 256) -> None:
        self._subs: set[asyncio.Queue[str]] = set()
        self._qsize = queue_size

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=self._qsize)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subs.discard(q)

    def publish(self, payload: str) -> None:
        for q in list(self._subs):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(payload)


def fmt_qty(q: float) -> str:
    """Signed contract quantity for event text: ``+2`` for whole lots, ``+0.039`` for fractional ones."""
    if float(q).is_integer():
        return f"{int(q):+d}"
    return f"{q:+.3f}".rstrip("0")


def replace_tick_equity(tp: TickPoint, ts: datetime, equity: float) -> TickPoint:
    return TickPoint(
        ts=max(tp.ts, ts),
        root=tp.root,
        contract=tp.contract,
        price=tp.price,
        volume=tp.volume,
        equity=equity,
    )


@dataclass
class _CommoditySlot:
    spec: ContractSpec
    features: CommodityFeatureEngine
    regime: RegimeMachine
    panic_kind: PanicKindTracker = field(default_factory=PanicKindTracker)
    panic_ep: EpisodeTracker = field(init=False)
    euph_ep: EpisodeTracker = field(init=False)
    cshort_ep: EpisodeTracker = field(init=False)
    hours: HourlyAggregator = field(default_factory=HourlyAggregator)
    f_vel_hist: deque[float] = field(default_factory=lambda: deque(maxlen=400))
    g_hist: deque[float] = field(default_factory=lambda: deque(maxlen=400))
    history: deque[BarPoint] = field(default_factory=lambda: deque(maxlen=600))
    ticks: deque[TickPoint] = field(default_factory=lambda: deque(maxlen=2400))
    daily_rets: deque[float] = field(default_factory=lambda: deque(maxlen=252))
    last_bar: CommodityBar | None = None
    last_feats: CommodityFeatures | None = None
    live_price: float | None = None
    live_ts: datetime | None = None
    prev_day_close: float | None = None
    last_rebalance_day: date | None = None
    pending_settle_day: date | None = None  # ET date of this root's latest session-close (settlement) bar
    stale: bool = False
    target_contracts: float = 0
    fractional_target: float = 0.0
    binding_cap: str = "flat_signal"
    signals: GateReport | None = None  # latest pre-trade sentiment gate report
    gate_block_sig: str = ""  # last emitted blocking set (event de-dup)
    edge_cost: EdgeCostEstimate | None = None  # latest pre-trade edge-vs-cost evaluation
    edge_suppressed_count: int = 0
    edge_suppress_sig: str = ""
    roll_alerted_key: str = ""

    def __post_init__(self) -> None:
        self.panic_ep = EpisodeTracker(self.spec.root, "panic")
        self.euph_ep = EpisodeTracker(self.spec.root, "euphoria")
        self.cshort_ep = EpisodeTracker(self.spec.root, "crowded_short")

    def append_tick(self, tp: TickPoint) -> TickPoint | None:
        """Append ``tp`` or update in place on matching ``ts``; ignore out-of-order older timestamps."""
        if self.ticks and tp.ts == self.ticks[-1].ts:
            self.ticks[-1] = tp
            return tp
        if not self.ticks or tp.ts > self.ticks[-1].ts:
            self.ticks.append(tp)
            return tp
        return None


def _apply_profile(cand: Candidate, prof: StrategyProfile) -> Candidate:
    """Scale a tactical/overlay candidate by the strategy profile (balanced ⇒ identity)."""
    if cand.action is Action.REDUCE:
        return replace(cand, reduce_fraction=prof.trim_frac, max_cum_reduce=prof.trim_max_cum)
    return replace(
        cand,
        k_stop=cand.k_stop * prof.tactical_k_stop_mult,
        target_r=prof.tactical_target_r,
        horizon=cand.horizon * prof.tactical_horizon_mult,
        risk_frac=cand.risk_frac * prof.risk_mult,
    )


class Engine:
    """MacroSentiment Alpha v3.2 multi-commodity engine."""

    def __init__(
        self,
        settings: Settings,
        store: Store,
        hub: Hub | None = None,
        *,
        execution_adapter: ExecutionAdapter | None = None,
        compiled_strategy: CompiledStrategy | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.hub = hub or Hub()
        self.world_risk_tracker = CausalWorldRiskTracker()
        self.compiled_strategy: CompiledStrategy | None = compiled_strategy
        self._manifest_rule_hyp: ManifestRuleHypothesis | None = None
        # World-risk hardening state: per-root reduce-only event holds, provenance archive, feed-health state.
        self._event_hold: dict[str, datetime] = {}
        self._event_hold_sig: dict[str, str] = {}
        self._suppressed_seen: set[tuple[str, str, str, str]] = set()
        self._last_decision: dict[str, str] = {}
        self._feed_status: dict[str, str] = {}
        self._cfr_archived_version: int = -1
        self.regime_calibration: dict[str, dict[str, Any]] = {}
        self.provenance: ProvenanceArchive | None = (
            ProvenanceArchive(store._db, lambda: store.run_id) if settings.provenance_enabled else None
        )
        self.hol = holidays_for_range(2020, 2032)

        self.status: EngineStatus = "warming"
        # Preserve the full 8-root watch-only deck for core8 / 3-root pilot; expand dynamically for broader universes.
        if settings.active_roots and all(r in CORE_8_ROOTS for r in settings.active_roots):
            self.universe_order: tuple[str, ...] = CORE_8_ROOTS
        else:
            self.universe_order = (
                tuple(dict.fromkeys(r for r in settings.active_roots if r in SPECS)) or CORE_8_ROOTS
            )
        self.selected_root: str = (
            settings.selected_root if settings.selected_root in self.universe_order else self.universe_order[0]
        )
        self.active_roots: set[str] = {r for r in settings.active_roots if r in self.universe_order}
        self.bar_interval_s: float = settings.bar_interval_s
        self.bars_processed: int = 0
        self.market_time: datetime | None = None
        self.data_fault: bool = False
        self.provider_health: dict[str, str] = {}

        t_init = datetime(2025, 1, 1, tzinfo=UTC)
        self.slots: dict[str, _CommoditySlot] = {
            root: _CommoditySlot(
                spec=SPECS[root],
                features=CommodityFeatureEngine(
                    SPECS[root],
                    CommodityFeatureParams(bars_per_day=276 if settings.feed == "live" else 78),
                ),
                regime=RegimeMachine(RegimeParams(), start=t_init),
                history=deque(maxlen=settings.history_len),
                ticks=deque(maxlen=settings.tick_history_len),
            )
            for root in self.universe_order
        }

        # Strategy profile layering: ``base_profile`` holds the technical values (preset + value
        # overrides); ``profile_weights`` is the 100-point influence budget from the console sliders;
        # ``profile`` (what sizing / entries / stops actually read) is the weighted blend of the two.
        self.base_profile = settings.profile
        self.profile_weights: dict[str, float] = uniform_profile_weights()
        self.profile = weighted_profile(self.base_profile, self.profile_weights)
        self.settings = replace(settings, profile=self.profile)
        # Live sizing overrides (single source of truth from Settings; updated via gated Sentinel canary promotion)
        self.fear_kappa: float = settings.fear_kappa
        self.fear_floor: float = settings.fear_floor
        self.regime_mult_overrides: dict[str, float] = {}
        self.direction_deadband: float = 0.0
        # Daily utilisation & gate-block telemetry (fix utilisation before adding risk).
        self._daily_settlement_eq: deque[float] = deque([settings.starting_equity], maxlen=252)
        self._entry_gate_blocks: dict[str, int] = {}
        self._daily_gate_blocks: dict[str, int] = {}
        self._pre_event_trims: int = 0
        # Manual shadow draft (used when live_config_locked routes mid-session manual changes to shadow sleeves)
        self._shadow_draft_base: StrategyProfile = self.base_profile
        self._shadow_draft_weights: dict[str, float] = dict(self.profile_weights)
        self._shadow_draft_hyps: dict[str, bool] = {}
        self._last_routed_sleeve_id: str | None = None
        self._pre_promotion_snapshot: dict[str, Any] | None = None
        # Fractional-contract mode (MSA_FRACTIONAL): disabled in live execution mode (integer lots only)
        is_live_adapter = settings.execution_adapter != "paper"
        self.lot_step: float | None = (
            None if is_live_adapter else (settings.lot_step if settings.fractional and settings.lot_step > 0 else None)
        )
        self.broker = FuturesPaperBroker(
            starting_equity=settings.starting_equity,
            prefer_micro=settings.prefer_micro,
            tbill_rate=settings.tbill_rate,
            tactical_reserve_frac=self.profile.tactical_reserve_frac,
            max_margin_frac=self.profile.max_margin_frac,
            dir_k_stop=self.profile.dir_k_stop,
            trail_atr_mult=self.profile.trail_atr_mult,
            lot_step=self.lot_step,
            min_trade_notional=settings.min_trade_notional,
            min_commission=settings.min_commission,
            margin_model=settings.margin_model,
            cfd_dated=settings.cfd_dated,
        )
        self.ledgers = ParallelLedgerSuite(
            starting_equity=settings.starting_equity,
            prefer_micro=settings.prefer_micro,
            tbill_rate=settings.tbill_rate,
            lot_step=self.lot_step,
            margin_model=settings.margin_model,
            cfd_max_portfolio_leverage=settings.cfd_max_portfolio_leverage,
            cfd_min_mco_buffer=settings.cfd_min_mco_buffer,
            cfd_dated=settings.cfd_dated,
        )
        adapter_kwargs: dict[str, Any] = {}
        if settings.execution_adapter == "ibkr":
            adapter_kwargs = {
                "mode": settings.ibkr_mode,
                "host": settings.ibkr_host,
                "port": settings.ibkr_port,
                "base_url": settings.ibkr_base_url,
                "verify_ssl": settings.ibkr_verify_ssl,
            }
        self.execution_adapter: ExecutionAdapter = (
            execution_adapter
            if execution_adapter is not None
            else create_execution_adapter(
                settings.execution_adapter,
                broker=self.broker,
                account_id=settings.broker_account_id,
                **adapter_kwargs,
            )
        )
        self.pilot_approval: StageReviewApproval | None = StageReviewApproval.load(settings.stage_approval_path)
        self.pilot_limits: PilotStageLimits
        self.pilot_notes: list[str]
        self.pilot_limits, self.pilot_notes = resolve_pilot_limits(
            settings.live_pilot_stage,
            approval=self.pilot_approval,
        )
        self.breaker = CircuitBreaker()
        if is_live_adapter:
            # Staged live pilot imposes strictly tighter loss ceilings than research defaults.
            self.breaker.daily_loss_stop = min(self.breaker.daily_loss_stop, self.pilot_limits.max_daily_loss_stop)
            self.breaker.lock_dd_hwm = min(self.breaker.lock_dd_hwm, self.pilot_limits.max_hwm_lock_dd)
        self.breaker.new_session(settings.starting_equity)
        self._restored_killed = False
        # Immediately honor any persisted LOCKED/killed state on boot — before warmup or any API call can run.
        _boot_saved = self.store.get_state(engine_state.STATE_KEY)
        if isinstance(_boot_saved, dict):
            _boot_brk = _boot_saved.get("breaker")
            if (isinstance(_boot_brk, dict) and _boot_brk.get("state") == "locked") or _boot_saved.get(
                "status"
            ) == "killed":
                self.breaker.lock()
                if _boot_saved.get("status") == "killed":
                    self.status = "killed"
                    self._restored_killed = True
        self.order_router = OrderRouter(
            self.execution_adapter,
            self.store,
            max_orders_per_min=settings.max_orders_per_min,
        )
        self.parity = ParityTracker()
        self.burnin = BurnInLedger(self.store)
        self.last_clock_sync: ClockSyncStatus | None = None
        self.security_findings: list[str] = audit_runtime_security(
            host=settings.host,
            api_token=settings.api_token,
            execution_adapter=settings.execution_adapter,
        )
        self._eq_20d: deque[float] = deque([settings.starting_equity], maxlen=20)  # one mark per ET trading date
        self._eq_20d_last_day: date | None = None
        self._last_cme_session_date: date | None = None
        self._last_daily_accrual_day: date | None = None
        self._reconcile_fee_baseline: float = 0.0  # fees booked before this session (excluded from broker fee recon)

        self.locks = EpisodeLocks()
        if settings.direction_variant != "base" and (is_live_adapter or settings.feed == "live"):
            raise EngineError(
                f"direction_variant='{settings.direction_variant}' is research-only (killed pre-holdout) "
                "and blocked on live feeds and broker adapters."
            )
        if settings.fear_mode != "base" and (is_live_adapter or settings.feed == "live"):
            raise EngineError(
                f"fear_mode='{settings.fear_mode}' is research-only (Program F1) "
                "and blocked on live feeds and broker adapters."
            )
        self.redesign_controller: RedesignSleeveController | None = (
            RedesignSleeveController(settings.direction_variant, roots=self.universe_order)
            if settings.direction_variant != "base"
            else None
        )
        self.hypotheses: dict[str, Hypothesis] = {h.id: h for h in default_hypotheses()}
        if self.compiled_strategy is not None:
            cs = self.compiled_strategy
            self.fear_kappa = cs.manifest.fear_sizing.fear_kappa
            self.fear_floor = cs.manifest.fear_sizing.fear_floor
            self.regime_mult_overrides = dict(cs.manifest.fear_sizing.regime_mult)
            self.direction_deadband = cs.manifest.direction_model.deadband
            for h_id, h_on in cs.to_hypotheses_map().items():
                if h_id in self.hypotheses:
                    self.hypotheses[h_id].enabled = bool(h_on)
            if cs.tactical_rules:
                self._manifest_rule_hyp = ManifestRuleHypothesis(cs, self.world_risk_tracker)
                self.hypotheses[self._manifest_rule_hyp.id] = self._manifest_rule_hyp
        self.oos_gate: OOSGateReport | None = OOSGateReport.load(settings.oos_gate_path)
        if is_live_adapter and settings.require_oos_gate_for_live:
            # Keep H3 off by default in live mode unless its OOS excess-Sharpe gate explicitly passed.
            v3 = self.oos_gate.components.get("H3") if self.oos_gate is not None else None
            if v3 is None or not v3.passed:
                self.hypotheses["H3"].enabled = False
        self.news_tracker = NarrativeClusterTracker()

        self.events: deque[EventView] = deque(maxlen=500)
        self.trades: deque[TradeView] = deque(maxlen=500)
        self.fills: deque[FillView] = deque(maxlen=1000)
        self._fill_seq: int = 0
        self._last_broadcast_fill_id: int = 0
        self._last_broadcast_trade_cnt: int = 0
        # Whole-run equity curve mirrored from the `equity` table (ts, account equity, twin-ledger equities).
        # ~200k marks ≈ 2 years of live 5m bars; downsampled on read by `equity_history()`.
        self.equity_curve: deque[tuple[datetime, float, dict[str, float]]] = deque(maxlen=200_000)
        self.live_since: datetime | None = None
        self._stop_flag = False
        self._state_saved_mono: float = 0.0  # throttle for _persist_state
        self.restore_notes: list[str] = []
        self._restored_killed = self._restored_killed or self.status == "killed"

        if settings.feed == "live":
            self._live_feed: LiveCommodityFeed | None = LiveCommodityFeed(
                tbill_rate=settings.tbill_rate,
                eia_api_key=settings.eia_api_key,
                news_tracker=self.news_tracker,
                barchart_api_key=settings.barchart_api_key,
                barchart_base_url=settings.barchart_base_url,
                barchart_options_enabled=settings.barchart_options_enabled,
                roots=self.universe_order,
            )
            self._syn_feed: SyntheticCommodityFeed | None = None
        else:
            self._live_feed = None
            self._syn_feed = SyntheticCommodityFeed(
                seed=settings.seed,
                tbill_rate=settings.tbill_rate,
                roots=self.universe_order,
            )
            self.news_tracker = self._syn_feed.news_tracker

        # GROK World: CFR conflicts, the conflict trading channel (capped PIT ΔF on fear) and the outlook log.
        world_db = settings.world_db_path or (Path(settings.db_path).parent / "world_intel.sqlite3")
        self.world = WorldIntel(
            world_db,
            feed=settings.feed,
            conflict_trading=settings.conflict_trading_enabled,
            conflict_weight=settings.conflict_weight,
            roots=self.universe_order,
        )
        self.alerts = AlertDispatcher.from_env(store=store, source="engine")
        self._world_task: asyncio.Task[None] | None = None
        self._warmup_fut: asyncio.Future[None] | None = None

        self._code_version = _git_describe()
        self.config_snapshot: dict[str, Any] = self._build_config_snapshot()
        self.config_hash: str = config_hash(self.config_snapshot)
        self.store.origin = "replay"  # everything written before warm-up completes is replay, not live paper
        self.store.config_hash = self.config_hash
        self.store.start_run(
            {
                "version": "3.2.0",
                "feed": settings.feed,
                "starting_equity": settings.starting_equity,
                "active_roots": sorted(self.active_roots),
                "prefer_micro": settings.prefer_micro,
                "strategy_profile": self.base_profile.name,
                "profile": self.base_profile.as_dict(),
                "profile_weights": dict(self.profile_weights),
                "profile_effective": self.profile.as_dict(),
                "sigma_target_eff": self.settings.eff_sigma_target,
                "book_risk_frac_eff": self.settings.eff_book_risk_frac,
                "config_hash": self.config_hash,
                "config": self.config_snapshot,
                "code_version": self._code_version,
            }
        )
        self.store.append_audit(
            ts=datetime.now(UTC).isoformat(),
            kind="config",
            payload={
                "config_hash": self.config_hash,
                "execution_adapter": settings.execution_adapter,
                "pilot_stage": self.pilot_limits.name,
                "pilot_notes": list(self.pilot_notes),
                "security_findings": list(self.security_findings),
                "config": self.config_snapshot,
            },
            config_hash=self.config_hash,
        )
        self.store.commit()

    def _sizing_overrides(self) -> dict[str, Any]:
        ov: dict[str, Any] = {}
        if abs(self.fear_kappa - DEFAULT_FEAR_KAPPA) > 1e-9:
            ov["fear_kappa"] = round(self.fear_kappa, 6)
        if self.regime_mult_overrides:
            ov["regime_mult"] = {k: round(float(v), 6) for k, v in sorted(self.regime_mult_overrides.items())}
        if self.direction_deadband > 1e-9:
            ov["deadband"] = round(self.direction_deadband, 6)
        return ov

    def _build_config_snapshot(self) -> dict[str, Any]:
        return effective_config(
            self.settings,
            profile_name=self.base_profile.name,
            profile_weights=self.profile_weights,
            profile_effective=self.profile.as_dict(),
            profile_base=self.base_profile.as_dict(),
            sizing_overrides=self._sizing_overrides() or None,
        )

    def _refresh_config_hash(self, why: str) -> None:
        """Recompute the effective-config hash after a runtime change and leave an audit event if it moved."""
        new_cfg = self._build_config_snapshot()
        new_hash = config_hash(new_cfg)
        if new_hash == self.config_hash:
            return
        diff = config_diff(self.config_snapshot, new_cfg)
        old_hash = self.config_hash
        self.config_snapshot, self.config_hash = new_cfg, new_hash
        self.store.config_hash = new_hash
        ts = self.market_time or datetime.now(UTC)
        self._emit_event(
            ts,
            "config_change",
            "warn",
            f"Effective config changed ({why}): {old_hash} -> {new_hash}; "
            + ", ".join(f"{k}: {a!r}->{b!r}" for k, (a, b) in list(diff.items())[:8]),
            {
                "why": why,
                "old_hash": old_hash,
                "new_hash": new_hash,
                "diff": {k: [a, b] for k, (a, b) in diff.items()},
                "wall_ts": datetime.now(UTC).isoformat(),
            },
        )

    # ---- Durable state (restart safety) ---------------------------------------------------------

    STATE_SAVE_INTERVAL_S = 30.0

    def _persist_state(self, force: bool = False, *, allow_pre_live: bool = False) -> None:
        """Write the risk-critical state to the ``state`` table (live only unless ``allow_pre_live=True``).

        The caller owns the surrounding commit. Throttled to one write per ``STATE_SAVE_INTERVAL_S`` unless
        ``force`` (breaker transitions, operator actions, shutdown). Kill-switch / LOCKED transitions pass
        ``allow_pre_live=True`` so a LOCKED breaker always survives restarts even if triggered pre-warmup."""
        if self.live_since is None and not allow_pre_live:
            return
        now = time.monotonic()
        if not force and now - self._state_saved_mono < self.STATE_SAVE_INTERVAL_S:
            return
        try:
            self.store.put_state(engine_state.STATE_KEY, engine_state.capture(self))
            self._state_saved_mono = now
        except Exception:
            log.exception("engine state persistence failed (will retry)")

    def _restore_state(self) -> None:
        """Restore saved breaker/locks/hypotheses/book after warm-up (see :mod:`macrosentiment.engine_state`)."""
        ts = self.market_time or datetime.now(UTC)
        try:
            saved = self.store.get_state(engine_state.STATE_KEY)
            notes = engine_state.restore(self, saved)
        except Exception as exc:
            log.exception("engine state restore failed")
            notes = [f"state restore FAILED ({exc.__class__.__name__}); warm-up state kept"]
        self.restore_notes = notes
        self._reconcile_fee_baseline = float(self.broker.cumulative_fees)
        self._restored_killed = self.status == "killed"
        for n in notes:
            log.info("state restore: %s", n)
        failed = any("FAILED" in n for n in notes)
        self._emit_event(
            ts,
            "state_restored",
            "warn" if failed else "info",
            "Engine state restore: " + "; ".join(notes),
            {"notes": notes, "wall_ts": datetime.now(UTC).isoformat()},
        )

    # ---- Logging & Persistence Helpers -----------------------------------------------------

    def _dispatch_alert(
        self,
        *,
        kind: str,
        severity: str,
        title: str,
        message: str,
        action: str = "",
        dedup_key: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        """Dispatch an external mobile/push alert (live session only; warm-up replay stays silent)."""
        if self.live_since is None:
            return
        with contextlib.suppress(Exception):
            self.alerts.dispatch(
                kind=kind,
                severity=severity,
                title=title,
                message=message,
                action=action,
                dedup_key=dedup_key,
                data=data,
            )

    def _effective_direction(self, feats: CommodityFeatures) -> float:
        if self.redesign_controller is not None:
            return self.redesign_controller.effective_direction(feats.root)
        carry_on = self.hypotheses["H5"].enabled
        trend_on = self.hypotheses["H6"].enabled
        if carry_on and trend_on:
            return feats.direction
        if carry_on:
            return max(-1.0, min(1.0, feats.carry_comp))
        if trend_on:
            return max(-1.0, min(1.0, feats.trend_comp))
        return 0.0

    def _evaluate_direction_edge_cost(
        self, slot: _CommoditySlot, cur_qty: float, target_qty: float
    ) -> EdgeCostEstimate | None:
        b, feats = slot.last_bar, slot.last_feats
        if b is None or feats is None:
            return None
        px = self._mark_price_for(slot.spec.root)
        if px <= 0:
            px = b.close
        return estimate_direction_edge_cost(
            spec=slot.spec,
            regime=slot.regime.state,
            price=px,
            vol_fc_ann=feats.vol_fc_ann,
            direction=self._effective_direction(feats),
            cur_qty=cur_qty,
            target_qty=target_qty,
            prefer_micro=self.settings.prefer_micro,
            lot_step=self.lot_step,
            min_commission=self.settings.min_commission,
            min_edge_ratio=self.settings.edge_cost_min_ratio,
            gate_enabled=self.settings.edge_cost_gate_enabled,
            margin_model=self.settings.margin_model,
            cfd_dated=self.settings.cfd_dated,
        )

    def _check_upcoming_roll_alert(self, slot: _CommoditySlot, ts: datetime) -> None:
        pos = self.broker.positions.get(f"direction:{slot.spec.root}")
        if pos is None or pos.qty == 0:
            return
        d_et = ts.astimezone(ET).date()
        hy, hm = held_contract(slot.spec, d_et, hol=self.hol)
        r_dt = roll_date(slot.spec, hy, hm, hol=self.hol)
        days_left = max(0, (r_dt - d_et).days)
        in_win = in_roll_window(slot.spec, d_et, hol=self.hol)
        if not in_win and days_left > self.settings.roll_alert_days:
            return
        key = f"{slot.spec.root}:{pos.contract}:{r_dt.isoformat()}"
        if slot.roll_alerted_key == key:
            return
        slot.roll_alerted_key = key
        nxt = slot.last_bar.second_contract if slot.last_bar else "next"
        msg = (
            f"{slot.spec.root} ({pos.exec_symbol} {pos.contract} -> {nxt}) roll in {days_left}d "
            f"on {r_dt.isoformat()} ({fmt_qty(pos.qty)} lots)"
        )
        self._emit_event(
            ts,
            "upcoming_roll",
            "warn" if days_left <= 1 else "info",
            msg,
            {
                "root": slot.spec.root,
                "contract": pos.contract,
                "next_contract": nxt,
                "roll_date": r_dt.isoformat(),
                "days_to_roll": days_left,
                "qty": pos.qty,
            },
        )
        self._dispatch_alert(
            kind="upcoming_roll",
            severity="warn" if days_left <= 1 else "info",
            title=f"Upcoming Roll · {slot.spec.root} ({days_left}d)",
            message=msg,
            dedup_key=f"upcoming_roll:{key}",
            data={"root": slot.spec.root, "contract": pos.contract, "roll_date": r_dt.isoformat(), "days": days_left},
        )

    def _emit_event(
        self,
        ts: datetime,
        kind: str,
        level: EventLevel,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> EventView:
        payload = data or {}
        eid = self.store.add_event(ts.isoformat(), kind, level, message, payload)
        ev = EventView(id=eid, ts=ts, kind=kind, level=level, message=message, data=payload)
        self.events.append(ev)
        return ev

    def _append_fill_view(
        self,
        f: FuturesFill,
        *,
        pos_qty_after: float | None = None,
    ) -> FillView:
        self._fill_seq += 1
        if pos_qty_after is None:
            pos = self.broker.positions.get(f"{f.sleeve}:{f.root}")
            pos_qty_after = pos.qty if pos is not None else 0
        clean_reason = f.reason.split(" |sig ", 1)[0]
        fv = FillView(
            id=self._fill_seq,
            ts=f.ts,
            root=f.root,
            exec_symbol=f.exec_symbol,
            contract=f.contract,
            sleeve=f.sleeve,
            hypothesis=f.hypothesis,
            side="BUY" if f.qty > 0 else "SELL",
            qty=f.qty,
            pos_qty_after=pos_qty_after,
            price=round(f.price, 4),
            commission=round(f.commission, 2),
            slippage_pts=round(f.slippage_pts, 5),
            realized_pnl=round(f.realized_pnl, 2),
            reason=clean_reason,
        )
        self.fills.append(fv)
        return fv

    def _record_fill(
        self,
        f: FuturesFill,
        signals: GateReport | None = None,
        *,
        pos_qty_after: float | None = None,
    ) -> FillView:
        """Persist a fill; risk-increasing fills carry the sentiment inputs considered (``|sig ...``)."""
        reason = f.reason if signals is None else f"{f.reason} |sig {signals.summary()}"
        self.store.add_fill(
            ts=f.ts.isoformat(),
            symbol=f.exec_symbol,
            contract=f.contract,
            sleeve=f.sleeve,
            qty=f.qty,
            price=f.price,
            commission=f.commission,
            reason=reason,
            tag=f.hypothesis,
            decision_id=self._last_decision.get(f.root),
        )
        return self._append_fill_view(f, pos_qty_after=pos_qty_after)

    # ---- Pre-trade sentiment gate ----------------------------------------------------------

    def _sentiment_report(self, slot: _CommoditySlot) -> GateReport | None:
        bar, feats = slot.last_bar, slot.last_feats
        if bar is None or feats is None:
            return None
        live_feed = self._live_feed is not None
        conflict_on = live_feed and self.settings.conflicts_enabled and self.world.channel.enabled
        c_asof: datetime | None = None
        c_val: float | None = None
        if conflict_on:
            try:
                cc = self.world.channel.contribution(slot.spec.root, bar.ts)
                c_asof, c_val = cc.as_of, cc.delta_f
            except Exception:
                log.exception("conflict channel read failed (gate treats it as missing)")
        return evaluate_sentiment(
            slot.spec.root,
            bar,
            feats,
            slot.regime.state.value,
            live=self.live_since is not None,
            now=datetime.now(UTC) if live_feed else None,
            news_ok_at=self._live_feed.last_news_ok if self._live_feed is not None else None,
            news_live_source=live_feed,
            conflict_enabled=conflict_on,
            conflict_asof=c_asof,
            conflict_value=c_val,
            conflict_gate_mode=self.settings.conflict_gate_mode,
            conflict_last_known_df=(
                self.world.channel.last_known_delta(slot.spec.root, bar.ts) if conflict_on else None
            ),
            conflict_material_df=self.settings.conflict_gate_material_df,
        )

    def _gate_entry(self, slot: _CommoditySlot, ts: datetime, what: str) -> GateReport | None:
        """Fresh report for a NEW-risk decision; returns None (and logs once per change) when blocked."""
        rep = self._sentiment_report(slot)
        slot.signals = rep
        if rep is None:
            return None
        root = slot.spec.root
        if self._event_hold_active(root, ts):
            hsig = self._event_hold[root].isoformat()
            if self._event_hold_sig.get(root) != hsig:
                self._event_hold_sig[root] = hsig
                self._emit_event(ts, "sentiment_gate", "warn",
                                 f"{root}: new {what} entry blocked - reduce-only event hold until {hsig}",
                                 {"root": root, "blocking": ["event_hold"], "hold_until": hsig})
            return None
        if rep.ok:
            slot.gate_block_sig = ""
            return rep
        sig = ",".join(rep.blocking)
        if sig != slot.gate_block_sig:
            slot.gate_block_sig = sig
            self._emit_event(
                ts,
                "sentiment_gate",
                "warn",
                f"{slot.spec.root}: new {what} entry blocked — sentiment inputs not fresh: {sig}",
                {"root": slot.spec.root, "blocking": rep.blocking, "signals": rep.as_dict()},
            )
        return None

    def _record_closed_trades(self, prev_len: int) -> list[TradeView]:
        added: list[TradeView] = []
        for tr in self.broker.closed_trades[prev_len:]:
            tv = self._to_trade_view(tr)
            self.trades.append(tv)
            self.store.add_trade(tv.model_dump(mode="json"))
            added.append(tv)
        return added

    @staticmethod
    def _to_trade_view(tr: ClosedFuturesTrade) -> TradeView:
        return TradeView(
            id=tr.id,
            root=tr.root,
            exec_symbol=tr.exec_symbol,
            contract=tr.contract,
            sleeve=tr.sleeve,
            hypothesis=tr.hypothesis,
            side=tr.side,
            qty=tr.qty,
            entry_ts=tr.entry_ts,
            exit_ts=tr.exit_ts,
            entry_price=tr.entry_price,
            exit_price=tr.exit_price,
            gross_pnl=round(tr.gross_pnl, 2),
            fees=round(tr.fees, 2),
            net_pnl=round(tr.net_pnl, 2),
            exit_reason=tr.exit_reason,
        )

    def _record_roll(self, r: RollRecord) -> None:
        self.store.add_roll(
            ts=r.ts.isoformat(),
            root=r.root,
            from_contract=r.from_contract,
            to_contract=r.to_contract,
            qty=r.qty,
            state=r.state,
            data=asdict(r),
        )
        if self.broker.fills and self.broker.fills[-1].hypothesis == "ROLL":
            self._append_fill_view(self.broker.fills[-1], pos_qty_after=r.qty)

    # ---- Cross-Commodity Portfolio Correlation & Breadth -----------------------------------

    def _avg_pairwise_corr(self) -> float:
        active = [r for r in self.universe_order if r in self.active_roots and len(self.slots[r].daily_rets) >= 20]
        if len(active) < 2:
            return 0.25
        corrs: list[float] = []
        for i, r1 in enumerate(active):
            for r2 in active[i + 1 :]:
                a = list(self.slots[r1].daily_rets)
                b = list(self.slots[r2].daily_rets)
                n = min(len(a), len(b))
                if n < 15:
                    continue
                xa, xb = a[-n:], b[-n:]
                ma, mb = sum(xa) / n, sum(xb) / n
                va = sum((v - ma) ** 2 for v in xa)
                vb = sum((v - mb) ** 2 for v in xb)
                if va > 1e-12 and vb > 1e-12:
                    cov = sum((u - ma) * (v - mb) for u, v in zip(xa, xb, strict=False))
                    corrs.append(cov / math.sqrt(va * vb))
        return sum(corrs) / len(corrs) if corrs else 0.25

    def _effective_n_map(self, active_tuple: tuple[str, ...]) -> tuple[dict[str, float], float]:
        """Return ``(per_root_divisor_map, portfolio_n_eff)``.

        Preserves the scalar ``effective_n`` formula for ``<= 10`` markets (exact ``core8`` / pilot
        compatibility) and switches to the shrunk cross-asset correlation matrix for broad portfolios.
        """
        if len(active_tuple) <= 10:
            ne = effective_n(self._avg_pairwise_corr(), len(active_tuple))
            return {r: ne for r in active_tuple}, ne
        rets_by_root = {r: self.slots[r].daily_rets for r in active_tuple if r in self.slots}
        return causal_shrunk_effective_n(rets_by_root, active_tuple)

    def _regimes_map(self) -> dict[str, Regime]:
        return {r: self.slots[r].regime.state for r in self.universe_order}

    def _stress_breadth(self) -> float:
        stressed = sum(1 for s in self.slots.values() if s.regime.state in (Regime.ANXIETY, Regime.PANIC))
        return stressed / len(self.slots)

    # ---- Warm-up & Quantile Threshold Calibration (§3.2) -----------------------------------

    def _sync_conflicts(self) -> None:
        try:
            self.world.sync_channel()
        except Exception:
            log.exception("conflict channel sync failed (keeping previous observations)")
        ch = getattr(self.world, "channel", None)
        if self.provenance is not None and ch is not None and ch.version != self._cfr_archived_version:
            self._cfr_archived_version = ch.version
            try:
                from macrosentiment.core.conflict_channel import CONFLICT_CHANNEL_VERSION

                now = datetime.now(UTC)
                per_root = {}
                for r in self.universe_order:
                    cc = ch.contribution(r, now)
                    self.world_risk_tracker.record_pressure(r, now, cc.pressure)
                    per_root[r] = {"pressure": cc.pressure, "worsening": cc.worsening, "delta_f": cc.delta_f,
                                   "as_of": cc.as_of.isoformat() if cc.as_of else None}
                self.provenance.cfr(now, CONFLICT_CHANNEL_VERSION, ch.version, ch.n_observations, ch.enabled, per_root)
            except Exception:
                log.exception("provenance CFR snapshot failed")

    def _conflict_add(self, root: str, ts: datetime) -> float:
        """Conflict channel ΔF for ``root`` at bar time ``ts`` (point-in-time; 0.0 when disabled/no data)."""
        if not self.settings.world_risk_inputs:
            return 0.0  # study toggle: CFR dF off (news shock is zeroed in _features_update)
        try:
            if self.compiled_strategy is not None:
                wr_spec = self.compiled_strategy.manifest.world_risk
                if wr_spec.mode == "off":
                    return 0.0
                if wr_spec.mode == "velocity_surprise":
                    cc = self.world.channel.contribution(root, ts)
                    _, p_delta = self.world_risk_tracker.pressure_delta(root, ts)
                    raw = 2.0 * wr_spec.conflict_weight * p_delta + cc.worsening
                    return max(0.0, min(0.15, raw))
            return self.world.channel.fear_add(root, ts)
        except Exception:  # fail-safe: a broken conflict cache must never stop trading or inflate fear
            log.exception("conflict channel read failed (ΔF=0)")
            return 0.0

    def _features_update(self, slot: _CommoditySlot, bar: CommodityBar) -> CommodityFeatures:
        root = slot.spec.root
        if self.settings.world_risk_inputs:
            return slot.features.update(bar, self._conflict_add(root, bar.ts))
        return slot.features.update(bar, 0.0, news_impulse_override=0.0)

    def _record_bar_provenance(self, slot: _CommoditySlot, bar: CommodityBar, feats: CommodityFeatures) -> None:
        root = slot.spec.root
        did = decision_id(root, bar.ts)
        self._last_decision[root] = did
        if self.provenance is None or self.live_since is None:
            return
        try:
            self.provenance.bar(
                did, bar.ts, root, feats, float(bar.news_impulse), self.settings.world_risk_inputs,
                slot.regime.state.value, asdict(slot.regime.p),
                str(self.regime_calibration.get(root, {}).get("status", "unknown")),
            )
        except Exception:
            log.exception("provenance bar write failed (trading unaffected)")

    def _log_suppressed(self, ts: datetime, kind: str, root: str | None, ref_id: str | None, reason: str,
                        data: dict[str, Any] | None = None) -> None:
        key = (kind, root or "", ref_id or "", reason)
        if key in self._suppressed_seen:
            return
        self._suppressed_seen.add(key)
        if len(self._suppressed_seen) > 5000:
            self._suppressed_seen.clear()
        msg = f"{kind} suppressed on {root or '-'} ({ref_id}): {reason}"
        self._emit_event(ts, "world_risk_suppressed", "info", msg,
                         {"kind": kind, "root": root, "ref_id": ref_id, "reason": reason, **(data or {})})
        if self.provenance is not None:
            try:
                self.provenance.suppressed(ts, kind, root, ref_id, reason, data)
            except Exception:
                log.exception("provenance suppression write failed")

    def _event_hold_active(self, root: str, ts: datetime) -> bool:
        until = self._event_hold.get(root)
        return until is not None and ts < until

    def _contained_event_shock(self, ni: ScoredNewsItem) -> None:
        # Tier-1 high-urgency item under containment: explicit relevance only, capped roots, reduce-only hold
        # (no forced regime change, no new risk; exits and reductions remain available).
        mode = self.settings.event_shock_mode
        relevant = [r for r in ni.relevant if r in self.slots and r in ni.commodities]
        for r in ni.commodities:
            if mode == "off":
                self._log_suppressed(ni.available_ts, "event_shock", r, ni.item_id, "event_shock_disabled")
            elif r not in relevant:
                self._log_suppressed(ni.available_ts, "event_shock", r, ni.item_id, "no_explicit_commodity_relevance",
                                     {"channel": ni.channel, "urgency": ni.urgency})
        if mode == "off":
            return
        ranked = sorted(relevant, key=lambda r: (-ni.fear_pressure.get(r, 0.0), r))
        keep = ranked[: max(0, self.settings.event_shock_max_roots)]
        for r in ranked[len(keep):]:
            self._log_suppressed(ni.available_ts, "event_shock", r, ni.item_id, "multi_root_cap",
                                 {"max_roots": self.settings.event_shock_max_roots})
        hold = timedelta(minutes=self.settings.event_hold_min)
        for r in keep:
            until = ni.available_ts + hold
            self._event_hold[r] = max(until, self._event_hold.get(r, until))
            self._emit_event(ni.available_ts, "event_shock_contained", "warn",
                             f"{r}: tier-1 event ({ni.channel}) -> reduce-only hold until {until.isoformat()}",
                             {"root": r, "item_id": ni.item_id, "cluster_id": ni.cluster_id,
                              "hold_until": until.isoformat()})

    def _check_feed_health(self, now: datetime) -> None:
        # Sentinel-compatible feed-stall alerts: events of kind feed_degraded / feed_recovered + push alert.
        if self._live_feed is None or self.live_since is None:
            return
        checks: list[tuple[str, float | None, float]] = []
        last_ok = getattr(self._live_feed, "last_news_ok", None)
        news_age = (now - last_ok).total_seconds() / 60.0 if last_ok is not None else None
        checks.append(("news_wires", news_age, self.settings.feed_alert_news_stall_min))
        if self.settings.conflicts_enabled and self.world.channel.enabled:
            latest = None
            try:
                latest = self.world.channel.contribution("CL", now).as_of
            except Exception:
                latest = None
            cfr_age = (now - latest).total_seconds() / 60.0 if latest is not None else None
            checks.append(("cfr_conflict", cfr_age, self.settings.feed_alert_cfr_stall_h * 60.0))
        for feed, age, lim in checks:
            status = "ok" if (age is not None and age <= lim) else ("missing" if age is None else "stalled")
            prev = self._feed_status.get(feed)
            if status == prev:
                continue
            self._feed_status[feed] = status
            if self.provenance is not None:
                try:
                    self.provenance.feed(now, feed, status, None if age is None else round(age, 1), lim)
                except Exception:
                    log.exception("provenance feed write failed")
            if status == "ok" and prev is None:
                continue
            kind = "feed_recovered" if status == "ok" else "feed_degraded"
            msg = f"{feed} {status}" + ("" if age is None else f" (age {age:.0f} min, limit {lim:.0f})")
            self._emit_event(now, kind, "info" if status == "ok" else "warn", msg,
                             {"feed": feed, "status": status, "age_min": age, "limit_min": lim})
            self._dispatch_alert(kind="stale_feed", severity="info" if status == "ok" else "warn",
                                 title=f"Feed {status.upper()} · {feed}", message=msg,
                                 dedup_key=f"feed:{feed}:{status}", data={"feed": feed, "status": status})

    def warmup(self) -> None:
        self.regime_calibration = {}
        self._sync_conflicts()
        if self._live_feed is not None:
            bundle = self._live_feed.warmup_universe(self.settings.warmup_days)
        else:
            assert self._syn_feed is not None
            bundle = self._syn_feed.warmup_universe(min(self.settings.warmup_days, 90))

        self.provider_health = dict(bundle.provider_health)
        for rec in bundle.pit_records[:400]:
            self.store.add_pit_record(
                series=rec.series,
                event_ts=rec.event_ts.isoformat(),
                publish_ts=rec.publish_ts.isoformat(),
                available_ts=rec.available_ts.isoformat(),
                value=rec.value,
                vintage=rec.vintage,
                source="cftc_socrata",
            )
        for ni in bundle.news_items:
            self._persist_news(ni)

        now_ts = datetime.now(UTC)
        seed_daily_by_day: dict[date, dict[str, CommodityBar]] = {}
        intra_by_root: dict[str, list[CommodityBar]] = {}

        for root in self.universe_order:
            slot = self.slots[root]
            bars = bundle.bars_by_root.get(root, [])
            if not bars:
                slot.stale = True
                continue

            # Split daily warm-up bars vs recent 5m bars; reserve final <=15 daily sessions for causal pilot seed
            daily_bars = [b for b in bars if b.bar_of_day == 77 and b.session_close]
            intra_bars = [b for b in bars if not (b.bar_of_day == 77 and b.session_close)]
            if not intra_bars and daily_bars:
                intra_bars = daily_bars[-30:]
                daily_bars = daily_bars[:-30]

            seed_n = min(15, max(0, len(daily_bars) - 85))
            cal_daily = daily_bars[:-seed_n] if seed_n > 0 else daily_bars
            seed_daily = daily_bars[-seed_n:] if seed_n > 0 else []

            for b in cal_daily:
                feats = self._features_update(slot, b)
                slot.hours.update(b, feats.g_tilde)
                slot.last_bar = b
                slot.last_feats = feats
                slot.prev_day_close = b.close
                if b.held_ret_1d is not None and math.isfinite(bar_ret := b.held_ret_1d):
                    slot.daily_rets.append(bar_ret)

            # Mechanical per-commodity quantile re-mapping on strictly prior history (§3.2), guarded: unready warm-up
            # bars are excluded and degenerate remaps fall back to the documented reference thresholds.
            if self.settings.regime_calibration_guard:
                ft_s, fr_s, fv_s, gt_s, n_tot = slot.features.remap_samples()
                remapped, calib = calibrate_regime_params(ft_s, fr_s, fv_s, gt_s, n_total=n_tot)
            else:
                remapped = quantile_remap_params(
                    slot.features.f_tilde_history,
                    slot.features.f_raw_history,
                    slot.features.f_vel_history,
                    slot.features.g_tilde_history,
                    min_obs=80,
                )
                calib = {"status": "legacy_unguarded", "n_total": len(slot.features.f_tilde_history)}
            self.regime_calibration[root] = calib
            first_post = seed_daily[0].ts if seed_daily else (intra_bars[0].ts if intra_bars else bars[-1].ts)
            slot.regime = RegimeMachine(remapped, start=first_post, initial_state=Regime.CALM)
            self.store.add_trial(
                ts=now_ts.isoformat(),
                phase="v3.2_pilot_init",
                category="quantile_remap",
                commodity=root,
                params={**asdict(remapped), "calibration": calib},
            )
            if calib.get("status") == "fallback_reference":
                self._emit_event(
                    first_post,
                    "regime_calibration",
                    "warn",
                    f"{root}: quantile remap rejected ({'; '.join(calib.get('reasons', []))}); "
                    "using documented reference thresholds",
                    {"root": root, **{k: calib.get(k) for k in ("n_total", "n_valid", "zero_share", "reasons")}},
                )

            for b in seed_daily:
                seed_daily_by_day.setdefault(b.ts.astimezone(ET).date(), {})[root] = b
            # Seed settlements are stepped before the intraday replay, so any intraday bar at or before the last
            # seed settlement would rewind this slot's clock (RegimeMachine requires monotonic timestamps).
            if seed_daily:
                last_seed_ts = seed_daily[-1].ts
                intra_bars = [b for b in intra_bars if b.ts > last_seed_ts]
            intra_by_root[root] = intra_bars

        # Step causal post-calibration daily settlements (captures live rolls + parallel twin ledger drift)
        for d_key in sorted(seed_daily_by_day):
            day_slice = {r: [b] for r, b in seed_daily_by_day[d_key].items()}
            self.step_bars(day_slice, broadcast=False, commit=False)

        # Step recent 5m Globex bars chronologically across the universe so intraday marks & equity align
        ts_buckets: dict[datetime, dict[str, list[CommodityBar]]] = {}
        for root, ibars in intra_by_root.items():
            for b in ibars:
                ts_buckets.setdefault(b.ts, {}).setdefault(root, []).append(b)
        for ts_step in sorted(ts_buckets):
            self.step_bars(ts_buckets[ts_step], broadcast=False, commit=False)

        # Ensure initial allocation if warmup_days < 85 (e.g. short synthetic test runs)
        if self.market_time is not None:
            if not seed_daily_by_day:
                self._rebalance_universe(self.market_time, reason="pilot_initial_allocation")
                self._record_current_equity_point(self.market_time)
            self._seed_warmup_ticks(bundle.ticks_by_root)
            active_str = ", ".join(sorted(self.active_roots))
            self._emit_event(
                self.market_time,
                "warmup_complete",
                "info",
                f"v3.2 universe warm ({len(self.universe_order)} markets; active pilot: {active_str})",
                {"feed": self.settings.feed, "equity": round(self.broker.equity(), 2)},
            )
            self.store.commit()

        self._last_broadcast_fill_id = self.fills[-1].id if self.fills else 0
        self._last_broadcast_trade_cnt = len(self.broker.closed_trades)
        self.live_since = self.market_time
        self.store.origin = "live"  # rows written from here on are live paper-session rows
        self._restore_state()
        if self.market_time is not None:
            self._record_current_equity_point(self.market_time)  # post-restore equity (first live mark)
            self.store.commit()
        self._persist_state(force=True)
        self.store.commit()
        if self.settings.autostart:
            allowed, reasons = self._check_live_oos_gate()
            if allowed:
                self.status = "running"
            else:
                self.status = "paused"
                self._emit_event(
                    self.market_time or datetime.now(UTC),
                    "oos_gate_blocked",
                    "error",
                    "Live autostart blocked by OOS promotion gate: " + "; ".join(reasons),
                    {"reasons": reasons, "execution_adapter": self.settings.execution_adapter},
                )
        else:
            self.status = "paused"
        if self._restored_killed:  # the kill switch must survive a restart (breaker is LOCKED too)
            self.status = "killed"

    def _seed_warmup_ticks(self, ticks_by_root: dict[str, list[RawPriceTick]]) -> None:
        """Populate per-market ``slot.ticks`` from 1m / sub-bar warm-up ticks aligned to ``equity_curve``."""
        if not ticks_by_root:
            return
        eq_pts = list(self.equity_curve)
        eq_ts = [pt[0] for pt in eq_pts]
        eq_vals = [pt[1] for pt in eq_pts]
        default_eq = round(self.broker.equity(), 2)

        def _interp_eq(ts: datetime) -> float:
            if not eq_ts:
                return default_eq
            idx = bisect_right(eq_ts, ts)
            if idx <= 0:
                return eq_vals[0]
            if idx >= len(eq_ts):
                return eq_vals[-1]
            t0, e0 = eq_ts[idx - 1], eq_vals[idx - 1]
            t1, e1 = eq_ts[idx], eq_vals[idx]
            span = (t1 - t0).total_seconds()
            if 0.0 < span <= 900.0:
                w = (ts - t0).total_seconds() / span
                return round(e0 + (e1 - e0) * w, 2)
            return e0

        for root, raw_ticks in ticks_by_root.items():
            if not raw_ticks or root not in self.slots:
                continue
            slot = self.slots[root]
            first_ts = raw_ticks[0].ts
            prior = [tp for tp in slot.ticks if tp.ts < first_ts]
            slot.ticks.clear()
            for tp_old in prior:
                slot.append_tick(tp_old)

            last_b = slot.last_bar
            pos_dir = self.broker.positions.get(f"direction:{root}")
            pos_tac = self.broker.positions.get(f"tactical:{root}")
            net_qty = (pos_dir.qty if pos_dir else 0) + (pos_tac.qty if pos_tac else 0)
            pv = slot.spec.exec_point_value(self.settings.prefer_micro)

            for rt in raw_ticks:
                eq_t = _interp_eq(rt.ts)
                if last_b is not None and rt.ts > last_b.ts and net_qty != 0:
                    eq_t = round(eq_t + (rt.price - last_b.close) * net_qty * pv, 2)
                slot.append_tick(
                    TickPoint(
                        ts=rt.ts,
                        root=root,
                        contract=rt.contract,
                        price=round(rt.price, 5),
                        volume=round(rt.volume, 2),
                        equity=eq_t,
                    )
                )

            tail = raw_ticks[-1]
            if last_b is not None and tail.ts > last_b.ts:
                slot.live_price = tail.price
                slot.live_ts = tail.ts
                spread2 = last_b.f2 - last_b.close
                for key_p in (f"direction:{root}", f"tactical:{root}"):
                    p_open = self.broker.positions.get(key_p)
                    if p_open is None or p_open.limit_locked:
                        continue
                    if p_open.contract == tail.contract:
                        p_open.mark_price = tail.price
                    elif p_open.contract == last_b.second_contract:
                        p_open.mark_price = tail.price + spread2
                if self.market_time is None or tail.ts > self.market_time:
                    self.market_time = tail.ts
                self._record_current_equity_point(self.market_time)

    def _persist_news(self, ni: ScoredNewsItem) -> None:
        if self.provenance is not None:
            try:
                self.provenance.news(ni, GEO_CLASSIFIER_VERSION)
            except Exception:
                log.exception("provenance news write failed")
        self.store.add_news_item(
            item_id=ni.item_id,
            publish_ts=ni.publish_ts.isoformat(),
            available_ts=ni.available_ts.isoformat(),
            source=ni.source,
            headline=ni.headline,
            channel=ni.channel,
            commodities=list(ni.commodities),
            urgency=ni.urgency,
            cluster_id=ni.cluster_id,
            data={
                "item_id": ni.item_id,
                "source": ni.source,
                "tier1": ni.tier1,
                "publish_ts": ni.publish_ts.isoformat(),
                "headline": ni.headline,
                "channel": ni.channel,
                "commodities": list(ni.commodities),
                "fear_pressure": ni.fear_pressure,
                "price_direction": ni.price_direction,
                "urgency": ni.urgency,
                "is_rumor": ni.is_rumor,
                "is_retraction": ni.is_retraction,
                "cluster_id": ni.cluster_id,
            },
        )

    # ---- Daily Direction-Book Rebalance (H5 Carry + H6 Trend) ------------------------------

    def _compute_root_target(
        self, root: str, equity: float, n_eff_val: float, regimes: dict[str, Regime]
    ) -> tuple[float, float, str, float, float]:
        """Compute ``(timed_contracts, raw_fractional, binding_cap, m_corr, m_event)`` for ``root``."""
        slot = self.slots[root]
        feats = slot.last_feats
        bar = slot.last_bar
        if feats is None or bar is None:
            return 0, 0.0, "warming_up", 1.0, 1.0

        spec = slot.spec
        ev_state = scheduled_event_state(root, bar.ts, self.hol)
        eff_m_event = ev_state.m_event
        if (
            self.settings.pre_event_trim_enabled
            and bar.session_close
            and next_tier_a_event_after_close(root, bar.ts.astimezone(ET).date(), self.hol)[0]
        ):
            eff_m_event = min(eff_m_event, self.settings.pre_event_keep_mult)
        # Inactive / watch-only roots hold no risk and must not penalise active peers through M_corr.
        sector_peers = [
            regimes[r]
            for r in self.universe_order
            if SPECS[r].sector == spec.sector and (r in self.active_roots or r == root)
        ]
        m_corr = sector_corr_multiplier(sector_peers, slot.regime.state)
        m_reg_base = self.regime_mult_overrides.get(slot.regime.state.value, self._regime_mult(slot.regime.state))
        m_cb = self.breaker.risk_scale()
        fear_floor = (
            self.compiled_strategy.manifest.fear_sizing.fear_floor
            if self.compiled_strategy is not None
            else self.fear_floor
        )

        adv_scale = 1.0
        manifest_filter_ok = True
        whole_lot_adv_block = False
        rsig: RedesignRootSignal | None = None
        if self.compiled_strategy is not None:
            wr_spec = self.compiled_strategy.manifest.world_risk
            wr_ctx = self.world_risk_tracker.context_for(
                root,
                bar.ts,
                window_days=wr_spec.adverse_window_days,
                require_explicit=wr_spec.require_explicit_match_for_shock,
            )
            d_eff, adv_mult, manifest_filter_ok = self.compiled_strategy.evaluate_direction(
                feats,
                regime=slot.regime.state.value,
                direction_position=self.broker.direction_position(root),
                world_risk=wr_ctx,
            )
            if adv_mult < 0.999:
                if self.lot_step is None and wr_spec.whole_lot_safe_adverse and not wr_ctx.tier1:
                    whole_lot_adv_block = True
                else:
                    adv_scale = adv_mult
        elif self.redesign_controller is not None:
            d_eff = self.redesign_controller.effective_direction(root)
            if self.direction_deadband > 0.0 and abs(d_eff) < self.direction_deadband:
                d_eff = 0.0
        else:
            carry_on = self.hypotheses["H5"].enabled
            trend_on = self.hypotheses["H6"].enabled
            if carry_on and trend_on:
                d_eff = feats.direction
            elif carry_on:
                d_eff = max(-1.0, min(1.0, feats.carry_comp))
            elif trend_on:
                d_eff = max(-1.0, min(1.0, feats.trend_comp))
            else:
                d_eff = 0.0
            if self.direction_deadband > 0.0 and abs(d_eff) < self.direction_deadband:
                d_eff = 0.0

        mf, m_reg, fr_eff = resolve_direction_fear_controls(
            fear_mode=self.settings.fear_mode,
            direction=d_eff,
            f_smooth=feats.f_tilde,
            ret_5d_z=feats.ret_5d_z,
            base_fear_rising=fear_rising(feats, slot.regime.p),
            base_m_regime=m_reg_base,
            kappa=self.fear_kappa,
            floor=fear_floor,
        )

        if root not in self.active_roots:
            return 0, 0.0, "watch_only", m_corr, eff_m_event

        if (
            self.execution_adapter.is_live
            and self.pilot_limits.allowed_roots is not None
            and root not in self.pilot_limits.allowed_roots
        ):
            cur_blocked = self.broker.direction_position(root)
            if cur_blocked == 0:
                return 0, 0.0, f"pilot_stage{self.pilot_limits.stage}_root_blocked", m_corr, eff_m_event

        px_live = self._mark_price_for(root)
        px = px_live if px_live > 0 else bar.close

        atr = feats.atr_1d or max(bar.close * 0.018, spec.tick * 10)
        pv = spec.exec_point_value(self.settings.prefer_micro)
        mpc = stressed_margin(
            spec, slot.regime.state, self.settings.prefer_micro, price=px, margin_model=self.settings.margin_model
        )
        margin_avail = self.broker.margin_free_for_book(regimes, exclude_root=root)
        gap_sig = grain_gap_sigma(spec, atr)
        hold_qty: float = 0
        if self.profile.hold_frac is not None and self.lot_step is None:
            cur0 = self.broker.direction_position(root)
            pos0 = self.broker.positions.get(f"direction:{root}")
            tr0 = pos0.trimmed_qty if pos0 is not None else 0
            hold_qty = cur0 + tr0 if cur0 != 0 else 0  # pre-trim size (signed trims are re-applied below)

        sizing_equity = (
            min(equity, self.pilot_limits.max_effective_equity_usd)
            if (self.execution_adapter.is_live and self.pilot_limits.max_effective_equity_usd is not None)
            else equity
        )

        raw_vt_override: float | None = None
        eff_n_call = n_eff_val
        if self.redesign_controller is not None and self.compiled_strategy is None:
            scale_r = mf * m_reg * m_cb * m_corr * eff_m_event
            rsig = self.redesign_controller.root_signal(
                root,
                equity=sizing_equity,
                price=px,
                point_value=pv,
                sigma_target_ann=self.settings.eff_sigma_target * adv_scale,
                scale=scale_r,
                non_positive_price=feats.non_positive_price,
            )
            d_eff = rsig.d_eff
            if self.direction_deadband > 0.0 and abs(d_eff) < self.direction_deadband:
                d_eff = 0.0
                raw_vt_override = 0.0
            else:
                raw_vt_override = rsig.raw_vt_signed
            eff_n_call = rsig.n_eff_used

        whole, frac, binding = target_contracts_detailed(
            equity=sizing_equity,
            direction=d_eff,
            sigma_target_ann=self.settings.eff_sigma_target * adv_scale,
            sigma_fc_ann=max(feats.vol_fc_ann, 0.05),
            price=px,
            point_value=pv,
            n_eff=eff_n_call,
            stop_atr=atr,
            k_stop=self.profile.dir_k_stop,
            daily_atr=atr,
            risk_frac=self.settings.eff_book_risk_frac * adv_scale,
            margin_per_contract=mpc,
            margin_available=margin_avail,
            m_fear_c=mf,
            m_regime=m_reg,
            m_cb=m_cb,
            m_corr=m_corr,
            m_event=eff_m_event,
            max_gap_loss_frac=self.profile.max_gap_loss_frac,
            gap_sigma=gap_sig,
            min_lot_frac=self.profile.min_lot_frac,
            hold_qty=hold_qty,
            hold_frac=self.profile.hold_frac,
            lot_step=self.lot_step,
            raw_vt_override=raw_vt_override,
        )

        # Stage-1 infrastructure one-lot rule (live adapters only): lot rounding floored the target to 0, but one micro
        # contract fits inside the stage's explicit stop-risk allowance and the gap / margin caps.
        infra_frac = self.pilot_limits.infra_one_lot_max_stop_risk_frac
        if (
            self.execution_adapter.is_live
            and infra_frac is not None
            and whole == 0
            and binding.startswith("lot_rounding")
            and spec.micro is not None
            and px > 0
            and d_eff != 0.0
        ):
            one_stop_risk = self.profile.dir_k_stop * atr * pv
            one_gap_loss = gap_sig * atr * pv
            if (
                one_stop_risk <= sizing_equity * infra_frac
                and one_gap_loss <= sizing_equity * self.profile.max_gap_loss_frac * m_cb * m_corr * eff_m_event
                and margin_avail >= mpc
            ):
                whole = 1 if d_eff > 0 else -1
                binding = "stage1_infra_one_lot"

        # Enforce gross notional leverage cap: risk-driven CFD portfolio cap (default 5x, decoupled from 20:1
        # broker margin floor) or §7.2 3x CME cap, plus an internal CFD MCO buffer (equity / margin >= 2.0x).
        other_notional = sum(p.notional_usd for p in self.broker.positions.values() if p.root != root)
        if self.settings.margin_model == "cfd":
            port_cap_x = max_gross_leverage("cfd", self.settings.cfd_max_portfolio_leverage)
            root_cap_x = min(spec.cfd_max_leverage, port_cap_x)
            max_notional_rem = max(0.0, min(port_cap_x * equity - other_notional, root_cap_x * equity))
            cap_label = f"{port_cap_x:g}x"
        else:
            max_notional_rem = max(0.0, 3.0 * equity - other_notional)
            cap_label = "3x"
        if px > 0 and abs(whole) * px * pv > max_notional_rem:
            cap_n = self.broker.quantize(max_notional_rem / (px * pv))
            whole = cap_n if whole > 0 else -cap_n
            binding = f"gross_notional_{cap_label}_cap"

        if self.settings.margin_model == "cfd" and whole != 0 and mpc > 0.0 and self.settings.cfd_min_mco_buffer > 1.0:
            max_port_margin = equity / self.settings.cfd_min_mco_buffer
            other_margin = sum(
                abs(p.qty)
                * stressed_margin(
                    SPECS[p.root],
                    regimes.get(p.root, Regime.CALM),
                    self.settings.prefer_micro,
                    price=p.mark_price,
                    margin_model="cfd",
                )
                for p in self.broker.positions.values()
                if p.root != root
            )
            rem_mco_margin = max(0.0, max_port_margin - other_margin)
            if abs(whole) * mpc > rem_mco_margin:
                cap_n = self.broker.quantize(rem_mco_margin / mpc)
                whole = cap_n if whole > 0 else -cap_n
                binding = "cfd_mco_buffer_cap"

        # Enforce §7.2 sector (<=40%) and single-commodity (<=20%) caps on book risk. A position's risk is its
        # dollar loss to the disaster stop (|qty| x k_stop x ATR_1d x PV); the caps are shares of the book's risk
        # budget, equity x per-trade risk x independent markets. Only ever shrinks new risk.
        if whole != 0 and px > 0:
            stop_risk_per_contract = self.profile.dir_k_stop * atr * pv
            if stop_risk_per_contract > 0:
                held_risk: dict[str, float] = {}
                for p in self.broker.positions.values():
                    if p.root == root:
                        continue
                    r_ = abs(p.qty) * p.k_stop * p.stop_atr * p.point_value
                    held_risk[p.root] = held_risk.get(p.root, 0.0) + r_
                proposed_risk = abs(whole) * stop_risk_per_contract
                # Book risk budget = equity x per-trade risk x max(active roots, 1 / name_cap). The previous
                # ``max(n_eff, 1)`` anchor made the 20% single-name cap < 1.0x of one trade's stop-risk budget
                # whenever n_eff < 5 (e.g. 0.4x on the 3-root CL/GC/HG pilot), starving entries.
                base_name_cap, base_sector_cap = concentration_cap_fracs(len(self.active_roots))
                name_cap_live = self.pilot_limits.name_cap_frac if self.execution_adapter.is_live else base_name_cap
                sector_cap_live = (
                    self.pilot_limits.sector_cap_frac if self.execution_adapter.is_live else base_sector_cap
                )
                n_budget = book_risk_budget_roots(len(self.active_roots), name_cap_frac=name_cap_live)
                allowed_risk = concentration_cap(
                    proposed_risk,
                    root=root,
                    sector_of={r: s.sector for r, s in SPECS.items()},
                    root_risk=held_risk,
                    risk_budget=sizing_equity * self.settings.eff_book_risk_frac * n_budget,
                    sector_cap_frac=sector_cap_live,
                    name_cap_frac=name_cap_live,
                )
                if allowed_risk < proposed_risk:
                    cap_n = self.broker.quantize(allowed_risk / stop_risk_per_contract)
                    capped = self.broker.quantize(cap_n if whole > 0 else -cap_n)
                    if abs(capped) < abs(whole):
                        whole = capped
                        binding = "sector_or_name_cap"

        cur_pos = self.broker.direction_position(root)
        if self.execution_adapter.is_live:
            other_contracts = sum(abs(p.qty) for p in self.broker.positions.values() if p.root != root)
            whole_pilot, pilot_reason = apply_staged_pilot_cap(
                limits=self.pilot_limits,
                root=root,
                cur_qty=cur_pos,
                proposed_qty=whole,
                other_open_contracts=other_contracts,
                price=px,
                point_value=pv,
                other_notional_usd=other_notional,
                equity=equity,
            )
            if pilot_reason is not None:
                whole = whole_pilot
                binding = pilot_reason
        pos_obj = self.broker.positions.get(f"direction:{root}")
        active_trim = pos_obj.trimmed_qty if pos_obj is not None else 0
        if whole != 0 and (whole > 0) == (cur_pos >= 0):
            # Overlay trims shrink magnitude toward zero but must never cross zero against D_c.
            trimmed_mag = max(0.0, abs(whole) - abs(active_trim))
            adjusted_whole = math.copysign(trimmed_mag, whole) if trimmed_mag > 0 else 0
            if self.lot_step is None:
                adjusted_whole = int(adjusted_whole)
        else:
            adjusted_whole = whole
        if self.profile.entry_threshold > 0.0 and abs(d_eff) < self.profile.entry_threshold:
            gated = self.broker.quantize(gate_increase(float(cur_pos), float(adjusted_whole), False))
            if gated != adjusted_whole:
                adjusted_whole = gated
                binding = f"entry_threshold |D|<{self.profile.entry_threshold:g}"
        if (not manifest_filter_ok) or whole_lot_adv_block:
            gated = self.broker.quantize(gate_increase(float(cur_pos), float(adjusted_whole), False))
            if gated != adjusted_whole:
                adjusted_whole = gated
                binding = "geo_adverse_entry_gate" if whole_lot_adv_block else "manifest_custom_filter"
        if self.lot_step is not None:
            adjusted_whole = self.broker.quantize(adjusted_whole)
        if rsig is not None and not rsig.allow_increase_today:
            gated_b1 = self.broker.quantize(gate_increase(float(cur_pos), float(adjusted_whole), False))
            if gated_b1 != adjusted_whole:
                adjusted_whole = gated_b1
                binding = "hold_band"
        eff_band = rsig.band_width if rsig is not None else self.profile.rebalance_band
        if (
            rsig is not None
            and rsig.use_continuous_band
            and cur_pos != 0
            and adjusted_whole != cur_pos
            and abs(frac) > 1e-9
            and (frac > 0) == (cur_pos > 0)
            and not (
                abs(adjusted_whole) < abs(cur_pos)
                and (
                    binding in ("stop_cap", "gap_cap", "margin_cap", "sector_or_name_cap", "cfd_mco_buffer_cap")
                    or binding.startswith("gross_notional_")
                )
            )
            and self.redesign_controller is not None
        ):
            q_ref = self.redesign_controller.last_trade_ref(root)
            ref_mag = max(abs(frac), abs(q_ref))
            if ref_mag > 1e-9 and abs(frac - q_ref) < eff_band * ref_mag:
                adjusted_whole = cur_pos
                binding = "hold_band"
        timed = apply_timing(
            cur_pos,
            adjusted_whole,
            fr_eff,
            band=eff_band,
            min_change=self.lot_step or 1.0,
        )
        if timed != adjusted_whole and fr_eff:
            binding = "fear_rising_timing_gate"

        return timed, frac, binding, m_corr, eff_m_event

    def _record_gate_block(
        self,
        ts: datetime,
        root: str,
        gate: EntryGate | str,
        detail: str = "",
        *,
        emit_event: bool = False,
    ) -> None:
        """Record which gate blocked an attempted risk-increasing entry (utilisation diagnostics).

        ``gate`` must be a canonical :class:`EntryGate` (or its string value); an unknown name raises
        ``ValueError`` so a typo cannot silently create a new gate in the logs.
        """
        gate = (gate if isinstance(gate, EntryGate) else EntryGate(gate)).value
        self._entry_gate_blocks[gate] = self._entry_gate_blocks.get(gate, 0) + 1
        self._daily_gate_blocks[gate] = self._daily_gate_blocks.get(gate, 0) + 1
        self.store.append_audit(
            ts=ts.isoformat(),
            kind="entry_gate_blocked",
            payload={"root": root, "gate": gate, "detail": detail},
        )
        if emit_event:
            self._emit_event(
                ts,
                "entry_gate_blocked",
                "info",
                f"{root}: entry blocked by {gate}" + (f" ({detail})" if detail else ""),
                {"root": root, "gate": gate, "detail": detail},
            )

    def _utilisation_metrics(self, eq: float) -> dict[str, Any]:
        """Compute realised_vol / target_vol and gross_notional / cap ratios."""
        eqs = list(self._daily_settlement_eq)
        if len(eqs) >= 3:
            rets = [(eqs[i] / eqs[i - 1] - 1.0) for i in range(1, len(eqs)) if eqs[i - 1] > 0.0]
            if len(rets) >= 2:
                mean_r = sum(rets) / len(rets)
                var_r = sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1)
                realised_vol = math.sqrt(max(var_r, 0.0)) * math.sqrt(252.0)
            else:
                realised_vol = 0.0
        else:
            realised_vol = 0.0

        target_vol = max(self.settings.eff_sigma_target, 1e-6)
        vol_util = realised_vol / target_vol
        gross_not = self.broker.gross_notional()
        gross_cap = max_gross_leverage(self.settings.margin_model, self.settings.cfd_max_portfolio_leverage) * max(
            eq, 1.0
        )
        gross_util = gross_not / gross_cap if gross_cap > 0.0 else 0.0
        underutilized = len(eqs) >= 21 and (vol_util < 0.20 or gross_util < 0.20)
        return {
            "realised_vol_ann": round(realised_vol, 4),
            "target_vol_ann": round(target_vol, 4),
            "vol_utilization_ratio": round(vol_util, 4),
            "gross_notional_utilization_ratio": round(gross_util, 4),
            "underutilized": underutilized,
            "sessions": max(0, len(eqs) - 1),
        }

    def _rebalance_universe(self, ts: datetime, reason: str = "daily_settlement_rebalance") -> list[TradeView]:
        regimes = self._regimes_map()
        _acc_day = ts.astimezone(ET).date()
        if self._last_daily_accrual_day != _acc_day:
            # T-bill interest / CFD financing accrue at most once per ET trade date (never per root / per toggle).
            self._last_daily_accrual_day = _acc_day
            self.broker.accrue_daily_tbill(regimes)
            self.broker.accrue_daily_cfd_financing()
        eq = self.broker.equity()
        active_tuple = tuple(r for r in self.universe_order if r in self.active_roots)
        n_eff_map, n_eff_val = self._effective_n_map(active_tuple)
        if self.redesign_controller is not None and reason == "daily_settlement_rebalance":
            bars_today = {
                r: self.slots[r].last_bar
                for r in self.universe_order
                if self.slots[r].last_bar is not None
                and self.slots[r].last_feats is not None
                and self.slots[r].last_bar.session_close
                and self.slots[r].last_bar.ts.astimezone(ET).date() == _acc_day
            }
            feats_today = {
                r: self.slots[r].last_feats
                for r in bars_today
                if self.slots[r].last_feats is not None
            }
            if bars_today:
                self.redesign_controller.on_settlement_day(
                    _acc_day,
                    bars_today,
                    feats_today,
                    active_roots=active_tuple,
                    equity=eq,
                    sigma_target_ann=self.settings.eff_sigma_target,
                    prefer_micro=self.settings.prefer_micro,
                    hol=self.hol,
                )
        self._daily_gate_blocks = {}

        prev_closed = len(self.broker.closed_trades)
        closed_for_prob = 0
        prices_map: dict[str, float] = {}
        contracts_map: dict[str, str] = {}
        dirs_map: dict[str, float] = {}
        carry_map: dict[str, float] = {}
        trend_map: dict[str, float] = {}
        rv_map: dict[str, float] = {}
        vfc_map: dict[str, float] = {}
        ft_map: dict[str, float] = {}
        fr_map: dict[str, bool] = {}
        atr_map: dict[str, float] = {}
        mcorr_map: dict[str, float] = {}
        mev_map: dict[str, float] = {}
        entry_ok_map: dict[str, bool] = {}
        features_map: dict[str, CommodityFeatures] = {}
        wr_map: dict[str, Any] = {}

        for root in self.universe_order:
            slot = self.slots[root]
            if slot.last_bar is None or slot.last_feats is None:
                continue
            b, feats = slot.last_bar, slot.last_feats
            if reason == "daily_settlement_rebalance":
                # Settlement rebalance runs at most once per root per ET date and only for roots whose OWN settlement
                # bar has arrived (metals 13:30 / grains 14:15 / energy 14:30 ET stagger across live polls).
                d_settle = b.ts.astimezone(ET).date()
                if slot.pending_settle_day != d_settle or slot.last_rebalance_day == d_settle:
                    continue
                slot.last_rebalance_day = d_settle
            timed, frac, binding, m_corr, m_ev = self._compute_root_target(
                root, eq, n_eff_map.get(root, n_eff_val), regimes
            )
            slot.target_contracts = timed
            slot.fractional_target = round(frac, 3)
            slot.binding_cap = binding

            prices_map[root] = b.close
            contracts_map[root] = b.held_contract
            dirs_map[root] = self._effective_direction(feats)
            carry_map[root] = feats.carry_comp
            trend_map[root] = feats.trend_comp
            rv_map[root] = feats.rv_ewma_ann
            vfc_map[root] = feats.vol_fc_ann
            ft_map[root] = feats.f_tilde
            fr_map[root] = fear_rising(feats, slot.regime.p)
            atr_map[root] = feats.atr_1d or max(b.close * 0.018, slot.spec.tick * 10)
            mcorr_map[root] = m_corr
            mev_map[root] = m_ev
            rep_now = self._sentiment_report(slot)
            slot.signals = rep_now
            entry_ok_map[root] = rep_now is None or rep_now.ok
            features_map[root] = feats
            wr_map[root] = self.world_risk_tracker.context_for(root, b.ts)

            cur_qty = self.broker.direction_position(root)
            ec = self._evaluate_direction_edge_cost(slot, cur_qty, timed)
            slot.edge_cost = ec
            if timed == cur_qty:
                # Log which upstream sizing/timing gate prevented a desired entry when flat or under-sized
                if abs(frac) > 1e-6 and abs(cur_qty) < abs(frac) and binding not in ("vol_target", "flat_signal"):
                    self._record_gate_block(
                        ts, root, normalize_binding_gate(binding), f"frac={frac:+.3f}, cur={cur_qty:+.3f}"
                    )
                pos_h = self.broker.positions.get(f"direction:{root}")
                if self.execution_adapter.is_live and pos_h is not None and pos_h.qty != 0 and not b.limit_locked:
                    # Held position: re-peg the daily disaster stop (locally and on the working broker stop).
                    pos_h.stop_price = self.broker._disaster_stop(
                        slot.spec, b.close, pos_h.qty, atr_map[root], k_stop=self.broker.dir_k_stop
                    )
                    self._sync_live_stop(root)
                continue

            # Reductions toward 0 are always permitted; risk-increasing entries respect roll/event/breaker/edge gates
            increasing = abs(timed) > abs(cur_qty) or (timed != 0 and cur_qty != 0 and (timed > 0) != (cur_qty > 0))
            d_et = b.ts.astimezone(ET).date()
            roll_blk = in_roll_window(slot.spec, d_et, hol=self.hol)
            ev_state_now = scheduled_event_state(root, b.ts, self.hol)
            ev_blk = ev_state_now.blackout
            sig_rep: GateReport | None = None
            if increasing:
                if not self.breaker.record_opportunity():
                    self._record_gate_block(
                        ts, root, EntryGate.BREAKER, f"state={self.breaker.state.value}", emit_event=True
                    )
                    continue
                if slot.stale:
                    self._record_gate_block(ts, root, EntryGate.STALE_DATA, "stale feed bar", emit_event=True)
                    continue
                if roll_blk:
                    self._record_gate_block(ts, root, EntryGate.ROLL_WINDOW, f"d={d_et.isoformat()}", emit_event=True)
                    continue
                if ev_blk:
                    self._record_gate_block(
                        ts, root, EntryGate.EVENT_BLACKOUT, ev_state_now.active_event or "tier_a_event", emit_event=True
                    )
                    continue
                sig_rep = self._gate_entry(slot, ts, "direction")
                if sig_rep is None:  # sentiment gate: keep the risk-reducing part only
                    self._record_gate_block(ts, root, EntryGate.SENTIMENT_GATE, "stale_or_missing_input")
                    timed = self.broker.quantize(gate_increase(float(cur_qty), float(timed), False))
                    slot.target_contracts = timed
                    slot.binding_cap = "sentiment_gate"
                    if timed == cur_qty:
                        continue
                if ec is not None and ec.suppressed:
                    # Pre-trade edge-vs-cost gate: suppress risk-increasing leg when edge < friction.
                    # Keep slot.target_contracts as the desired target so the pre-trade meter continues
                    # showing the exact suppressed delta, while executing only any risk-reducing part.
                    self._record_gate_block(
                        ts,
                        root,
                        EntryGate.EDGE_BELOW_COST,
                        f"edge={ec.expected_edge_bps:.1f}bp<cost={ec.total_cost_bps:.1f}bp",
                    )
                    timed = self.broker.quantize(gate_increase(float(cur_qty), float(timed), False))
                    slot.binding_cap = "edge_below_cost"
                    slot.edge_suppressed_count += 1
                    esig = f"dir:{ec.action}:{round(ec.net_edge_ticks, 1)}"
                    if esig != slot.edge_suppress_sig:
                        slot.edge_suppress_sig = esig
                        self._emit_event(
                            ts,
                            "edge_cost_suppressed",
                            "info",
                            f"{root}: {ec.action} suppressed — expected edge {ec.expected_edge_ticks:.2f}t "
                            f"(${ec.expected_edge_usd:.2f}) < friction {ec.total_cost_ticks:.2f}t "
                            f"(${ec.total_cost_usd:.2f})",
                            ec.as_dict(),
                        )
                    if timed == cur_qty:
                        continue
                else:
                    slot.edge_suppress_sig = ""

            # Market sanity check (crossed/inverted OHLC or fat-finger print) before submitting orders
            delta_qty = timed - cur_qty
            if abs(delta_qty) > 1e-9:
                sanity = check_market_sanity(b, prev_close=slot.prev_day_close)
                if not sanity.ok:
                    self._record_gate_block(ts, root, EntryGate.MARKET_SANITY, ", ".join(sanity.faults))
                    self._emit_event(
                        ts,
                        "market_sanity_fault",
                        "error",
                        f"{root}: order blocked by market sanity guard ({', '.join(sanity.faults)})",
                        {"root": root, "faults": sanity.faults},
                    )
                    self.store.append_audit(
                        ts=ts.isoformat(),
                        kind="risk_check",
                        payload={"root": root, "check": "market_sanity", "ok": False, "faults": sanity.faults},
                    )
                    continue

            exec_target = timed
            exec_ref_price = b.close
            shadow_sim_px: float | None = None
            cid: str | None = None
            if abs(delta_qty) > 1e-9:
                order_side: OrderSide = "BUY" if delta_qty > 0 else "SELL"
                exec_sym = slot.spec.exec_symbol(self.settings.prefer_micro)
                exec_con = exec_contract_code(slot.spec, b.held_contract, self.settings.prefer_micro)
                shadow_sim_px, _ = self.broker._exec_price(slot.spec, b.close, delta_qty, slot.regime.state)
                cid = make_client_order_id(
                    ts=ts,
                    root=root,
                    contract=b.held_contract,
                    sleeve="direction",
                    hypothesis="H5+H6",
                    side=order_side,
                    qty=abs(delta_qty),
                    tag=reason,
                )
                self.parity.record_intended(
                    client_order_id=cid,
                    ts=ts,
                    root=root,
                    exec_symbol=exec_sym,
                    contract=exec_con,
                    sleeve="direction",
                    hypothesis="H5+H6",
                    side=order_side,
                    intended_qty=abs(delta_qty),
                    intended_price=b.close,
                    intended_cost_usd=ec.total_cost_usd if ec is not None else 0.0,
                )
                if self.execution_adapter.is_live:
                    is_flip = cur_qty != 0 and timed != 0 and (timed > 0) != (cur_qty > 0)
                    is_reduction_or_exit = (
                        not is_flip and cur_qty != 0 and (timed == 0 or abs(timed) < abs(cur_qty))
                    )
                    tick_sz = slot.spec.tick
                    if is_flip:
                        # Sign flip = two broker steps: (1) reduce-only close of the old side + cancel its stop, then
                        # (2) a fresh bracket for the new side. One bracket of |timed - cur| would be mis-sized and
                        # would leave the old working stop attached to the wrong side.
                        close_side: OrderSide = "SELL" if cur_qty > 0 else "BUY"
                        close_cid = make_client_order_id(
                            ts=ts,
                            root=root,
                            contract=b.held_contract,
                            sleeve="direction",
                            hypothesis="H5+H6",
                            side=close_side,
                            qty=abs(cur_qty),
                            tag=f"{reason}:flip_close",
                        )
                        rec1, res1, ack_ms = self.order_router.submit_market(
                            client_order_id=close_cid,
                            root=root,
                            exec_symbol=exec_sym,
                            contract=exec_con,
                            sleeve="direction",
                            hypothesis="H5+H6",
                            side=close_side,
                            qty=int(round(abs(cur_qty))),
                            ref_price=b.close,
                            reduce_only=True,
                        )
                        if res1 is not None and res1.raw.get("fill_id"):
                            self.order_router.known_fill_ids.add(str(res1.raw["fill_id"]))
                        closed_q = int(min(abs(cur_qty), rec1.filled_qty)) if res1 is not None else 0
                        if rec1.status in ("REJECTED", "CANCELLED", "UNKNOWN") or closed_q <= 0:
                            self.parity.record_broker(
                                cid,
                                qty=0,
                                price=0.0,
                                cost_usd=0.0,
                                status=rec1.status,
                                ack_latency_ms=ack_ms,
                            )
                            self._handle_live_order_fault(ts, root, rec1, cid)
                            slot.last_rebalance_day = d_et
                            continue
                        sgn_cur = 1.0 if cur_qty > 0 else -1.0
                        exec_target = cur_qty - sgn_cur * closed_q
                        tot_q = float(closed_q)
                        tot_notional = closed_q * (rec1.avg_fill_price or b.close)
                        tot_cost = float(res1.raw.get("commission", 0.0)) if res1 is not None else 0.0
                        last_status = rec1.status
                        if closed_q >= abs(cur_qty):
                            self.order_router.cancel_protective_stops_for_symbol(exec_sym, sleeve="direction")
                            exec_target = 0
                            stop_dist = self.profile.dir_k_stop * atr_map[root]
                            new_side: OrderSide = "BUY" if timed > 0 else "SELL"
                            stop_px = round_to_tick(
                                max(tick_sz, b.close - stop_dist if new_side == "BUY" else b.close + stop_dist),
                                tick_sz,
                            )
                            rec2, res2, ack2 = self.order_router.submit_bracket(
                                client_order_id=cid,
                                root=root,
                                exec_symbol=exec_sym,
                                contract=exec_con,
                                sleeve="direction",
                                hypothesis="H5+H6",
                                side=new_side,
                                qty=int(round(abs(timed))),
                                stop_price=stop_px,
                                ref_price=b.close,
                            )
                            ack_ms = max(ack_ms, ack2)
                            last_status = rec2.status
                            if res2 is not None and res2.raw.get("fill_id"):
                                self.order_router.known_fill_ids.add(str(res2.raw["fill_id"]))
                            if (
                                res2 is None
                                or rec2.status in ("REJECTED", "CANCELLED", "UNKNOWN")
                                or rec2.filled_qty <= 0
                            ):
                                self._handle_live_order_fault(ts, root, rec2, cid)  # old side is already flat
                            else:
                                open_q = int(min(abs(timed), rec2.filled_qty))
                                exec_target = open_q if timed > 0 else -open_q
                                tot_q += open_q
                                tot_notional += open_q * (rec2.avg_fill_price or b.close)
                                tot_cost += float(res2.raw.get("commission", 0.0)) if res2 is not None else 0.0
                        self.parity.record_broker(
                            cid,
                            qty=int(tot_q),
                            price=tot_notional / tot_q if tot_q > 0 else 0.0,
                            cost_usd=tot_cost,
                            status=last_status,
                            ack_latency_ms=ack_ms,
                        )
                    else:
                        if is_reduction_or_exit:
                            ord_rec, brk_res, ack_ms = self.order_router.submit_market(
                                client_order_id=cid,
                                root=root,
                                exec_symbol=exec_sym,
                                contract=exec_con,
                                sleeve="direction",
                                hypothesis="H5+H6",
                                side=order_side,
                                qty=int(round(abs(delta_qty))),
                                ref_price=b.close,
                                reduce_only=True,
                            )
                        else:
                            stop_dist = self.profile.dir_k_stop * atr_map[root]
                            stop_px = round_to_tick(
                                max(tick_sz, b.close - stop_dist if order_side == "BUY" else b.close + stop_dist),
                                tick_sz,
                            )
                            ord_rec, brk_res, ack_ms = self.order_router.submit_bracket(
                                client_order_id=cid,
                                root=root,
                                exec_symbol=exec_sym,
                                contract=exec_con,
                                sleeve="direction",
                                hypothesis="H5+H6",
                                side=order_side,
                                qty=int(round(abs(delta_qty))),
                                stop_price=stop_px,
                                ref_price=b.close,
                            )
                        self.parity.record_broker(
                            cid,
                            qty=ord_rec.filled_qty,
                            price=ord_rec.avg_fill_price,
                            cost_usd=float(brk_res.raw.get("commission", 0.0)) if brk_res is not None else 0.0,
                            status=ord_rec.status,
                            ack_latency_ms=ack_ms,
                        )
                        if ord_rec.status in ("REJECTED", "CANCELLED", "UNKNOWN"):
                            self._handle_live_order_fault(ts, root, ord_rec, cid)
                            slot.last_rebalance_day = d_et
                            continue
                        if ord_rec.filled_qty <= 0:
                            # Working order awaiting async fill — do not mutate local position until filled
                            slot.last_rebalance_day = d_et
                            continue
                        exec_target = cur_qty + (ord_rec.filled_qty if delta_qty > 0 else -ord_rec.filled_qty)
                        if ord_rec.avg_fill_price > 0.0:
                            exec_ref_price = ord_rec.avg_fill_price
                        if brk_res is not None and brk_res.raw.get("fill_id"):
                            self.order_router.known_fill_ids.add(str(brk_res.raw["fill_id"]))

            prev_fills_len = len(self.broker.fills)
            breaker_derisk = self.breaker.risk_scale() < 1.0 and abs(exec_target) < abs(cur_qty)
            fill, c_cnt = self.broker.rebalance_direction_book(
                ts=ts,
                root=root,
                contract=b.held_contract,
                target_qty=exec_target,
                ref_price=exec_ref_price,
                atr_1d=atr_map[root],
                regime=slot.regime.state,
                limit_locked=b.limit_locked,
                reason=reason,
                bypass_min_trade=breaker_derisk,
            )
            if self.execution_adapter.is_live:
                # Resize / re-peg (or cancel) the working broker stop to mirror the post-rebalance local stop.
                self._sync_live_stop(root)
            if fill is None and abs(delta_qty) > 1e-9 and self.lot_step and not b.limit_locked:
                self._record_gate_block(ts, root, EntryGate.MIN_TRADE_NOTIONAL, f"delta={delta_qty:+.4f}")
            closed_for_prob += c_cnt
            if fill is not None:
                if self.redesign_controller is not None:
                    new_pos_q = self.broker.direction_position(root)
                    self.redesign_controller.record_trade_ref(root, 0.0 if new_pos_q == 0 else frac)
                if cid is not None:
                    sim_px = (
                        shadow_sim_px
                        if (self.execution_adapter.is_live and shadow_sim_px is not None)
                        else fill.price
                    )
                    self.parity.record_simulated(
                        cid,
                        qty=abs(fill.qty),
                        price=sim_px,
                        cost_usd=fill.commission,
                    )
                    self.store.append_audit(
                        ts=ts.isoformat(),
                        kind="order_fill",
                        payload={
                            "client_order_id": cid,
                            "root": root,
                            "contract": fill.contract,
                            "qty": fill.qty,
                            "price": fill.price,
                            "commission": fill.commission,
                            "sleeve": "direction",
                            "live_routed": self.execution_adapter.is_live,
                        },
                    )
                if len(self.broker.fills) - prev_fills_len >= 2:
                    self._record_fill(self.broker.fills[prev_fills_len], None, pos_qty_after=0)
                self._record_fill(fill, sig_rep, pos_qty_after=self.broker.direction_position(root))
                mf_now = m_fear(feats.f_tilde, kappa=self.fear_kappa, floor=self.fear_floor)
                d_logged = dirs_map.get(root, feats.direction)
                self._emit_event(
                    ts,
                    "direction_rebalance",
                    "trade",
                    f"{fill.exec_symbol} ({fill.contract}) {fmt_qty(fill.qty)} @ {fill.price:g} "
                    f"[D={d_logged:+.2f}, M_fear={mf_now:.2f}, cap={binding}]",
                    {
                        "root": root,
                        "contract": fill.contract,
                        "qty": fill.qty,
                        "price": fill.price,
                        "direction": round(d_logged, 3),
                        "binding": binding,
                        "signals": sig_rep.as_dict() if sig_rep is not None else None,
                    },
                )
            slot.last_rebalance_day = d_et

        # Update all 5 parallel twin ledgers + fractional shadow ledger on identical prices!
        if active_tuple:
            self.ledgers.on_daily_settlement(
                active_roots=active_tuple,
                prices=prices_map,
                contracts=contracts_map,
                directions=dirs_map,
                rv_anns=rv_map,
                vol_fc_anns=vfc_map,
                f_tildes=ft_map,
                fear_risings=fr_map,
                atr_1ds=atr_map,
                regimes=regimes,
                m_cb=self.breaker.risk_scale(),
                m_corrs=mcorr_map,
                m_events=mev_map,
                n_eff=n_eff_val,
                sigma_target=self.settings.eff_sigma_target,
                book_risk_frac=self.settings.eff_book_risk_frac,
                base_sigma_target=self.settings.sigma_target_ann,
                base_book_risk_frac=self.settings.book_risk_frac,
                entry_ok=entry_ok_map,
                carry_comps=carry_map,
                trend_comps=trend_map,
                features_by_root=features_map,
                world_risk_by_root=wr_map,
                live_profile=self.profile,
                fear_kappa=self.fear_kappa,
                fear_floor=self.fear_floor,
                min_trade_notional=self.settings.min_trade_notional,
            )

        # Daily utilisation publication: realised vol / target vol, gross notional / cap, & gate blocks.
        eq_post = self.broker.equity()
        self._daily_settlement_eq.append(eq_post)
        util = self._utilisation_metrics(eq_post)
        util_payload = {
            **util,
            "gross_notional": round(self.broker.gross_notional(), 2),
            "gross_notional_cap": round(
                max_gross_leverage(self.settings.margin_model, self.settings.cfd_max_portfolio_leverage)
                * max(eq_post, 1.0),
                2,
            ),
            "gate_blocks_today": dict(self._daily_gate_blocks),
            "pre_event_trims_total": self._pre_event_trims,
        }
        self.store.append_audit(ts=ts.isoformat(), kind="daily_utilisation", payload=util_payload)
        self._emit_event(
            ts,
            "utilisation_report",
            "warn" if util["underutilized"] else "info",
            f"Daily utilisation: vol {util['realised_vol_ann'] * 100:.2f}% / {util['target_vol_ann'] * 100:.1f}% "
            f"({util['vol_utilization_ratio'] * 100:.1f}%), "
            f"gross/cap {util['gross_notional_utilization_ratio'] * 100:.1f}%"
            + (" [UNDERUTILISED <20%]" if util["underutilized"] else ""),
            util_payload,
        )

        if closed_for_prob > 0:
            self._update_breaker(ts, trades_closed=closed_for_prob)
        return self._record_closed_trades(prev_closed)

    def _update_breaker(self, ts: datetime, trades_closed: int = 0) -> None:
        eq = self.broker.equity()
        et_now = ts.astimezone(ET)
        cme_day = et_now.date() if et_now.hour < 18 else date.fromordinal(et_now.date().toordinal() + 1)
        if self._last_cme_session_date != cme_day:
            self.breaker.new_session(eq)
            self._last_cme_session_date = cme_day

        # One equity mark per ET trading date (the window is 20 SESSIONS regardless of bar cadence / root count):
        # update today's mark intraday, append when the date advances.
        d_mark = et_now.date()
        if self._eq_20d_last_day == d_mark and self._eq_20d:
            self._eq_20d[-1] = eq
        else:
            self._eq_20d.append(eq)
            self._eq_20d_last_day = d_mark
        peak_20d = max(self._eq_20d) if self._eq_20d else eq
        any_panic = any(s.regime.state is Regime.PANIC for s in self.slots.values())
        prev_state = self.breaker.state
        prev_daily = self.breaker.daily_stopped
        new_state = self.breaker.update(ts, eq, peak_20d, in_panic=any_panic, trades_closed=trades_closed)
        if new_state != prev_state or (self.breaker.daily_stopped and not prev_daily):
            msg = f"Circuit breaker: {prev_state.value} -> {new_state.value}" + (
                " (2% CME daily loss stop tripped)" if self.breaker.daily_stopped else ""
            )
            self._emit_event(
                ts,
                "breaker_transition",
                "warn" if new_state is not BreakerState.LOCKED else "error",
                msg,
                {"state": new_state.value, "equity": round(eq, 2)},
            )
            sev = (
                "critical"
                if (new_state in (BreakerState.LOCKED, BreakerState.HALTED) or self.breaker.daily_stopped)
                else ("warn" if new_state in (BreakerState.RISK_HALVED, BreakerState.PROBATION) else "info")
            )
            self._dispatch_alert(
                kind="breaker_transition",
                severity=sev,
                title=f"Circuit Breaker · {prev_state.value.upper()} → {new_state.value.upper()}",
                message=f"{msg} | Equity ${eq:,.2f}, M_CB ×{self.breaker.risk_scale():.2f}",
                dedup_key=f"breaker:{prev_state.value}:{new_state.value}:{int(self.breaker.daily_stopped)}",
                data={
                    "prev_state": prev_state.value,
                    "state": new_state.value,
                    "daily_stopped": self.breaker.daily_stopped,
                    "equity": round(eq, 2),
                    "risk_scale": self.breaker.risk_scale(),
                },
            )
            self._persist_state(force=True)

    # ---- Bar Processing Step ---------------------------------------------------------------

    def step_bars(
        self,
        bars_by_root: dict[str, list[CommodityBar]],
        new_news: list[ScoredNewsItem] | None = None,
        *,
        broadcast: bool = True,
        commit: bool = True,
    ) -> None:
        events_before = len(self.events)
        fills_before_id = self.fills[-1].id if self.fills else 0
        new_trades: list[TradeView] = []
        tick_bars: dict[str, BarPoint] = {}
        bar_vols: dict[str, float] = {}
        self._sync_conflicts()

        if new_news:
            for ni in new_news:
                self._persist_news(ni)
                cleared_roots = self.world_risk_tracker.ingest_news(ni)
                if cleared_roots and self.compiled_strategy is not None:
                    r_decay = self.compiled_strategy.manifest.world_risk.relief_decay_mult
                    if r_decay < 0.999:
                        for cr in cleared_roots:
                            sl_cr = self.slots.get(cr)
                            if sl_cr is not None and sl_cr.features._news_ewma.value is not None:
                                sl_cr.features._news_ewma.value *= r_decay
                if ni.urgency >= 0.60:
                    self._emit_event(
                        ni.available_ts,
                        "news_wire",
                        "info" if ni.urgency < 0.80 else "warn",
                        f"[{ni.source}] {ni.channel} ({','.join(ni.commodities)}): {ni.headline[:110]}",
                        {"cluster_id": ni.cluster_id, "urgency": ni.urgency},
                    )
                # §8.1 Event-driven fast shock override for high-urgency Tier-1 arrivals
                if ni.tier1 and ni.urgency >= 0.80 and self.settings.event_shock_mode != "legacy":
                    self._contained_event_shock(ni)
                elif ni.tier1 and ni.urgency >= 0.80:
                    for r_hit in ni.commodities:
                        slot_h = self.slots.get(r_hit)
                        if slot_h and slot_h.last_feats:
                            shock_f = slot_h.last_feats.f + ni.fear_pressure.get(r_hit, 0.0) * 1.5
                            _, tr = slot_h.regime.on_item(
                                ni.available_ts,
                                shock_f,
                                max(slot_h.last_feats.f_vel, 1.6),
                                slot_h.last_feats.structural_stress,
                            )
                            if tr is not None:
                                self._emit_event(
                                    ni.available_ts,
                                    "regime_transition",
                                    "warn",
                                    f"{r_hit} immediate event shock: {tr.prev.value} -> {tr.curr.value} ({tr.rule})",
                                    {"root": r_hit, "rule": tr.rule},
                                )

        settlement_triggered = False
        latest_ts = self.market_time
        self._check_feed_health(datetime.now(UTC))

        for root in self.universe_order:
            slot = self.slots[root]
            for bar in bars_by_root.get(root, []):
                faults = validate_commodity_bar(bar)
                if faults:
                    slot.stale = True
                    self.data_fault = True
                    self._emit_event(
                        bar.ts,
                        "data_fault",
                        "error",
                        f"{root} bar validation failed ({', '.join(faults)}); {root} entries frozen.",
                        {"root": root, "faults": faults},
                    )
                    self._dispatch_alert(
                        kind="stale_feed",
                        severity="critical",
                        title=f"Stale / Faulty Feed · {root}",
                        message=f"{root} bar validation failed ({', '.join(faults)}); new entries frozen.",
                        dedup_key=f"stale_feed:fault:{root}",
                        data={"root": root, "faults": faults},
                    )
                    continue
                slot.stale = False

                # 1. Execute calendar-spread roll BEFORE marking if held contract rolled (§8 item 3)
                pos_dir = self.broker.positions.get(f"direction:{root}")
                if pos_dir is not None and pos_dir.contract != bar.held_contract:
                    atr_r = (
                        slot.last_feats.atr_1d
                        if (slot.last_feats and slot.last_feats.atr_1d)
                        else max(bar.close * 0.018, slot.spec.tick * 10)
                    )
                    roll_near = bar.f1 if bar.f1 > 0 else pos_dir.mark_price
                    roll_far = bar.f2 if bar.f2 > 0 else bar.open
                    if self.execution_adapter.is_live:
                        exec_sym_r = pos_dir.exec_symbol
                        roll_res = self.order_router.submit_roll(
                            CalendarSpreadRollRequest(
                                root=root,
                                exec_symbol=exec_sym_r,
                                from_contract=exec_contract_code(
                                    slot.spec, pos_dir.contract, self.settings.prefer_micro
                                ),
                                to_contract=exec_contract_code(
                                    slot.spec, bar.held_contract, self.settings.prefer_micro
                                ),
                                qty=int(round(pos_dir.qty)),
                                stop_price=round_to_tick(
                                    self.broker._disaster_stop(
                                        slot.spec, roll_far, pos_dir.qty, atr_r, k_stop=self.broker.dir_k_stop
                                    ),
                                    slot.spec.tick,
                                ),
                            )
                        )
                        for leg in ("front", "back"):
                            leg_raw = roll_res.raw.get(leg) if isinstance(roll_res.raw, dict) else None
                            if isinstance(leg_raw, dict) and leg_raw.get("fill_id"):
                                self.order_router.known_fill_ids.add(str(leg_raw["fill_id"]))
                        if roll_res.status in ("REJECTED", "CANCELLED", "UNKNOWN"):
                            self._emit_event(
                                bar.ts,
                                "live_order_fault",
                                "error",
                                f"{root}: live calendar roll {roll_res.status}; local contract NOT rolled",
                                {"root": root, "status": roll_res.status, "roll_order_id": roll_res.roll_order_id},
                            )
                            self._halt_on_control_breach(
                                bar.ts,
                                f"Live calendar roll fault on {root}: {roll_res.status}",
                                {"root": root, "status": roll_res.status},
                            )
                            continue
                        # The old-contract stop is dead after the roll; the new one is attached below.
                        self.order_router.cancel_protective_stops_for_symbol(exec_sym_r, sleeve="direction")
                        fronts = roll_res.raw.get("front") if isinstance(roll_res.raw, dict) else None
                        backs = roll_res.raw.get("back") if isinstance(roll_res.raw, dict) else None
                        px_f = float((fronts or {}).get("avg_fill_price", 0.0) or 0.0)
                        px_b = float((backs or {}).get("avg_fill_price", 0.0) or 0.0)
                        roll_near = px_f if px_f > 0 else roll_near
                        roll_far = px_b if px_b > 0 else roll_far
                    roll_rec = self.broker.execute_calendar_roll(
                        ts=bar.ts,
                        root=root,
                        to_contract=bar.held_contract,
                        near_price=roll_near,
                        far_price=roll_far,
                        atr_1d=atr_r,
                    )
                    if roll_rec is not None and self.execution_adapter.is_live:
                        self._attach_live_stop_after_roll(bar.ts, root, slot, roll_res)
                    if roll_rec is not None:
                        self._record_roll(roll_rec)
                        roll_msg = (
                            f"Calendar roll {roll_rec.exec_symbol}: {roll_rec.from_contract} -> {roll_rec.to_contract} "
                            f"({fmt_qty(roll_rec.qty)} lots, cost ${roll_rec.roll_cost_usd:.2f})"
                        )
                        self._emit_event(
                            bar.ts,
                            "contract_roll",
                            "trade",
                            roll_msg,
                            asdict(roll_rec),
                        )
                        self._dispatch_alert(
                            kind="upcoming_roll",
                            severity="info",
                            title=f"Contract Rolled · {roll_rec.exec_symbol}",
                            message=roll_msg,
                            dedup_key=f"roll_exec:{root}:{roll_rec.from_contract}:{roll_rec.to_contract}",
                            data=asdict(roll_rec),
                        )
                self._check_upcoming_roll_alert(slot, bar.ts)

                # 2. Mark positions & trigger protective stops / 2R targets / retractions
                prev_closed = len(self.broker.closed_trades)
                fills, closed_prob = self.broker.on_bar_mark_and_stops(
                    ts=bar.ts,
                    root=root,
                    contract=bar.held_contract,
                    open_px=bar.open,
                    high_px=bar.high,
                    low_px=bar.low,
                    close_px=bar.close,
                    regime=slot.regime.state,
                    limit_locked=bar.limit_locked,
                    retracted_clusters=self.news_tracker.retracted_clusters,
                    conflicted_episodes=slot.panic_kind.conflicts,
                    live_exit=self._live_exit_cb(bar.ts, "tactical_software_exit"),
                )
                if self.execution_adapter.is_live:
                    for fl in fills:
                        self.order_router.cancel_protective_stops_for_symbol(fl.exec_symbol, sleeve=fl.sleeve)
                    if f"tactical:{root}" in self.broker.positions:
                        self._sync_live_stop(root, "tactical")
                for fl in fills:
                    self._record_fill(fl)
                    if "stop" in fl.reason:
                        self.locks.start_cooldown(fl.hypothesis, root, bar.ts)
                    self._emit_event(
                        bar.ts,
                        "protective_exit",
                        "trade",
                        f"{fl.exec_symbol} ({fl.contract}) exit {fmt_qty(fl.qty)} @ {fl.price:g} "
                        f"({fl.reason}, P&L ${fl.realized_pnl:+.2f})",
                        {"root": root, "reason": fl.reason, "pnl": round(fl.realized_pnl, 2)},
                    )
                    if fl.reason == "disaster_stop":
                        self._dispatch_alert(
                            kind="disaster_stop",
                            severity="critical",
                            title=f"DISASTER STOP · {fl.exec_symbol} ({fl.contract})",
                            message=(
                                f"Stopped out {fmt_qty(fl.qty)} @ {fl.price:g} | "
                                f"Realized P&L ${fl.realized_pnl:+.2f} | Regime {slot.regime.state.value.upper()}"
                            ),
                            dedup_key=f"disaster_stop:{root}:{fl.contract}:{bar.ts.isoformat()}",
                            data={
                                "root": root,
                                "exec_symbol": fl.exec_symbol,
                                "contract": fl.contract,
                                "qty": fl.qty,
                                "price": fl.price,
                                "pnl": round(fl.realized_pnl, 2),
                            },
                        )
                new_trades.extend(self._record_closed_trades(prev_closed))

                # 3. Update feature engine (+ conflict channel ΔF on F), 1h Panama aggregator, and RegimeMachine
                feats = self._features_update(slot, bar)
                self._record_bar_provenance(slot, bar, feats)
                slot.hours.update(bar, feats.g_tilde)
                slot.f_vel_hist.append(feats.f_vel)
                slot.g_hist.append(feats.g_tilde)
                if bar.session_close:
                    slot.prev_day_close = bar.close
                    if bar.held_ret_1d is not None and math.isfinite(bar.held_ret_1d):
                        slot.daily_rets.append(bar.held_ret_1d)

                prev_reg = slot.regime.state
                curr_reg, tr = slot.regime.update(
                    bar.ts,
                    feats.f_tilde,
                    feats.f_vel,
                    feats.g_tilde,
                    feats.structural_stress,
                    f_unsmoothed=feats.f,
                    active=bar.active_session,
                )
                if tr is not None:
                    if curr_reg is Regime.PANIC and prev_reg is not Regime.PANIC:
                        slot.features.reset_panic_episode_spread()
                    self._emit_event(
                        bar.ts,
                        "regime_transition",
                        "warn" if curr_reg in (Regime.ANXIETY, Regime.PANIC) else "info",
                        f"{root} regime: {tr.prev.value.upper()} -> {tr.curr.value.upper()} ({tr.rule})",
                        {"root": root, "prev": tr.prev.value, "curr": tr.curr.value, "rule": tr.rule},
                    )

                ep_panic = slot.panic_ep.update(bar.ts, curr_reg is Regime.PANIC)
                ep_euph = slot.euph_ep.update(bar.ts, curr_reg is Regime.EUPHORIA)
                ep_cs = slot.cshort_ep.update(bar.ts, crowded_short(feats, slot.regime.p))
                if curr_reg is Regime.PANIC:
                    pk = classify(
                        feats.d_ry_5d_z,
                        feats.ret_5d_z,
                        self._stress_breadth(),
                        bool(bar.vix and bar.vix >= 28.0),
                    )
                    slot.panic_kind.update(ep_panic, pk)

                slot.last_bar = bar
                slot.last_feats = feats
                if slot.live_ts is not None and bar.ts >= slot.live_ts:
                    slot.live_price = None
                    slot.live_ts = None
                slot.signals = self._sentiment_report(slot)  # API status (entries re-check on decision)
                latest_ts = max(latest_ts, bar.ts) if latest_ts else bar.ts
                self.bars_processed += 1

                # 4. Enforce margin call & update circuit breaker + twin marks
                prev_mc = len(self.broker.closed_trades)
                mc_fills = self.broker.enforce_margin_call(
                    bar.ts,
                    {r: (self.slots[r].last_bar.close if self.slots[r].last_bar else 0.0) for r in self.universe_order},
                    self._regimes_map(),
                    live_exit=self._live_exit_cb(bar.ts, "margin_call"),
                )
                for mcf in mc_fills:
                    if self.execution_adapter.is_live:
                        self._sync_live_stop(mcf.root, mcf.sleeve)
                    self._record_fill(mcf)
                    self._emit_event(
                        bar.ts,
                        "margin_call",
                        "error",
                        f"Forced margin reduction on {mcf.exec_symbol}: {fmt_qty(mcf.qty)} @ {mcf.price:g}",
                        {"root": mcf.root, "qty": mcf.qty},
                    )
                    self._dispatch_alert(
                        kind="disaster_stop",
                        severity="critical",
                        title=f"MARGIN CALL · {mcf.exec_symbol}",
                        message=(
                            f"Forced liquidation {fmt_qty(mcf.qty)} @ {mcf.price:g} "
                            f"(P&L ${mcf.realized_pnl:+.2f})."
                        ),
                        dedup_key=f"margin_call:{mcf.root}:{bar.ts.isoformat()}",
                        data={"root": mcf.root, "qty": mcf.qty, "price": mcf.price},
                    )
                new_trades.extend(self._record_closed_trades(prev_mc))

                self._update_breaker(bar.ts, trades_closed=closed_prob)
                eq_now = self.broker.equity()
                self.ledgers.mark_bar(root, bar.held_contract, bar.close, eq_now)
                self.ledgers.on_bar_managed_tactical(
                    bar=bar,
                    regime=slot.regime.state,
                    retracted_clusters=self.news_tracker.retracted_clusters,
                )

                # 4b. Intraday pre-event existing-position trim ahead of Tier-A releases ([-120m, -15m])
                if root in self.active_roots and not bar.limit_locked and not bar.session_close:
                    new_trades.extend(self._evaluate_pre_event_trim(slot, bar, feats))

                # 5. Evaluate Intraday Overlays (H2a, H2a-S, H4a) & Tactical Hypotheses (H1, H3)
                if root in self.active_roots and bar.active_session and not bar.limit_locked:
                    new_trades.extend(self._evaluate_intraday_hypotheses(slot, bar, feats, ep_panic, ep_euph, ep_cs))

                if bar.session_close:
                    settlement_triggered = True
                    slot.pending_settle_day = bar.ts.astimezone(ET).date()

                bp = BarPoint(
                    ts=bar.ts,
                    root=root,
                    contract=bar.held_contract,
                    open=bar.open,
                    high=bar.high,
                    low=bar.low,
                    close=bar.close,
                    panama_close=bar.panama_close,
                    f_tilde=round(feats.f_tilde, 4),
                    g_tilde=round(feats.g_tilde, 4),
                    f_vel=round(feats.f_vel, 4),
                    iv30_pct=round(feats.iv30_pct, 3),
                    roll_yield_sa=round(feats.roll_yield_sa, 4),
                    direction=round(feats.direction, 4),
                    equity=round(self.broker.equity(), 2),
                    regime=curr_reg.value,  # type: ignore[arg-type]
                    structural_stress=feats.structural_stress,
                )
                slot.history.append(bp)
                tick_bars[root] = bp
                bar_vols[root] = bar.volume

        stepped_ticks: dict[str, TickPoint] = {}
        if latest_ts is not None:
            self.market_time = latest_ts
            if settlement_triggered:
                new_trades.extend(self._rebalance_universe(latest_ts))
                # Post-rebalance overnight pre-event trim for any root facing a Tier-A release next business day
                for r_ev in self.universe_order:
                    sl_ev = self.slots[r_ev]
                    if (
                        r_ev in self.active_roots
                        and sl_ev.last_bar is not None
                        and sl_ev.last_feats is not None
                        and sl_ev.last_bar.session_close
                        and not sl_ev.last_bar.limit_locked
                    ):
                        new_trades.extend(self._evaluate_pre_event_trim(sl_ev, sl_ev.last_bar, sl_ev.last_feats))
            else:
                # Refresh live target diagnostics between settlements
                eq = self.broker.equity()
                regs = self._regimes_map()
                active_t = tuple(r for r in self.universe_order if r in self.active_roots)
                ne_map, ne = self._effective_n_map(active_t)
                for r in self.universe_order:
                    t_u, f_u, b_cap, _, _ = self._compute_root_target(r, eq, ne_map.get(r, ne), regs)
                    self.slots[r].target_contracts = t_u
                    self.slots[r].fractional_target = round(f_u, 3)
                    self.slots[r].binding_cap = b_cap
                    self.slots[r].edge_cost = self._evaluate_direction_edge_cost(
                        self.slots[r], self.broker.direction_position(r), t_u
                    )

            eq_final = round(self.broker.equity(), 2)
            for r_b, bp_b in tick_bars.items():
                bp_b.equity = eq_final
                saved_tp = self.slots[r_b].append_tick(
                    TickPoint(
                        ts=bp_b.ts,
                        root=r_b,
                        contract=bp_b.contract,
                        price=round(bp_b.close, 5),
                        volume=round(bar_vols.get(r_b, 0.0), 2),
                        equity=eq_final,
                    )
                )
                if saved_tp is not None:
                    stepped_ticks[r_b] = saved_tp

            self._record_current_equity_point(latest_ts)
            if commit:
                self._persist_state()
                self.store.commit()

        if tick_bars:
            self._world_step()

        new_fills = [fv for fv in self.fills if fv.id > fills_before_id]
        if (tick_bars or new_fills or new_trades) and broadcast and self.hub._subs:
            if self.fills:
                self._last_broadcast_fill_id = self.fills[-1].id
            self._last_broadcast_trade_cnt = len(self.broker.closed_trades)
            msg = TickMessage(
                state=self.snapshot(),
                bars=tick_bars,
                ticks=stepped_ticks,
                events=list(self.events)[events_before:],
                trades=new_trades,
                fills=new_fills,
            )
            self.hub.publish(msg.model_dump_json())

    def step_ticks(
        self,
        raw_ticks: dict[str, RawPriceTick],
        *,
        broadcast: bool = True,
    ) -> None:
        """Mark open positions on live sub-bar ticks, honor protective stops, and stream ``TickMessage``."""
        if not raw_ticks:
            return
        events_before = len(self.events)
        fills_before_id = self.fills[-1].id if self.fills else 0
        new_trades: list[TradeView] = []
        valid_ticks: dict[str, RawPriceTick] = {}
        latest_ts = self.market_time

        for root in self.universe_order:
            rt = raw_ticks.get(root)
            if rt is None or not math.isfinite(rt.price) or rt.price <= -1000.0 or abs(rt.price) >= 900_000.0:
                continue
            slot = self.slots[root]
            prev_mark_px = self._mark_price_for(root)
            valid_ticks[root] = rt

            prev_closed = len(self.broker.closed_trades)
            lim_locked = bool(slot.last_bar.limit_locked) if slot.last_bar else False
            contracts_to_mark: list[tuple[str, float]] = [(rt.contract, rt.price)]
            seen_contracts = {rt.contract}
            for key_alt in (f"direction:{root}", f"tactical:{root}"):
                pos_alt = self.broker.positions.get(key_alt)
                if pos_alt is None or pos_alt.contract in seen_contracts:
                    continue
                seen_contracts.add(pos_alt.contract)
                if slot.last_bar is not None and pos_alt.contract == slot.last_bar.second_contract:
                    alt_px = rt.price + (slot.last_bar.f2 - slot.last_bar.close)
                elif prev_mark_px > 0:
                    alt_px = pos_alt.mark_price + (rt.price - prev_mark_px)
                else:
                    alt_px = rt.price
                contracts_to_mark.append((pos_alt.contract, alt_px))

            fills: list[FuturesFill] = []
            closed_prob = 0
            for mark_contract, mark_px in contracts_to_mark:
                c_fills, c_prob = self.broker.on_bar_mark_and_stops(
                    ts=rt.ts,
                    root=root,
                    contract=mark_contract,
                    open_px=mark_px,
                    high_px=mark_px,
                    low_px=mark_px,
                    close_px=mark_px,
                    regime=slot.regime.state,
                    limit_locked=lim_locked,
                    retracted_clusters=self.news_tracker.retracted_clusters,
                    conflicted_episodes=slot.panic_kind.conflicts,
                    live_exit=self._live_exit_cb(rt.ts, "tactical_software_exit"),
                )
                fills.extend(c_fills)
                closed_prob += c_prob

            if self.execution_adapter.is_live:
                for fl in fills:
                    self.order_router.cancel_protective_stops_for_symbol(fl.exec_symbol, sleeve=fl.sleeve)
                if f"tactical:{root}" in self.broker.positions:
                    self._sync_live_stop(root, "tactical")
            for fl in fills:
                self._record_fill(fl)
                if "stop" in fl.reason:
                    self.locks.start_cooldown(fl.hypothesis, root, rt.ts)
                self._emit_event(
                    rt.ts,
                    "protective_exit",
                    "trade",
                    f"{fl.exec_symbol} ({fl.contract}) exit {fmt_qty(fl.qty)} @ {fl.price:g} "
                    f"({fl.reason}, P&L ${fl.realized_pnl:+.2f})",
                    {"root": root, "reason": fl.reason, "pnl": round(fl.realized_pnl, 2)},
                )
                if fl.reason == "disaster_stop":
                    self._dispatch_alert(
                        kind="disaster_stop",
                        severity="critical",
                        title=f"DISASTER STOP · {fl.exec_symbol} ({fl.contract})",
                        message=(
                            f"Tick stop {fmt_qty(fl.qty)} @ {fl.price:g} | "
                            f"Realized P&L ${fl.realized_pnl:+.2f} | Regime {slot.regime.state.value.upper()}"
                        ),
                        dedup_key=f"disaster_stop:{root}:{fl.contract}:{rt.ts.isoformat()}",
                        data={
                            "root": root,
                            "exec_symbol": fl.exec_symbol,
                            "contract": fl.contract,
                            "qty": fl.qty,
                            "price": fl.price,
                            "pnl": round(fl.realized_pnl, 2),
                        },
                    )
            new_trades.extend(self._record_closed_trades(prev_closed))
            if closed_prob > 0:
                self._update_breaker(rt.ts, trades_closed=closed_prob)

            if slot.live_ts is None or rt.ts >= slot.live_ts:
                slot.live_price = rt.price
                slot.live_ts = rt.ts
            latest_ts = max(latest_ts, rt.ts) if latest_ts else rt.ts

        if not valid_ticks:
            return

        # Intraday marks can breach the daily/20d loss stops between bars: evaluate the breaker on every tick batch.
        self._update_breaker(latest_ts or max(t.ts for t in valid_ticks.values()))

        eq_raw = self.broker.equity()
        eq_now = round(eq_raw, 2)
        regs = self._regimes_map()
        active_t = tuple(r for r in self.universe_order if r in self.active_roots)
        ne_map, ne = self._effective_n_map(active_t)
        for r in self.universe_order:
            t_u, f_u, b_cap, _, _ = self._compute_root_target(r, eq_raw, ne_map.get(r, ne), regs)
            self.slots[r].target_contracts = t_u
            self.slots[r].fractional_target = round(f_u, 3)
            self.slots[r].binding_cap = b_cap
            self.slots[r].edge_cost = self._evaluate_direction_edge_cost(
                self.slots[r], self.broker.direction_position(r), t_u
            )

        out_ticks: dict[str, TickPoint] = {}
        for root, rt in valid_ticks.items():
            slot_r = self.slots[root]
            if slot_r.last_bar is None or rt.contract == slot_r.last_bar.held_contract:
                self.ledgers.mark_bar(root, rt.contract, rt.price, eq_now)
            saved = slot_r.append_tick(
                TickPoint(
                    ts=rt.ts,
                    root=root,
                    contract=rt.contract,
                    price=round(rt.price, 5),
                    volume=round(rt.volume, 2),
                    equity=eq_now,
                )
            )
            if saved is not None:
                out_ticks[root] = saved

        new_fills = [fv for fv in self.fills if fv.id > fills_before_id]
        if latest_ts is not None:
            self.market_time = latest_ts
            led_map = {
                row["id"]: row["equity"] for row in self.ledgers.summary(self.broker.equity(), len(self.trades))
            }
            self._record_equity(latest_ts, eq_now, led_map)
            if new_fills or new_trades:
                self.store.add_equity(latest_ts.isoformat(), eq_now, led_map)
                self._persist_state(force=True)
                self.store.commit()

        if (out_ticks or new_fills or new_trades) and broadcast and self.hub._subs:
            if self.fills:
                self._last_broadcast_fill_id = self.fills[-1].id
            self._last_broadcast_trade_cnt = len(self.broker.closed_trades)
            msg = TickMessage(
                state=self.snapshot(),
                bars={},
                ticks=out_ticks,
                events=list(self.events)[events_before:],
                trades=new_trades,
                fills=new_fills,
            )
            self.hub.publish(msg.model_dump_json())

    def _evaluate_pre_event_trim(
        self,
        slot: _CommoditySlot,
        bar: CommodityBar,
        feats: CommodityFeatures,
    ) -> list[TradeView]:
        """§8.3 Pre-event existing-position trim ahead of Tier-A releases (EIA, WASDE, OPEC+, FOMC, and NFP for
        GC/SI only; NFP is Tier B, sizing-only, for every other root).

        Fires at most once per (root, event_key) during the intraday pre-release window ``[-120m, -15m]``
        OR on session close prior to a Tier-A release date (protecting overnight/daily-bar books against
        asymmetric gap and grain limit-lock risk). Always reduce-only and exempt from entry gates.
        """
        if not self.settings.pre_event_trim_enabled:
            return []
        root = slot.spec.root
        pos = self.broker.positions.get(f"direction:{root}")
        if pos is None or pos.qty == 0 or pos.limit_locked:
            return []

        ev_state = scheduled_event_state(root, bar.ts, self.hol)
        ev_label = ""
        ev_key = ""
        if ev_state.pre_event_trim and ev_state.event_key:
            ev_label = ev_state.active_event or "Tier-A Release"
            ev_key = ev_state.event_key
        elif bar.session_close:
            d_et = bar.ts.astimezone(ET).date()
            has_ev, lbl, key = next_tier_a_event_after_close(root, d_et, self.hol)
            if has_ev:
                ev_label, ev_key = lbl, key
        if not ev_key:
            return []

        ok, _ = self.locks.can_enter("PRE_EVENT_TRIM", ev_key, bar.ts)
        if not ok:
            return []

        atr_d = feats.atr_1d or max(abs(bar.close) * 0.018, slot.spec.tick * 10)
        cur_qty = pos.qty
        prev_closed = len(self.broker.closed_trades)
        self.locks.reserve("PRE_EVENT_TRIM", ev_key)
        max_reduce: float | None = None
        if self.execution_adapter.is_live:
            # Live: preview the trim, route the reduce-only order FIRST, then mutate the local book by what filled.
            tgt, pre_status = self.broker.compute_pre_event_trim_target(
                root=root,
                ref_price=bar.close,
                atr_1d=atr_d,
                keep_mult=self.settings.pre_event_keep_mult,
                max_gap_loss_frac=self.profile.max_gap_loss_frac,
            )
            if tgt is None:
                self.locks.release("PRE_EVENT_TRIM", ev_key)
                if pre_status == "already_within_pre_event_cap":
                    self.locks.consume("PRE_EVENT_TRIM", ev_key)
                return []
            filled_live = self._route_live_reduce_only(
                ts=bar.ts,
                key=f"direction:{root}",
                signed_delta=tgt - cur_qty,
                ref_price=bar.close,
                tag=f"PRE_EVENT_TRIM:{ev_key}",
            )
            if filled_live <= 0:
                self.locks.release("PRE_EVENT_TRIM", ev_key)
                return []
            max_reduce = float(filled_live)
        fill, status = self.broker.apply_pre_event_trim(
            ts=bar.ts,
            root=root,
            event_label=ev_label,
            ref_price=bar.close,
            atr_1d=atr_d,
            regime=slot.regime.state,
            keep_mult=self.settings.pre_event_keep_mult,
            max_gap_loss_frac=self.profile.max_gap_loss_frac,
            max_reduce=max_reduce,
        )
        if fill is None:
            self.locks.release("PRE_EVENT_TRIM", ev_key)
            if status == "already_within_pre_event_cap":
                self.locks.consume("PRE_EVENT_TRIM", ev_key)
            return []
        if self.execution_adapter.is_live:
            self._sync_live_stop(root)

        self.locks.consume("PRE_EVENT_TRIM", ev_key)
        self._pre_event_trims += 1
        self._record_fill(fill, pos_qty_after=self.broker.direction_position(root))
        self.store.append_audit(
            ts=bar.ts.isoformat(),
            kind="pre_event_trim",
            payload={
                "root": root,
                "event": ev_label,
                "event_key": ev_key,
                "qty_before": cur_qty,
                "trim_qty": fill.qty,
                "qty_after": self.broker.direction_position(root),
                "price": fill.price,
            },
        )
        self._emit_event(
            bar.ts,
            "pre_event_trim",
            "trade",
            f"Pre-event trim ({ev_label}) on {fill.exec_symbol}: {fmt_qty(fill.qty)} @ {fill.price:g} "
            f"({fmt_qty(cur_qty)} -> {fmt_qty(self.broker.direction_position(root))})",
            {"root": root, "event": ev_label, "event_key": ev_key, "qty": fill.qty},
        )
        return self._record_closed_trades(prev_closed)

    def _evaluate_intraday_hypotheses(
        self,
        slot: _CommoditySlot,
        bar: CommodityBar,
        feats: CommodityFeatures,
        ep_panic: str,
        ep_euph: str,
        ep_cs: str,
    ) -> list[TradeView]:
        root = slot.spec.root
        d_et = bar.ts.astimezone(ET).date()
        ev_state = scheduled_event_state(root, bar.ts, self.hol)
        self.news_tracker.update_shock_range(root, bar.panama_high, bar.panama_low, bar.ts)
        clusters = self.news_tracker.active_summaries(bar.ts)
        credit_stress = any(c.channel == "CREDIT_LIQUIDITY_STRESS" and not c.retracted for c in clusters)

        ctx = SignalContext(
            root=root,
            bar=bar,
            features=feats,
            regime=slot.regime.state,
            regime_params=slot.regime.p,
            panic_episode_id=ep_panic,
            euphoria_episode_id=ep_euph,
            crowded_short_episode_id=ep_cs,
            panic_h1_eligible=slot.panic_kind.h1_eligible(ep_panic),
            hours=slot.hours,
            f_vel_hist=slot.f_vel_hist,
            g_hist=slot.g_hist,
            direction_position=self.broker.direction_position(root),
            in_roll_window=in_roll_window(slot.spec, d_et, hol=self.hol),
            event_blackout=ev_state.blackout,
            active_clusters=clusters,
            credit_stress_active=credit_stress,
            h3_min_urgency=self.profile.h3_min_urgency,
            h3_require_relevance=self.settings.h3_require_relevance,
            h3_require_tier1=self.settings.h3_require_tier1,
            trim_frac=self.profile.trim_frac,
            trim_max_cum=self.profile.trim_max_cum,
        )
        prof = self.profile
        wr_shadow = self.world_risk_tracker.context_for(root, bar.ts)
        self.ledgers.evaluate_managed_tactical(
            ctx=ctx,
            world_risk=wr_shadow,
            m_cb=self.breaker.risk_scale(),
            m_event=ev_state.m_event,
            edge_cost_gate_enabled=self.settings.edge_cost_gate_enabled,
        )

        prev_closed = len(self.broker.closed_trades)
        for hyp in self.hypotheses.values():
            if not hyp.enabled or hyp.research_only or hyp.action is Action.DIRECTION_BOOK:
                continue
            cand = hyp.evaluate(ctx)
            while ctx.suppressed:
                h_id, cid, why = ctx.suppressed.pop(0)
                self._log_suppressed(bar.ts, h_id, root, cid, why)
            if cand is None:
                continue
            # Single source of truth: ALWAYS apply active StrategyProfile (balanced included) so signals.py
            # never silently diverges from StrategyProfile on trim_frac, trim_max_cum, target_r, or stops.
            cand = _apply_profile(cand, prof)
            ok, _ = self.locks.can_enter(cand.hypothesis, cand.lock_key, bar.ts)
            if not ok:
                continue

            if cand.action is Action.REDUCE:
                self.locks.reserve(cand.hypothesis, cand.lock_key)
                self.ledgers.apply_fractional_trim(
                    root, bar.held_contract, bar.close, slot.regime.state, cand.reduce_fraction
                )
                atr_d = feats.atr_1d or max(bar.close * 0.018, slot.spec.tick * 10)
                trim_max_cut: float | None = None
                live_trim_failed = False
                if self.execution_adapter.is_live:
                    cut_pv, cut_status = self.broker.compute_overlay_trim_cut(
                        root=root, ref_price=bar.close, frac=cand.reduce_fraction, max_cum=cand.max_cum_reduce
                    )
                    pos_tr = self.broker.positions.get(f"direction:{root}")
                    if cut_pv > 0 and pos_tr is not None:
                        sgn_tr = 1.0 if pos_tr.qty > 0 else -1.0
                        filled_tr = self._route_live_reduce_only(
                            ts=bar.ts,
                            key=f"direction:{root}",
                            signed_delta=-sgn_tr * cut_pv,
                            ref_price=bar.close,
                            tag=f"{cand.hypothesis}_trim",
                        )
                        if filled_tr > 0:
                            trim_max_cut = float(filled_tr)
                        else:
                            live_trim_failed = True
                    else:
                        live_trim_failed = True
                if live_trim_failed:
                    fill, status = None, "live_exit_unconfirmed"
                else:
                    fill, status = self.broker.apply_overlay_trim(
                        ts=bar.ts,
                        root=root,
                        hypothesis=cand.hypothesis,
                        ref_price=bar.close,
                        atr_1d=atr_d,
                        regime=slot.regime.state,
                        frac=cand.reduce_fraction,
                        max_cum=cand.max_cum_reduce,
                        max_cut=trim_max_cut,
                    )
                    if fill is not None and self.execution_adapter.is_live:
                        self._sync_live_stop(root)
                trim_pct = int(round(cand.reduce_fraction * 100))
                if fill is not None:
                    self.locks.consume(cand.hypothesis, cand.lock_key)
                    self._record_fill(fill)
                    self._emit_event(
                        bar.ts,
                        "overlay_trim",
                        "trade",
                        f"{cand.hypothesis} {trim_pct}% trim on {fill.exec_symbol}: "
                        f"{fmt_qty(fill.qty)} @ {fill.price:g}",
                        {"hypothesis": cand.hypothesis, "root": root, "qty": fill.qty, "frac": cand.reduce_fraction},
                    )
                else:
                    self.locks.release(cand.hypothesis, cand.lock_key)
                    if status == "below_min_trim":
                        self.locks.consume(cand.hypothesis, cand.lock_key)
                        self._emit_event(
                            bar.ts,
                            "below_min_trim",
                            "info",
                            f"{cand.hypothesis} on {root}: {trim_pct}% trim below the minimum lot/trade size "
                            "(applied in fractional shadow).",
                            {"root": root, "hypothesis": cand.hypothesis},
                        )
            else:
                # Tactical H1 (2nd listed contract) or H3 (narrative playbook), funded from 10% tactical reserve
                if not self.breaker.record_opportunity():
                    continue
                eq = self.broker.equity()
                live_tac = self.execution_adapter.is_live
                if live_tac:
                    plim = self.pilot_limits
                    root_blocked = plim.allowed_roots is not None and root not in plim.allowed_roots
                    if not plim.allow_live_orders or root_blocked:
                        self._record_gate_block(
                            bar.ts,
                            root,
                            EntryGate.PILOT_STAGE_CAP,
                            f"tactical {cand.hypothesis} blocked by {plim.name}",
                        )
                        continue
                    if plim.max_effective_equity_usd is not None:
                        eq = min(eq, plim.max_effective_equity_usd)
                any_panic = any(s.regime.state is Regime.PANIC for s in self.slots.values())
                risk_cap = (0.0075 if any_panic else 0.015) * prof.tactical_risk_cap_mult * eq
                if self.broker.tactical_open_risk() >= risk_cap:
                    continue
                tac_rep = self._gate_entry(slot, bar.ts, f"tactical {cand.hypothesis}")
                if tac_rep is None:
                    continue

                pv = slot.spec.exec_point_value(self.settings.prefer_micro)
                ref_px = bar.f2 if cand.contract == feats.second_contract else bar.close
                mpc = stressed_margin(
                    slot.spec,
                    slot.regime.state,
                    self.settings.prefer_micro,
                    price=ref_px,
                    margin_model=self.settings.margin_model,
                )
                tac_free = self.broker.margin_free_for_tactical(self._regimes_map())
                atr_d = feats.atr_1d or max(bar.close * 0.018, slot.spec.tick * 10)
                max_by_margin = tac_free / mpc if self.lot_step else math.floor(tac_free / mpc)
                base_mreg = self._regime_mult(slot.regime.state)
                tac_mreg = (
                    max(base_mreg, SHOCK_CATALYST_MIN_REGIME_MULT)
                    if cand.hypothesis.startswith("RULE:")
                    else base_mreg
                )
                units = position_size(
                    equity=eq,
                    risk_frac=cand.risk_frac,
                    stop_atr=cand.stop_atr,
                    k_stop=cand.k_stop,
                    point_value=pv,
                    daily_atr=atr_d,
                    m_regime=tac_mreg,
                    m_cb=self.breaker.risk_scale(),
                    m_event=ev_state.m_event,
                    max_gap_loss_frac=prof.max_gap_loss_frac,
                    gap_sigma=grain_gap_sigma(slot.spec, atr_d),
                    max_units=max_by_margin,
                    lot_step=self.lot_step,
                )
                if units <= 0:
                    continue

                signed_u = units if cand.action is Action.LONG else -units
                if live_tac:
                    sanity_t = check_market_sanity(bar, prev_close=slot.prev_day_close)
                    if not sanity_t.ok:
                        self._record_gate_block(bar.ts, root, EntryGate.MARKET_SANITY, ", ".join(sanity_t.faults))
                        continue
                    dir_cur = float(self.broker.direction_position(root))
                    other_contracts_t = sum(abs(p.qty) for p in self.broker.positions.values() if p.root != root)
                    other_notional_t = sum(p.notional_usd for p in self.broker.positions.values() if p.root != root)
                    capped_net, cap_why = apply_staged_pilot_cap(
                        limits=self.pilot_limits,
                        root=root,
                        cur_qty=dir_cur,
                        proposed_qty=dir_cur + signed_u,
                        other_open_contracts=other_contracts_t,
                        price=ref_px,
                        point_value=pv,
                        other_notional_usd=other_notional_t,
                        equity=eq,
                    )
                    if cap_why is not None:
                        new_signed = capped_net - dir_cur
                        if new_signed * signed_u <= 0:
                            self._record_gate_block(bar.ts, root, EntryGate.PILOT_STAGE_CAP, cap_why)
                            continue
                        signed_u = new_signed if abs(new_signed) < abs(signed_u) else signed_u
                tac_ec = estimate_tactical_edge_cost(
                    spec=slot.spec,
                    regime=slot.regime.state,
                    price=ref_px,
                    qty=signed_u,
                    stop_atr=cand.stop_atr,
                    k_stop=cand.k_stop,
                    target_r=cand.target_r,
                    prefer_micro=self.settings.prefer_micro,
                    lot_step=self.lot_step,
                    min_commission=self.settings.min_commission,
                    min_edge_ratio=self.settings.edge_cost_min_ratio,
                    gate_enabled=self.settings.edge_cost_gate_enabled,
                    margin_model=self.settings.margin_model,
                    cfd_dated=self.settings.cfd_dated,
                    horizon_days=max(1.0, cand.horizon.total_seconds() / 86_400.0),
                )
                if tac_ec.suppressed:
                    slot.edge_suppressed_count += 1
                    self._emit_event(
                        bar.ts,
                        "edge_cost_suppressed",
                        "info",
                        f"{cand.hypothesis} {root} tactical entry suppressed — expected edge "
                        f"{tac_ec.expected_edge_ticks:.2f}t (${tac_ec.expected_edge_usd:.2f}) < "
                        f"friction {tac_ec.total_cost_ticks:.2f}t (${tac_ec.total_cost_usd:.2f})",
                        {**tac_ec.as_dict(), "hypothesis": cand.hypothesis},
                    )
                    continue
                self.locks.reserve(cand.hypothesis, cand.lock_key)
                cid = cand.lock_key.split(":cluster:")[1] if ":cluster:" in cand.lock_key else None
                tac_qty = signed_u
                tac_px = ref_px
                tac_order_id = make_client_order_id(
                    ts=bar.ts,
                    root=root,
                    contract=cand.contract,
                    sleeve="tactical",
                    hypothesis=cand.hypothesis,
                    side="BUY" if signed_u > 0 else "SELL",
                    qty=abs(signed_u),
                    tag=cand.lock_key,
                )
                self.parity.record_intended(
                    client_order_id=tac_order_id,
                    ts=bar.ts,
                    root=root,
                    exec_symbol=slot.spec.exec_symbol(self.settings.prefer_micro),
                    contract=exec_contract_code(slot.spec, cand.contract, self.settings.prefer_micro),
                    sleeve="tactical",
                    hypothesis=cand.hypothesis,
                    side="BUY" if signed_u > 0 else "SELL",
                    intended_qty=abs(signed_u),
                    intended_price=ref_px,
                    intended_cost_usd=tac_ec.total_cost_usd,
                )
                tac_shadow_px: float | None = None
                if self.execution_adapter.is_live:
                    tac_shadow_px, _ = self.broker._exec_price(slot.spec, ref_px, signed_u, slot.regime.state)
                    t_side: OrderSide = "BUY" if signed_u > 0 else "SELL"
                    s_dist = cand.k_stop * cand.stop_atr
                    tk = slot.spec.tick
                    s_px = round_to_tick(max(tk, ref_px - s_dist if t_side == "BUY" else ref_px + s_dist), tk)
                    t_raw = ref_px + cand.target_r * s_dist if t_side == "BUY" else ref_px - cand.target_r * s_dist
                    t_px = round_to_tick(max(tk, t_raw), tk)
                    t_rec, t_res, t_lat = self.order_router.submit_bracket(
                        client_order_id=tac_order_id,
                        root=root,
                        exec_symbol=slot.spec.exec_symbol(self.settings.prefer_micro),
                        contract=exec_contract_code(slot.spec, cand.contract, self.settings.prefer_micro),
                        sleeve="tactical",
                        hypothesis=cand.hypothesis,
                        side=t_side,
                        qty=int(round(abs(signed_u))),
                        stop_price=s_px,
                        target_price=t_px,
                        ref_price=ref_px,
                    )
                    if t_res is not None and t_res.raw.get("fill_id"):
                        self.order_router.known_fill_ids.add(str(t_res.raw["fill_id"]))
                    self.parity.record_broker(
                        tac_order_id,
                        qty=t_rec.filled_qty,
                        price=t_rec.avg_fill_price,
                        cost_usd=float(t_res.raw.get("commission", 0.0)) if t_res is not None else 0.0,
                        status=t_rec.status,
                        ack_latency_ms=t_lat,
                    )
                    if t_rec.status in ("REJECTED", "CANCELLED", "UNKNOWN") or t_rec.filled_qty <= 0:
                        if t_rec.status in ("REJECTED", "CANCELLED", "UNKNOWN"):
                            self._handle_live_order_fault(bar.ts, root, t_rec, tac_order_id)
                        self.locks.release(cand.hypothesis, cand.lock_key)
                        continue
                    tac_qty = t_rec.filled_qty if signed_u > 0 else -t_rec.filled_qty
                    if t_rec.avg_fill_price > 0.0:
                        tac_px = t_rec.avg_fill_price

                fill = self.broker.open_tactical(
                    ts=bar.ts,
                    root=root,
                    contract=cand.contract,
                    hypothesis=cand.hypothesis,
                    lock_key=cand.lock_key,
                    qty=tac_qty,
                    ref_price=tac_px,
                    stop_atr=cand.stop_atr,
                    k_stop=cand.k_stop,
                    target_r=cand.target_r,
                    horizon_ts=bar.ts + cand.horizon,
                    regime=slot.regime.state,
                    cluster_id=cid,
                )
                if fill is not None:
                    self.parity.record_simulated(
                        tac_order_id,
                        qty=abs(fill.qty),
                        price=tac_shadow_px if tac_shadow_px is not None else fill.price,
                        cost_usd=fill.commission,
                    )
                    self.locks.consume(cand.hypothesis, cand.lock_key)
                    if cand.hypothesis.startswith("RULE:") and self._manifest_rule_hyp is not None:
                        self._manifest_rule_hyp.record_rule_fill(cand.hypothesis, root, bar.ts)
                    self._record_fill(fill, tac_rep)
                    self._emit_event(
                        bar.ts,
                        "tactical_entry",
                        "trade",
                        f"{cand.hypothesis} {fill.exec_symbol} ({fill.contract}) "
                        f"{fmt_qty(fill.qty)} @ {fill.price:g} — {cand.reason}",
                        {
                            "hypothesis": cand.hypothesis,
                            "root": root,
                            "contract": fill.contract,
                            "qty": fill.qty,
                            "signals": tac_rep.as_dict(),
                        },
                    )
                else:
                    self.locks.release(cand.hypothesis, cand.lock_key)

        return self._record_closed_trades(prev_closed)

    # ---- Async Run Loop --------------------------------------------------------------------

    def _world_step(self) -> None:
        """GROK outlook bookkeeping (analysis only); failures are swallowed so trading is never affected."""
        if self.market_time is None:
            return
        try:
            inputs: dict[str, OutlookInputs] = {}
            for root in self.universe_order:
                slot = self.slots[root]
                b, f = slot.last_bar, slot.last_feats
                if b is None or f is None or b.close <= 0:
                    continue
                inputs[root] = OutlookInputs(
                    root=root,
                    price=b.close,
                    panama=b.panama_close,
                    iv30_pct=f.iv30_pct,
                    rv_ann=f.rv_ewma_ann,
                    f_tilde=f.f_tilde - f.conflict_f,  # outlook adds conflict vol itself; avoid double count
                    carry=f.carry_comp,
                    trend=f.trend_comp,
                    cot_rank=f.cot_pct_rank,
                    conflict_pressure=0.0,
                    conflict_dir=0.0,
                    iv_standin=bool(f.iv30_standin),
                )
            self.world.step(self.market_time, inputs, phase="warmup" if self.status == "warming" else "forward")
        except Exception:
            log.exception("world/outlook step failed (analysis only; ignored)")

    async def _conflict_loop(self) -> None:
        """Polite CFR polling: the tracker itself enforces >= 6h between full refreshes."""
        while not self._stop_flag:
            try:
                if self.world.tracker.due():
                    tr = self.world.tracker
                    v0, n0 = tr.version, len(tr.status_changes(500))
                    await asyncio.to_thread(tr.refresh)
                    if tr.version != v0 and not self._stop_flag:
                        now = self.market_time or datetime.now(UTC)
                        changes = tr.status_changes(500)
                        on = self.world.channel.enabled
                        for ch in reversed(changes[: max(0, len(changes) - n0)]):
                            worse = ch["new_status"].lower() == "worsening"
                            tail = " (adds to fear for exposed markets)" if (on and worse) else ""
                            self._emit_event(
                                now,
                                "conflict_status",
                                "warn" if worse else "info",
                                f"CFR: {ch['name']} {ch['old_status']} → {ch['new_status']}{tail}",
                            )
                        self._sync_conflicts()
                        if on:
                            view = self.world.channel_view(datetime.now(UTC))
                            parts = [
                                f"{r} +{v.delta_f:.2f}"
                                for r, v in sorted(view.roots.items(), key=lambda kv: -kv[1].delta_f)
                                if v.delta_f >= 0.005
                            ]
                            self._emit_event(
                                now,
                                "conflict_channel",
                                "info",
                                "Conflict channel updated — added to fear F: " + (", ".join(parts) or "none"),
                                {r: v.delta_f for r, v in view.roots.items()},
                            )
                        self._broadcast_status()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("conflict tracker loop error (ignored)")
            await asyncio.sleep(60)

    async def run(self) -> None:
        if self.settings.conflicts_enabled and self._world_task is None:
            self._world_task = asyncio.create_task(self._conflict_loop())
        try:
            # Keep a handle on the warm-up thread so shutdown can wait for it before closing the store.
            self._warmup_fut = asyncio.ensure_future(asyncio.to_thread(self.warmup))
            await asyncio.shield(self._warmup_fut)
            self._broadcast_status()
            last_bar_poll = 0.0
            loop = asyncio.get_running_loop()
            while not self._stop_flag:
                if self.status != "running":
                    await asyncio.sleep(0.25)
                    continue
                if self._live_feed is not None:
                    raw_ticks = await asyncio.to_thread(self._live_feed.poll_live_ticks)
                    if raw_ticks:
                        self.step_ticks(raw_ticks)
                    now_mono = loop.time()
                    if now_mono - last_bar_poll >= self.settings.live_poll_s:
                        last_bar_poll = now_mono
                        panama_px = {
                            r: (self.slots[r].last_bar.panama_close if self.slots[r].last_bar else 0.0)
                            for r in self.universe_order
                        }
                        new_bars, new_news, _ = await asyncio.to_thread(self._live_feed.poll_live_step, panama_px)
                        self.provider_health = dict(self._live_feed.provider_health)
                        if new_bars or new_news:
                            self.step_bars(new_bars, new_news)
                        else:
                            now_utc = datetime.now(UTC)
                            any_open = any(
                                globex_session_active(self.slots[r].spec, now_utc, self.hol)
                                for r in self.active_roots
                                if r in self.slots
                            )
                            if (
                                any_open
                                and self.market_time is not None
                                and (now_utc - self.market_time).total_seconds() / 60.0
                                > self.settings.live_stale_grace_min
                            ):
                                age_m = (now_utc - self.market_time).total_seconds() / 60.0
                                self._dispatch_alert(
                                    kind="stale_feed",
                                    severity="critical",
                                    title="Stale Live Market Feed",
                                    message=(
                                        f"No fresh Globex bars received for {age_m:.1f} min "
                                        f"(threshold {self.settings.live_stale_grace_min:.0f}m)."
                                    ),
                                    dedup_key="stale_feed:live_clock",
                                    data={"age_min": round(age_m, 1)},
                                )
                    tick_sleep = max(0.5, min(self.settings.live_tick_s, self.settings.live_poll_s))
                    if (
                        self.execution_adapter.is_live
                        and (time.monotonic() - self.order_router.last_reconcile_mono)
                        >= self.settings.reconcile_interval_s
                    ):
                        await asyncio.to_thread(self.reconcile)
                    await asyncio.sleep(tick_sleep)
                else:
                    assert self._syn_feed is not None
                    new_bars, new_news, _ = self._syn_feed.next_bars()
                    sub_by_root = {
                        r: self._syn_feed.subticks_for_bar(bars[0], n_sub=5)
                        for r, bars in new_bars.items()
                        if bars
                    }
                    slice_s = max(0.01, self.bar_interval_s / 5.0)
                    for idx_sub in range(4):
                        if self._stop_flag or self.status != "running":
                            break
                        tick_slice = {
                            r: subs[idx_sub] for r, subs in sub_by_root.items() if idx_sub < len(subs)
                        }
                        if tick_slice:
                            self.step_ticks(tick_slice)
                        await asyncio.sleep(slice_s)
                    if not self._stop_flag:
                        self.step_bars(new_bars, new_news)
                        await asyncio.sleep(slice_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("Engine loop fault")
            self.data_fault = True
            self.status = "paused"
            now = self.market_time or datetime.now(UTC)
            self._emit_event(now, "engine_fault", "error", f"Engine paused on fault: {exc}")
            self._broadcast_status()

    async def wait_idle(self, timeout: float = 30.0) -> None:
        """Wait for an in-flight warm-up thread (it cannot be cancelled) so the store is not closed under it."""
        fut = self._warmup_fut
        if fut is not None and not fut.done():
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(fut), timeout)

    def stop(self) -> None:
        self._stop_flag = True
        self.world.tracker.abort()
        if self._world_task is not None:
            self._world_task.cancel()
            self._world_task = None
        if self.status not in ("killed", "stopped"):
            self.status = "stopped"

    # ---- Operator Controls -----------------------------------------------------------------

    def _mark_price_for(self, root: str) -> float:
        slot = self.slots[root]
        b = slot.last_bar
        if slot.live_price is not None and slot.live_ts is not None and (b is None or slot.live_ts >= b.ts):
            return slot.live_price
        return b.close if b is not None else 0.0

    def _record_current_equity_point(self, ts: datetime) -> None:
        eq_now = round(self.broker.equity(), 2)
        led_map = {
            row["id"]: row["equity"] for row in self.ledgers.summary(self.broker.equity(), len(self.trades))
        }
        self.store.add_equity(ts.isoformat(), eq_now, led_map)
        self._record_equity(ts, eq_now, led_map)

    def _broadcast_status(self) -> None:
        new_fills = [fv for fv in self.fills if fv.id > self._last_broadcast_fill_id]
        if self.fills:
            self._last_broadcast_fill_id = self.fills[-1].id
        new_tr_cnt = len(self.broker.closed_trades) - self._last_broadcast_trade_cnt
        new_trades = list(self.trades)[-new_tr_cnt:] if new_tr_cnt > 0 else []
        self._last_broadcast_trade_cnt = len(self.broker.closed_trades)
        msg = StatusMessage(
            state=self.snapshot(),
            events=list(self.events)[-10:],
            trades=new_trades,
            fills=new_fills,
        )
        self.hub.publish(msg.model_dump_json())

    def _regime_mult(self, state: Regime) -> float:
        """Per-regime sizing multiplier, honoring ``MSA_ANXIETY_MULT`` without mutating globals."""
        if state is Regime.ANXIETY:
            return self.settings.anxiety_mult
        return REGIME_MULTIPLIER[state]

    def _is_live_execution(self) -> bool:
        return self.settings.execution_adapter != "paper"

    def _reload_oos_gate(self) -> OOSGateReport | None:
        # Fail closed: a deleted / corrupt gate file must NOT keep a previously cached approval alive.
        self.oos_gate = OOSGateReport.load(self.settings.oos_gate_path)
        return self.oos_gate

    def _is_paper_broker_account(self) -> bool:
        """True only for the simulated ``paper`` adapter or an IBKR paper account (``DU*`` / ``DF*``)."""
        adapter = self.settings.execution_adapter.strip().lower()
        if adapter == "paper":
            return True
        if adapter == "ibkr":
            return is_ibkr_paper_account(self.settings.broker_account_id)
        return False

    def _oos_gate_enforced(self) -> bool:
        """OOS gate is always enforced on non-paper live accounts, even if MSA_REQUIRE_OOS_GATE=0."""
        if not self._is_live_execution():
            return False
        if self.settings.require_oos_gate_for_live:
            return True
        return not self._is_paper_broker_account()

    def _check_live_oos_gate(self, extra_hyp: str | None = None) -> tuple[bool, list[str]]:
        if not self._is_live_execution():
            return True, []
        if self.compiled_strategy is not None and self.compiled_strategy.manifest.research_only:
            mid = self.compiled_strategy.manifest.id
            return False, [f"Strategy manifest '{mid}' is research-only: no live capital"]
        if self.settings.direction_variant != "base":
            return False, [
                f"direction_variant '{self.settings.direction_variant}' is research-only (killed pre-holdout): "
                "no live capital"
            ]
        if self.settings.fear_mode != "base":
            return False, [
                f"fear_mode '{self.settings.fear_mode}' is research-only (Program F1): no live capital"
            ]
        if not self._oos_gate_enforced():
            return True, []
        report = self._reload_oos_gate()
        enabled = {hid for hid, h in self.hypotheses.items() if h.enabled}
        if extra_hyp is not None:
            enabled.add(extra_hyp)
        return check_live_trading_allowed(
            report,
            enabled_hypotheses=enabled,
            gate_path=self.settings.oos_gate_path,
            strategy_profile=self.profile.name,
            pre_event_trim_enabled=self.settings.pre_event_trim_enabled,
            require_hmac=True,
            expected_code_commit=current_code_commit(),
            expected_config_hash=config_hash(self._build_config_snapshot()),
        )

    def _enforce_live_oos_gate(self, extra_hyp: str | None = None) -> None:
        allowed, reasons = self._check_live_oos_gate(extra_hyp=extra_hyp)
        if not allowed:
            raise EngineError("Live trading blocked by OOS excess-Sharpe gate: " + "; ".join(reasons))

    def oos_gate_status(self) -> dict[str, Any]:
        """Current OOS promotion-gate verdict (read-only in paper mode, enforced in live mode)."""
        report = self._reload_oos_gate()
        enabled = {hid for hid, h in self.hypotheses.items() if h.enabled}
        enforced = self._oos_gate_enforced()
        allowed, reasons = check_live_trading_allowed(
            report,
            enabled_hypotheses=enabled,
            gate_path=self.settings.oos_gate_path,
            strategy_profile=self.profile.name,
            pre_event_trim_enabled=self.settings.pre_event_trim_enabled,
            require_hmac=enforced,
            expected_code_commit=current_code_commit(),
            expected_config_hash=config_hash(self._build_config_snapshot()),
        )
        if self.settings.direction_variant != "base":
            allowed = False
            reasons = [
                f"direction_variant '{self.settings.direction_variant}' is research-only (killed pre-holdout): "
                "no live capital",
                *reasons,
            ]
        if self.settings.fear_mode != "base":
            allowed = False
            reasons = [
                f"fear_mode '{self.settings.fear_mode}' is research-only (Program F1): no live capital",
                *reasons,
            ]
        return {
            "enforced": enforced,
            "paper_broker_account": self._is_paper_broker_account(),
            "execution_adapter": self.settings.execution_adapter,
            "gate_path": str(self.settings.oos_gate_path),
            "present": report is not None,
            "live_trading_allowed": allowed,
            "blockers": reasons,
            "report": report.as_dict() if report is not None else None,
        }

    def start(self) -> None:
        if self.status == "killed":
            raise EngineError("Kill switch engaged; restart process or reset breaker before resuming.")
        if self.breaker.state in (BreakerState.LOCKED, BreakerState.HALTED):
            raise EngineError(
                f"Circuit breaker is {self.breaker.state.value.upper()}: reset it (with a review note) before resuming."
            )
        if self.order_router.has_uncertain_orders:
            raise EngineError("Uncertain broker orders pending reconciliation: reconnect/recover before resuming.")
        self._enforce_live_oos_gate()
        self.data_fault = False
        self.status = "running"
        ts = self.market_time or datetime.now(UTC)
        self._emit_event(ts, "operator", "info", "Engine resumed by operator")
        self._broadcast_status()

    def pause(self) -> None:
        if self.status == "killed":
            raise EngineError("Engine is killed.")
        self.status = "paused"
        ts = self.market_time or datetime.now(UTC)
        self._emit_event(ts, "operator", "info", "Engine paused by operator")
        self._broadcast_status()

    def set_speed(self, bar_interval_s: float) -> None:
        if self.settings.feed == "live":
            raise EngineError("Replay speed cannot be altered on a live market feed.")
        self.bar_interval_s = bar_interval_s
        self._broadcast_status()

    def flatten(self, *, from_kill: bool = False, kill_failed_symbols: Any = ()) -> int:
        """Flatten every open position. On a live adapter each exit is routed to the broker FIRST and a position is
        only closed locally once the broker confirmed the fill (so local never claims flat while the broker is not).
        """
        ts = self.market_time or datetime.now(UTC)
        prices = {r: self._mark_price_for(r) for r in self.universe_order}
        regs = self._regimes_map()
        live = self.execution_adapter.is_live
        exclude: set[str] = set()
        partial_fills: list[FuturesFill] = []
        if from_kill:
            # emergency_cancel_and_flatten already flattened the broker: keep local only where the broker flatten failed
            failed = set(kill_failed_symbols)
            exclude = {k for k, p in self.broker.positions.items() if p.exec_symbol in failed}
        elif live:
            for key, pos in list(self.broker.positions.items()):
                px = prices.get(pos.root) or pos.mark_price
                filled = self._route_live_reduce_only(
                    ts=ts, key=key, signed_delta=-pos.qty, ref_price=px, tag="operator_flatten", unique=True
                )
                if filled + 1e-9 >= abs(pos.qty):
                    continue
                exclude.add(key)
                if 0 < filled < abs(pos.qty) and key.startswith("direction:"):
                    sgn = 1.0 if pos.qty > 0 else -1.0
                    pfill, _ = self.broker.rebalance_direction_book(
                        ts=ts,
                        root=pos.root,
                        contract=pos.contract,
                        target_qty=pos.qty - sgn * filled,
                        ref_price=px,
                        atr_1d=pos.stop_atr,
                        regime=regs.get(pos.root, Regime.PANIC),
                        reason="operator_flatten_partial",
                        bypass_min_trade=True,
                    )
                    if pfill is not None:
                        partial_fills.append(pfill)
                    self._sync_live_stop(pos.root)
        prev_closed = len(self.broker.closed_trades)
        fills = self.broker.flatten_all(ts, prices, regs, "operator_flatten", exclude_keys=exclude)
        for fl in partial_fills:
            self._record_fill(fl)
        for fl in fills:
            self._record_fill(fl, pos_qty_after=0)
            if live and not from_kill:
                self.order_router.cancel_protective_stops_for_symbol(fl.exec_symbol, sleeve=fl.sleeve)
        self._record_closed_trades(prev_closed)
        if exclude:
            self._emit_event(
                ts,
                "flatten_incomplete",
                "error",
                f"Flatten left {len(exclude)} position(s) open locally because the broker exit was not confirmed: "
                f"{', '.join(sorted(exclude))}",
                {"positions": sorted(exclude)},
            )
        if fills or partial_fills:
            self._record_current_equity_point(ts)
            eq_now = round(self.broker.equity(), 2)
            for fl in fills:
                slot_f = self.slots[fl.root]
                if slot_f.ticks:
                    slot_f.append_tick(replace_tick_equity(slot_f.ticks[-1], ts, eq_now))
        self._emit_event(ts, "operator_flatten", "warn", f"Operator flattened {len(fills)} open position(s)")
        self.store.append_audit(
            ts=ts.isoformat(),
            kind="operator_intervention",
            payload={"action": "flatten", "flattened": len(fills), "kept_local": sorted(exclude)},
        )
        self._persist_state(force=True)
        self.store.commit()
        self._broadcast_status()
        return len(fills)

    # ---- Live OMS routing helpers (risk-reducing exits go to the broker FIRST) --------------------

    def _route_live_reduce_only(
        self,
        *,
        ts: datetime,
        key: str,
        signed_delta: float,
        ref_price: float,
        tag: str,
        unique: bool = False,
    ) -> int:
        """Route a reduce-only market exit of local position ``key`` to the live broker.

        Returns the number of lots the broker confirmed filled (0 on rejection / unknown / unfilled / duplicate).
        Callers must mutate the local book by AT MOST the returned quantity so local == broker at all times.
        """
        pos = self.broker.positions.get(key)
        if pos is None or not self.execution_adapter.is_live:
            return 0
        qty = int(round(abs(signed_delta)))
        if qty <= 0:
            return 0
        spec = self.slots[pos.root].spec
        order_side: OrderSide = "BUY" if signed_delta > 0 else "SELL"
        exec_sym = spec.exec_symbol(self.settings.prefer_micro)
        exec_con = exec_contract_code(spec, pos.contract, self.settings.prefer_micro)
        cid = make_client_order_id(
            ts=ts,
            root=pos.root,
            contract=pos.contract,
            sleeve=pos.sleeve,
            hypothesis=tag,
            side=order_side,
            qty=qty,
            tag=f"{tag}:{time.time_ns()}" if unique else tag,
        )
        rec, res, _lat = self.order_router.submit_market(
            client_order_id=cid,
            root=pos.root,
            exec_symbol=exec_sym,
            contract=exec_con,
            sleeve=pos.sleeve,
            hypothesis=tag,
            side=order_side,
            qty=qty,
            ref_price=ref_price,
            reduce_only=True,
        )
        if res is not None and res.raw.get("fill_id"):
            self.order_router.known_fill_ids.add(str(res.raw["fill_id"]))
        if res is None or rec.status in ("REJECTED", "CANCELLED", "UNKNOWN") or rec.filled_qty <= 0:
            self._emit_event(
                ts,
                "live_order_fault",
                "error",
                f"{pos.root}: live reduce-only exit ({tag}) {rec.status} ({rec.reject_reason or cid})",
                rec.as_dict(),
            )
            if rec.status == "UNKNOWN":
                self._halt_on_control_breach(
                    ts, f"Live exit control halt on {pos.root}: {rec.status} ({rec.reject_reason})", rec.as_dict()
                )
            return 0
        return int(min(qty, rec.filled_qty))

    def _attach_live_stop_after_roll(self, ts: datetime, root: str, slot: Any, roll_res: Any) -> None:
        """Track the protective stop the roll attached to the new contract (warn loudly if none was attached)."""
        pos = self.broker.positions.get(f"direction:{root}")
        if pos is None or abs(pos.qty) < 1e-9:
            return
        spec = slot.spec
        exec_sym = spec.exec_symbol(self.settings.prefer_micro)
        exec_con = exec_contract_code(spec, pos.contract, self.settings.prefer_micro)
        stop_id = str(getattr(roll_res, "stop_order_id", "") or "")
        if not stop_id:
            self._emit_event(
                ts,
                "roll_stop_unattached",
                "error",
                f"{root}: rolled to {exec_con} but no broker-resident stop was confirmed; position is UNPROTECTED",
                {"root": root, "contract": exec_con},
            )
            self.store.append_audit(
                ts=ts.isoformat(), kind="stop_attach_error", payload={"root": root, "contract": exec_con}
            )
            return
        side: OrderSide = "SELL" if pos.qty > 0 else "BUY"
        self.order_router.register_protective_stop(
            client_order_id=f"ROLLSTOP-{exec_sym}-{exec_con}-{int(ts.timestamp())}",
            root=root,
            exec_symbol=exec_sym,
            contract=exec_con,
            sleeve="direction",
            side=side,
            qty=max(1, int(round(abs(pos.qty)))),
            stop_price=round_to_tick(pos.stop_price, spec.tick),
            stop_order_id=stop_id,
            broker_order_id=str(getattr(roll_res, "back_order_id", "") or ""),
        )

    def _handle_live_order_fault(self, ts: datetime, root: str, rec: Any, cid: str) -> None:
        """Surface a rejected / cancelled / unknown live order and halt on control-plane faults."""
        self._emit_event(
            ts,
            "live_order_fault",
            "error",
            f"{root}: live adapter order {rec.status} ({rec.reject_reason or cid})",
            rec.as_dict(),
        )
        if rec.status == "UNKNOWN" or rec.reject_reason == "runaway_order_rate_limit":
            self._halt_on_control_breach(
                ts,
                f"Live order control halt on {root}: {rec.status} ({rec.reject_reason})",
                rec.as_dict(),
            )

    def _sync_live_stop(self, root: str, sleeve: str = "direction") -> None:
        """Mirror the local protective stop (size + price) onto the working broker stop; cancel it when flat."""
        if not self.execution_adapter.is_live:
            return
        spec = self.slots[root].spec
        exec_sym = spec.exec_symbol(self.settings.prefer_micro)
        pos = self.broker.positions.get(f"{sleeve}:{root}")
        if pos is None or abs(pos.qty) < 1e-9:
            self.order_router.cancel_protective_stops_for_symbol(exec_sym, sleeve=sleeve)
            return
        self.order_router.resize_protective_stop(
            exec_sym,
            max(1, int(round(abs(pos.qty)))),
            round_to_tick(pos.stop_price, spec.tick),
            sleeve=sleeve,
        )

    def _live_exit_cb(self, ts: datetime, tag: str) -> Any:
        """``live_exit`` callback for the paper broker's software-triggered exits when routing live."""
        if not self.execution_adapter.is_live:
            return None

        def _cb(key: str, signed_delta: float, ref_price: float) -> float:
            return float(
                self._route_live_reduce_only(ts=ts, key=key, signed_delta=signed_delta, ref_price=ref_price, tag=tag)
            )

        return _cb

    def _halt_on_control_breach(self, ts: datetime, reason: str, data: dict[str, Any] | None = None) -> None:
        """Automatically halt trading on unresolved reconciliation, runaway-order, or clock-skew breach."""
        self.breaker.state = BreakerState.HALTED
        self.status = "paused"
        self._emit_event(ts, "control_halt", "error", reason, data or {})
        self.store.append_audit(ts=ts.isoformat(), kind="control_halt", payload={"reason": reason, **(data or {})})
        self._dispatch_alert(
            kind="breaker_transition",
            severity="critical",
            title="AUTOMATIC CONTROL HALT",
            message=reason,
            dedup_key=f"control_halt:{reason[:48]}",
            data=data or {},
        )
        self._persist_state(force=True)
        self.store.commit()
        self._broadcast_status()

    def reconcile(self, *, halt_on_breach: bool = True) -> ReconciliationReport:
        """Run independent position, open-order, fill, cash, margin, fee & drop-copy reconciliation."""
        regimes = self._regimes_map()
        rep = self.order_router.reconcile_now(
            local_positions=self.broker.positions,
            local_equity=self.broker.equity(),
            local_margin_used=self.broker.initial_margin_used(regimes),
            local_cash=self.broker.cash,
            local_fees=max(0.0, self.broker.cumulative_fees - self._reconcile_fee_baseline),
        )
        if not rep.is_clean and halt_on_breach:
            ts = self.market_time or datetime.now(UTC)
            self._halt_on_control_breach(
                ts,
                f"Reconciliation mismatch halted engine: {'; '.join(rep.breaches)}",
                rep.as_dict(),
            )
        return rep

    def reconnect_broker(self, *, halt_on_breach: bool = True) -> ReconciliationReport:
        """Reconnect broker adapter, recover any UNKNOWN/PARTIAL orders, and reconcile before resuming."""
        regimes = self._regimes_map()
        rep = self.order_router.reconnect_and_recover(
            local_positions=self.broker.positions,
            local_equity=self.broker.equity(),
            local_margin_used=self.broker.initial_margin_used(regimes),
            local_cash=self.broker.cash,
            local_fees=max(0.0, self.broker.cumulative_fees - self._reconcile_fee_baseline),
        )
        if not rep.is_clean and halt_on_breach:
            ts = self.market_time or datetime.now(UTC)
            self._halt_on_control_breach(
                ts,
                f"Post-reconnect reconciliation mismatch: {'; '.join(rep.breaches)}",
                rep.as_dict(),
            )
        return rep

    def check_clock(self, reference_utc: datetime, *, source: str = "broker_server") -> ClockSyncStatus:
        """Verify local wall clock against authoritative broker/exchange UTC timestamp."""
        st = check_clock_sync(
            reference_utc=reference_utc,
            reference_source=source,
            max_allowed_ms=self.settings.max_clock_skew_ms,
        )
        self.last_clock_sync = st
        self.store.append_audit(ts=st.checked_at, kind="clock_sync", payload=st.as_dict())
        if not st.ok:
            self.data_fault = True
            self._halt_on_control_breach(
                datetime.now(UTC),
                f"Clock skew {st.skew_ms:+.1f}ms exceeds +/-{st.max_allowed_ms:.0f}ms ({source})",
                st.as_dict(),
            )
        else:
            self.store.commit()
        return st

    def capital_tier_plan(self) -> CapitalTierPlan:
        """Compute exact integer-lot capital-tier allocations across active roots."""
        eq = self.broker.equity()
        regimes = self._regimes_map()
        active_list = [r for r in self.universe_order if r in self.active_roots]
        n_eff_map, n_eff_val = self._effective_n_map(tuple(active_list))
        cands: list[RootCandidate] = []
        for root in active_list:
            slot = self.slots[root]
            b, f = slot.last_bar, slot.last_feats
            if b is None or f is None or b.close <= 0.0:
                continue
            spec = slot.spec
            atr = f.atr_1d or max(b.close * 0.018, spec.tick * 10)
            mpc = stressed_margin(
                spec,
                slot.regime.state,
                self.settings.prefer_micro,
                price=b.close,
                margin_model=self.settings.margin_model,
            )
            cands.append(
                RootCandidate(
                    root=root,
                    exec_symbol=spec.exec_symbol(self.settings.prefer_micro),
                    direction=f.direction,
                    price=b.close,
                    point_value=spec.exec_point_value(self.settings.prefer_micro),
                    sigma_target_ann=self.settings.eff_sigma_target,
                    sigma_fc_ann=max(f.vol_fc_ann, 0.05),
                    n_eff=n_eff_map.get(root, n_eff_val),
                    stop_atr=atr,
                    k_stop=self.profile.dir_k_stop,
                    daily_atr=atr,
                    risk_frac=self.settings.eff_book_risk_frac,
                    margin_per_contract=mpc,
                    m_fear_c=m_fear(f.f_tilde, kappa=self.fear_kappa, floor=self.fear_floor),
                    m_regime=self._regime_mult(slot.regime.state),
                    m_cb=self.breaker.risk_scale(),
                    max_gap_loss_frac=self.profile.max_gap_loss_frac,
                    gap_sigma=grain_gap_sigma(spec, atr),
                )
            )
        return optimize_capital_tiers(
            equity=eq,
            margin_available=self.broker.margin_free_for_book(regimes),
            candidates=cands,
        )

    def pilot_status(self) -> dict[str, Any]:
        """Current staged capital limits, approval state, and operational resilience checks."""
        return {
            "execution_adapter": self.settings.execution_adapter,
            "is_live": self.execution_adapter.is_live,
            "requested_stage": self.settings.live_pilot_stage,
            "stage_purpose": self.pilot_limits.purpose,
            "active_limits": self.pilot_limits.as_dict(),
            "stage_notes": list(self.pilot_notes),
            "approval": asdict(self.pilot_approval) if self.pilot_approval is not None else None,
            "has_uncertain_orders": self.order_router.has_uncertain_orders,
            "duplicate_blocks": self.order_router.duplicate_blocks,
            "runaway_blocks": self.order_router.runaway_blocks,
            "reconnect_count": self.order_router.reconnect_count,
            "last_clock_sync": self.last_clock_sync.as_dict() if self.last_clock_sync is not None else None,
            "security_findings": list(self.security_findings),
            "last_kill_report": (
                self.order_router.last_kill_report.as_dict()
                if self.order_router.last_kill_report is not None
                else None
            ),
            "burnin": self.burnin.summary(),
        }

    def burnin_status(self) -> dict[str, Any]:
        """Current 20-session broker-sandbox shadow burn-in status and frozen thresholds."""
        out = self.burnin.summary()
        out["pilot_stage"] = self.pilot_limits.stage
        out["pilot_name"] = self.pilot_limits.name
        out["pilot_purpose"] = self.pilot_limits.purpose
        if self.burnin.status != "NOT_STARTED":
            out["thresholds"] = self.burnin.state.get("thresholds")
            out["sessions"] = list(self.burnin.state.get("sessions", []))
            out["halts"] = list(self.burnin.state.get("halts", []))
        return out

    def burnin_start(self, *, operator: str, thresholds: BurnInThresholds | None = None) -> dict[str, Any]:
        """Freeze acceptance thresholds before session 1 and open a new burn-in run."""
        try:
            res = self.burnin.start(
                operator=operator,
                thresholds=thresholds,
                stage_purpose=self.pilot_limits.purpose,
            )
        except ValueError as exc:
            raise EngineError(str(exc)) from exc
        ts = self.market_time or datetime.now(UTC)
        self._emit_event(
            ts,
            "burnin_start",
            "info",
            f"Burn-in run {res['run_id']} started by {operator} ({res['sandbox']}, target={res['sessions_target']})",
            res,
        )
        return res

    def burnin_premarket(
        self,
        *,
        session_date: str,
        broker_connected: bool | None = None,
        data_realtime: bool | None = None,
        feed_age_min: float | None = None,
        clock_skew_ms: float | None = None,
    ) -> dict[str, Any]:
        """Evaluate & persist the pre-market checklist before a burn-in session starts."""
        adapter_conn = getattr(self.execution_adapter, "_connected", False)
        connected = bool(adapter_conn) if broker_connected is None else bool(broker_connected)
        rt_detail = "operator_override"
        if data_realtime is None:
            rt_ok, rt_detail = self.execution_adapter.check_realtime_data()
        else:
            rt_ok = bool(data_realtime)

        age_min = feed_age_min
        if age_min is None:
            now_utc = datetime.now(UTC)
            ages = [
                max(0.0, (now_utc - s.last_bar.ts).total_seconds() / 60.0)
                for s in self.slots.values()
                if s.spec.root in self.active_roots and s.last_bar is not None
            ]
            age_min = max(ages) if ages else None

        skew_ms = clock_skew_ms
        if skew_ms is None and self.last_clock_sync is not None:
            skew_ms = self.last_clock_sync.skew_ms

        chain_ok, _, _ = self.store.verify_audit_chain()
        chk = PreMarketCheck(
            broker_connected=connected,
            data_realtime=rt_ok,
            feed_age_min=age_min,
            clock_skew_ms=skew_ms,
            audit_chain_ok=chain_ok,
            uncertain_orders=self.order_router.has_uncertain_orders,
            security_findings=tuple(self.security_findings),
        )
        try:
            fails = self.burnin.record_premarket(session_date, chk)
        except ValueError as exc:
            raise EngineError(str(exc)) from exc
        return {
            "ok": not fails,
            "session_date": session_date,
            "realtime_detail": rt_detail,
            "fails": fails,
            "check": asdict(chk),
        }

    def burnin_close_session(
        self,
        *,
        session_date: str,
        since_iso: str | None = None,
        kill_drill_latency_ms: float | None = None,
        kill_drill_flat_verified: bool = True,
        excused_reason: str | None = None,
        reconciliation_runs: int | None = None,
        reconciliation_hard_breaches: int | None = None,
        restart_order_state_losses: int = 0,
    ) -> dict[str, Any]:
        """Score a burn-in session from live engine evidence; hard breaches halt the engine."""
        if reconciliation_runs is not None or reconciliation_hard_breaches is not None:
            chain_ok, _, _ = self.store.verify_audit_chain()
            base_ev = evidence_from_engine(
                self,
                session_date=session_date,
                since_iso=since_iso or f"{session_date}T00:00:00+00:00",
                kill_drill_latency_ms=kill_drill_latency_ms,
                kill_drill_flat_verified=kill_drill_flat_verified,
                excused_reason=excused_reason,
            )
            ev = SessionEvidence(
                session_date=session_date,
                reconciliation_runs=(
                    reconciliation_runs if reconciliation_runs is not None else base_ev.reconciliation_runs
                ),
                reconciliation_hard_breaches=(
                    reconciliation_hard_breaches
                    if reconciliation_hard_breaches is not None
                    else base_ev.reconciliation_hard_breaches
                ),
                orders=base_ev.orders,
                kill_drill_latency_ms=kill_drill_latency_ms,
                kill_drill_flat_verified=kill_drill_flat_verified,
                audit_chain_ok=chain_ok,
                restart_order_state_losses=restart_order_state_losses,
                excused_reason=excused_reason,
            )
        else:
            ev = evidence_from_engine(
                self,
                session_date=session_date,
                since_iso=since_iso or f"{session_date}T00:00:00+00:00",
                kill_drill_latency_ms=kill_drill_latency_ms,
                kill_drill_flat_verified=kill_drill_flat_verified,
                excused_reason=excused_reason,
            )
            if restart_order_state_losses > 0:
                ev = SessionEvidence(
                    session_date=ev.session_date,
                    reconciliation_runs=ev.reconciliation_runs,
                    reconciliation_hard_breaches=ev.reconciliation_hard_breaches,
                    orders=ev.orders,
                    kill_drill_latency_ms=ev.kill_drill_latency_ms,
                    kill_drill_flat_verified=ev.kill_drill_flat_verified,
                    audit_chain_ok=ev.audit_chain_ok,
                    restart_order_state_losses=restart_order_state_losses,
                    excused_reason=ev.excused_reason,
                )
        try:
            verdict = self.burnin.close_session(ev)
        except ValueError as exc:
            raise EngineError(str(exc)) from exc
        if verdict.status == "HARD_BREACH":
            ts = self.market_time or datetime.now(UTC)
            self.breaker.state = BreakerState.HALTED
            if self.status == "running":
                self.status = "paused"
            self._emit_event(
                ts,
                "burnin_hard_breach",
                "error",
                f"Burn-in session {session_date} HARD BREACH ({', '.join(verdict.hard_breaches)}); engine halted.",
                asdict(verdict),
            )
        return {"verdict": asdict(verdict), "summary": self.burnin.summary()}

    def burnin_resolve_halt(self, *, root_cause: str, fixed_by: str) -> dict[str, Any]:
        """Record written root-cause analysis (>= 20 chars) to resume after a non-terminal burn-in halt."""
        try:
            return self.burnin.resolve_halt(root_cause=root_cause, fixed_by=fixed_by)
        except ValueError as exc:
            raise EngineError(str(exc)) from exc

    def burnin_final_report(
        self,
        *,
        signer: str,
        signing_key: bytes | None = None,
        out_path: Path | None = None,
    ) -> dict[str, Any]:
        """Generate canonical SHA-256 / HMAC-signed final burn-in report and append to immutable audit_log."""
        try:
            rep = self.burnin.final_report(signer=signer, signing_key=signing_key)
        except ValueError as exc:
            raise EngineError(str(exc)) from exc
        if out_path is not None:
            import json as _json

            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(_json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return rep

    def kill(self) -> KillSwitchLatencyReport:
        ts = self.market_time or datetime.now(UTC)
        # Lock breaker, mark killed, and commit to SQLite FIRST so a mid-kill crash still reboots LOCKED.
        self.breaker.lock()
        self.status = "killed"
        self._persist_state(force=True, allow_pre_live=True)
        self.store.commit()
        kill_rep = self.order_router.emergency_cancel_and_flatten(local_positions=self.broker.positions)
        n = self.flatten(from_kill=True, kill_failed_symbols=kill_rep.failed_symbols)
        self._emit_event(
            ts,
            "kill_switch",
            "error",
            f"KILL SWITCH ENGAGED: cancelled {kill_rep.orders_cancelled} order(s), flattened {n} position(s) "
            f"in {kill_rep.total_latency_ms:.1f}ms and LOCKED circuit breaker.",
            kill_rep.as_dict(),
        )
        self._dispatch_alert(
            kind="breaker_transition",
            severity="critical",
            title="KILL SWITCH ENGAGED · Breaker LOCKED",
            message=(
                f"Cancelled {kill_rep.orders_cancelled} order(s), flattened {n} position(s) "
                f"({kill_rep.total_latency_ms:.1f}ms); engine killed and circuit breaker LOCKED."
            ),
            dedup_key=f"kill_switch:{ts.isoformat()}",
            data={**kill_rep.as_dict(), "flattened": n, "state": "locked"},
        )
        self._persist_state(force=True, allow_pre_live=True)
        self.store.commit()
        self._broadcast_status()
        return kill_rep

    def reset_breaker(self, note: str, reviewer: str = "operator") -> None:
        ts = self.market_time or datetime.now(UTC)
        eq = self.broker.equity()
        self.breaker.manual_reset(eq, reviewer=reviewer, note=note)
        if self.status == "killed":
            self.status = "paused"
        self._emit_event(
            ts,
            "breaker_reset",
            "warn",
            f"Breaker manually reset to PROBATION by {reviewer} (anchor ${eq:,.2f}): {note or 'no note'}",
            {"reviewer": reviewer, "anchor": round(eq, 2), "note": note},
        )
        self.store.append_audit(
            ts=ts.isoformat(),
            kind="operator_intervention",
            payload={"action": "breaker_reset", "reviewer": reviewer, "anchor": round(eq, 2), "note": note},
        )
        self._dispatch_alert(
            kind="breaker_transition",
            severity="warn",
            title="Circuit Breaker Reset → PROBATION",
            message=f"Manual reset by {reviewer} (anchor ${eq:,.2f}): {note or 'no note'}",
            dedup_key=f"breaker_reset:{ts.isoformat()}",
            data={"reviewer": reviewer, "anchor": round(eq, 2), "state": "probation"},
        )
        self._persist_state(force=True)
        self.store.commit()
        self._broadcast_status()

    def set_hypothesis(self, hid: str, enabled: bool) -> None:
        hyp = self.hypotheses.get(hid)
        if hyp is None:
            raise KeyError(hid)
        if hyp.research_only and enabled:
            raise EngineError(f"{hid} is research-only and gated in the Trials Registry.")
        if self.live_config_locked:
            self._shadow_draft_hyps[hid] = bool(enabled)
            self._route_manual_to_shadow("hypothesis_toggle", {"hypothesis": hid, "enabled": bool(enabled)})
            return
        if enabled:
            self._enforce_live_oos_gate(extra_hyp=hid)
        hyp.enabled = enabled
        ts = self.market_time or datetime.now(UTC)
        self._emit_event(ts, "hypothesis_toggle", "info", f"Hypothesis {hid} {'enabled' if enabled else 'disabled'}")
        self._persist_state(force=True)
        self.store.commit()
        self._broadcast_status()

    def set_commodity_active(self, root: str, active: bool) -> None:
        code = root.upper()
        if code not in self.slots:
            raise KeyError(code)
        if self.live_config_locked:
            raise EngineError("Live run config is locked; the active-commodity universe cannot be changed mid-run.")
        ts = self.market_time or datetime.now(UTC)
        fills_before = self._fill_seq
        if active:
            self.active_roots.add(code)
            self._rebalance_universe(ts, reason=f"activate_{code}")
        else:
            self.active_roots.discard(code)
            failed_exit = False
            # Flatten any open direction/tactical position on deactivated commodity cleanly
            for slv in ("direction", "tactical"):
                key = f"{slv}:{code}"
                if key in self.broker.positions:
                    pos_d = self.broker.positions[key]
                    px = self._mark_price_for(code) or pos_d.mark_price
                    if self.execution_adapter.is_live:
                        filled = self._route_live_reduce_only(
                            ts=ts, key=key, signed_delta=-pos_d.qty, ref_price=px, tag=f"deactivate_{code}", unique=True
                        )
                        if filled + 1e-9 < abs(pos_d.qty):
                            failed_exit = True
                            continue
                    prev_c = len(self.broker.closed_trades)
                    fl = self.broker._close_position(
                        key, ts, px, self.slots[code].regime.state, "commodity_deactivated"
                    )
                    if fl:
                        self._record_fill(fl, pos_qty_after=0)
                        if self.execution_adapter.is_live:
                            self.order_router.cancel_protective_stops_for_symbol(fl.exec_symbol, sleeve=slv)
                    self._record_closed_trades(prev_c)
            if failed_exit:
                self.active_roots.add(code)  # keep managing the position we could not exit at the broker
                raise EngineError(f"Live broker exit for {code} was not confirmed; commodity remains active.")
        if self._fill_seq > fills_before:
            self._record_current_equity_point(ts)
            eq_now = round(self.broker.equity(), 2)
            slot_c = self.slots[code]
            if slot_c.ticks:
                slot_c.append_tick(replace_tick_equity(slot_c.ticks[-1], ts, eq_now))
        exec_sym = SPECS[code].exec_symbol(self.settings.prefer_micro)
        mode_lbl = "ACTIVE EXECUTION" if active else "WATCH-ONLY"
        self._emit_event(
            ts,
            "universe_toggle",
            "info",
            f"{code} ({exec_sym}) set to {mode_lbl}",
            {"root": code, "active": active, "active_roots": sorted(self.active_roots)},
        )
        self._persist_state(force=True)
        self.store.commit()
        self._broadcast_status()

    def select_commodity(self, root: str) -> None:
        code = root.upper()
        if code not in self.slots:
            raise KeyError(code)
        self.selected_root = code
        self._broadcast_status()

    # ---- Live-run parameter lock & isolated shadow / canary sleeves -------------------------

    @property
    def live_config_locked(self) -> bool:
        """True when mid-session manual parameter edits are locked out of the live book."""
        return self.settings.is_live_locked

    def _route_manual_to_shadow(self, why: str, detail: dict[str, Any]) -> str:
        """Route a manual parameter edit into an isolated shadow/paper sleeve (live book untouched)."""
        cand_eff = weighted_profile(self._shadow_draft_base, self._shadow_draft_weights)
        cand_cfg = {
            "base": self._shadow_draft_base.as_dict(),
            "weights": {k: round(float(v), 4) for k, v in sorted(self._shadow_draft_weights.items())},
            "effective": cand_eff.as_dict(),
            "hypotheses": dict(sorted(self._shadow_draft_hyps.items())),
        }
        shash = config_hash(cand_cfg)[:8]
        sleeve_id = f"shadow_manual_{shash}"
        eq_now = max(1.0, self.broker.equity())
        ts = self.market_time or datetime.now(UTC)
        self.ledgers.register_managed_sleeve(
            sleeve_id=sleeve_id,
            label=f"Manual Shadow ({cand_eff.name} #{shash})",
            kind="manual",
            profile=cand_eff,
            config_hash=shash,
            starting_equity=eq_now,
            fear_kappa=self.fear_kappa,
            regime_mult=dict(self.regime_mult_overrides),
            deadband=self.direction_deadband,
            risk_scale=1.0,
            hypotheses_override=dict(self._shadow_draft_hyps),
            metadata={"why": why, "detail": detail, "live_config_hash": self.config_hash},
            created_ts=ts.isoformat(),
        )
        self._last_routed_sleeve_id = sleeve_id
        self._emit_event(
            ts,
            "manual_routed_to_shadow",
            "warn",
            f"Live run locked: routed manual {why} into isolated shadow sleeve {sleeve_id} "
            f"(live config_hash {self.config_hash} unchanged)",
            {
                "why": why,
                "sleeve_id": sleeve_id,
                "live_config_hash": self.config_hash,
                "shadow_config_hash": shash,
                "detail": detail,
            },
        )
        self._broadcast_status()
        return sleeve_id

    def deploy_strategy_shadow(self, compiled: CompiledStrategy, *, risk_scale: float = 1.0) -> dict[str, Any]:
        """Mount a compiled declarative ``StrategyManifest`` into an isolated paper shadow sleeve.

        Guarantee: the live book (``base_profile``, ``profile``, ``broker``, ``config_hash``) is NEVER mutated.
        """
        eq_now = max(1.0, self.broker.equity())
        ts = self.market_time or datetime.now(UTC)
        kwargs = compiled.to_shadow_sleeve_kwargs(
            starting_equity=eq_now,
            created_ts=ts.isoformat(),
            risk_scale=risk_scale,
        )
        sleeve = self.ledgers.register_managed_sleeve(
            **kwargs,
            runtime=DeclarativeShadowRuntime(compiled),
        )
        self._emit_event(
            ts,
            "strategy_shadow_deployed",
            "info",
            f"Mounted strategy manifest '{compiled.manifest.id}' (#{compiled.strategy_hash[:8]}) "
            f"into isolated shadow sleeve {sleeve.sleeve_id} (live book untouched)",
            {
                "strategy_id": compiled.manifest.id,
                "strategy_version": compiled.manifest.version,
                "strategy_hash": compiled.strategy_hash,
                "author": compiled.manifest.author,
                "sleeve_id": sleeve.sleeve_id,
                "live_config_hash": self.config_hash,
            },
        )
        self._broadcast_status()
        return {
            "strategy_id": compiled.manifest.id,
            "strategy_version": compiled.manifest.version,
            "strategy_hash": compiled.strategy_hash,
            "sleeve": sleeve.view(),
            "live_config_hash": self.config_hash,
            "live_untouched": True,
        }

    def retire_shadow_sleeve(self, sleeve_id: str, reason: str = "operator_retire") -> dict[str, Any]:
        """Retire an isolated manual shadow sleeve cleanly without touching the live book."""
        sl = self.ledgers.managed_sleeves.get(sleeve_id)
        if sl is None:
            raise KeyError(sleeve_id)
        if sl.kind == "canary":
            raise EngineError("Canary sleeves must be retired via /api/canary/rollback or /api/canary/promote.")
        snap = self.ledgers.retire_managed_sleeve(sleeve_id, status="retired", reason=reason)
        ts = self.market_time or datetime.now(UTC)
        self._emit_event(
            ts,
            "shadow_sleeve_retired",
            "info",
            f"Retired isolated shadow sleeve {sleeve_id} ({reason})",
            {"sleeve_id": sleeve_id, "reason": reason},
        )
        self._broadcast_status()
        assert snap is not None
        return snap

    def sleeves_state(self) -> dict[str, Any]:
        return {
            "live_config_locked": self.live_config_locked,
            "live_config_hash": self.config_hash,
            "active_sleeves": self.ledgers.sleeves_view(),
            "archived_sleeves": list(self.ledgers.archived_sleeves[-20:]),
        }

    def canary_state(self) -> dict[str, Any]:
        active = self.ledgers.active_canary_sleeve()
        archived = [s for s in self.ledgers.archived_sleeves if s.get("kind") == "canary"][-20:]
        return {
            "live_config_locked": self.live_config_locked,
            "live_config_hash": self.config_hash,
            "active_canary": active.view() if active is not None else None,
            "has_pre_promotion_snapshot": self._pre_promotion_snapshot is not None,
            "history": archived,
        }

    def apply_canary(
        self,
        *,
        canary_id: str,
        proposal_id: str,
        decision_id: str,
        hyp_id: str,
        spec_hash: str,
        mutation: dict[str, Any],
        risk_budget: dict[str, Any],
        rollback_triggers: dict[str, Any],
    ) -> dict[str, Any]:
        """Deploy a Sentinel-gated parameter proposal into an isolated, risk-budget-capped canary sleeve."""
        if self.status == "killed" or self.breaker.state is BreakerState.LOCKED:
            raise EngineError(f"Cannot deploy canary while engine={self.status} breaker={self.breaker.state.value}.")
        if self.ledgers.active_canary_sleeve() is not None:
            raise EngineError("Another canary sleeve is already active (single-canary-at-a-time policy).")

        # Defense-in-depth hard caps on canary risk budget
        risk_scale = float(risk_budget.get("canary_risk_scale", 0.25))
        if not math.isfinite(risk_scale) or not (0.05 <= risk_scale <= 0.50):
            raise EngineError(f"canary_risk_scale={risk_scale:g} outside allowed canary cap [0.05, 0.50]")
        max_size = min(1.50, float(risk_budget.get("max_size_mult", 1.25)))
        max_risk = min(1.50, float(risk_budget.get("max_risk_mult", 1.25)))
        max_margin = min(0.50, float(risk_budget.get("max_margin_frac", 0.45)))

        prof_updates: dict[str, Any] = {}
        c_fear_kappa = self.fear_kappa
        c_regime_mult = dict(self.regime_mult_overrides)
        c_deadband = self.direction_deadband

        for k, v in mutation.items():
            if k == "fear_kappa":
                fv = float(v)
                if not math.isfinite(fv) or not (0.10 <= fv <= 2.0):
                    raise EngineError(f"fear_kappa={fv:g} outside [0.10, 2.0]")
                c_fear_kappa = fv
            elif k == "deadband":
                dv = float(v)
                if not math.isfinite(dv) or not (0.0 <= dv <= 0.50):
                    raise EngineError(f"deadband={dv:g} outside [0.0, 0.50]")
                c_deadband = dv
            elif k == "regime_mult":
                if not isinstance(v, dict):
                    raise EngineError("regime_mult must be a dict")
                for rk, rv in v.items():
                    if rk not in ("calm", "anxiety", "panic", "euphoria"):
                        raise EngineError(f"unknown regime {rk!r}")
                    rfv = float(rv)
                    if not math.isfinite(rfv) or not (0.20 <= rfv <= 1.0):
                        raise EngineError(f"regime_mult[{rk!r}]={rfv:g} outside [0.20, 1.0]")
                    c_regime_mult[rk] = rfv
            elif k in PROFILE_BOUNDS:
                if v is None:
                    if k not in PROFILE_NULLABLE:
                        raise EngineError(f"{k} cannot be null")
                    prof_updates[k] = None
                else:
                    lo, hi = PROFILE_BOUNDS[k]
                    pv = float(v)
                    if not math.isfinite(pv) or not (lo <= pv <= hi):
                        raise EngineError(f"{k}={pv:g} outside [{lo:g}, {hi:g}]")
                    if k == "size_mult":
                        pv = min(pv, max_size)
                    elif k == "risk_mult":
                        pv = min(pv, max_risk)
                    elif k == "max_margin_frac":
                        pv = min(pv, max_margin)
                    prof_updates[k] = pv
            else:
                raise EngineError(f"unsupported canary mutation parameter: {k!r}")

        cand_prof = replace(self.profile, **prof_updates) if prof_updates else self.profile
        raw_roots = risk_budget.get("target_roots")
        target_roots: tuple[str, ...] | None = None
        if raw_roots:
            valid_roots = tuple(r.upper() for r in raw_roots if r.upper() in SPECS)
            if not valid_roots:
                raise EngineError("target_roots contains no valid commodity roots")
            target_roots = valid_roots

        clean_cid = "".join(ch for ch in canary_id if ch.isalnum() or ch in ("_", "-"))[:24] or "canary"
        sleeve_id = f"canary_{clean_cid}"
        ts = self.market_time or datetime.now(UTC)
        chash = config_hash({"mutation": mutation, "profile": cand_prof.as_dict(), "risk_scale": risk_scale})[:8]
        sleeve = self.ledgers.register_managed_sleeve(
            sleeve_id=sleeve_id,
            label=f"Canary {hyp_id} ({int(round(risk_scale * 100))}% risk)",
            kind="canary",
            profile=cand_prof,
            config_hash=chash,
            starting_equity=max(1.0, self.broker.equity()),
            fear_kappa=c_fear_kappa,
            regime_mult=c_regime_mult,
            deadband=c_deadband,
            risk_scale=risk_scale,
            target_roots=target_roots,
            metadata={
                "canary_id": clean_cid,
                "proposal_id": proposal_id,
                "decision_id": decision_id,
                "hyp_id": hyp_id,
                "spec_hash": spec_hash,
                "mutation": dict(mutation),
                "risk_budget": dict(risk_budget),
                "rollback_triggers": dict(rollback_triggers),
                "live_config_hash_at_start": self.config_hash,
            },
            created_ts=ts.isoformat(),
        )
        self._emit_event(
            ts,
            "canary_applied",
            "info",
            f"Deployed Sentinel canary {sleeve_id} for {hyp_id} at {risk_scale:.2f}x risk budget "
            f"(live config_hash {self.config_hash} locked)",
            {
                "canary_id": clean_cid,
                "sleeve_id": sleeve_id,
                "proposal_id": proposal_id,
                "hyp_id": hyp_id,
                "mutation": mutation,
                "risk_scale": risk_scale,
            },
        )
        self._persist_state(force=True)
        self.store.commit()
        self._broadcast_status()
        return {"sleeve_id": sleeve_id, "canary": sleeve.view(), "live_config_hash": self.config_hash}

    def rollback_canary(
        self,
        *,
        canary_id: str | None = None,
        reason: str = "auto_rollback",
        trigger: str = "auto_rollback",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Roll back the active canary sleeve (or revert a prior canary live promotion)."""
        ts = self.market_time or datetime.now(UTC)
        active = self.ledgers.active_canary_sleeve()
        if active is not None:
            active_cid = str(active.metadata.get("canary_id") or "")
            if canary_id and canary_id != active_cid and canary_id != active.sleeve_id:
                raise EngineError(f"active canary is {active_cid!r}, not {canary_id!r}")
            snap = self.ledgers.retire_managed_sleeve(active.sleeve_id, status="rolled_back", reason=reason)
            self._emit_event(
                ts,
                "canary_rolled_back",
                "warn",
                f"Canary {active.sleeve_id} rolled back ({trigger}): {reason}",
                {
                    "canary_id": active_cid,
                    "sleeve_id": active.sleeve_id,
                    "trigger": trigger,
                    "reason": reason,
                    "details": details or {},
                },
            )
            self._persist_state(force=True)
            self.store.commit()
            self._broadcast_status()
            return {"rolled_back": True, "kind": "canary_sleeve", "sleeve": snap, "live_config_hash": self.config_hash}

        # No active sleeve, but if a canary was previously promoted to live, revert to pre-promotion snapshot!
        if self._pre_promotion_snapshot is not None:
            prev = self._pre_promotion_snapshot
            self.base_profile = StrategyProfile(**prev["base_profile"])
            self.profile_weights = dict(prev["profile_weights"])
            self.fear_kappa = float(prev["fear_kappa"])
            self.regime_mult_overrides = dict(prev["regime_mult_overrides"])
            self.direction_deadband = float(prev["direction_deadband"])
            self._pre_promotion_snapshot = None
            self._install_effective_profile(why=f"canary_rollback:{trigger}")
            self._emit_event(
                ts,
                "canary_rolled_back",
                "warn",
                f"Reverted promoted live parameters to pre-promotion snapshot ({trigger}): {reason}",
                {"trigger": trigger, "reason": reason, "restored_config_hash": self.config_hash},
            )
            self._persist_state(force=True)
            self.store.commit()
            self._broadcast_status()
            return {"rolled_back": True, "kind": "live_promotion_revert", "live_config_hash": self.config_hash}

        raise EngineError("No active canary sleeve or promoted snapshot to roll back.")

    def promote_canary(
        self,
        *,
        canary_id: str,
        decision_id: str,
        rationale: str = "",
        apply_to_live: bool = False,
    ) -> dict[str, Any]:
        """Promote a cleared canary sleeve; if ``apply_to_live``, snapshots & updates live config safely."""
        active = self.ledgers.active_canary_sleeve()
        if active is None:
            raise EngineError("No active canary sleeve to promote.")
        active_cid = str(active.metadata.get("canary_id") or "")
        if canary_id and canary_id != active_cid and canary_id != active.sleeve_id:
            raise EngineError(f"active canary is {active_cid!r}, not {canary_id!r}")

        ts = self.market_time or datetime.now(UTC)
        mutation = dict(active.metadata.get("mutation") or {})
        applied_live = False
        if apply_to_live:
            self._pre_promotion_snapshot = {
                "base_profile": self.base_profile.as_dict(),
                "profile_weights": dict(self.profile_weights),
                "fear_kappa": self.fear_kappa,
                "regime_mult_overrides": dict(self.regime_mult_overrides),
                "direction_deadband": self.direction_deadband,
                "config_hash": self.config_hash,
            }
            prof_updates: dict[str, Any] = {}
            for k in mutation:
                if k == "fear_kappa":
                    self.fear_kappa = active.fear_kappa
                elif k == "deadband":
                    self.direction_deadband = active.deadband
                elif k == "regime_mult":
                    self.regime_mult_overrides = dict(active.regime_mult)
                elif k in PROFILE_BOUNDS:
                    prof_updates[k] = getattr(active.profile, k)
            if prof_updates:
                self.base_profile = replace(self.base_profile, **prof_updates)
            self._install_effective_profile(why=f"canary_promote:{active_cid}")
            applied_live = True

        snap = self.ledgers.retire_managed_sleeve(active.sleeve_id, status="promoted", reason=rationale or "promoted")
        self._emit_event(
            ts,
            "canary_promoted",
            "info",
            f"Canary {active.sleeve_id} promoted (apply_to_live={applied_live}): {rationale or decision_id}",
            {
                "canary_id": active_cid,
                "decision_id": decision_id,
                "apply_to_live": applied_live,
                "live_config_hash": self.config_hash,
            },
        )
        self._persist_state(force=True)
        self.store.commit()
        self._broadcast_status()
        return {
            "promoted": True,
            "apply_to_live": applied_live,
            "sleeve": snap,
            "live_config_hash": self.config_hash,
        }

    # ---- Runtime strategy-profile adjustments (console sliders) ------------------------------

    def _install_effective_profile(self, why: str = "profile") -> None:
        """Re-blend base values + influence weights and swap the result in everywhere it is read live."""
        prof = weighted_profile(self.base_profile, self.profile_weights)
        self.profile = prof
        # Settings is frozen and its eff_sigma_target / eff_book_risk_frac properties are read every
        # bar (direction sizing) and at every daily settlement (twin ledgers), so replace it too.
        self.settings = replace(self.settings, profile=prof)
        if hasattr(self, "config_hash"):  # not yet set while __init__ is still wiring the first profile
            self._refresh_config_hash(why)
        # Broker-owned profile knobs (margin caps, direction disaster stop, tactical trailing stop)
        # are plain attributes re-read on each sizing / mark cycle — keep them in sync.
        self.broker.dir_k_stop = prof.dir_k_stop
        self.broker.trail_atr_mult = prof.trail_atr_mult
        self.broker.tactical_reserve_frac = prof.tactical_reserve_frac
        self.broker.max_margin_frac = prof.max_margin_frac

    def update_profile(self, updates: dict[str, float | None]) -> StrategyProfile:
        """Adjust one or more of the profile's TECHNICAL values at runtime (value-level endpoint).

        On locked live runs (``live_config_locked=True``), routes the change into an isolated manual
        shadow/paper sleeve instead of mutating the live book or corrupting its track record.
        """
        if not updates:
            raise EngineError("no profile parameters given")
        unknown = sorted(set(updates) - set(PROFILE_BOUNDS))
        if unknown:
            raise EngineError(f"unknown profile parameter(s): {', '.join(unknown)}")
        for fld, val in updates.items():
            if val is None:
                if fld not in PROFILE_NULLABLE:
                    raise EngineError(f"{fld} cannot be switched off")
                continue
            lo, hi = PROFILE_BOUNDS[fld]
            if not math.isfinite(val) or not lo <= val <= hi:
                raise EngineError(f"{fld}={val:g} outside its slider bounds [{lo:g}, {hi:g}]")
        if self.live_config_locked:
            self._shadow_draft_base = replace(self._shadow_draft_base, **updates)
            self._route_manual_to_shadow("profile_update", {k: v for k, v in updates.items()})
            return self.profile
        self.base_profile = replace(self.base_profile, **updates)
        self._install_effective_profile()
        ts = self.market_time or datetime.now(UTC)
        self._emit_event(
            ts,
            "profile_update",
            "info",
            f"Strategy profile {self.base_profile.name} values adjusted: "
            + ", ".join(f"{k}={'off' if v is None else format(v, 'g')}" for k, v in updates.items()),
            {k: v for k, v in updates.items()},
        )
        self._broadcast_status()
        return self.profile

    def set_profile_weights(
        self,
        weights: dict[str, float],
        *,
        rebalance: bool = False,
        locked: list[str] | set[str] = (),
    ) -> dict[str, float]:
        """Set the 100-point 3-slider influence budget (``margin``, ``risk``, ``tempo``).

        On locked live runs, routes the adjusted weights into an isolated manual shadow/paper sleeve.
        """
        unknown = sorted(set(weights) - set(PROFILE_WEIGHT_GROUPS))
        if unknown:
            raise EngineError(
                f"unknown weight slider(s): {', '.join(unknown)}; expected {', '.join(PROFILE_WEIGHT_GROUPS)}"
            )
        for grp, w in weights.items():
            if not math.isfinite(w) or not 0.0 <= w <= 100.0:
                raise EngineError(f"{grp} weight {w:g} outside [0, 100] pts")
        cur_w = self._shadow_draft_weights if self.live_config_locked else self.profile_weights
        if rebalance:
            merged = rebalance_profile_weights(cur_w, weights, locked=frozenset(locked))
            total = sum(merged.values())
        else:
            merged = dict(cur_w)
            merged.update(weights)
            total = sum(merged.values())
            if 100.0 < total <= 100.005:
                # Absorb sub-millipoint client rounding noise cleanly.
                top_k = max(merged, key=lambda k: merged[k])
                merged[top_k] = max(0.0, merged[top_k] - (total - 100.0))
                total = sum(merged.values())
            if total > 100.0 + 1e-6:
                raise EngineError(f"weights sum to {total:g} pts — the budget is 100; lower one to raise another")
        if self.live_config_locked:
            self._shadow_draft_weights = merged
            self._route_manual_to_shadow("profile_weights", {k: round(v, 4) for k, v in merged.items()})
            return dict(self.profile_weights)
        self.profile_weights = merged
        self._install_effective_profile()
        ts = self.market_time or datetime.now(UTC)
        free = max(0.0, 100.0 - total)
        self._emit_event(
            ts,
            "profile_weights",
            "info",
            f"Profile influence weights set: {total:.1f}/100 pts "
            f"(margin={merged['margin']:.1f}, risk={merged['risk']:.1f}, tempo={merged['tempo']:.1f})"
            + (f" [{free:.1f} pts free]" if free > 0.05 else ""),
            {k: round(v, 4) for k, v in merged.items()},
        )
        self._broadcast_status()
        return dict(self.profile_weights)

    def set_profile_preset(self, preset_name: str) -> StrategyProfile:
        """Switch the active StrategyProfile preset (`balanced` / `active` / `patient`) at runtime.

        On locked live runs, routes the preset switch into an isolated manual shadow/paper sleeve.
        """
        key = preset_name.strip().lower()
        if key not in STRATEGY_PROFILES:
            raise EngineError(f"unknown strategy profile {preset_name!r}")
        if self.live_config_locked:
            self._shadow_draft_base = profile_from_env(key)
            self._route_manual_to_shadow("profile_preset", {"profile": key})
            return self.profile
        self.base_profile = profile_from_env(key)
        self._install_effective_profile()
        ts = self.market_time or datetime.now(UTC)
        self._emit_event(
            ts,
            "profile_preset",
            "info",
            f"Switched strategy profile preset to {self.base_profile.name}",
            {"profile": self.base_profile.name},
        )
        self._broadcast_status()
        return self.profile

    def reset_profile_weights(self) -> dict[str, float]:
        """Return the influence budget to the uniform split (or route to shadow when live-locked)."""
        if self.live_config_locked:
            self._shadow_draft_weights = uniform_profile_weights()
            self._route_manual_to_shadow("profile_weights_reset", {})
            return dict(self.profile_weights)
        self.profile_weights = uniform_profile_weights()
        self._install_effective_profile()
        ts = self.market_time or datetime.now(UTC)
        self._emit_event(ts, "profile_weights", "info", "Profile influence weights reset to the uniform split")
        self._broadcast_status()
        return dict(self.profile_weights)

    def reset_profile(self) -> StrategyProfile:
        """Restore the running profile's preset values (or route to shadow when live-locked)."""
        if self.live_config_locked:
            self._shadow_draft_base = profile_from_env(self.base_profile.name)
            self._route_manual_to_shadow("profile_reset", {"profile": self.base_profile.name})
            return self.profile
        self.base_profile = profile_from_env(self.base_profile.name)
        self._install_effective_profile()
        ts = self.market_time or datetime.now(UTC)
        self._emit_event(
            ts, "profile_update", "info", f"Strategy profile {self.base_profile.name} reset to preset values"
        )
        self._broadcast_status()
        return self.profile

    def history_for(self, root: str | None = None, limit: int = 600) -> list[BarPoint]:
        code = (root or self.selected_root).upper()
        slot = self.slots.get(code) or self.slots[self.selected_root]
        return list(slot.history)[-limit:]

    def ticks_for(self, root: str | None = None, limit: int = 1200) -> list[TickPoint]:
        code = (root or self.selected_root).upper()
        slot = self.slots.get(code) or self.slots[self.selected_root]
        return list(slot.ticks)[-limit:]

    def fills_for(self, root: str | None = None, limit: int = 300) -> list[FillView]:
        if root is None or not root.strip():
            return list(self.fills)[-limit:]
        code = root.strip().upper()
        if code not in SPECS:
            return []
        return [fv for fv in self.fills if fv.root == code][-limit:]

    def _record_equity(self, ts: datetime, equity: float, ledgers: dict[str, float]) -> None:
        """Mirror of `Store.add_equity` (INSERT OR REPLACE on ts) kept in memory for `/api/equity`."""
        curve = self.equity_curve
        if curve and curve[-1][0] == ts:
            curve[-1] = (ts, equity, dict(ledgers))
        elif not curve or curve[-1][0] < ts:
            curve.append((ts, equity, dict(ledgers)))

    def equity_history(self, max_points: int = 2000) -> EquityHistory:
        """Whole-run account equity curve, min/max-bucket downsampled so drawdown troughs and peaks survive."""
        pts = list(self.equity_curve)
        n = len(pts)
        if n > max_points:
            # Each bucket contributes its min and max equity marks (in time order); always keep first/last.
            n_buckets = max(1, (max_points - 2) // 2)
            size = (n - 2) / n_buckets
            keep = {0, n - 1}
            for b in range(n_buckets):
                lo = 1 + int(b * size)
                hi = min(n - 1, 1 + int((b + 1) * size))
                if lo >= hi:
                    continue
                seg = range(lo, hi)
                keep.add(min(seg, key=lambda i: pts[i][1]))
                keep.add(max(seg, key=lambda i: pts[i][1]))
            pts = [pts[i] for i in sorted(keep)]
        labels = {
            row["id"]: row["label"]
            for row in self.ledgers.summary(self.broker.equity(), len(self.broker.closed_trades))
        }
        return EquityHistory(
            starting_equity=self.settings.starting_equity,
            live_since=self.live_since,
            total_points=n,
            downsampled=n > len(pts),
            ledger_labels=labels,
            points=[EquityPoint(ts=t, equity=e, ledgers=led) for t, e, led in pts],
        )

    # ---- Wire Snapshot Builder -------------------------------------------------------------

    def close(self) -> None:
        """Persist durable state, then release the world DB handles. Safe to call more than once."""
        with contextlib.suppress(Exception):
            self._persist_state(force=True)
            self.store.commit()
        with contextlib.suppress(Exception):
            self.world.close()

    def _world_summary(self) -> WorldSummaryView | None:
        try:
            return self.world.summary(self.market_time)
        except Exception:
            log.exception("world summary failed (ignored)")
            return None

    def _world_outlook(self, root: str) -> OutlookView | None:
        try:
            return self.world.outlook_view(root)
        except Exception:
            log.exception("outlook view failed (ignored)")
            return None

    def conflicts(self, slug: str | None = None) -> ConflictsResponse:
        snap = self.snapshot()
        return self.world.conflicts_response(
            snap.commodities, list(self.news_tracker.items), set(self.active_roots), slug=slug, at=self.market_time
        )

    def snapshot(self) -> StateSnapshot:
        now = self.market_time or datetime.now(UTC)
        d_et = now.astimezone(ET).date()
        eq = self.broker.equity()
        regimes = self._regimes_map()
        active_list = [r for r in self.universe_order if r in self.active_roots]
        _, n_eff_val = self._effective_n_map(tuple(active_list))
        if self.live_since is not None:  # refresh gate status so the API shows "would an entry pass right now"
            for s_ in self.slots.values():
                with contextlib.suppress(Exception):
                    s_.signals = self._sentiment_report(s_)

        all_panic_eps: list[Episode] = []
        for s in self.slots.values():
            all_panic_eps.extend(s.panic_ep.episodes)
        declustered_cnt = len(decluster(all_panic_eps, now))

        comm_snaps: dict[str, CommoditySnapshot] = {}
        for root in self.universe_order:
            slot = self.slots[root]
            spec = slot.spec
            b = slot.last_bar
            f = slot.last_feats
            hy, hm = held_contract(spec, d_et, hol=self.hol)
            r_dt = roll_date(spec, hy, hm, hol=self.hol)
            days_to_roll = max(0, (r_dt - d_et).days)
            ev_state = scheduled_event_state(root, now, self.hol)
            peers = [regimes[r] for r in self.universe_order if SPECS[r].sector == spec.sector]
            m_corr = sector_corr_multiplier(peers, slot.regime.state)
            pv = spec.exec_point_value(self.settings.prefer_micro)
            live_px = self._mark_price_for(root)
            ref_mpc_px = live_px if live_px > 0 else (b.close if b else None)
            mpc = stressed_margin(
                spec,
                slot.regime.state,
                self.settings.prefer_micro,
                price=ref_mpc_px,
                margin_model=self.settings.margin_model,
            )
            atr_val = f.atr_1d if (f and f.atr_1d) else ((b.close * 0.018) if b else 1.0)
            t_chk = check_min_account(
                equity=eq,
                point_value=pv,
                daily_atr=atr_val,
                book_k_stop=self.profile.dir_k_stop,
                book_risk_frac=self.settings.eff_book_risk_frac,
                h1_k_stop=2.0 * self.profile.tactical_k_stop_mult,
            )
            has_px = b is not None or slot.live_price is not None
            pan_offset = (b.panama_close - b.close) if b else 0.0
            live_panama = live_px + pan_offset
            f_delta = (live_px - f.f1) if (has_px and f is not None and f.f1 > 0) else 0.0
            live_f1 = live_px if has_px else (f.f1 if f else 0.0)
            live_f2 = (f.f2 + f_delta) if f else 0.0
            live_f3 = (f.f3 + f_delta) if f else 0.0
            chg_pct = 0.0
            if live_px > 0 and slot.prev_day_close and slot.prev_day_close > 0:
                chg_pct = (live_px / slot.prev_day_close - 1.0) * 100.0

            ep_id = slot.panic_ep.current_id
            pk = slot.panic_kind.labels.get(ep_id, PanicKind.UNCLASSIFIED)

            ec_obj = slot.edge_cost or self._evaluate_direction_edge_cost(
                slot, self.broker.direction_position(root), slot.target_contracts
            )
            comm_snaps[root] = CommoditySnapshot(
                root=root,
                name=spec.name,
                sector=spec.sector,  # type: ignore[arg-type]
                asset_class=spec.asset_class,
                signal_mode=spec.signal_mode,
                exec_symbol=spec.exec_symbol(self.settings.prefer_micro),
                active_trading=(root in self.active_roots),
                session_open=globex_session_active(spec, now, self.hol),
                stale=slot.stale,
                limit_locked=bool(b.limit_locked) if b else False,
                in_roll_window=in_roll_window(spec, d_et, hol=self.hol),
                event_blackout=ev_state.blackout,
                active_event=ev_state.active_event,
                held_contract=b.held_contract if b else f"{root}?",
                second_contract=b.second_contract if b else f"{root}?",
                third_contract=b.third_contract if b else f"{root}?",
                roll_date=r_dt.isoformat(),
                days_to_roll=days_to_roll,
                point_value=pv,
                tick=spec.tick,
                margin_per_contract=round(mpc, 2),
                margin_rate=(
                    spec.cfd_margin_rate
                    if self.settings.margin_model == "cfd"
                    else (round(mpc / (ref_mpc_px * pv), 4) if ref_mpc_px and pv else 0.10)
                ),
                max_leverage=(
                    spec.cfd_max_leverage
                    if self.settings.margin_model == "cfd"
                    else (round((ref_mpc_px * pv) / mpc, 2) if ref_mpc_px and pv and mpc > 0 else 3.0)
                ),
                close=round(live_px, 4) if has_px else 0.0,
                panama_close=round(live_panama, 4) if has_px else 0.0,
                change_pct=round(chg_pct, 3),
                f1=round(live_f1, 4),
                f2=round(live_f2, 4),
                f3=round(live_f3, 4),
                roll_yield_ann=round(f.roll_yield_ann, 4) if f else 0.0,
                roll_yield_sa=round(f.roll_yield_sa, 4) if f else 0.0,
                z_carry=round(f.z_carry, 3) if f else 0.0,
                carry_comp=round(f.carry_comp, 4) if f else 0.0,
                trend_comp=round(f.trend_comp, 4) if f else 0.0,
                direction=round(f.direction, 4) if f else 0.0,
                m_fear=round(m_fear(f.f_tilde, kappa=self.fear_kappa, floor=self.fear_floor), 3) if f else 1.0,
                m_fear_ex_conflict=(
                    round(m_fear(f.f_tilde - f.conflict_f, kappa=self.fear_kappa, floor=self.fear_floor), 3)
                    if f
                    else 1.0
                ),
                m_regime=self._regime_mult(slot.regime.state),
                m_corr=round(m_corr, 3),
                m_event=ev_state.m_event,
                target_contracts=slot.target_contracts,
                fractional_target=slot.fractional_target,
                held_contracts=self.broker.direction_position(root),
                binding_cap=slot.binding_cap,
                book_tradeable=t_chk.book_tradeable,
                h1_tradeable=t_chk.h1_tradeable,
                book_min_equity=round(t_chk.book_min_equity, 0),
                h1_min_equity=round(t_chk.h1_min_equity, 0),
                full_symbol=spec.root,
                full_point_value=spec.point_value,
                lot_ratio=round(pv / spec.point_value, 6),
                exec_contract=exec_contract_code(spec, b.held_contract if b else "", self.settings.prefer_micro),
                fractional_target_full=round(slot.fractional_target * pv / spec.point_value, 4),
                min_equity_one_lot=min_equity_for_one_lot(eq, slot.fractional_target, slot.binding_cap),
                iv30_pct=round(f.iv30_pct, 2) if f else 0.0,
                iv30_standin=bool(f.iv30_standin) if f else True,
                iv_term_ratio=round(f.iv_term_ratio, 4) if (f and f.iv_term_ratio is not None) else None,
                rr25=round(f.rr25, 3) if (f and f.rr25 is not None) else None,
                signed_rr25_z=round(f.signed_rr25_z, 3) if f else 0.0,
                skew_sign=spec.skew_sign,
                cot_mm_net_pct_oi=round(f.cot_mm_net_pct_oi, 4) if (f and f.cot_mm_net_pct_oi is not None) else None,
                cot_pct_rank=round(f.cot_pct_rank, 4) if (f and f.cot_pct_rank is not None) else None,
                crack_321_usd=round(f.crack_321_usd, 2) if (f and f.crack_321_usd is not None) else None,
                implied_lease=round(f.implied_lease, 4) if (f and f.implied_lease is not None) else None,
                f_slow=round(f.f_slow, 3) if f else 0.0,
                f_fast=round(f.f_fast, 3) if f else 0.0,
                f=round(f.f, 3) if f else 0.0,
                f_tilde=round(f.f_tilde, 3) if f else 0.0,
                f_vel=round(f.f_vel, 3) if f else 0.0,
                g_tilde=round(f.g_tilde, 3) if f else 0.0,
                news_shock=round(f.news_shock, 3) if f else 0.0,
                conflict_df=round(f.conflict_f, 4) if f else 0.0,
                signals=slot.signals.as_dict() if slot.signals is not None else {},
                signals_ok=slot.signals.ok if slot.signals is not None else True,
                signals_blocking=slot.signals.blocking if slot.signals is not None else [],
                edge_cost=EdgeCostView(**ec_obj.as_dict()) if ec_obj is not None else None,
                edge_suppressed_count=slot.edge_suppressed_count,
                stretch=round(f.stretch, 3) if f else 0.0,
                atr_1d=round(f.atr_1d, 4) if (f and f.atr_1d is not None) else None,
                rv_ewma_ann=round(f.rv_ewma_ann, 4) if f else 0.0,
                vol_fc_ann=round(f.vol_fc_ann, 4) if f else 0.0,
                structural_stress=bool(f.structural_stress) if f else False,
                stress_reasons=list(f.stress_reasons) if f else [],
                fear_rising=fear_rising(f, slot.regime.p) if f else False,
                crowded_short=crowded_short(f, slot.regime.p) if f else False,
                curve_not_breaking=bool(f.curve_not_breaking) if f else False,
                weight_mode=f.weight_mode if f else "",
                iv_var_share=f.iv_var_share if f else 0.0,
                regime=RegimeDetailView(
                    state=slot.regime.state.value,  # type: ignore[arg-type]
                    active_in_state_min=round(slot.regime.active_in_state_min, 1),
                    pending_target=slot.regime.pending_target.value if slot.regime.pending_target else None,  # type: ignore[arg-type]
                    pending_elapsed_min=round(slot.regime.pending_elapsed_min, 1),
                    pending_required_min=slot.regime.pending_required_min,
                    panic_episode_id=ep_id,
                    euphoria_episode_id=slot.euph_ep.current_id,
                    panic_kind=pk.value,  # type: ignore[arg-type]
                    panic_conflict=(ep_id in slot.panic_kind.conflicts),
                    h1_eligible=slot.panic_kind.h1_eligible(ep_id),
                    thresholds={k: float(v) for k, v in asdict(slot.regime.p).items()},
                ),
            )

        any_panic = any(s.regime.state is Regime.PANIC for s in self.slots.values())
        tac_cap = 0.0075 if any_panic else 0.015
        unreal = sum(p.unrealized_pnl for p in self.broker.positions.values())

        pos_views = [
            PositionView(
                id=p.id,
                root=p.root,
                exec_symbol=p.exec_symbol,
                contract=p.contract,
                sleeve=p.sleeve,
                hypothesis=p.hypothesis,
                side=p.side,
                qty=p.qty,
                point_value=p.point_value,
                entry_price=round(p.entry_price, 4),
                mark_price=round(p.mark_price, 4),
                notional_usd=round(p.notional_usd, 2),
                unrealized_pnl=round(p.unrealized_pnl, 2),
                stop_price=round(p.stop_price, 4),
                target_price=round(p.target_price, 4) if p.target_price is not None else None,
                horizon_ts=p.horizon_ts,
                opened_at=p.entry_ts,
                open_stop_risk_usd=round(p.open_stop_risk_usd, 2),
                trimmed_qty=p.trimmed_qty,
                limit_locked=p.limit_locked,
            )
            for p in self.broker.positions.values()
        ]
        roll_views = [RollView(**asdict(r)) for r in self.broker.rolls[-25:]]
        ledger_views = [LedgerView(**row) for row in self.ledgers.summary(eq, len(self.broker.closed_trades))]
        interv = self.broker.intervention_stats()
        util_now = self._utilisation_metrics(eq)

        news_views = [
            NewsItemView(
                item_id=n.item_id,
                source=n.source,
                tier1=n.tier1,
                publish_ts=n.publish_ts,
                headline=n.headline,
                channel=n.channel,
                commodities=list(n.commodities),
                fear_pressure=n.fear_pressure,
                price_direction=n.price_direction,
                urgency=n.urgency,
                is_rumor=n.is_rumor,
                is_retraction=n.is_retraction,
                cluster_id=n.cluster_id,
                url=n.url,
            )
            for n in reversed(self.news_tracker.items[-35:])
            if n.commodities
        ]
        cluster_views = [
            ClusterView(
                cluster_id=c.cluster_id,
                channel=c.channel,
                commodities=list(c.commodities),
                urgency=c.urgency,
                price_direction=c.price_direction,
                latest_ts=c.latest_ts,
                retracted=c.retracted,
                rumor_only=c.rumor_only,
            )
            for c in self.news_tracker.active_summaries(now)[:15]
        ]

        sel_hist = self.slots[self.selected_root].history
        live_hwm = max(self.breaker.hwm, eq)
        peak_20d = max(max(self._eq_20d), eq) if self._eq_20d else eq
        live_dd_hwm = max(0.0, (live_hwm - eq) / live_hwm) if live_hwm > 0 else self.breaker.last_dd_hwm
        live_dd_20d = max(0.0, (peak_20d - eq) / peak_20d) if peak_20d > 0 else self.breaker.last_dd_20d
        sess_eq = self.breaker.session_start_equity
        live_dd_daily = max(0.0, (sess_eq - eq) / sess_eq) if sess_eq > 0 else self.breaker.last_dd_daily

        return StateSnapshot(
            engine=EngineView(
                status=self.status,
                mode="live" if self._is_live_execution() else "paper",
                selected_root=self.selected_root,
                active_roots=active_list,
                universe_order=list(self.universe_order),
                prefer_micro=self.settings.prefer_micro,
                bar_interval_s=self.bar_interval_s,
                bars_processed=self.bars_processed,
                market_time=self.market_time,
                data_fault=self.data_fault,
                feed=self.settings.feed,
                auth_required=(self.settings.api_token is not None),
                n_eff=round(n_eff_val, 2),
                declustered_panic_episodes=declustered_cnt,
                trials_count=self.store.count_trials(),
                provider_health=self.provider_health,
                strategy_profile=self.base_profile.name,
                profile=self.base_profile.as_dict(),
                profile_weights=dict(self.profile_weights),
                profile_effective=self.profile.as_dict(),
                profile_schema=PROFILE_SCHEMA,
                config_hash=self.config_hash,
                code_version=dict(self._code_version),
                oos_gate=self.oos_gate_status(),
                live_config_locked=self.live_config_locked,
                shadow_sleeves=self.ledgers.sleeves_view(),
                active_canary=(
                    self.ledgers.active_canary_sleeve().view()
                    if self.ledgers.active_canary_sleeve() is not None
                    else None
                ),
                margin_model=self.settings.margin_model,
                cfd_max_portfolio_leverage=self.settings.cfd_max_portfolio_leverage,
                cfd_min_mco_buffer=self.settings.cfd_min_mco_buffer,
                cfd_dated=self.settings.cfd_dated,
            ),
            commodities=comm_snaps,
            world=self._world_summary(),
            outlook=self._world_outlook(self.selected_root),
            breaker=BreakerView(
                state=self.breaker.state.value,  # type: ignore[arg-type]
                risk_scale=self.breaker.risk_scale(),
                hwm=round(live_hwm, 2),
                dd_20d=round(live_dd_20d, 5),
                dd_hwm=round(live_dd_hwm, 5),
                dd_daily=round(live_dd_daily, 5),
                daily_loss_stop=self.breaker.daily_loss_stop,
                daily_stopped=self.breaker.daily_stopped,
                cooldown_until=self.breaker.cooldown_until,
                probation_trades=self.breaker.probation_trades,
                halve_dd_20d=self.breaker.halve_dd_20d,
                halt_dd_20d=self.breaker.halt_dd_20d,
                halve_dd_hwm=self.breaker.halve_dd_hwm,
                lock_dd_hwm=self.breaker.lock_dd_hwm,
                probation_clean_trades=self.breaker.probation_clean_trades,
                starvation_share=round(self.breaker.starvation_share, 4),
                opportunities_starved=self.breaker.opportunities_starved,
                opportunities_total=self.breaker.opportunities_total,
            ),
            portfolio=PortfolioView(
                equity=round(eq, 2),
                cash=round(self.broker.cash, 2),
                starting_equity=self.broker.starting_equity,
                realized_pnl=round(self.broker.cash - self.broker.starting_equity, 2),
                unrealized_pnl=round(unreal, 2),
                gross_notional=round(self.broker.gross_notional(), 2),
                gross_notional_cap=round(
                    max_gross_leverage(self.settings.margin_model, self.settings.cfd_max_portfolio_leverage) * eq, 2
                ),
                initial_margin_used=round(self.broker.initial_margin_used(regimes), 2),
                tactical_reserve=round(self.broker.tactical_reserve_usd(), 2),
                margin_free_book=round(self.broker.margin_free_for_book(regimes), 2),
                margin_free_tactical=round(self.broker.margin_free_for_tactical(regimes), 2),
                excess_margin=round(self.broker.excess_margin(regimes), 2),
                tactical_open_risk=round(self.broker.tactical_open_risk(), 2),
                tactical_open_risk_cap=tac_cap,
                cumulative_fees=round(self.broker.cumulative_fees, 2),
                cumulative_roll_costs=round(self.broker.cumulative_roll_costs, 2),
                cumulative_tbill_interest=round(self.broker.cumulative_tbill_interest, 2),
                positions=pos_views,
                rolls=roll_views,
                ledgers=ledger_views,
                intervention_rate=interv["intervention_rate"],
                operator_flatten_trades=interv["operator_flatten"],
                operator_net_pnl=interv["operator_net_pnl"],
                system_net_pnl=interv["system_net_pnl"],
                realised_vol_ann=util_now["realised_vol_ann"],
                target_vol_ann=util_now["target_vol_ann"],
                vol_utilization_ratio=util_now["vol_utilization_ratio"],
                gross_notional_utilization_ratio=util_now["gross_notional_utilization_ratio"],
                underutilized=util_now["underutilized"],
                entry_gate_blocks=dict(self._entry_gate_blocks),
                pre_event_trims=self._pre_event_trims,
            ),
            hypotheses=[
                HypothesisView(
                    id=h.id,
                    name=h.name,
                    action=str(h.action),
                    track=h.track,
                    description=h.description,
                    enabled=h.enabled,
                    implemented=h.implemented,
                    research_only=h.research_only,
                )
                for h in self.hypotheses.values()
            ],
            news=news_views,
            clusters=cluster_views,
            last_bar=sel_hist[-1] if sel_hist else None,
        )

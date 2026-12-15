"""Causal stitched historical backtest runner + Sentinel 33k-bar replay validator.

Replays stitched continuous roll-adjusted futures + PIT IV/COT through the exact production
``Engine``, ``FuturesPaperBroker``, ``CircuitBreaker``, and ``ParallelLedgerSuite`` with:
* Strict causal calibration window (first ``cal_days`` sessions calibrate per-commodity quantiles
  prior to trading; zero lookahead).
* Exact daily-cadence ``RegimeMachine`` dwell parameters so inter-day 1440m boundaries do not
  trap regimes in a one-way PANIC ratchet.
* Accurate fill-level + unrealized PnL attribution by market and by sleeve (``H5+H6`` vs ``H3``).
* Probabilistic Sharpe Ratio (PSR), Excess Sharpe over T-bills, Fear-Layer ablation, and
  automated ``OOSGateReport`` generation.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import statistics
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import NormalDist
from typing import Any

from macrosentiment.config import (
    DEFAULT_FEAR_FLOOR,
    DEFAULT_FEAR_KAPPA,
    DEFAULT_MIN_TRADE_NOTIONAL,
    STRATEGY_PROFILES,
    Settings,
    config_hash,
    max_gross_leverage,
)
from macrosentiment.core.commodity import (
    CME_31_ROOTS,
    COMMODITY_17_ROOTS,
    CORE_8_ROOTS,
    ET,
    FINANCIAL_14_ROOTS,
    SPECS,
    UNIVERSE_ORDER,
)
from macrosentiment.core.features import CommodityBar, CommodityFeatureEngine, CommodityFeatureParams
from macrosentiment.core.holdout import HoldoutAlreadyConsumed, HoldoutLock, holdout_spec_hash
from macrosentiment.core.oos_gate import OOSGateReport, current_code_commit, evaluate_oos_gate
from macrosentiment.core.redesign_bc import DirectionVariant
from macrosentiment.core.regime import (
    CalibrationGuard,
    Regime,
    RegimeMachine,
    RegimeParams,
    calibrate_regime_params,
)
from macrosentiment.core.risk import REGIME_MULTIPLIER
from macrosentiment.core.sentiment_gate import evaluate_sentiment
from macrosentiment.core.sizing_c import FearMode
from macrosentiment.core.strategy_spec import CompiledStrategy
from macrosentiment.core.trial_registry import TrialRegistry
from macrosentiment.data.commodities_feed import UniverseWarmupBundle
from macrosentiment.engine import Engine, Hub
from macrosentiment.sentinel.analyst import cvar, deflated_sharpe
from macrosentiment.sentinel.challenger import _params as _sentinel_params
from macrosentiment.sentinel.challenger import replay_book
from macrosentiment.store import Store

_NORM = NormalDist()
DEFAULT_MIN_TRIALS_FLOOR: int = 20
_INTRABAR_STOP_TARGET_REASONS = frozenset({"disaster_stop", "stop_loss", "profit_target_2R"})


@dataclass(frozen=True)
class BacktestConfig:
    label: str = "Balanced"
    preset: str = "balanced"
    sigma_target: float = 0.10
    book_risk_frac: float = 0.006
    starting_equity: float = 10_000.0
    fractional: bool = True
    cal_days: int = 252
    tbill_rate: float = 0.0425
    anxiety_mult: float | None = None  # defaults to core.risk.REGIME_MULTIPLIER[Regime.ANXIETY]
    weights: dict[str, float] | None = None
    overrides: dict[str, float | None] | None = None
    disable_hyps: tuple[str, ...] = ()
    enable_hyps: tuple[str, ...] = ()
    active_roots: tuple[str, ...] = UNIVERSE_ORDER
    margin_model: str = "cme"  # explicit CME futures vs OTC CFD margin/cost model
    edge_cost_gate_enabled: bool = True  # matches live Settings.from_env()
    roll_cost_mult: float = 1.0  # stress-test multiplier on calendar-roll spread & commission (1.0 = normal)
    auto_reset_breaker_days: int | None = None  # None = strict (no manual reset during OOS)
    compiled_strategy: CompiledStrategy | None = None  # optional declarative StrategyManifest runner
    fear_kappa: float = DEFAULT_FEAR_KAPPA
    fear_floor: float = DEFAULT_FEAR_FLOOR
    min_trade_notional: float = DEFAULT_MIN_TRADE_NOTIONAL
    pre_event_trim_enabled: bool = True
    next_open_fills: bool = False  # sensitivity mode: charge close->next_open gap on non-roll fills
    direction_variant: DirectionVariant = "base"  # "base" (H5/H6) | "B1" | "C1" | "B1+C1"
    prefer_micro: bool = True  # False => full-size CME contracts (e.g. $1M+ institutional tiers)
    fear_mode: FearMode = "base"  # Program F1: "base" | "no_fear" | "decoupled_sym" | "adverse_only"


@dataclass
class BacktestResult:
    label: str
    preset: str
    dataset: str
    oos_window: str
    oos_days: int
    anxiety_mult: float
    final_equity: float
    total_ret_pct: float
    cagr_pct: float
    ann_vol_pct: float
    excess_sharpe_vs_tbill: float
    sortino: float
    max_dd_pct: float
    calmar: float
    psr_gt_zero: float
    tbill_ret_pct: float
    vs_tbill_pct: float
    fear_ablation_pct: float
    trim_ablation_pct: float
    passive_roll_pct: float
    trading_pnl_ex_tbill: float
    tbill_interest: float
    fees: float
    fills: int
    closed_trades: int
    max_margin_util_pct: float
    max_gross_x: float
    breaker_trips: int
    locked: bool
    regime_pct: dict[str, float] = field(default_factory=dict)
    pnl_by_root: dict[str, float] = field(default_factory=dict)
    gross_pnl_by_root: dict[str, float] = field(default_factory=dict)
    cost_by_root: dict[str, float] = field(default_factory=dict)
    fills_by_root: dict[str, int] = field(default_factory=dict)
    eligible_roots: list[str] = field(default_factory=list)
    active_roots: list[str] = field(default_factory=list)
    pnl_by_sleeve: dict[str, float] = field(default_factory=dict)
    h56_excess_sharpe: float = 0.0
    h56_excess_return_pct: float = 0.0
    h56_trades: int = 0
    h3_excess_sharpe: float = 0.0
    h3_excess_return_pct: float = 0.0
    h3_trades: int = 0
    roll_costs: float = 0.0
    total_cost_usd: float = 0.0
    total_cost_bps: float = 0.0
    avg_gross_x: float = 0.0
    avg_margin_util_pct: float = 0.0
    stop_exits: int = 0
    h5_carry_active: bool = False
    h5_carry_active_pct: float = 0.0
    effective_direction_label: str = "H5+H6"
    vol_utilization_ratio: float = 0.0
    gross_utilization_ratio: float = 0.0
    underutilized: bool = False
    cvar_95_pct: float = 0.0
    no_fear_cvar_95_pct: float = 0.0
    fear_cvar_reduction_pct: float = 0.0
    pre_event_trims: int = 0
    entry_gate_blocks: dict[str, int] = field(default_factory=dict)
    gate_label: str = ""
    oos_gate: OOSGateReport | None = None

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.oos_gate is not None:
            d["oos_gate"] = self.oos_gate.as_dict()
        return d


@dataclass
class FoldResult:
    fold: int
    train_window: str
    train_days: int
    purge_days: int
    oos_window: str
    oos_days: int
    total_ret_pct: float
    tbill_ret_pct: float
    vs_tbill_pct: float
    excess_sharpe: float
    psr_gt_zero: float
    max_dd_pct: float
    avg_gross_x: float
    max_gross_x: float
    avg_margin_util_pct: float
    max_margin_util_pct: float
    fees: float
    roll_costs: float
    total_cost_usd: float
    total_cost_bps: float
    fills: int
    closed_trades: int
    stop_exits: int
    fear_ablation_pct: float
    breaker_trips: int
    locked: bool
    pnl_by_root: dict[str, float] = field(default_factory=dict)
    gross_pnl_by_root: dict[str, float] = field(default_factory=dict)
    cost_by_root: dict[str, float] = field(default_factory=dict)
    fills_by_root: dict[str, int] = field(default_factory=dict)
    eligible_roots: list[str] = field(default_factory=list)
    active_roots: list[str] = field(default_factory=list)
    entry_gate_blocks: dict[str, int] = field(default_factory=dict)
    # Traded-fold awareness: fold statistics recomputed on exposure-only return observations
    # (flat calendar days add zero information but inflate N). ``traded_days`` counts them.
    traded_days: int = 0
    traded_excess_sharpe: float = 0.0
    traded_psr_gt_zero: float = 0.5

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class WalkForwardResult:
    label: str
    preset: str
    dataset: str
    margin_model: str
    starting_equity: float
    fractional: bool
    anxiety_mult: float
    n_folds: int
    purge_days: int
    total_oos_days: int
    mean_excess_sharpe: float
    median_excess_sharpe: float
    std_excess_sharpe: float
    min_excess_sharpe: float
    max_excess_sharpe: float
    positive_folds: int
    pooled_excess_sharpe: float
    pooled_psr_gt_zero: float
    mean_vs_tbill_pct: float
    mean_max_dd_pct: float
    worst_max_dd_pct: float
    mean_avg_gross_x: float
    peak_max_gross_x: float
    total_fees: float
    total_roll_costs: float
    total_cost_usd: float
    total_fills: int
    h5_carry_active: bool
    h5_carry_active_pct: float = 0.0
    # Traded-fold-aware pooled statistics (exposure-only observations) + calendar reference values.
    calendar_pooled_excess_sharpe: float = 0.0
    calendar_pooled_psr_gt_zero: float = 0.5
    traded_oos_days: int = 0
    # Deflated Sharpe against the global research-expenditure counter M (trial registry).
    n_trials: int = 1
    trial_no: int = 0
    pooled_dsr: float = 0.0
    pooled_dsr_sr: float = 0.0
    pooled_dsr_sr0: float = 0.0
    # Holdout discipline: tail sessions carved out of the WF folds for one-shot evaluation.
    holdout_days: int = 0
    holdout_window: str = ""
    folds_below_min_traded: list[int] = field(default_factory=list)
    min_active_roots_for_oos: int = 1
    # Pooled vol-normalized risk & tail metrics (Program F1)
    pooled_cvar_95_pct: float = 0.0
    pooled_ann_vol_pct: float = 0.0
    tail_ratio: float = 0.0  # CVaR95_daily / std_daily (unitless)
    dd_per_vol: float = 0.0  # |worst_max_dd_pct| / pooled_ann_vol_pct (unitless)
    excess_calmar: float = 0.0  # pooled excess CAGR / |worst_max_dd_pct|
    attribution: dict[str, Any] = field(default_factory=dict)
    folds: list[FoldResult] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AnxietyAblationResult:
    research_only: bool
    note: str
    preset: str
    dataset: str
    margin_model: str
    starting_equity: float
    fractional: bool
    baseline_mult: float
    decoupled_mult: float
    baseline_full: BacktestResult
    decoupled_full: BacktestResult
    baseline_wf: WalkForwardResult
    decoupled_wf: WalkForwardResult
    deltas: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "research_only": self.research_only,
            "note": self.note,
            "preset": self.preset,
            "dataset": self.dataset,
            "margin_model": self.margin_model,
            "starting_equity": self.starting_equity,
            "fractional": self.fractional,
            "baseline_mult": self.baseline_mult,
            "decoupled_mult": self.decoupled_mult,
            "baseline_full": self.baseline_full.as_dict(),
            "decoupled_full": self.decoupled_full.as_dict(),
            "baseline_wf": self.baseline_wf.as_dict(),
            "decoupled_wf": self.decoupled_wf.as_dict(),
            "deltas": dict(self.deltas),
        }


@dataclass
class StressScenarioResult:
    name: str
    description: str
    final_equity: float
    total_ret_pct: float
    pnl_delta_vs_baseline_usd: float
    excess_sharpe: float
    max_dd_pct: float
    fees: float
    roll_costs: float
    fills: int
    stop_exits: int
    breaker_trips: int
    daily_stops_triggered: int
    breaker_states_seen: list[str]
    final_breaker_state: str
    locked: bool
    negative_bars_processed: int
    nonzero_targets_during_negative: int
    market_sanity_faults: int
    all_outputs_finite: bool
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StressSuiteResult:
    dataset: str
    preset: str
    margin_model: str
    starting_equity: float
    fractional: bool
    roll_cost_mult: float
    scenarios: list[StressScenarioResult] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "preset": self.preset,
            "margin_model": self.margin_model,
            "starting_equity": self.starting_equity,
            "fractional": self.fractional,
            "roll_cost_mult": self.roll_cost_mult,
            "scenarios": [s.as_dict() for s in self.scenarios],
        }


_REGIME_MULT_LOCK = threading.RLock()


def _sharpe_and_psr(daily_excess_rets: Sequence[float], periods_per_year: float = 252.0) -> tuple[float, float]:
    """Annualised Sharpe on daily excess returns + Probabilistic Sharpe Ratio P(SR > 0).

    ``periods_per_year`` defaults to 252 calendar sessions. Traded-day (exposure-only) series pass
    ``252 * calendar_sessions / traded_observations`` so a book that is flat part of the time is not
    credited with calendar-day compounding it never earned.
    """
    n = len(daily_excess_rets)
    if n < 5:
        return 0.0, 0.5
    mu = statistics.fmean(daily_excess_rets)
    sd = statistics.stdev(daily_excess_rets)
    if sd <= 1e-12:
        return 0.0, 0.5
    sr_daily = mu / sd
    sr_ann = sr_daily * math.sqrt(max(1.0, periods_per_year))
    # Bailey & López de Prado (2012) PSR accounting for sample skewness & excess kurtosis
    m3 = statistics.fmean((r - mu) ** 3 for r in daily_excess_rets) / (sd**3)
    m4 = statistics.fmean((r - mu) ** 4 for r in daily_excess_rets) / (sd**4)
    denom_sq = max(1e-9, 1.0 - m3 * sr_daily + ((m4 - 1.0) / 4.0) * (sr_daily**2))
    z = sr_daily * math.sqrt(n - 1) / math.sqrt(denom_sq)
    return sr_ann, _NORM.cdf(z)


def _traded_flags(daily_traded: Sequence[bool], n_returns: int) -> list[bool]:
    """Map an end-of-day exposure mask to the interval returns it covers (conservative OR).

    ``daily_traded[i]`` marks day ``i`` as having fills or a non-zero book. Interval return ``j``
    (day ``j`` -> ``j+1``) is kept when either endpoint carried exposure.
    """
    if not daily_traded:
        return [True] * n_returns
    mask = [bool(x) for x in daily_traded]
    flags: list[bool] = []
    for j in range(n_returns):
        lo = mask[j] if j < len(mask) else True
        hi = mask[j + 1] if j + 1 < len(mask) else mask[-1]
        flags.append(bool(lo or hi))
    return flags


def _daily_deflated_sharpe(daily_returns: Sequence[float], n_trials: int) -> dict[str, float]:
    """Bailey & López de Prado deflated Sharpe on a per-period (daily) return series."""
    return deflated_sharpe(daily_returns, max(1, int(n_trials)))


def _walk_forward_trial_spec(
    cfg: BacktestConfig, *, n_folds: int, purge_days: int, dataset_label: str, holdout_days: int
) -> dict[str, Any]:
    """Canonical design fingerprint for the trial registry (excludes cosmetic run labels)."""
    spec: dict[str, Any] = {
        "preset": cfg.preset,
        "dataset": dataset_label,
        "margin_model": cfg.margin_model,
        "sigma_target": cfg.sigma_target,
        "book_risk_frac": cfg.book_risk_frac,
        "starting_equity": cfg.starting_equity,
        "fractional": cfg.fractional,
        "cal_days": cfg.cal_days,
        "anxiety_mult": cfg.anxiety_mult,
        "disable_hyps": list(cfg.disable_hyps),
        "enable_hyps": list(cfg.enable_hyps),
        "active_roots": list(cfg.active_roots),
        "roll_cost_mult": cfg.roll_cost_mult,
        "next_open_fills": cfg.next_open_fills,
        "fear_kappa": cfg.fear_kappa,
        "fear_floor": cfg.fear_floor,
        "n_folds": int(n_folds),
        "purge_days": int(purge_days),
        "holdout_days": int(holdout_days),
    }
    if cfg.direction_variant != "base":
        spec["direction_variant"] = cfg.direction_variant
    if cfg.fear_mode != "base":
        spec["fear_mode"] = cfg.fear_mode
    if not cfg.prefer_micro:
        spec["prefer_micro"] = False
    return spec



def _equity_metrics(daily_eq: list[tuple[datetime, float]], start_eq: float, tbill_rate: float) -> dict[str, float]:
    if len(daily_eq) < 2:
        return {
            "final_equity": start_eq,
            "total_ret_pct": 0.0,
            "cagr_pct": 0.0,
            "ann_vol_pct": 0.0,
            "excess_sharpe": 0.0,
            "sortino": 0.0,
            "max_dd_pct": 0.0,
            "calmar": 0.0,
            "psr": 0.5,
        }
    eqs = [e for _, e in daily_eq]
    final_eq = eqs[-1]
    total_ret = (final_eq / start_eq) - 1.0
    days = max(1.0, (daily_eq[-1][0] - daily_eq[0][0]).total_seconds() / 86400.0)
    years = days / 365.25
    cagr = ((final_eq / start_eq) ** (1.0 / years) - 1.0) if (final_eq > 0 and years > 0) else -1.0

    rets = [(eqs[i] / eqs[i - 1]) - 1.0 for i in range(1, len(eqs)) if eqs[i - 1] > 0]
    rf_daily = tbill_rate / 252.0
    ex = [r - rf_daily for r in rets]
    std_r = statistics.stdev(rets) if len(rets) >= 2 else 0.0
    ann_vol = std_r * math.sqrt(252.0)
    excess_sharpe, psr = _sharpe_and_psr(ex)
    down = [min(0.0, r) for r in ex]
    down_dev = math.sqrt(statistics.fmean(d * d for d in down)) if down else 0.0
    sortino = (statistics.fmean(ex) / down_dev * math.sqrt(252.0)) if (ex and down_dev > 1e-12) else 0.0

    peak = eqs[0]
    max_dd = 0.0
    for e in eqs:
        if e > peak:
            peak = e
        dd = (e - peak) / peak if peak > 0 else 0.0
        if dd < max_dd:
            max_dd = dd
    # Calmar on EXCESS CAGR over T-bills: flat cash yield must not make a losing strategy look attractive.
    calmar = ((cagr - tbill_rate) / abs(max_dd)) if abs(max_dd) > 1e-9 else 0.0
    return {
        "final_equity": round(final_eq, 2),
        "total_ret_pct": round(total_ret * 100.0, 2),
        "cagr_pct": round(cagr * 100.0, 2),
        "ann_vol_pct": round(ann_vol * 100.0, 2),
        "excess_sharpe": round(excess_sharpe, 3),
        "sortino": round(sortino, 2),
        "max_dd_pct": round(max_dd * 100.0, 2),
        "calmar": round(calmar, 2),
        "psr": round(psr, 3),
    }


def _universe_for_config(cfg: BacktestConfig) -> tuple[str, ...]:
    """Match ``Engine.universe_order`` for a ``BacktestConfig`` (8-root watch-deck for core8/pilot, else active)."""
    if cfg.active_roots and all(r in CORE_8_ROOTS for r in cfg.active_roots):
        return CORE_8_ROOTS
    return tuple(dict.fromkeys(r for r in cfg.active_roots if r in SPECS)) or CORE_8_ROOTS


def _daily_bars_by_root(
    bundle: UniverseWarmupBundle,
    min_settle_check: int = 60,
    roots: Sequence[str] | None = None,
) -> dict[str, list[CommodityBar]]:
    out: dict[str, list[CommodityBar]] = {}
    root_seq = (
        tuple(roots)
        if roots is not None
        else tuple(dict.fromkeys(r for r in (*UNIVERSE_ORDER, *bundle.bars_by_root) if r in SPECS))
    )
    for root in root_seq:
        bars = bundle.bars_by_root.get(root, [])
        daily = [b for b in bars if b.session_close]
        settle_only = [b for b in daily if b.bar_of_day == 77]
        if len(settle_only) > min_settle_check:
            daily = settle_only
        out[root] = daily
    return out


def _run_window(
    bundle: UniverseWarmupBundle,
    cfg: BacktestConfig,
    *,
    dataset_label: str = "stitched_cme_historical",
    train_end_date: date | None = None,
    oos_start_date: date | None = None,
    oos_end_date: date | None = None,
) -> tuple[BacktestResult, list[float], dict[str, Any]]:
    """Run one strictly causal backtest window; optionally split by ``train_end_date`` + purge gap."""
    # ShadowSleeveBook twins read the module-global REGIME_MULTIPLIER, so an ANXIETY override must be applied under a
    # process-wide lock (concurrent backtests would otherwise race each other and the live engine's reads).
    _REGIME_MULT_LOCK.acquire()
    orig_anx = REGIME_MULTIPLIER[Regime.ANXIETY]
    eff_anx = orig_anx if cfg.anxiety_mult is None else float(cfg.anxiety_mult)
    REGIME_MULTIPLIER[Regime.ANXIETY] = eff_anx

    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            settings = Settings(
                db_path=tmp_path / "bt.sqlite3",
                world_db_path=tmp_path / "bt_world.sqlite3",
                feed="synthetic",
                active_roots=cfg.active_roots,
                starting_equity=cfg.starting_equity,
                prefer_micro=cfg.prefer_micro,
                fractional=cfg.fractional,
                margin_model=cfg.margin_model,  # type: ignore[arg-type]
                sigma_target_ann=cfg.sigma_target,
                book_risk_frac=cfg.book_risk_frac,
                tbill_rate=cfg.tbill_rate,
                profile=STRATEGY_PROFILES[cfg.preset],
                conflicts_enabled=False,
                autostart=False,
                history_len=400,
                edge_cost_gate_enabled=cfg.edge_cost_gate_enabled,
                anxiety_mult=eff_anx,
                fear_kappa=cfg.fear_kappa,
                fear_floor=cfg.fear_floor,
                min_trade_notional=cfg.min_trade_notional,
                pre_event_trim_enabled=cfg.pre_event_trim_enabled,
                require_oos_gate_for_live=False,
                direction_variant=cfg.direction_variant,
                fear_mode=cfg.fear_mode,
            )
            store = Store(settings.db_path)
            eng = Engine(settings, store, hub=Hub(), compiled_strategy=cfg.compiled_strategy)
            eng.broker.roll_cost_mult = max(0.0, float(cfg.roll_cost_mult))
            # Stitched history is ONE settlement bar per session: use the daily-mode feature engine so the intraday
            # constants (12 x 5m return window, 3-bar velocity x4, 4,680-bar composite window) are not misapplied.
            for _r, _sl in eng.slots.items():
                _sl.features = CommodityFeatureEngine(SPECS[_r], CommodityFeatureParams(bars_per_day=1))
            eng._world_step = lambda: None  # type: ignore[method-assign]
            eng._sentiment_report = lambda slot: (  # type: ignore[method-assign]
                None
                if (slot.last_bar is None or slot.last_feats is None)
                else evaluate_sentiment(
                    slot.spec.root,
                    slot.last_bar,
                    slot.last_feats,
                    slot.regime.state.value,
                    live=False,
                    historical_archive=True,
                )
            )

            for hid in cfg.disable_hyps:
                eng.set_hypothesis(hid, False)
            for hid in cfg.enable_hyps:
                eng.set_hypothesis(hid, True)
            if cfg.overrides:
                eng.update_profile(cfg.overrides)
            if cfg.weights:
                eng.set_profile_weights(cfg.weights, rebalance=False)

            universe = eng.universe_order
            daily_map = _daily_bars_by_root(bundle, min_settle_check=cfg.cal_days, roots=universe)
            oos_by_day: dict[date, dict[str, CommodityBar]] = {}
            warmup_by_day: dict[date, dict[str, tuple[CommodityBar, Any]]] = {}
            carry_bars_active = 0
            carry_bars_total = 0

            for root in universe:
                slot = eng.slots[root]
                daily = daily_map.get(root, [])
                if not daily:
                    continue
                if train_end_date is not None and oos_start_date is not None:
                    cal_bars = [b for b in daily if b.ts.astimezone(ET).date() <= train_end_date]
                    purge_bars = [
                        b for b in daily if train_end_date < b.ts.astimezone(ET).date() < oos_start_date
                    ]
                    oos_bars = [
                        b
                        for b in daily
                        if b.ts.astimezone(ET).date() >= oos_start_date
                        and (oos_end_date is None or b.ts.astimezone(ET).date() <= oos_end_date)
                    ]
                    if len(cal_bars) < 30 or not oos_bars:
                        continue
                else:
                    if len(daily) <= cfg.cal_days:
                        continue
                    cal_bars = daily[: cfg.cal_days]
                    purge_bars = []
                    oos_bars = daily[cfg.cal_days :]

                # 1a. Fit causal feature state & quantile cutoffs strictly on pre-purge training bars
                for b in cal_bars:
                    feats = slot.features.update(b, 0.0)
                    slot.hours.update(b, feats.g_tilde)
                    slot.last_bar = b
                    slot.last_feats = feats
                    slot.prev_day_close = b.close
                    if b.held_ret_1d is not None and math.isfinite(b.held_ret_1d):
                        slot.daily_rets.append(b.held_ret_1d)
                    if eng.redesign_controller is not None:
                        warmup_by_day.setdefault(b.ts.astimezone(ET).date(), {})[root] = (b, feats)

                ft_v, fr_v, fv_v, gt_v, n_hist = slot.features.remap_samples()
                base_p = RegimeParams()
                remap_core, _calib_diag = calibrate_regime_params(
                    ft_v,
                    fr_v,
                    fv_v,
                    gt_v,
                    n_total=n_hist,
                    base=base_p,
                    guard=CalibrationGuard(min_valid=120),
                )
                remapped = replace(
                    remap_core,
                    max_gap_min=10_080,
                    confirm_min=1_440,
                    min_state_min=2_880,
                    panic_exit_dwell_min=2_880,
                )

                # 1b. Advance feature buffers causally across any purge gap WITHOUT refitting quantiles or trading
                for b in purge_bars:
                    feats = slot.features.update(b, 0.0)
                    slot.hours.update(b, feats.g_tilde)
                    slot.last_bar = b
                    slot.last_feats = feats
                    slot.prev_day_close = b.close
                    if b.held_ret_1d is not None and math.isfinite(b.held_ret_1d):
                        slot.daily_rets.append(b.held_ret_1d)
                    if eng.redesign_controller is not None:
                        warmup_by_day.setdefault(b.ts.astimezone(ET).date(), {})[root] = (b, feats)

                slot.regime = RegimeMachine(remapped, start=oos_bars[0].ts, initial_state=Regime.CALM)
                is_carry_root = SPECS[root].signal_mode == "carry_trend"
                for b in oos_bars:
                    if is_carry_root:
                        carry_bars_total += 1
                        if abs(b.f2 - b.f1) > 1e-6 or abs(b.f3 - b.f1) > 1e-6:
                            carry_bars_active += 1
                    oos_by_day.setdefault(b.ts.astimezone(ET).date(), {})[root] = b

            # Advance cross-sectional B1/C1 sleeve state strictly chronologically across pre-OOS warmup/purge days
            if eng.redesign_controller is not None and warmup_by_day:
                first_oos_day = min(oos_by_day) if oos_by_day else None
                for d_w in sorted(warmup_by_day):
                    if first_oos_day is not None and d_w >= first_oos_day:
                        break
                    day_pairs = warmup_by_day[d_w]
                    eng.redesign_controller.on_settlement_day(
                        d_w,
                        {r: pair[0] for r, pair in day_pairs.items()},
                        {r: pair[1] for r, pair in day_pairs.items()},
                        active_roots=cfg.active_roots,
                        equity=cfg.starting_equity,
                        sigma_target_ann=cfg.sigma_target,
                        prefer_micro=eng.settings.prefer_micro,
                        hol=eng.hol,
                    )
                eng.redesign_controller.reset_trade_refs()

            sorted_days = sorted(oos_by_day)
            archived_news = sorted(getattr(bundle, "archived_news", None) or (), key=lambda it: it.available_ts)
            news_idx = 0
            if sorted_days and archived_news:
                first_oos_ts = min(b.ts for b in oos_by_day[sorted_days[0]].values())
                pre_cutoff = first_oos_ts - timedelta(hours=18)
                while news_idx < len(archived_news) and archived_news[news_idx].available_ts < pre_cutoff:
                    news_idx += 1
            daily_eq: list[tuple[datetime, float]] = []
            daily_traded: list[bool] = []
            daily_trading_pnl_by_date: list[tuple[str, float]] = []
            prev_trading_pnl = 0.0
            no_fear_eq_vals: list[float] = [cfg.starting_equity]
            h56_daily_ex: list[float] = []
            h3_daily_ex: list[float] = []
            prev_h56_cum = 0.0
            prev_h3_cum = 0.0
            prev_eq = cfg.starting_equity
            fills_seen = 0
            twin_books = (
                eng.ledgers.no_fear,
                eng.ledgers.no_trim,
                eng.ledgers.passive_roll,
                eng.ledgers.fractional_shadow,
                eng.ledgers.cfd_realistic,
                eng.ledgers.whole_realistic,
                *eng.ledgers.profile_books.values(),
            )
            twin_fills_seen: dict[str, int] = {b.name: len(b.recent_fills) for b in twin_books}
            cum_realized_by_sleeve: dict[str, float] = {"H5+H6": 0.0, "H3": 0.0, "other": 0.0}
            gap_pnl_by_root: dict[str, float] = {r: 0.0 for r in universe}
            eligible_roots_seen: set[str] = set()

            max_margin_util = 0.0
            max_gross_x = 0.0
            gross_x_series: list[float] = []
            margin_util_series: list[float] = []
            breaker_trips = 0
            daily_stops_triggered = 0
            halt_wait = 0
            prev_brk = eng.breaker.state.value
            prev_daily_stopped = eng.breaker.daily_stopped
            breaker_states_seen: list[str] = [prev_brk]
            regime_counts = {"calm": 0, "anxiety": 0, "panic": 0, "euphoria": 0}
            negative_bars_processed = 0
            nonzero_targets_during_negative = 0
            all_outputs_finite = True

            for day_idx, d_key in enumerate(sorted_days):
                day_slice = {r: [b] for r, b in oos_by_day[d_key].items()}
                eligible_roots_seen.update(day_slice.keys())
                neg_roots_today = [r for r, bl in day_slice.items() if bl[0].close <= 0.0]
                negative_bars_processed += len(neg_roots_today)
                day_news = []
                day_impulse: dict[str, float] = {}
                if news_idx < len(archived_news):
                    min_bar_ts = min(b.ts for bl in day_slice.values() for b in bl)
                    panama_px = {
                        r: eng.slots[r].last_bar.panama_close
                        for r in universe
                        if eng.slots[r].last_bar is not None
                    }
                    while news_idx < len(archived_news) and archived_news[news_idx].available_ts <= min_bar_ts:
                        it = archived_news[news_idx]
                        news_idx += 1
                        s_item, imp_map = eng.news_tracker.ingest(
                            headline=it.headline,
                            source=it.source,
                            tier1=it.tier1,
                            publish_ts=it.publish_ts,
                            available_ts=it.available_ts,
                            panama_prices=panama_px,
                            url=it.url,
                        )
                        if s_item is not None and s_item.commodities:
                            day_news.append(s_item)
                            for _r, _v in imp_map.items():
                                day_impulse[_r] = day_impulse.get(_r, 0.0) + _v
                if day_impulse:
                    # Archived headlines feed the fast-fear news channel exactly as live wires do (PIT-gated above).
                    day_slice = {
                        r: [replace(b, news_impulse=b.news_impulse + day_impulse.get(r, 0.0)) for b in bl]
                        for r, bl in day_slice.items()
                    }
                eng.step_bars(day_slice, new_news=day_news, broadcast=False, commit=False)

                for nr in neg_roots_today:
                    if abs(eng.slots[nr].target_contracts) > 1e-9:
                        nonzero_targets_during_negative += 1

                eq = eng.broker.equity()
                if not math.isfinite(eq):
                    all_outputs_finite = False
                if eng.market_time is not None:
                    daily_eq.append((eng.market_time, eq))
                no_fear_eq_vals.append(eng.ledgers.no_fear.cash)

                next_day_bars = (
                    oos_by_day[sorted_days[day_idx + 1]]
                    if (cfg.next_open_fills and day_idx + 1 < len(sorted_days))
                    else None
                )
                for fl in eng.broker.fills[fills_seen:]:
                    net_f = fl.realized_pnl  # already net of commission (FuturesPaperBroker)
                    # Intrabar stop/target fills already execute at their stop/target trigger on day d.
                    if (
                        next_day_bars is not None
                        and fl.hypothesis != "ROLL"
                        and fl.reason not in _INTRABAR_STOP_TARGET_REASONS
                    ):
                        cur_b = oos_by_day[d_key].get(fl.root)
                        nxt_b = next_day_bars.get(fl.root)
                        if (
                            cur_b is not None
                            and nxt_b is not None
                            and math.isfinite(nxt_b.open)
                            and nxt_b.open > 0.0
                            and cur_b.close > 0.0
                        ):
                            gap_pnl = (
                                -fl.qty
                                * (nxt_b.open - cur_b.close)
                                * SPECS[fl.root].exec_point_value(eng.settings.prefer_micro)
                            )
                            eng.broker.cash += gap_pnl
                            net_f += gap_pnl
                            gap_pnl_by_root[fl.root] = gap_pnl_by_root.get(fl.root, 0.0) + gap_pnl
                    if fl.sleeve == "direction" or fl.hypothesis in ("H5+H6", "H5", "H6"):
                        cum_realized_by_sleeve["H5+H6"] += net_f
                    elif fl.hypothesis == "H3" or fl.hypothesis.startswith("RULE:"):
                        cum_realized_by_sleeve["H3"] += net_f
                    else:
                        cum_realized_by_sleeve["other"] += net_f
                fills_seen_before = fills_seen
                fills_seen = len(eng.broker.fills)
                # Traded-day mask: exposure existed if this session filled or the book is non-flat.
                daily_traded.append(fills_seen > fills_seen_before or eng.broker.gross_notional() > 1e-9)

                if cfg.next_open_fills:
                    for tb in twin_books:
                        prev_tf = twin_fills_seen.get(tb.name, 0)
                        if next_day_bars is not None:
                            for t_root, t_delta in tb.recent_fills[prev_tf:]:
                                cur_b = oos_by_day[d_key].get(t_root)
                                nxt_b = next_day_bars.get(t_root)
                                if (
                                    cur_b is not None
                                    and nxt_b is not None
                                    and math.isfinite(nxt_b.open)
                                    and nxt_b.open > 0.0
                                    and cur_b.close > 0.0
                                ):
                                    tb.cash += (
                                        -t_delta
                                        * (nxt_b.open - cur_b.close)
                                        * SPECS[t_root].exec_point_value(eng.settings.prefer_micro)
                                    )
                                    tb._update_dd()
                        twin_fills_seen[tb.name] = len(tb.recent_fills)
                    no_fear_eq_vals[-1] = eng.ledgers.no_fear.cash
                    eq = eng.broker.equity()
                    if daily_eq and math.isfinite(eq):
                        daily_eq[-1] = (daily_eq[-1][0], eq)

                cur_trading_pnl = (eng.broker.equity() - cfg.starting_equity) - eng.broker.cumulative_tbill_interest
                if math.isfinite(cur_trading_pnl):
                    daily_trading_pnl_by_date.append((d_key.isoformat(), cur_trading_pnl - prev_trading_pnl))
                    prev_trading_pnl = cur_trading_pnl
                else:
                    daily_trading_pnl_by_date.append((d_key.isoformat(), 0.0))

                unrl_h56 = sum(
                    p.unrealized_pnl
                    for p in eng.broker.positions.values()
                    if p.sleeve == "direction" or p.hypothesis in ("H5+H6", "H5", "H6")
                )
                unrl_h3 = sum(
                    p.unrealized_pnl
                    for p in eng.broker.positions.values()
                    if p.hypothesis == "H3" or p.hypothesis.startswith("RULE:")
                )
                cur_h56_cum = cum_realized_by_sleeve["H5+H6"] + unrl_h56
                cur_h3_cum = cum_realized_by_sleeve["H3"] + unrl_h3
                denom = max(prev_eq, 1.0)
                h56_daily_ex.append((cur_h56_cum - prev_h56_cum) / denom)
                h3_daily_ex.append((cur_h3_cum - prev_h3_cum) / denom)
                prev_h56_cum = cur_h56_cum
                prev_h3_cum = cur_h3_cum
                prev_eq = eq

                if eq > 0:
                    mu_now = eng.broker.initial_margin_used(eng._regimes_map()) / eq
                    gx_now = eng.broker.gross_notional() / eq
                    max_margin_util = max(max_margin_util, mu_now)
                    max_gross_x = max(max_gross_x, gx_now)
                    margin_util_series.append(mu_now)
                    gross_x_series.append(gx_now)
                else:
                    margin_util_series.append(0.0)
                    gross_x_series.append(0.0)

                for r in day_slice:
                    st_r = eng.slots[r].regime.state.value
                    if st_r in regime_counts:
                        regime_counts[st_r] += 1

                if eng.breaker.daily_stopped and not prev_daily_stopped:
                    daily_stops_triggered += 1
                prev_daily_stopped = eng.breaker.daily_stopped

                b_state = eng.breaker.state.value
                if b_state not in breaker_states_seen:
                    breaker_states_seen.append(b_state)
                if b_state == "halted":
                    if prev_brk != "halted":
                        breaker_trips += 1
                    if cfg.auto_reset_breaker_days is not None:
                        halt_wait += 1
                        if halt_wait >= cfg.auto_reset_breaker_days:
                            eng.reset_breaker(note="backtest review reset", reviewer="backtest")
                            halt_wait = 0
                else:
                    halt_wait = 0
                prev_brk = eng.breaker.state.value

            pnl_by_root: dict[str, float] = {r: 0.0 for r in universe}
            cost_by_root: dict[str, float] = {r: 0.0 for r in universe}
            fills_by_root: dict[str, int] = {r: 0 for r in universe}
            for fl in eng.broker.fills:
                pnl_by_root[fl.root] = pnl_by_root.get(fl.root, 0.0) + fl.realized_pnl
                fills_by_root[fl.root] = fills_by_root.get(fl.root, 0) + 1
                if fl.hypothesis != "ROLL":
                    fl_slip = (
                        abs(fl.qty) * fl.slippage_pts * SPECS[fl.root].exec_point_value(eng.settings.prefer_micro)
                    )
                    cost_by_root[fl.root] = cost_by_root.get(fl.root, 0.0) + fl.commission + fl_slip
            for rr in eng.broker.rolls:
                cost_by_root[rr.root] = cost_by_root.get(rr.root, 0.0) + rr.roll_cost_usd
            for r_gp, gp_val in gap_pnl_by_root.items():
                if abs(gp_val) > 1e-12:
                    pnl_by_root[r_gp] = pnl_by_root.get(r_gp, 0.0) + gp_val
            for pos in eng.broker.positions.values():
                pnl_by_root[pos.root] = pnl_by_root.get(pos.root, 0.0) + pos.unrealized_pnl
            gross_pnl_by_root = {
                r: round(pnl_by_root.get(r, 0.0) + cost_by_root.get(r, 0.0), 2)
                for r in universe
            }
            cost_by_root = {r: round(cost_by_root.get(r, 0.0), 2) for r in universe}
            pnl_by_root = {r: round(v, 2) for r, v in sorted(pnl_by_root.items(), key=lambda kv: -kv[1])}
            eligible_roots_list = [r for r in universe if r in eligible_roots_seen]
            active_roots_list = [
                r
                for r in universe
                if fills_by_root.get(r, 0) > 0 or abs(pnl_by_root.get(r, 0.0)) > 1e-6
            ]

            pnl_by_sleeve = {
                "H5+H6": round(prev_h56_cum, 2),
                "H3": round(prev_h3_cum, 2),
                "other": round(cum_realized_by_sleeve["other"], 2),
            }

            h56_sharpe, _ = _sharpe_and_psr(h56_daily_ex)
            h3_sharpe, _ = _sharpe_and_psr(h3_daily_ex)
            h56_ex_ret_pct = (prev_h56_cum / cfg.starting_equity) * 100.0
            h3_ex_ret_pct = (prev_h3_cum / cfg.starting_equity) * 100.0

            h56_trades = sum(1 for t in eng.broker.closed_trades if t.sleeve == "direction")
            h3_trades = sum(
                1
                for t in eng.broker.closed_trades
                if t.hypothesis == "H3" or t.hypothesis.startswith("RULE:")
            )
            stop_exits = sum(1 for t in eng.broker.closed_trades if "stop" in t.exit_reason)

            # De-duplicated explicit execution costs: non-roll commissions + roll costs + non-roll fill slippage
            roll_comm = sum(fl.commission for fl in eng.broker.fills if fl.hypothesis == "ROLL")
            fill_slip_usd = sum(
                abs(fl.qty) * fl.slippage_pts * SPECS[fl.root].exec_point_value(eng.settings.prefer_micro)
                for fl in eng.broker.fills
                if fl.hypothesis != "ROLL"
            )
            snap_pf = eng.snapshot().portfolio
            total_cost_usd = (
                max(0.0, snap_pf.cumulative_fees - roll_comm) + snap_pf.cumulative_roll_costs + fill_slip_usd
            )
            total_cost_bps = (total_cost_usd / cfg.starting_equity) * 10_000.0 if cfg.starting_equity > 0 else 0.0

            ledgers = {r["id"]: r for r in eng.ledgers.summary(eng.broker.equity(), len(eng.broker.closed_trades))}
            tbill_ret = round(float(ledgers.get("tbill_cash", {}).get("return_pct", 0.0)), 2)
            no_fear_ret = round(float(ledgers.get("no_fear_twin", {}).get("return_pct", 0.0)), 2)
            no_trim_ret = round(float(ledgers.get("no_trim_twin", {}).get("return_pct", 0.0)), 2)
            passive_ret = round(float(ledgers.get("passive_roll", {}).get("return_pct", 0.0)), 2)

            m = _equity_metrics(daily_eq, cfg.starting_equity, cfg.tbill_rate)
            eq_vals = [e for _, e in daily_eq]
            rf_daily = cfg.tbill_rate / 252.0
            daily_raw_rets = [
                (eq_vals[i] / eq_vals[i - 1] - 1.0)
                for i in range(1, len(eq_vals))
                if eq_vals[i - 1] > 0
            ]
            daily_ex_dates = [
                daily_eq[i][0].astimezone(ET).date().isoformat()
                for i in range(1, len(daily_eq))
                if daily_eq[i - 1][1] > 0
            ]
            daily_ex_rets = [r - rf_daily for r in daily_raw_rets]
            nf_raw_rets = [
                (no_fear_eq_vals[i] / no_fear_eq_vals[i - 1] - 1.0)
                for i in range(1, len(no_fear_eq_vals))
                if no_fear_eq_vals[i - 1] > 0
            ]
            nf_ex_rets = [r - rf_daily for r in nf_raw_rets]
            cvar_95_val = cvar(daily_ex_rets, alpha=0.05) * 100.0
            nf_cvar_95_val = cvar(nf_ex_rets, alpha=0.05) * 100.0
            fear_cvar_red = (
                ((nf_cvar_95_val - cvar_95_val) / nf_cvar_95_val) * 100.0 if nf_cvar_95_val > 1e-9 else 0.0
            )

            tot_reg = max(1, sum(regime_counts.values()))
            reg_pct = {k: round(v / tot_reg * 100.0, 1) for k, v in regime_counts.items()}
            oos_win = f"{sorted_days[0]} -> {sorted_days[-1]}" if sorted_days else "empty"
            carry_pct = round((carry_bars_active / carry_bars_total * 100.0), 1) if carry_bars_total > 0 else 0.0
            carry_active = carry_pct >= 80.0
            eff_dir_label = "H5+H6" if carry_active else f"H6-only (H5 carry inactive: {carry_pct:.1f}%)"

            gate = evaluate_oos_gate(
                dataset=dataset_label,
                oos_window=oos_win,
                oos_days=len(sorted_days),
                strategy_profile=cfg.preset,
                anxiety_mult=eff_anx,
                portfolio_excess_sharpe=m["excess_sharpe"],
                portfolio_return_pct=m["total_ret_pct"],
                tbill_return_pct=tbill_ret,
                fear_ablation_pct=round(m["total_ret_pct"] - no_fear_ret, 2),
                max_dd_pct=m["max_dd_pct"],
                h56_excess_sharpe=h56_sharpe,
                h56_excess_return_pct=h56_ex_ret_pct,
                h56_trades=h56_trades,
                h3_excess_sharpe=h3_sharpe,
                h3_excess_return_pct=h3_ex_ret_pct,
                h3_trades=h3_trades,
                h5_carry_active=carry_active,
                h5_carry_active_pct=carry_pct,
                cvar_95_pct=cvar_95_val,
                fear_cvar_reduction_pct=fear_cvar_red,
                code_commit=current_code_commit(),
                config_hash=config_hash(eng._build_config_snapshot()),
            )
            h56_passed = bool(gate.components.get("H5+H6") and gate.components["H5+H6"].passed)
            if gate.approved_for_live:
                gate_label = "H5+H6 PASS" if carry_active else f"H6-only PASS (H5 inactive; H3 {h3_trades}t)"
            elif h56_passed and m["excess_sharpe"] > 0 and (m["total_ret_pct"] - tbill_ret) > 0:
                gate_label = (
                    f"H5+H6 PASS (H3 {h3_trades}t)"
                    if carry_active
                    else f"H6-only PASS (H5 inactive; H3 {h3_trades}t)"
                )
            else:
                gate_label = "BLOCKED"

            locked_final = eng.breaker.state.value == "locked"
            final_brk_state = eng.breaker.state.value
            n_fills = len(eng.broker.fills)
            n_closed = len(eng.broker.closed_trades)
            sanity_faults = sum(1 for ev in eng.events if ev.kind == "market_sanity_fault")
            roll_count = len(eng.broker.rolls)
            avg_gx = statistics.fmean(gross_x_series) if gross_x_series else 0.0
            avg_mu = statistics.fmean(margin_util_series) if margin_util_series else 0.0
            eff_target_vol_pct = max(eng.settings.eff_sigma_target * 100.0, 1e-6)
            vol_util_ratio = m["ann_vol_pct"] / eff_target_vol_pct
            gross_cap_x = max_gross_leverage(cfg.margin_model, eng.settings.cfd_max_portfolio_leverage)
            gross_util_ratio = avg_gx / gross_cap_x if gross_cap_x > 0 else 0.0
            underutilized_flag = len(sorted_days) >= 20 and (vol_util_ratio < 0.20 or gross_util_ratio < 0.20)
            gate_blocks_snap = dict(eng._entry_gate_blocks)
            pre_event_trims_cnt = int(eng._pre_event_trims)
            eng.close()
            store.close()

            res = BacktestResult(
                label=cfg.label,
                preset=cfg.preset,
                dataset=dataset_label,
                oos_window=oos_win,
                oos_days=len(sorted_days),
                anxiety_mult=round(eff_anx, 3),
                final_equity=m["final_equity"],
                total_ret_pct=m["total_ret_pct"],
                cagr_pct=m["cagr_pct"],
                ann_vol_pct=m["ann_vol_pct"],
                excess_sharpe_vs_tbill=m["excess_sharpe"],
                sortino=m["sortino"],
                max_dd_pct=m["max_dd_pct"],
                calmar=m["calmar"],
                psr_gt_zero=m["psr"],
                tbill_ret_pct=tbill_ret,
                vs_tbill_pct=round(m["total_ret_pct"] - tbill_ret, 2),
                fear_ablation_pct=round(m["total_ret_pct"] - no_fear_ret, 2),
                trim_ablation_pct=round(m["total_ret_pct"] - no_trim_ret, 2),
                passive_roll_pct=passive_ret,
                trading_pnl_ex_tbill=round(
                    m["final_equity"] - cfg.starting_equity - snap_pf.cumulative_tbill_interest, 2
                ),
                tbill_interest=round(snap_pf.cumulative_tbill_interest, 2),
                fees=round(snap_pf.cumulative_fees, 2),
                fills=n_fills,
                closed_trades=n_closed,
                max_margin_util_pct=round(max_margin_util * 100.0, 1),
                max_gross_x=round(max_gross_x, 2),
                breaker_trips=breaker_trips,
                locked=locked_final,
                regime_pct=reg_pct,
                pnl_by_root=pnl_by_root,
                gross_pnl_by_root=gross_pnl_by_root,
                cost_by_root=cost_by_root,
                fills_by_root=fills_by_root,
                eligible_roots=eligible_roots_list,
                active_roots=active_roots_list,
                pnl_by_sleeve=pnl_by_sleeve,
                h56_excess_sharpe=round(h56_sharpe, 3),
                h56_excess_return_pct=round(h56_ex_ret_pct, 2),
                h56_trades=h56_trades,
                h3_excess_sharpe=round(h3_sharpe, 3),
                h3_excess_return_pct=round(h3_ex_ret_pct, 2),
                h3_trades=h3_trades,
                roll_costs=round(snap_pf.cumulative_roll_costs, 2),
                total_cost_usd=round(total_cost_usd, 2),
                total_cost_bps=round(total_cost_bps, 2),
                avg_gross_x=round(avg_gx, 3),
                avg_margin_util_pct=round(avg_mu * 100.0, 2),
                stop_exits=stop_exits,
                h5_carry_active=carry_active,
                h5_carry_active_pct=carry_pct,
                effective_direction_label=eff_dir_label,
                vol_utilization_ratio=round(vol_util_ratio, 4),
                gross_utilization_ratio=round(gross_util_ratio, 4),
                underutilized=underutilized_flag,
                cvar_95_pct=round(cvar_95_val, 4),
                no_fear_cvar_95_pct=round(nf_cvar_95_val, 4),
                fear_cvar_reduction_pct=round(fear_cvar_red, 2),
                pre_event_trims=pre_event_trims_cnt,
                entry_gate_blocks=gate_blocks_snap,
                gate_label=gate_label,
                oos_gate=gate,
            )
            trace = {
                "daily_stops_triggered": daily_stops_triggered,
                "breaker_states_seen": breaker_states_seen,
                "final_breaker_state": final_brk_state,
                "negative_bars_processed": negative_bars_processed,
                "nonzero_targets_during_negative": nonzero_targets_during_negative,
                "market_sanity_faults": sanity_faults,
                "all_outputs_finite": all_outputs_finite,
                "roll_count": roll_count,
                "daily_traded": daily_traded,
                "daily_ex_dates": daily_ex_dates,
                "daily_trading_pnl_by_date": daily_trading_pnl_by_date,
            }
            return res, daily_ex_rets, trace
    finally:
        REGIME_MULTIPLIER[Regime.ANXIETY] = orig_anx
        _REGIME_MULT_LOCK.release()


def run_stitched_backtest(
    bundle: UniverseWarmupBundle,
    cfg: BacktestConfig,
    *,
    dataset_label: str = "stitched_cme_historical",
) -> BacktestResult:
    """Run a strict zero-lookahead stitched historical backtest on ``bundle``."""
    res, _, _ = _run_window(bundle, cfg, dataset_label=dataset_label)
    return res


def run_manifest_backtest(
    bundle: UniverseWarmupBundle,
    compiled: CompiledStrategy,
    *,
    starting_equity: float = 10_000.0,
    fractional: bool = True,
    margin_model: str = "cfd",
    cal_days: int = 252,
    dataset_label: str = "stitched_cme_historical",
) -> BacktestResult:
    """Run a strictly causal stitched historical backtest for a compiled declarative ``StrategyManifest``."""
    kw = compiled.to_backtest_kwargs(
        starting_equity=starting_equity,
        fractional=fractional,
        margin_model=margin_model,
    )
    cfg = BacktestConfig(**kw, cal_days=cal_days, compiled_strategy=compiled)
    return run_stitched_backtest(bundle, cfg, dataset_label=dataset_label)


def run_manifest_walk_forward(
    bundle: UniverseWarmupBundle,
    compiled: CompiledStrategy,
    *,
    n_folds: int = 5,
    purge_days: int = 5,
    starting_equity: float = 10_000.0,
    fractional: bool = True,
    margin_model: str = "cfd",
    cal_days: int = 252,
    dataset_label: str = "stitched_cme_historical",
) -> WalkForwardResult:
    """Run a purged expanding-window walk-forward CV for a compiled declarative ``StrategyManifest``."""
    kw = compiled.to_backtest_kwargs(
        starting_equity=starting_equity,
        fractional=fractional,
        margin_model=margin_model,
    )
    cfg = BacktestConfig(**kw, cal_days=cal_days, compiled_strategy=compiled)
    return run_walk_forward_backtest(
        bundle, cfg, n_folds=n_folds, purge_days=purge_days, dataset_label=dataset_label
    )


def load_cached_backtest_bundle(cache_dir: Path) -> tuple[UniverseWarmupBundle, str]:
    """Load the frozen 5-year stitched archive + PIT news archive read-only from ``cache_dir``."""
    import gzip
    import pickle

    from macrosentiment.data.news_archive import load_archived_news

    pkl_path = Path(cache_dir) / "stitched_5y.pkl.gz"
    if not pkl_path.is_file():
        raise FileNotFoundError(f"Cached 5y stitched archive not found: {pkl_path}")
    with gzip.open(pkl_path, "rb") as fh:
        obj = pickle.load(fh)
    if isinstance(obj, tuple) and len(obj) >= 2:
        bundle = obj[0] if hasattr(obj[0], "bars_by_root") else obj[1]
        meta = obj[1] if hasattr(obj[0], "bars_by_root") else obj[0]
        label = str(getattr(meta, "source", "stitched_5y"))
    else:
        bundle, label = obj, "stitched_5y"

    news_db = Path(cache_dir) / "news_archive.sqlite3"
    if news_db.is_file():
        news = tuple(load_archived_news(news_db))
        if hasattr(bundle, "archived_news"):
            bundle = replace(bundle, archived_news=news)
        else:
            object.__setattr__(bundle, "archived_news", news)
    return bundle, label


def run_walk_forward_backtest(
    bundle: UniverseWarmupBundle,
    cfg: BacktestConfig,
    *,
    n_folds: int = 5,
    purge_days: int = 5,
    dataset_label: str = "stitched_cme_historical",
    holdout_days: int = 0,
    min_traded_days_per_fold: int = 10,
    min_active_roots_for_oos: int = 1,
    trial_registry: TrialRegistry | None = None,
    n_trials: int | None = None,
    register_trial: bool = True,
) -> WalkForwardResult:
    """Purged expanding-window walk-forward CV across ``n_folds`` (default >= 5) non-overlapping OOS folds.

    Each fold calibrates regime quantile thresholds strictly on data ending ``purge_days`` sessions before
    the test fold starts, advances causal feature buffers across the purge gap without trading, and starts
    fresh at ``cfg.starting_equity`` so fold-level Excess Sharpe, exposure, costs, and drawdowns are clean.

    Traded-fold awareness: fold and pooled Sharpe/PSR statistics are computed on *exposure-only* return
    observations (sessions with fills or a non-zero book), with the annualisation factor scaled by the
    calendar/traded density. Flat days add no information but inflate N, so pooling them overstates
    significance. Calendar-based pooled values are retained alongside (``calendar_*``) for reference.

    Deflated Sharpe (Bailey & López de Prado): pooled DSR is computed against ``n_trials`` — the global
    research-expenditure counter M. Pass a :class:`TrialRegistry` to persist this evaluation as a
    registered trial (``register_trial``) and to read M from disk; an explicit ``n_trials`` can raise
    (never lower) M for trials run outside the registry.

    Holdout discipline: ``holdout_days`` reserves the last N sessions of the sample out of the folds
    entirely (``holdout_window`` reports the reserved span) for a one-shot ``run_holdout_evaluation``.
    ``folds_below_min_traded`` flags folds with fewer than ``min_traded_days_per_fold`` exposure
    observations (a fold too thin to trust must not masquerade as evidence).
    """
    if n_folds < 2:
        raise ValueError("n_folds must be >= 2")
    purge = max(0, int(purge_days))
    holdout = max(0, int(holdout_days))
    universe = _universe_for_config(cfg)
    daily_map = _daily_bars_by_root(bundle, min_settle_check=cfg.cal_days, roots=universe)
    all_dates = sorted({b.ts.astimezone(ET).date() for bars in daily_map.values() for b in bars})
    min_train = max(60, cfg.cal_days)
    oos_start_idx = min_train + purge
    req_roots = max(1, min(int(min_active_roots_for_oos), max(1, len(cfg.active_roots))))
    if req_roots > 1:
        # Staggered-entry fold start: advance until >= req_roots active markets each have >= min_train prior bars.
        root_dates: dict[str, list[date]] = {
            r: sorted({b.ts.astimezone(ET).date() for b in daily_map.get(r, [])})
            for r in cfg.active_roots
            if daily_map.get(r)
        }
        ready_dates = sorted(
            d_list[min_train - 1]
            for d_list in root_dates.values()
            if len(d_list) >= min_train
        )
        if len(ready_dates) >= req_roots:
            target_train_end = ready_dates[req_roots - 1]
            for idx_d, d_val in enumerate(all_dates):
                if d_val >= target_train_end:
                    oos_start_idx = max(oos_start_idx, idx_d + 1 + purge)
                    break
    if len(all_dates) <= oos_start_idx + n_folds * 10 + holdout:
        raise ValueError(
            f"insufficient history ({len(all_dates)} sessions) for {n_folds} purged folds "
            f"+ {holdout}d holdout (min_train={min_train}, purge={purge})"
        )

    if holdout:
        holdout_window = f"{all_dates[len(all_dates) - holdout]} -> {all_dates[-1]}"
        oos_dates = all_dates[oos_start_idx : len(all_dates) - holdout]
    else:
        holdout_window = ""
        oos_dates = all_dates[oos_start_idx:]
    fold_len = len(oos_dates) // n_folds
    folds: list[FoldResult] = []
    pooled_ex: list[float] = []
    pooled_ex_dates: list[str] = []
    pooled_ex_traded: list[float] = []
    pnl_by_year_raw: dict[str, float] = {}
    sessions_by_year: dict[str, int] = {}
    ex_by_year: dict[str, list[float]] = {}
    carry_pcts: list[float] = []
    folds_below: list[int] = []

    for k in range(n_folds):
        s_off = k * fold_len
        e_off = (k + 1) * fold_len - 1 if k < n_folds - 1 else len(oos_dates) - 1
        oos_s_date = oos_dates[s_off]
        oos_e_date = oos_dates[e_off]
        train_end_idx = oos_start_idx + s_off - purge - 1
        train_e_date = all_dates[train_end_idx]
        train_days = train_end_idx + 1
        train_win = f"{all_dates[0]} -> {train_e_date}"

        fold_cfg = replace(cfg, label=f"{cfg.label} [fold {k + 1}/{n_folds}]")
        res, daily_ex, trace = _run_window(
            bundle,
            fold_cfg,
            dataset_label=dataset_label,
            train_end_date=train_e_date,
            oos_start_date=oos_s_date,
            oos_end_date=oos_e_date,
        )
        flags = _traded_flags(trace.get("daily_traded") or [], len(daily_ex))
        fold_traded = [r for r, t in zip(daily_ex, flags, strict=True) if t]
        fold_density = (252.0 * max(res.oos_days, 1) / len(fold_traded)) if fold_traded else 252.0
        traded_sr, traded_psr = _sharpe_and_psr(fold_traded, periods_per_year=fold_density)
        carry_pcts.append(res.h5_carry_active_pct)
        pooled_ex.extend(daily_ex)
        fold_ex_dates = list(trace.get("daily_ex_dates") or [])
        if len(fold_ex_dates) == len(daily_ex):
            pooled_ex_dates.extend(fold_ex_dates)
            for dt_s, ex_r in zip(fold_ex_dates, daily_ex, strict=True):
                ex_by_year.setdefault(dt_s[:4], []).append(ex_r)
        for dt_s, dpnl in trace.get("daily_trading_pnl_by_date") or []:
            yr = dt_s[:4]
            pnl_by_year_raw[yr] = pnl_by_year_raw.get(yr, 0.0) + float(dpnl)
            sessions_by_year[yr] = sessions_by_year.get(yr, 0) + 1
        pooled_ex_traded.extend(fold_traded)
        if len(fold_traded) < max(1, int(min_traded_days_per_fold)):
            folds_below.append(k + 1)
        folds.append(
            FoldResult(
                fold=k + 1,
                train_window=train_win,
                train_days=train_days,
                purge_days=purge,
                oos_window=res.oos_window,
                oos_days=res.oos_days,
                total_ret_pct=res.total_ret_pct,
                tbill_ret_pct=res.tbill_ret_pct,
                vs_tbill_pct=res.vs_tbill_pct,
                excess_sharpe=res.excess_sharpe_vs_tbill,
                psr_gt_zero=res.psr_gt_zero,
                max_dd_pct=res.max_dd_pct,
                avg_gross_x=res.avg_gross_x,
                max_gross_x=res.max_gross_x,
                avg_margin_util_pct=res.avg_margin_util_pct,
                max_margin_util_pct=res.max_margin_util_pct,
                fees=res.fees,
                roll_costs=res.roll_costs,
                total_cost_usd=res.total_cost_usd,
                total_cost_bps=res.total_cost_bps,
                fills=res.fills,
                closed_trades=res.closed_trades,
                stop_exits=res.stop_exits,
                fear_ablation_pct=res.fear_ablation_pct,
                breaker_trips=res.breaker_trips,
                locked=res.locked,
                pnl_by_root=res.pnl_by_root,
                gross_pnl_by_root=res.gross_pnl_by_root,
                cost_by_root=res.cost_by_root,
                fills_by_root=res.fills_by_root,
                eligible_roots=res.eligible_roots,
                active_roots=res.active_roots,
                entry_gate_blocks=res.entry_gate_blocks,
                traded_days=len(fold_traded),
                traded_excess_sharpe=round(traded_sr, 3),
                traded_psr_gt_zero=round(traded_psr, 3),
            )
        )

    # Standard per-root and per-fold attribution summary (Step G default artifact).
    attr_by_root: dict[str, dict[str, Any]] = {}
    for r in universe:
        r_net = round(sum(float(f.pnl_by_root.get(r, 0.0)) for f in folds), 2)
        r_gross = round(sum(float(f.gross_pnl_by_root.get(r, 0.0)) for f in folds), 2)
        r_cost = round(sum(float(f.cost_by_root.get(r, 0.0)) for f in folds), 2)
        r_fills = sum(int(f.fills_by_root.get(r, 0)) for f in folds)
        attr_by_root[r] = {
            "gross_pnl_usd": r_gross,
            "net_pnl_usd": r_net,
            "cost_usd": r_cost,
            "fills": r_fills,
        }
    attr_gate_blocks: dict[str, int] = {}
    attr_by_fold: list[dict[str, Any]] = []
    for f in folds:
        for gk, gv in f.entry_gate_blocks.items():
            attr_gate_blocks[gk] = attr_gate_blocks.get(gk, 0) + int(gv)
        attr_by_fold.append(
            {
                "fold": f.fold,
                "calendar_span": f.oos_window,
                "oos_days": f.oos_days,
                "traded_days": f.traded_days,
                "eligible_roots": list(f.eligible_roots),
                "active_roots": list(f.active_roots),
                "fills": f.fills,
                "gross_pnl_usd": round(sum(f.gross_pnl_by_root.values()), 2),
                "net_pnl_usd": round(sum(f.pnl_by_root.values()), 2),
                "cost_usd": round(f.total_cost_usd, 2),
                "excess_sharpe": f.excess_sharpe,
                "traded_excess_sharpe": f.traded_excess_sharpe,
                "gate_blocks": dict(f.entry_gate_blocks),
            }
        )
    attr_by_year: dict[str, dict[str, Any]] = {}
    for yr in sorted(set(pnl_by_year_raw) | set(ex_by_year)):
        yr_ex = ex_by_year.get(yr, [])
        yr_sr, yr_psr = _sharpe_and_psr(yr_ex) if len(yr_ex) >= 2 else (0.0, 0.5)
        attr_by_year[yr] = {
            "sessions": int(sessions_by_year.get(yr, len(yr_ex))),
            "net_trading_pnl_usd": round(pnl_by_year_raw.get(yr, 0.0), 2),
            "calendar_excess_sharpe": round(yr_sr, 3),
            "calendar_psr_gt_zero": round(yr_psr, 3),
        }
    ex_2022_rets = [r for dt_s, r in zip(pooled_ex_dates, pooled_ex, strict=False) if dt_s[:4] != "2022"]
    ex_2022_sr, ex_2022_psr = _sharpe_and_psr(ex_2022_rets) if len(ex_2022_rets) >= 2 else (0.0, 0.5)
    ex_2022_payload = {
        "net_trading_pnl_usd": round(sum(v for yr, v in pnl_by_year_raw.items() if yr != "2022"), 2),
        "year_2022_net_trading_pnl_usd": round(pnl_by_year_raw.get("2022", 0.0), 2),
        "calendar_excess_sharpe": round(ex_2022_sr, 3),
        "calendar_psr_gt_zero": round(ex_2022_psr, 3),
        "ex_2022_sessions": len(ex_2022_rets),
    }
    attribution_payload = {
        "by_root": attr_by_root,
        "by_fold": attr_by_fold,
        "by_year": attr_by_year,
        "ex_2022": ex_2022_payload,
        "gate_blocks_total": dict(sorted(attr_gate_blocks.items(), key=lambda kv: -kv[1])),
    }

    sharpes = [f.excess_sharpe for f in folds]
    calendar_sr, calendar_psr = _sharpe_and_psr(pooled_ex)
    calendar_days_total = sum(f.oos_days for f in folds)
    pooled_density = (
        252.0 * max(calendar_days_total, 1) / len(pooled_ex_traded) if pooled_ex_traded else 252.0
    )
    pooled_sr, pooled_psr = (
        _sharpe_and_psr(pooled_ex_traded, periods_per_year=pooled_density)
        if len(pooled_ex_traded) >= 5
        else (calendar_sr, calendar_psr)
    )
    # Deflated Sharpe vs the global research-expenditure counter M (registry count includes this run).
    prior_trials = trial_registry.count() if trial_registry is not None else 0
    explicit_trials = max(0, int(n_trials)) if n_trials is not None else 0
    m_trials = max(
        1,
        prior_trials + (1 if (trial_registry is not None and register_trial) else 0),
        explicit_trials,
    )
    dsr = _daily_deflated_sharpe(pooled_ex_traded or pooled_ex, m_trials)
    trial_row: dict[str, Any] | None = None
    if trial_registry is not None and register_trial:
        trial_row = trial_registry.register(
            kind="walk_forward",
            spec=_walk_forward_trial_spec(
                cfg, n_folds=n_folds, purge_days=purge, dataset_label=dataset_label, holdout_days=holdout
            ),
            metric="pooled_dsr",
            threshold=0.95,
            observed=dsr["dsr"],
            meta={
                "pooled_excess_sharpe": round(pooled_sr, 3),
                "pooled_psr_gt_zero": round(pooled_psr, 3),
                "traded_oos_days": len(pooled_ex_traded),
                "total_oos_days": calendar_days_total,
                "n_trials": m_trials,
            },
        )
        m_trials = max(m_trials, int(trial_row.get("trial_no") or 0))
    avg_carry_pct = round(statistics.fmean(carry_pcts), 1) if carry_pcts else 0.0
    eff_anx = REGIME_MULTIPLIER[Regime.ANXIETY] if cfg.anxiety_mult is None else float(cfg.anxiety_mult)
    worst_dd_pct = round(min(f.max_dd_pct for f in folds), 2)
    pooled_daily_std = statistics.stdev(pooled_ex) if len(pooled_ex) >= 2 else 0.0
    pooled_cvar_daily = cvar(pooled_ex, alpha=0.05) if pooled_ex else 0.0
    pooled_ann_vol_pct = pooled_daily_std * math.sqrt(252.0) * 100.0
    tail_ratio = (pooled_cvar_daily / pooled_daily_std) if pooled_daily_std > 1e-12 else 0.0
    dd_per_vol = (abs(worst_dd_pct) / pooled_ann_vol_pct) if pooled_ann_vol_pct > 1e-9 else 0.0
    ex_growth = 1.0
    for r in pooled_ex:
        ex_growth *= max(1e-6, 1.0 + r)
    ex_cagr_pct = (
        ((ex_growth ** (252.0 / len(pooled_ex))) - 1.0) * 100.0 if pooled_ex and ex_growth > 0.0 else 0.0
    )
    excess_calmar = (ex_cagr_pct / abs(worst_dd_pct)) if abs(worst_dd_pct) > 1e-9 else 0.0
    return WalkForwardResult(
        label=cfg.label,
        preset=cfg.preset,
        dataset=dataset_label,
        margin_model=cfg.margin_model,
        starting_equity=cfg.starting_equity,
        fractional=cfg.fractional,
        anxiety_mult=round(eff_anx, 3),
        n_folds=len(folds),
        purge_days=purge,
        total_oos_days=calendar_days_total,
        mean_excess_sharpe=round(statistics.fmean(sharpes), 3),
        median_excess_sharpe=round(statistics.median(sharpes), 3),
        std_excess_sharpe=round(statistics.stdev(sharpes), 3) if len(sharpes) >= 2 else 0.0,
        min_excess_sharpe=round(min(sharpes), 3),
        max_excess_sharpe=round(max(sharpes), 3),
        positive_folds=sum(1 for s in sharpes if s > 0.0),
        pooled_excess_sharpe=round(pooled_sr, 3),
        pooled_psr_gt_zero=round(pooled_psr, 3),
        mean_vs_tbill_pct=round(statistics.fmean(f.vs_tbill_pct for f in folds), 2),
        mean_max_dd_pct=round(statistics.fmean(f.max_dd_pct for f in folds), 2),
        worst_max_dd_pct=worst_dd_pct,
        mean_avg_gross_x=round(statistics.fmean(f.avg_gross_x for f in folds), 3),
        peak_max_gross_x=round(max(f.max_gross_x for f in folds), 2),
        total_fees=round(sum(f.fees for f in folds), 2),
        total_roll_costs=round(sum(f.roll_costs for f in folds), 2),
        total_cost_usd=round(sum(f.total_cost_usd for f in folds), 2),
        total_fills=sum(f.fills for f in folds),
        h5_carry_active=avg_carry_pct >= 80.0,
        h5_carry_active_pct=avg_carry_pct,
        calendar_pooled_excess_sharpe=round(calendar_sr, 3),
        calendar_pooled_psr_gt_zero=round(calendar_psr, 3),
        traded_oos_days=len(pooled_ex_traded),
        n_trials=m_trials,
        trial_no=int(trial_row.get("trial_no") or 0) if trial_row else 0,
        pooled_dsr=round(dsr["dsr"], 4),
        pooled_dsr_sr=round(dsr["sr"], 4),
        pooled_dsr_sr0=round(dsr["sr0"], 4),
        holdout_days=holdout,
        holdout_window=holdout_window,
        folds_below_min_traded=folds_below,
        min_active_roots_for_oos=req_roots,
        pooled_cvar_95_pct=round(pooled_cvar_daily * 100.0, 4),
        pooled_ann_vol_pct=round(pooled_ann_vol_pct, 4),
        tail_ratio=round(tail_ratio, 4),
        dd_per_vol=round(dd_per_vol, 4),
        excess_calmar=round(excess_calmar, 4),
        attribution=attribution_payload,
        folds=folds,
    )


def run_holdout_evaluation(
    bundle: UniverseWarmupBundle,
    cfg: BacktestConfig,
    *,
    holdout_days: int,
    purge_days: int = 5,
    dataset_label: str = "stitched_cme_historical",
    holdout_lock: HoldoutLock | None = None,
    allow_reuse: bool = False,
    trial_registry: TrialRegistry | None = None,
    n_trials: int | None = DEFAULT_MIN_TRIALS_FLOOR,
) -> dict[str, Any]:
    """One-shot evaluation of the reserved tail holdout fold (``data/holdout_consumed.jsonl``)."""
    holdout = int(holdout_days)
    if holdout < 20:
        raise ValueError("holdout_days must be >= 20")
    purge = max(0, int(purge_days))
    daily_map = _daily_bars_by_root(bundle, min_settle_check=cfg.cal_days)
    all_dates = sorted({b.ts.astimezone(ET).date() for bars in daily_map.values() for b in bars})
    min_train = max(60, cfg.cal_days)
    if len(all_dates) <= min_train + purge + holdout:
        raise ValueError(f"insufficient history ({len(all_dates)}d) for {holdout}d holdout")

    oos_s_date = all_dates[len(all_dates) - holdout]
    oos_e_date = all_dates[-1]
    train_e_date = all_dates[len(all_dates) - holdout - purge - 1]
    window_str = f"{oos_s_date} -> {oos_e_date}"
    spec_h = holdout_spec_hash(
        dataset=dataset_label,
        preset=cfg.preset,
        margin_model=cfg.margin_model,
        window=window_str,
        days=holdout,
        config={
            "active_roots": list(cfg.active_roots),
            "starting_equity": cfg.starting_equity,
            "fractional": cfg.fractional,
            "next_open_fills": cfg.next_open_fills,
            "disable_hyps": list(cfg.disable_hyps),
            "fear_kappa": cfg.fear_kappa,
            "fear_floor": cfg.fear_floor,
            "anxiety_mult": cfg.anxiety_mult,
            **({"direction_variant": cfg.direction_variant} if cfg.direction_variant != "base" else {}),
            **({"prefer_micro": False} if not cfg.prefer_micro else {}),
        },
    )
    lock = holdout_lock or HoldoutLock()
    if lock.is_consumed() and not allow_reuse:
        raise HoldoutAlreadyConsumed(
            f"Holdout window {window_str} ({spec_h[:12]}) was already evaluated; pass allow_reuse=True to override."
        )

    res, daily_ex, trace = _run_window(
        bundle,
        replace(cfg, label=f"{cfg.label} [HOLDOUT {window_str}]"),
        dataset_label=dataset_label,
        train_end_date=train_e_date,
        oos_start_date=oos_s_date,
        oos_end_date=oos_e_date,
    )
    flags = _traded_flags(trace.get("daily_traded") or [], len(daily_ex))
    traded_ex = [r for r, t in zip(daily_ex, flags, strict=True) if t]
    density = (252.0 * max(res.oos_days, 1) / len(traded_ex)) if traded_ex else 252.0
    traded_sr, traded_psr = _sharpe_and_psr(traded_ex, periods_per_year=density)
    eff_trials = max(DEFAULT_MIN_TRIALS_FLOOR, int(n_trials)) if n_trials is not None else DEFAULT_MIN_TRIALS_FLOOR
    m_trials = max(eff_trials, (trial_registry.count() if trial_registry is not None else 0) + 1)
    dsr = _daily_deflated_sharpe(traded_ex or daily_ex, m_trials)

    metrics = {
        "total_ret_pct": res.total_ret_pct,
        "vs_tbill_pct": res.vs_tbill_pct,
        "excess_sharpe": res.excess_sharpe_vs_tbill,
        "traded_days": len(traded_ex),
        "traded_excess_sharpe": round(traded_sr, 3),
        "traded_psr_gt_zero": round(traded_psr, 3),
        "dsr": round(dsr["dsr"], 4),
        "n_trials": m_trials,
        "max_dd_pct": res.max_dd_pct,
        "fills": res.fills,
        "total_cost_usd": res.total_cost_usd,
        "pnl_by_root": res.pnl_by_root,
        "gross_pnl_by_root": res.gross_pnl_by_root,
    }
    rec = lock.consume(
        spec_hash=spec_h,
        label=cfg.label,
        window=window_str,
        days=holdout,
        allow_reuse=allow_reuse,
        metrics=metrics,
    )
    if trial_registry is not None:
        trial_registry.register(
            kind="holdout",
            spec={"spec_hash": spec_h, "window": window_str, "days": holdout, "label": cfg.label},
            metric="holdout_dsr",
            threshold=0.95,
            observed=dsr["dsr"],
            meta=metrics,
        )
    return {
        "record": rec.as_dict(),
        "result": res.as_dict(),
        "metrics": metrics,
    }


def run_anxiety_decoupling_ablation(
    bundle: UniverseWarmupBundle,
    base_cfg: BacktestConfig,
    *,
    baseline_mult: float = 0.90,
    decoupled_mult: float = 1.00,
    n_folds: int = 5,
    purge_days: int = 5,
    dataset_label: str = "stitched_cme_historical",
) -> AnxietyAblationResult:
    """Research ablation decoupling ANXIETY regime cut (1.0) so M_fear alone scales risk.

    Does NOT alter live ``REGIME_MULTIPLIER[Regime.ANXIETY]`` defaults (research only).
    """
    cfg_base = replace(
        base_cfg, label=f"{base_cfg.preset} [anx={baseline_mult:.2f} baseline]", anxiety_mult=baseline_mult
    )
    cfg_dec = replace(
        base_cfg, label=f"{base_cfg.preset} [anx={decoupled_mult:.2f} M_fear-only]", anxiety_mult=decoupled_mult
    )
    b_full = run_stitched_backtest(bundle, cfg_base, dataset_label=dataset_label)
    d_full = run_stitched_backtest(bundle, cfg_dec, dataset_label=dataset_label)
    b_wf = run_walk_forward_backtest(
        bundle, cfg_base, n_folds=n_folds, purge_days=purge_days, dataset_label=dataset_label
    )
    d_wf = run_walk_forward_backtest(
        bundle, cfg_dec, n_folds=n_folds, purge_days=purge_days, dataset_label=dataset_label
    )

    fills_delta_pct = ((d_full.fills - b_full.fills) / b_full.fills * 100.0) if b_full.fills > 0 else 0.0
    deltas = {
        "full_excess_sharpe_delta": round(d_full.excess_sharpe_vs_tbill - b_full.excess_sharpe_vs_tbill, 3),
        "full_psr_delta": round(d_full.psr_gt_zero - b_full.psr_gt_zero, 3),
        "full_vs_tbill_pct_delta": round(d_full.vs_tbill_pct - b_full.vs_tbill_pct, 2),
        "full_max_dd_pct_delta": round(d_full.max_dd_pct - b_full.max_dd_pct, 2),
        "full_fills_delta": float(d_full.fills - b_full.fills),
        "full_fills_delta_pct": round(fills_delta_pct, 1),
        "full_avg_gross_x_delta": round(d_full.avg_gross_x - b_full.avg_gross_x, 3),
        "full_max_gross_x_delta": round(d_full.max_gross_x - b_full.max_gross_x, 2),
        "full_fees_delta": round(d_full.fees - b_full.fees, 2),
        "wf_mean_excess_sharpe_delta": round(d_wf.mean_excess_sharpe - b_wf.mean_excess_sharpe, 3),
        "wf_pooled_excess_sharpe_delta": round(d_wf.pooled_excess_sharpe - b_wf.pooled_excess_sharpe, 3),
        "wf_worst_max_dd_pct_delta": round(d_wf.worst_max_dd_pct - b_wf.worst_max_dd_pct, 2),
        "wf_fills_delta": float(d_wf.total_fills - b_wf.total_fills),
    }
    return AnxietyAblationResult(
        research_only=True,
        note=(
            "Research-only ablation comparing M_regime(ANXIETY)=1.0 (M_fear-only scaling) vs current "
            f"default {baseline_mult:.2f}. Live REGIME_MULTIPLIER[ANXIETY] remains unchanged."
        ),
        preset=base_cfg.preset,
        dataset=dataset_label,
        margin_model=base_cfg.margin_model,
        starting_equity=base_cfg.starting_equity,
        fractional=base_cfg.fractional,
        baseline_mult=baseline_mult,
        decoupled_mult=decoupled_mult,
        baseline_full=b_full,
        decoupled_full=d_full,
        baseline_wf=b_wf,
        decoupled_wf=d_wf,
        deltas=deltas,
    )


def _inject_negative_price_bars(
    bundle: UniverseWarmupBundle,
    *,
    root: str = "CL",
    start_bar_index: int = 320,
) -> tuple[UniverseWarmupBundle, list[str]]:
    """Return a copy of ``bundle`` with a 2020-style multi-session negative-price shock injected into ``root``."""
    orig_bars = list(bundle.bars_by_root.get(root, []))
    daily_idx = [i for i, b in enumerate(orig_bars) if b.session_close and b.bar_of_day == 77]
    if len(daily_idx) < 40:
        daily_idx = [i for i, b in enumerate(orig_bars) if b.session_close]
    if not daily_idx:
        return bundle, []

    anchor_pos = min(max(260, start_bar_index), max(0, len(daily_idx) - 8))
    # 6-session April-2020 WTI shock path: crash into negative settlement, repeated negative sessions, then recovery
    shock_path = (
        # (open, high, low, close)
        (24.00, 24.50, 17.80, 18.27),
        (-37.63, 1.50, -40.32, -37.63),
        (-14.20, -8.50, -21.00, -14.20),
        (-2.50, 0.20, -6.40, -2.50),
        (10.01, 12.40, 6.20, 10.01),
        (16.50, 18.00, 13.80, 16.50),
    )
    injected_dates: list[str] = []
    prev_close = orig_bars[daily_idx[max(0, anchor_pos - 1)]].close
    prev_panama = orig_bars[daily_idx[max(0, anchor_pos - 1)]].panama_close
    for step, (o_px, h_px, l_px, c_px) in enumerate(shock_path):
        idx = daily_idx[anchor_pos + step]
        b = orig_bars[idx]
        d_pts = c_px - prev_close
        pan_c = prev_panama + d_pts
        pan_o = pan_c + (o_px - c_px)
        pan_h = pan_c + (h_px - c_px)
        pan_l = pan_c + (l_px - c_px)
        ret_1d = (c_px / prev_close - 1.0) if (prev_close > 0.0 and c_px > 0.0) else math.nan
        orig_bars[idx] = replace(
            b,
            open=o_px,
            high=h_px,
            low=l_px,
            close=c_px,
            panama_open=pan_o,
            panama_high=pan_h,
            panama_low=pan_l,
            panama_close=pan_c,
            f1=c_px,
            f2=max(c_px + 15.0, 20.0),
            f3=max(c_px + 22.0, 26.0),
            held_ret_1d=ret_1d,
            pnl_pts_1d=d_pts,
        )
        injected_dates.append(str(b.ts.astimezone(ET).date()))
        prev_close = c_px
        prev_panama = pan_c

    new_map = dict(bundle.bars_by_root)
    new_map[root] = orig_bars
    return replace(bundle, bars_by_root=new_map), injected_dates


def _run_active_long_negative_price_drill(cfg: BacktestConfig) -> StressScenarioResult:
    """Guaranteed active-position April-2020 WTI negative-price stress drill (direct Engine + Broker + Breaker).

    Holds a live long CL position entering a repeated negative-price crash (``$22 -> $18.27 -> -$37.63 ->
    -$14.20 -> -$2.50 -> +$10.01``) to prove stop execution, zero-lot negative-price sizing guard, and
    circuit-breaker escalation under gap-through negative prints.
    """
    from datetime import UTC, timedelta

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        settings = Settings(
            db_path=tmp_path / "neg_stress.sqlite3",
            world_db_path=tmp_path / "neg_world.sqlite3",
            feed="synthetic",
            active_roots=("CL",),
            starting_equity=cfg.starting_equity,
            prefer_micro=cfg.prefer_micro,
            fractional=cfg.fractional,
            margin_model=cfg.margin_model,  # type: ignore[arg-type]
            sigma_target_ann=cfg.sigma_target,
            book_risk_frac=cfg.book_risk_frac,
            tbill_rate=cfg.tbill_rate,
            profile=STRATEGY_PROFILES[cfg.preset],
            conflicts_enabled=False,
            autostart=False,
            edge_cost_gate_enabled=cfg.edge_cost_gate_enabled,
            require_oos_gate_for_live=False,
        )
        store = Store(settings.db_path)
        eng = Engine(settings, store, hub=Hub())
        eng._world_step = lambda: None  # type: ignore[method-assign]
        eng.warmup()
        from macrosentiment.core.risk import CircuitBreaker

        eng.broker.positions.clear()
        eng.broker.fills.clear()
        eng.broker.closed_trades.clear()
        eng.broker.cash = cfg.starting_equity
        eng.breaker = CircuitBreaker()
        eng.breaker.new_session(cfg.starting_equity)
        eng._eq_20d.clear()
        eng._eq_20d.append(cfg.starting_equity)

        slot_cl = eng.slots["CL"]
        base_bar = slot_cl.last_bar
        assert base_bar is not None
        contract = base_bar.held_contract
        t0 = base_bar.ts + timedelta(days=1)

        # Hold a live long CL position at $18.27 (Friday 2020-04-17 close) entering Monday 2020-04-20's -$37.63 gap!
        pv = SPECS["CL"].exec_point_value(True)
        qty = max(1.0, round((0.05 * cfg.starting_equity) / (18.27 * pv))) if not cfg.fractional else round(
            (0.05 * cfg.starting_equity) / (18.27 * pv), 3
        )
        eng.broker.rebalance_direction_book(
            ts=t0,
            root="CL",
            contract=contract,
            target_qty=qty,
            ref_price=18.27,
            atr_1d=1.8,
            regime=Regime.CALM,
        )
        stop_price_before = eng.broker.positions["direction:CL"].stop_price
        entry_price = eng.broker.positions["direction:CL"].entry_price

        shock_bars = (
            # Day 1: 2020-04-20 gap open straight through disaster stop into -$37.63!
            (-37.63, 1.50, -40.32, -37.63),
            # Day 2: repeated negative session
            (-14.20, -8.50, -21.00, -14.20),
            # Day 3: third consecutive negative session
            (-2.50, 0.20, -6.40, -2.50),
            # Day 4: recovery back positive (breaker stays LOCKED until manual operator reset)
            (10.01, 12.40, 6.20, 10.01),
        )

        states_seen = [eng.breaker.state.value]
        daily_stops = 0
        breaker_trips = 0
        neg_bars = 0
        nonzero_neg_targets = 0
        all_finite = True
        peak_eq = cfg.starting_equity
        max_dd = 0.0
        prev_c = 18.27
        prev_pan = base_bar.panama_close
        prev_brk = eng.breaker.state.value
        prev_ds = eng.breaker.daily_stopped
        per_day_log: list[dict[str, Any]] = []

        for step, (o_px, h_px, l_px, c_px) in enumerate(shock_bars, start=1):
            ts_bar = t0 + timedelta(days=step)
            if ts_bar.tzinfo is None:
                ts_bar = ts_bar.replace(tzinfo=UTC)
            d_pts = c_px - prev_c
            pan_c = prev_pan + d_pts
            ret_1d = (c_px / prev_c - 1.0) if (prev_c > 0.0 and c_px > 0.0) else math.nan
            b = replace(
                base_bar,
                ts=ts_bar,
                open=o_px,
                high=h_px,
                low=l_px,
                close=c_px,
                panama_open=pan_c + (o_px - c_px),
                panama_high=pan_c + (h_px - c_px),
                panama_low=pan_c + (l_px - c_px),
                panama_close=pan_c,
                f1=c_px,
                f2=max(c_px + 15.0, 20.0),
                f3=max(c_px + 22.0, 26.0),
                held_ret_1d=ret_1d,
                pnl_pts_1d=d_pts,
                session_close=True,
                bar_of_day=77,
            )
            if c_px <= 0.0:
                neg_bars += 1
            eng.step_bars({"CL": [b]}, broadcast=False, commit=False)
            eq_now = eng.broker.equity()
            if not math.isfinite(eq_now):
                all_finite = False
            peak_eq = max(peak_eq, eq_now)
            if peak_eq > 0:
                max_dd = min(max_dd, (eq_now - peak_eq) / peak_eq)
            tgt = eng.slots["CL"].target_contracts
            if c_px <= 0.0 and abs(tgt) > 1e-9:
                nonzero_neg_targets += 1
            st_b = eng.breaker.state.value
            if st_b not in states_seen:
                states_seen.append(st_b)
            if st_b in ("halted", "locked") and prev_brk not in ("halted", "locked"):
                breaker_trips += 1
            if eng.breaker.daily_stopped and not prev_ds:
                daily_stops += 1
            per_day_log.append(
                {
                    "day": step,
                    "close": c_px,
                    "target_qty": tgt,
                    "binding_cap": eng.slots["CL"].binding_cap,
                    "held_qty": eng.broker.direction_position("CL"),
                    "equity": round(eq_now, 2),
                    "breaker": st_b,
                    "daily_stopped": eng.breaker.daily_stopped,
                }
            )
            prev_c = c_px
            prev_pan = pan_c
            prev_brk = st_b
            prev_ds = eng.breaker.daily_stopped

        stop_trades = [t for t in eng.broker.closed_trades if "stop" in t.exit_reason]
        sanity_faults = sum(1 for ev in eng.events if ev.kind == "market_sanity_fault")
        final_eq = eng.broker.equity()
        tot_ret = (final_eq / cfg.starting_equity - 1.0) * 100.0
        final_state = eng.breaker.state.value
        locked = final_state == "locked"
        fees = round(eng.broker.cumulative_fees, 2)
        n_fills = len(eng.broker.fills)
        eng.close()
        store.close()

        return StressScenarioResult(
            name="negative_price_active_long_2020",
            description=(
                f"Active long CL ({qty:g} MCL @ ${entry_price:.2f}, stop ${stop_price_before:.2f}) "
                "hit by April-2020 repeated negative-price gap (-$37.63 -> -$14.20 -> -$2.50 -> +$10.01)"
            ),
            final_equity=round(final_eq, 2),
            total_ret_pct=round(tot_ret, 2),
            pnl_delta_vs_baseline_usd=round(final_eq - cfg.starting_equity, 2),
            excess_sharpe=0.0,
            max_dd_pct=round(max_dd * 100.0, 2),
            fees=fees,
            roll_costs=0.0,
            fills=n_fills,
            stop_exits=len(stop_trades),
            breaker_trips=breaker_trips,
            daily_stops_triggered=daily_stops,
            breaker_states_seen=states_seen,
            final_breaker_state=final_state,
            locked=locked,
            negative_bars_processed=neg_bars,
            nonzero_targets_during_negative=nonzero_neg_targets,
            market_sanity_faults=sanity_faults,
            all_outputs_finite=all_finite,
            details={
                "initial_qty": qty,
                "entry_price": round(entry_price, 4),
                "stop_price_before_gap": round(stop_price_before, 4),
                "stop_exit_price": round(stop_trades[0].exit_price, 4) if stop_trades else None,
                "stop_exit_net_pnl": round(stop_trades[0].net_pnl, 2) if stop_trades else None,
                "daily_trace": per_day_log,
            },
        )


def run_stress_suite(
    bundle: UniverseWarmupBundle,
    cfg: BacktestConfig,
    *,
    roll_cost_mult: float = 2.0,
    dataset_label: str = "stitched_cme_historical",
) -> StressSuiteResult:
    """Run baseline vs doubled roll-cost shock + 2020-style repeated negative-price stress scenarios."""
    base_res, _, base_trace = _run_window(bundle, replace(cfg, roll_cost_mult=1.0), dataset_label=dataset_label)
    roll_res, _, roll_trace = _run_window(
        bundle,
        replace(cfg, label=f"{cfg.label} [{roll_cost_mult:g}x roll cost]", roll_cost_mult=roll_cost_mult),
        dataset_label=dataset_label,
    )

    neg_bundle, injected_dates = _inject_negative_price_bars(bundle, root="CL", start_bar_index=320)
    neg_res, _, neg_trace = _run_window(
        neg_bundle,
        replace(cfg, label=f"{cfg.label} [2020 negative-price archive]"),
        dataset_label=f"{dataset_label}+neg2020",
    )
    active_neg = _run_active_long_negative_price_drill(cfg)

    def _pack(
        name: str, desc: str, r: BacktestResult, tr: dict[str, Any], extra: dict[str, Any] | None = None
    ) -> StressScenarioResult:
        return StressScenarioResult(
            name=name,
            description=desc,
            final_equity=r.final_equity,
            total_ret_pct=r.total_ret_pct,
            pnl_delta_vs_baseline_usd=round(r.final_equity - base_res.final_equity, 2),
            excess_sharpe=r.excess_sharpe_vs_tbill,
            max_dd_pct=r.max_dd_pct,
            fees=r.fees,
            roll_costs=r.roll_costs,
            fills=r.fills,
            stop_exits=r.stop_exits,
            breaker_trips=r.breaker_trips,
            daily_stops_triggered=int(tr["daily_stops_triggered"]),
            breaker_states_seen=list(tr["breaker_states_seen"]),
            final_breaker_state=str(tr["final_breaker_state"]),
            locked=r.locked,
            negative_bars_processed=int(tr["negative_bars_processed"]),
            nonzero_targets_during_negative=int(tr["nonzero_targets_during_negative"]),
            market_sanity_faults=int(tr["market_sanity_faults"]),
            all_outputs_finite=bool(tr["all_outputs_finite"]),
            details=extra or {},
        )

    scenarios = [
        _pack(
            "baseline",
            "Baseline 1x roll cost on unmodified 5y stitched archive",
            base_res,
            base_trace,
            {"roll_count": base_trace["roll_count"]},
        ),
        _pack(
            "doubled_roll_cost",
            f"{roll_cost_mult:g}x calendar-roll spread & commission shock on identical stitched archive",
            roll_res,
            roll_trace,
            {
                "roll_cost_mult": roll_cost_mult,
                "roll_count": roll_trace["roll_count"],
                "roll_cost_delta_usd": round(roll_res.roll_costs - base_res.roll_costs, 2),
                "excess_sharpe_delta": round(roll_res.excess_sharpe_vs_tbill - base_res.excess_sharpe_vs_tbill, 3),
            },
        ),
        _pack(
            "negative_price_archive_2020",
            "5y archive with 6-session April-2020 repeated negative CL bars injected (-$37.63, -$14.20, -$2.50)",
            neg_res,
            neg_trace,
            {
                "injected_dates": injected_dates,
                "excess_sharpe_delta": round(neg_res.excess_sharpe_vs_tbill - base_res.excess_sharpe_vs_tbill, 3),
            },
        ),
        active_neg,
    ]
    return StressSuiteResult(
        dataset=dataset_label,
        preset=cfg.preset,
        margin_model=cfg.margin_model,
        starting_equity=cfg.starting_equity,
        fractional=cfg.fractional,
        roll_cost_mult=roll_cost_mult,
        scenarios=scenarios,
    )


def run_sentinel_replay(
    sentinel_db: Path,
    anxiety_multipliers: Sequence[float] = (0.65, 0.85, 0.90, 0.95, 1.00),
) -> list[dict[str, Any]]:
    """Replay recorded real intraday bars from ``sentinel.sqlite3`` across ANXIETY multipliers."""
    if not sentinel_db.is_file():
        return []
    conn = sqlite3.connect(f"file:{sentinel_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT root, event_ts, close, panama_close, direction, regime, f_tilde, iv30_pct "
            "FROM market_bars WHERE close IS NOT NULL ORDER BY event_ts"
        )
    ]
    conn.close()
    if not rows:
        return []

    out: list[dict[str, Any]] = []
    for anx in anxiety_multipliers:
        params = _sentinel_params({"regime_mult": {"anxiety": float(anx)}})
        per_hr, decisions, turnover, stitch_stats = replay_book(rows, params)
        rets = [per_hr[k] for k in sorted(per_hr)]
        n_hr = len(rets)
        mean_r = statistics.fmean(rets) if rets else 0.0
        sd_r = statistics.stdev(rets) if n_hr >= 2 else 0.0
        # Annualised hourly Sharpe (~24h × 252 trading days ≈ 6048 bars/yr; use observed hrs/day)
        n_days = max(1, len({k[:10] for k in per_hr}))
        bars_per_year = (n_hr / n_days) * 252.0
        sharpe = (mean_r / sd_r * math.sqrt(bars_per_year)) if sd_r > 1e-12 else 0.0
        eq = 1.0
        peak = 1.0
        max_dd = 0.0
        for r in rets:
            eq *= math.exp(r)
            peak = max(peak, eq)
            max_dd = min(max_dd, (eq - peak) / peak)
        out.append(
            {
                "bars": len(rows),
                "hours": n_hr,
                "days": n_days,
                "anxiety_mult": float(anx),
                "excess_return_pct": round((eq - 1.0) * 100.0, 3),
                "sharpe": round(sharpe, 3),
                "max_dd_pct": round(max_dd * 100.0, 3),
                "decisions": decisions,
            }
        )
    return out


# ---- Frozen Pre-Agreed Validation Criteria, Concentration & Leave-One-Market-Out (LOMO) ----


@dataclass(frozen=True)
class ValidationCriteria:
    """Pre-agreed statistical, data-coverage, risk, and concentration criteria (frozen before run).

    ``digest()`` returns a canonical SHA-256 fingerprint so reviewers can verify the bar was fixed
    prior to inspecting licensed ``F1/F2/F3`` walk-forward results.
    """

    min_folds: int = 5
    min_purge_days: int = 5
    min_oos_days: int = 1000  # hard floor (~4y+ OOS); <2000d emits a warning for 10y target
    recommended_oos_days: int = 2000
    require_licensed_carry: bool = True
    min_h5_carry_active_pct: float = 80.0
    min_pooled_excess_sharpe: float = 0.50
    min_pooled_psr: float = 0.95
    min_mean_fold_excess_sharpe: float = 0.35
    min_positive_fold_frac: float = 0.60  # >= 3/5 positive folds
    max_worst_fold_dd_pct: float = -8.0
    max_full_dd_pct: float = -10.0
    forbid_breaker_lock: bool = True
    min_active_roots: int = 4
    max_top1_positive_pnl_share: float = 0.55
    min_lomo_worst_pooled_sharpe: float = 0.0
    min_lomo_drop_top1_sharpe: float = 0.25
    require_h5_and_h6_positive: bool = True
    max_combined_sharpe_drag_vs_best_arm: float = 0.10
    require_realistic_costs: bool = True

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ConcentrationMetrics:
    active_roots_traded: list[str]
    inactive_roots: list[str]
    n_active_roots: int
    pnl_by_root: dict[str, float]
    fills_by_root: dict[str, int]
    top1_root: str | None
    top1_pnl_usd: float
    top1_positive_pnl_share: float
    top2_positive_pnl_share: float
    positive_pnl_hhi: float
    realized_ann_vol_pct: float
    vol_utilization_ratio: float

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LeaveOneMarketOutEntry:
    dropped_root: str
    remaining_roots: list[str]
    pooled_excess_sharpe: float
    pooled_psr_gt_zero: float
    mean_fold_excess_sharpe: float
    positive_folds: int
    n_folds: int
    worst_max_dd_pct: float
    total_cost_usd: float
    total_fills: int
    delta_pooled_sharpe_vs_full: float

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SignalArmResult:
    arm: str
    disable_hyps: tuple[str, ...]
    h5_carry_active_pct: float
    h5_carry_active: bool
    full: BacktestResult
    walk_forward: WalkForwardResult
    concentration: ConcentrationMetrics

    def as_dict(self) -> dict[str, Any]:
        return {
            "arm": self.arm,
            "disable_hyps": list(self.disable_hyps),
            "h5_carry_active_pct": self.h5_carry_active_pct,
            "h5_carry_active": self.h5_carry_active,
            "full": self.full.as_dict(),
            "walk_forward": self.walk_forward.as_dict(),
            "concentration": self.concentration.as_dict(),
        }


@dataclass
class SignalValidationSuiteResult:
    dataset: str
    preset: str
    margin_model: str
    starting_equity: float
    fractional: bool
    n_folds: int
    purge_days: int
    criteria: ValidationCriteria
    criteria_digest: str
    arms: dict[str, SignalArmResult]
    lomo: list[LeaveOneMarketOutEntry]
    passed: bool
    checks: list[dict[str, Any]]
    blockers: list[str]
    warnings: list[str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "preset": self.preset,
            "margin_model": self.margin_model,
            "starting_equity": self.starting_equity,
            "fractional": self.fractional,
            "n_folds": self.n_folds,
            "purge_days": self.purge_days,
            "criteria": asdict(self.criteria),
            "criteria_digest": self.criteria_digest,
            "arms": {k: v.as_dict() for k, v in self.arms.items()},
            "lomo": [e.as_dict() for e in self.lomo],
            "passed": self.passed,
            "checks": list(self.checks),
            "blockers": list(self.blockers),
            "warnings": list(self.warnings),
        }


def compute_concentration_metrics(
    full_res: BacktestResult,
    wf_res: WalkForwardResult,
    *,
    universe: Sequence[str] = UNIVERSE_ORDER,
    sigma_target: float = 0.10,
) -> ConcentrationMetrics:
    """Compute cross-market concentration & realized-vol utilization across purged walk-forward folds."""
    pnl_agg: dict[str, float] = {r: 0.0 for r in universe}
    fills_agg: dict[str, int] = {r: 0 for r in universe}
    for fold in wf_res.folds:
        for r in universe:
            pnl_agg[r] += float(fold.pnl_by_root.get(r, 0.0))
            fills_agg[r] += int(fold.fills_by_root.get(r, 0))
    pnl_sorted = {r: round(v, 2) for r, v in sorted(pnl_agg.items(), key=lambda kv: -kv[1])}
    active = [r for r in universe if fills_agg.get(r, 0) > 0 or abs(pnl_agg.get(r, 0.0)) > 1e-6]
    inactive = [r for r in universe if r not in active]

    pos_items = sorted(((r, v) for r, v in pnl_agg.items() if v > 0.0), key=lambda kv: -kv[1])
    pos_total = sum(v for _, v in pos_items)
    if pos_items and pos_total > 1e-9:
        top1_root, top1_pnl = pos_items[0]
        shares = [v / pos_total for _, v in pos_items]
        top1_share = shares[0]
        top2_share = sum(shares[:2])
        hhi = sum(s * s for s in shares)
    else:
        top1_root = next(iter(pnl_sorted), None)
        top1_pnl = pnl_sorted[top1_root] if top1_root else 0.0
        top1_share = 1.0 if active else 0.0
        top2_share = 1.0 if active else 0.0
        hhi = 1.0 if active else 0.0

    vol_util = (full_res.ann_vol_pct / (sigma_target * 100.0)) if sigma_target > 0 else 0.0
    return ConcentrationMetrics(
        active_roots_traded=active,
        inactive_roots=inactive,
        n_active_roots=len(active),
        pnl_by_root=pnl_sorted,
        fills_by_root=fills_agg,
        top1_root=top1_root,
        top1_pnl_usd=round(top1_pnl, 2),
        top1_positive_pnl_share=round(top1_share, 4),
        top2_positive_pnl_share=round(top2_share, 4),
        positive_pnl_hhi=round(hhi, 4),
        realized_ann_vol_pct=full_res.ann_vol_pct,
        vol_utilization_ratio=round(vol_util, 4),
    )


def run_signal_validation_suite(
    bundle: UniverseWarmupBundle,
    base_cfg: BacktestConfig,
    *,
    n_folds: int = 5,
    purge_days: int = 5,
    criteria: ValidationCriteria | None = None,
    lomo_all_roots: bool = False,
    dataset_label: str = "stitched_cme_historical",
    holdout_days: int = 0,
    min_active_roots_for_oos: int = 1,
    trial_registry: TrialRegistry | None = None,
    n_trials: int | None = DEFAULT_MIN_TRIALS_FLOOR,
) -> SignalValidationSuiteResult:
    """Evaluate H5-only, H6-only, and H5+H6 across >=5 purged folds + LOMO against frozen criteria."""
    eff_trials = max(DEFAULT_MIN_TRIALS_FLOOR, int(n_trials)) if n_trials is not None else DEFAULT_MIN_TRIALS_FLOOR
    crit = criteria or ValidationCriteria()
    crit_digest = crit.digest()

    # Isolate direction-book arms cleanly (disable tactical H1/H3/H2b so H3 news trades never
    # masquerade as H5 carry or H6 trend performance).
    tactical_off = ("H1", "H3", "H2b")
    arm_specs: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("H5-only", ("H6", *tactical_off)),
        ("H6-only", ("H5", *tactical_off)),
        ("H5+H6", tactical_off),
    )
    arms: dict[str, SignalArmResult] = {}
    for arm_name, disable_hyps in arm_specs:
        arm_cfg = replace(
            base_cfg,
            label=f"{base_cfg.preset} [{arm_name}]",
            disable_hyps=tuple(dict.fromkeys((*base_cfg.disable_hyps, *disable_hyps))),
        )
        full_res = run_stitched_backtest(bundle, arm_cfg, dataset_label=dataset_label)
        wf_res = run_walk_forward_backtest(
            bundle,
            arm_cfg,
            n_folds=n_folds,
            purge_days=purge_days,
            dataset_label=dataset_label,
            holdout_days=holdout_days,
            min_active_roots_for_oos=min_active_roots_for_oos,
            trial_registry=trial_registry if arm_name == "H5+H6" else None,
            n_trials=eff_trials,
            register_trial=(arm_name == "H5+H6" and trial_registry is not None),
        )
        conc = compute_concentration_metrics(
            full_res, wf_res, universe=base_cfg.active_roots, sigma_target=base_cfg.sigma_target
        )
        arms[arm_name] = SignalArmResult(
            arm=arm_name,
            disable_hyps=disable_hyps,
            h5_carry_active_pct=wf_res.h5_carry_active_pct,
            h5_carry_active=wf_res.h5_carry_active,
            full=full_res,
            walk_forward=wf_res,
            concentration=conc,
        )

    comb = arms["H5+H6"]
    h5_arm = arms["H5-only"]
    h6_arm = arms["H6-only"]

    # Leave-One-Market-Out (LOMO) on H5+H6 across every root that traded (or full universe if requested)
    lomo_targets = list(base_cfg.active_roots) if lomo_all_roots else list(comb.concentration.active_roots_traded)
    lomo_entries: list[LeaveOneMarketOutEntry] = []
    for drop_r in lomo_targets:
        rem_roots = tuple(r for r in base_cfg.active_roots if r != drop_r)
        if not rem_roots:
            continue
        lomo_cfg = replace(
            base_cfg,
            label=f"{base_cfg.preset} [H5+H6 LOMO -{drop_r}]",
            active_roots=rem_roots,
            disable_hyps=tuple(dict.fromkeys((*base_cfg.disable_hyps, *tactical_off))),
        )
        lomo_wf = run_walk_forward_backtest(
            bundle,
            lomo_cfg,
            n_folds=n_folds,
            purge_days=purge_days,
            dataset_label=dataset_label,
            holdout_days=holdout_days,
            min_active_roots_for_oos=min_active_roots_for_oos,
            n_trials=eff_trials,
            register_trial=False,
        )
        lomo_entries.append(
            LeaveOneMarketOutEntry(
                dropped_root=drop_r,
                remaining_roots=list(rem_roots),
                pooled_excess_sharpe=lomo_wf.pooled_excess_sharpe,
                pooled_psr_gt_zero=lomo_wf.pooled_psr_gt_zero,
                mean_fold_excess_sharpe=lomo_wf.mean_excess_sharpe,
                positive_folds=lomo_wf.positive_folds,
                n_folds=lomo_wf.n_folds,
                worst_max_dd_pct=lomo_wf.worst_max_dd_pct,
                total_cost_usd=lomo_wf.total_cost_usd,
                total_fills=lomo_wf.total_fills,
                delta_pooled_sharpe_vs_full=round(
                    lomo_wf.pooled_excess_sharpe - comb.walk_forward.pooled_excess_sharpe, 3
                ),
            )
        )

    # Evaluate frozen pre-agreed acceptance checks
    checks: list[dict[str, Any]] = []
    blockers: list[str] = []
    warnings: list[str] = []

    def _check(name: str, ok: bool, observed: Any, threshold: Any, detail: str) -> None:
        checks.append(
            {"name": name, "passed": bool(ok), "observed": observed, "threshold": threshold, "detail": detail}
        )
        if not ok:
            blockers.append(f"{name}: {detail}")

    wf = comb.walk_forward
    conc = comb.concentration
    min_pos_folds = math.ceil(crit.min_positive_fold_frac * wf.n_folds)

    _check(
        "realistic_costs_enabled",
        (not crit.require_realistic_costs)
        or (base_cfg.edge_cost_gate_enabled and base_cfg.margin_model == "cme" and base_cfg.roll_cost_mult >= 1.0),
        {
            "margin_model": base_cfg.margin_model,
            "edge_cost_gate": base_cfg.edge_cost_gate_enabled,
            "roll_cost_mult": base_cfg.roll_cost_mult,
        },
        {"margin_model": "cme", "edge_cost_gate": True, "roll_cost_mult": ">=1.0"},
        f"margin={base_cfg.margin_model}, edge_gate={base_cfg.edge_cost_gate_enabled}, "
        f"roll_mult={base_cfg.roll_cost_mult}",
    )
    _check(
        "purged_folds_count",
        wf.n_folds >= crit.min_folds and wf.purge_days >= crit.min_purge_days,
        {"n_folds": wf.n_folds, "purge_days": wf.purge_days},
        {"min_folds": crit.min_folds, "min_purge_days": crit.min_purge_days},
        f"folds={wf.n_folds} (min {crit.min_folds}), purge={wf.purge_days}d (min {crit.min_purge_days}d)",
    )
    _check(
        "oos_history_length",
        wf.total_oos_days >= crit.min_oos_days,
        wf.total_oos_days,
        crit.min_oos_days,
        f"total_oos_days={wf.total_oos_days} (min {crit.min_oos_days})",
    )
    if wf.total_oos_days < crit.recommended_oos_days:
        warnings.append(
            f"OOS span is {wf.total_oos_days}d (< {crit.recommended_oos_days}d recommended ~10y licensed archive)"
        )
    _check(
        "licensed_f1_f2_f3_carry_coverage",
        (not crit.require_licensed_carry) or (wf.h5_carry_active_pct >= crit.min_h5_carry_active_pct),
        wf.h5_carry_active_pct,
        crit.min_h5_carry_active_pct,
        f"F2/F3 active carry on {wf.h5_carry_active_pct:.1f}% of OOS bars "
        f"(required >= {crit.min_h5_carry_active_pct:.1f}%)",
    )
    _check(
        "pooled_excess_sharpe",
        wf.pooled_excess_sharpe >= crit.min_pooled_excess_sharpe,
        wf.pooled_excess_sharpe,
        crit.min_pooled_excess_sharpe,
        f"H5+H6 pooled Excess Sharpe={wf.pooled_excess_sharpe:+.3f} (required >= {crit.min_pooled_excess_sharpe:+.2f})",
    )
    _check(
        "pooled_psr_significance",
        wf.pooled_psr_gt_zero >= crit.min_pooled_psr,
        wf.pooled_psr_gt_zero,
        crit.min_pooled_psr,
        f"H5+H6 pooled PSR={wf.pooled_psr_gt_zero:.3f} (required >= {crit.min_pooled_psr:.2f})",
    )
    _check(
        "mean_fold_excess_sharpe",
        wf.mean_excess_sharpe >= crit.min_mean_fold_excess_sharpe,
        wf.mean_excess_sharpe,
        crit.min_mean_fold_excess_sharpe,
        f"H5+H6 mean fold Excess Sharpe={wf.mean_excess_sharpe:+.3f} "
        f"(required >= {crit.min_mean_fold_excess_sharpe:+.2f})",
    )
    _check(
        "positive_fold_consistency",
        wf.positive_folds >= min_pos_folds,
        f"{wf.positive_folds}/{wf.n_folds}",
        f">={min_pos_folds}/{wf.n_folds}",
        f"{wf.positive_folds}/{wf.n_folds} positive folds (required >= {min_pos_folds}/{wf.n_folds})",
    )
    _check(
        "risk_drawdown_and_breaker",
        (
            wf.worst_max_dd_pct >= crit.max_worst_fold_dd_pct
            and comb.full.max_dd_pct >= crit.max_full_dd_pct
            and ((not crit.forbid_breaker_lock) or (not comb.full.locked and all(not f.locked for f in wf.folds)))
        ),
        {
            "worst_fold_dd_pct": wf.worst_max_dd_pct,
            "full_max_dd_pct": comb.full.max_dd_pct,
            "any_locked": comb.full.locked or any(f.locked for f in wf.folds),
        },
        {
            "worst_fold_dd_pct": f">={crit.max_worst_fold_dd_pct}%",
            "full_max_dd_pct": f">={crit.max_full_dd_pct}%",
            "any_locked": False,
        },
        f"worst_fold_dd={wf.worst_max_dd_pct:+.2f}%, full_dd={comb.full.max_dd_pct:+.2f}%, locked={comb.full.locked}",
    )
    _check(
        "market_breadth_active_roots",
        conc.n_active_roots >= crit.min_active_roots,
        {"n_active_roots": conc.n_active_roots, "active": conc.active_roots_traded},
        crit.min_active_roots,
        f"traded {conc.n_active_roots}/{len(base_cfg.active_roots)} markets {conc.active_roots_traded} "
        f"(required >= {crit.min_active_roots})",
    )
    _check(
        "top1_market_concentration",
        conc.top1_positive_pnl_share <= crit.max_top1_positive_pnl_share,
        {"top1_root": conc.top1_root, "share": conc.top1_positive_pnl_share, "hhi": conc.positive_pnl_hhi},
        crit.max_top1_positive_pnl_share,
        f"top-1 market ({conc.top1_root}) contributes {conc.top1_positive_pnl_share * 100:.1f}% of positive PnL "
        f"(HHI={conc.positive_pnl_hhi:.3f}, max allowed {crit.max_top1_positive_pnl_share * 100:.0f}%)",
    )
    if lomo_entries:
        worst_lomo = min(lomo_entries, key=lambda e: e.pooled_excess_sharpe)
        top1_lomo = next((e for e in lomo_entries if e.dropped_root == conc.top1_root), worst_lomo)
        _check(
            "lomo_drop_top1_survival",
            (
                worst_lomo.pooled_excess_sharpe >= crit.min_lomo_worst_pooled_sharpe
                and top1_lomo.pooled_excess_sharpe >= crit.min_lomo_drop_top1_sharpe
            ),
            {
                "drop_top1_root": top1_lomo.dropped_root,
                "drop_top1_pooled_sharpe": top1_lomo.pooled_excess_sharpe,
                "worst_lomo_root": worst_lomo.dropped_root,
                "worst_lomo_pooled_sharpe": worst_lomo.pooled_excess_sharpe,
            },
            {
                "min_drop_top1_sharpe": crit.min_lomo_drop_top1_sharpe,
                "min_worst_lomo_sharpe": crit.min_lomo_worst_pooled_sharpe,
            },
            f"dropping top-1 ({top1_lomo.dropped_root}) -> pooled ExSh={top1_lomo.pooled_excess_sharpe:+.3f} "
            f"(required >= {crit.min_lomo_drop_top1_sharpe:+.2f}); worst LOMO (-{worst_lomo.dropped_root})="
            f"{worst_lomo.pooled_excess_sharpe:+.3f}",
        )
    else:
        _check(
            "lomo_drop_top1_survival",
            False,
            "no_active_roots_for_lomo",
            crit.min_lomo_drop_top1_sharpe,
            "No active traded roots available to run Leave-One-Market-Out robustness check",
        )

    best_single = max(h5_arm.walk_forward.pooled_excess_sharpe, h6_arm.walk_forward.pooled_excess_sharpe)
    both_pos = (
        h5_arm.walk_forward.pooled_excess_sharpe > 0.0 and h6_arm.walk_forward.pooled_excess_sharpe > 0.0
    )
    comb_competitive = wf.pooled_excess_sharpe >= best_single - crit.max_combined_sharpe_drag_vs_best_arm
    _check(
        "signal_arms_h5_h6_synergy",
        ((not crit.require_h5_and_h6_positive) or (both_pos and comb_competitive)),
        {
            "H5_only_pooled_sharpe": h5_arm.walk_forward.pooled_excess_sharpe,
            "H6_only_pooled_sharpe": h6_arm.walk_forward.pooled_excess_sharpe,
            "H5_plus_H6_pooled_sharpe": wf.pooled_excess_sharpe,
        },
        {
            "both_positive": True,
            "combined_vs_best_arm": f">=-{crit.max_combined_sharpe_drag_vs_best_arm:.2f}",
        },
        f"H5-only={h5_arm.walk_forward.pooled_excess_sharpe:+.3f}, "
        f"H6-only={h6_arm.walk_forward.pooled_excess_sharpe:+.3f}, "
        f"H5+H6={wf.pooled_excess_sharpe:+.3f}",
    )

    return SignalValidationSuiteResult(
        dataset=dataset_label,
        preset=base_cfg.preset,
        margin_model=base_cfg.margin_model,
        starting_equity=base_cfg.starting_equity,
        fractional=base_cfg.fractional,
        n_folds=n_folds,
        purge_days=purge_days,
        criteria=crit,
        criteria_digest=crit_digest,
        arms=arms,
        lomo=lomo_entries,
        passed=not blockers,
        checks=checks,
        blockers=blockers,
        warnings=warnings,
    )


def run_trim_ablation(
    bundle: UniverseWarmupBundle,
    base_cfg: BacktestConfig,
    *,
    dataset_label: str = "stitched_cme_historical",
) -> dict[str, Any]:
    """Controlled A/B test of overlay trims (H2a/H2a-S/H4a) vs no-trim book & no-trim twin.

    Only keeps trims if they beat the identical no-trim book on excess Sharpe or CVaR tail risk
    without degrading net return.
    """
    full_res = run_stitched_backtest(
        bundle,
        replace(base_cfg, label=f"{base_cfg.label} [trims ON]"),
        dataset_label=dataset_label,
    )
    no_trim_hyps = tuple(dict.fromkeys((*base_cfg.disable_hyps, "H2a", "H2a-S", "H4a")))
    notrim_res = run_stitched_backtest(
        bundle,
        replace(base_cfg, label=f"{base_cfg.label} [trims OFF]", disable_hyps=no_trim_hyps),
        dataset_label=dataset_label,
    )
    delta_ret = round(full_res.total_ret_pct - notrim_res.total_ret_pct, 3)
    delta_sh = round(full_res.excess_sharpe_vs_tbill - notrim_res.excess_sharpe_vs_tbill, 3)
    delta_cvar = round(full_res.cvar_95_pct - notrim_res.cvar_95_pct, 4)  # <= 0 means trims reduced tail loss
    trims_helped = (delta_ret > 0.0 and delta_sh >= -0.02) or (delta_cvar < -0.005 and delta_sh >= 0.0)
    return {
        "dataset": dataset_label,
        "full": full_res.as_dict(),
        "no_trim": notrim_res.as_dict(),
        "delta_return_pct": delta_ret,
        "delta_excess_sharpe": delta_sh,
        "delta_cvar_95_pct": delta_cvar,
        "twin_trim_ablation_pct": full_res.trim_ablation_pct,
        "keep_trims": trims_helped,
        "recommendation": (
            "KEEP small trims (beat no-trim A/B)"
            if trims_helped
            else "DISABLE or keep research-only (did not beat no-trim A/B)"
        ),
    }


def calibrate_fear_layer_oos(
    bundle: UniverseWarmupBundle,
    base_cfg: BacktestConfig,
    *,
    dataset_label: str = "stitched_cme_historical",
    kappas: Sequence[float] = (0.15, 0.25, 0.35, 0.50, 0.75),
    floors: Sequence[float] = (0.25, 0.35, 0.50),
    n_folds: int = 5,
    purge_days: int = 5,
) -> dict[str, Any]:
    """Out-of-sample calibration of ``M_fear(kappa, floor)`` with a CVaR tail-risk promotion criterion.

    Evaluates each ``(kappa, floor)`` on purged walk-forward OOS folds plus the full OOS span and
    scores candidates with a tail-risk-first loss function:
        ``loss = 10 * cvar_95_pct + 1.5 * |wf_worst_max_dd_pct| - 0.50 * wf_pooled_excess_sharpe``
    Promotion requires BOTH positive CVaR tail-risk reduction vs ``no_fear_twin`` (``cvar_pass=True``)
    and non-degraded OOS drawdown.
    """
    rows: list[dict[str, Any]] = []
    for k in kappas:
        for fl in floors:
            cand_cfg = replace(
                base_cfg,
                label=f"{base_cfg.preset} [k={k:.2f},fl={fl:.2f}]",
                fear_kappa=float(k),
                fear_floor=float(fl),
            )
            full_r = run_stitched_backtest(bundle, cand_cfg, dataset_label=dataset_label)
            wf_r = run_walk_forward_backtest(
                bundle, cand_cfg, n_folds=n_folds, purge_days=purge_days, dataset_label=dataset_label
            )
            cvar_pass = full_r.fear_cvar_reduction_pct >= 0.0
            loss = (
                full_r.cvar_95_pct * 10.0
                + abs(wf_r.worst_max_dd_pct) * 1.5
                - wf_r.pooled_excess_sharpe * 0.50
            )
            rows.append(
                {
                    "fear_kappa": round(float(k), 3),
                    "fear_floor": round(float(fl), 3),
                    "cvar_95_pct": full_r.cvar_95_pct,
                    "no_fear_cvar_95_pct": full_r.no_fear_cvar_95_pct,
                    "fear_cvar_reduction_pct": full_r.fear_cvar_reduction_pct,
                    "cvar_pass": cvar_pass,
                    "full_excess_sharpe": full_r.excess_sharpe_vs_tbill,
                    "wf_pooled_excess_sharpe": wf_r.pooled_excess_sharpe,
                    "wf_median_excess_sharpe": wf_r.median_excess_sharpe,
                    "wf_positive_folds": wf_r.positive_folds,
                    "wf_worst_max_dd_pct": wf_r.worst_max_dd_pct,
                    "fear_ablation_pct": full_r.fear_ablation_pct,
                    "vol_utilization_ratio": full_r.vol_utilization_ratio,
                    "loss": round(loss, 4),
                }
            )

    passing = [r for r in rows if r["cvar_pass"]]
    ranked = sorted(passing or rows, key=lambda r: r["loss"])
    best = ranked[0] if ranked else None
    return {
        "dataset": dataset_label,
        "criterion": "min(10*CVaR95_pct + 1.5*|WorstFoldDD_pct| - 0.5*PooledWFExSharpe) subject to CVaR_reduction >= 0",
        "n_folds": n_folds,
        "purge_days": purge_days,
        "candidates": sorted(rows, key=lambda r: r["loss"]),
        "recommended": best,
        "any_cvar_pass": bool(passing),
    }


def run_prereg_bc_comparison(
    bundle: UniverseWarmupBundle,
    base_cfg: BacktestConfig,
    *,
    n_folds: int = 4,
    purge_days: int = 5,
    holdout_days: int = 756,
    min_active_roots_for_oos: int = 4,
    dataset_label: str = "stitched_cme_historical",
    trial_registry: TrialRegistry | None = None,
    n_trials: int | None = DEFAULT_MIN_TRIALS_FLOOR,
    register_variants: bool = True,
) -> dict[str, Any]:
    """Run the frozen pre-registration 4-arm comparison (Base, B1, C1, B1+C1) + H5/H6 reference arms.

    Evaluates strictly on pre-holdout walk-forward folds (``holdout_days`` reserved untouched).
    Applies the frozen pass/kill criteria from ``docs/PREREGISTRATION_G_B1_C1.md`` verbatim:
      * B1 passes iff pooled ExSh >= H5-only + 0.30 AND grains (ZC/ZS/ZW) are no longer the dominant loss source
        (and ZC's per-fill net loss actually improved rather than merely trading fewer lots at the same loss/fill).
      * C1 passes iff pooled ExSh >= H6-only + 0.30 AND total fills <= H6-only fills.
      * B1+C1 continues to one-shot holdout iff pooled ExSh >= 0.00 on pre-holdout folds.
    """
    base_dis = tuple(dict.fromkeys((*base_cfg.disable_hyps, "H1", "H3", "H2b")))
    h5_only_dis = tuple(dict.fromkeys(("H6", *base_dis)))
    h6_only_dis = tuple(dict.fromkeys(("H5", *base_dis)))

    arm_specs: list[tuple[str, BacktestConfig, bool]] = [
        (
            "H5-only",
            replace(base_cfg, label=f"{base_cfg.preset} [H5-only]", disable_hyps=h5_only_dis, direction_variant="base"),
            False,
        ),
        (
            "H6-only",
            replace(base_cfg, label=f"{base_cfg.preset} [H6-only]", disable_hyps=h6_only_dis, direction_variant="base"),
            False,
        ),
        (
            "Base",
            replace(base_cfg, label=f"{base_cfg.preset} [Base H5+H6]", disable_hyps=base_dis, direction_variant="base"),
            False,
        ),
        (
            "B1",
            replace(base_cfg, label=f"{base_cfg.preset} [B1 carry]", disable_hyps=base_dis, direction_variant="B1"),
            register_variants,
        ),
        (
            "C1",
            replace(base_cfg, label=f"{base_cfg.preset} [C1 trend]", disable_hyps=base_dis, direction_variant="C1"),
            register_variants,
        ),
        (
            "B1+C1",
            replace(
                base_cfg,
                label=f"{base_cfg.preset} [B1+C1 risk-parity]",
                disable_hyps=base_dis,
                direction_variant="B1+C1",
            ),
            register_variants,
        ),
    ]

    eff_trials = max(DEFAULT_MIN_TRIALS_FLOOR, int(n_trials)) if n_trials is not None else DEFAULT_MIN_TRIALS_FLOOR
    arms_out: dict[str, dict[str, Any]] = {}
    wf_map: dict[str, WalkForwardResult] = {}
    for name, cfg_arm, reg_flag in arm_specs:
        wf = run_walk_forward_backtest(
            bundle,
            cfg_arm,
            n_folds=n_folds,
            purge_days=purge_days,
            dataset_label=dataset_label,
            holdout_days=holdout_days,
            min_active_roots_for_oos=min_active_roots_for_oos,
            trial_registry=trial_registry if reg_flag else None,
            n_trials=eff_trials,
            register_trial=reg_flag,
        )
        wf_map[name] = wf
        by_root = wf.attribution.get("by_root", {})
        grains = ("ZC", "ZS", "ZW")
        grain_net = round(sum(float(by_root.get(r, {}).get("net_pnl_usd", 0.0)) for r in grains), 2)
        grain_gross = round(sum(float(by_root.get(r, {}).get("gross_pnl_usd", 0.0)) for r in grains), 2)
        grain_fills = sum(int(by_root.get(r, {}).get("fills", 0)) for r in grains)
        total_neg = sum(min(0.0, float(v.get("net_pnl_usd", 0.0))) for v in by_root.values())
        grain_neg = sum(min(0.0, float(by_root.get(r, {}).get("net_pnl_usd", 0.0))) for r in grains)
        grain_loss_share = round((grain_neg / total_neg) if total_neg < -1e-9 else 0.0, 4)
        zc_info = by_root.get("ZC", {})
        zc_fills = int(zc_info.get("fills", 0))
        zc_net = float(zc_info.get("net_pnl_usd", 0.0))
        zc_pnl_per_fill = round(zc_net / zc_fills, 2) if zc_fills > 0 else 0.0
        arms_out[name] = {
            "walk_forward": wf.as_dict(),
            "diagnostics": {
                "grain_net_pnl_usd": grain_net,
                "grain_gross_pnl_usd": grain_gross,
                "grain_fills": grain_fills,
                "grain_loss_share_of_losers": grain_loss_share,
                "zc_fills": zc_fills,
                "zc_net_pnl_usd": round(zc_net, 2),
                "zc_net_pnl_per_fill": zc_pnl_per_fill,
            },
        }

    wf_h5, wf_h6 = wf_map["H5-only"], wf_map["H6-only"]
    wf_base, wf_b1, wf_c1, wf_bc = wf_map["Base"], wf_map["B1"], wf_map["C1"], wf_map["B1+C1"]

    b1_exsh_delta = round(wf_b1.pooled_excess_sharpe - wf_h5.pooled_excess_sharpe, 3)
    b1_margin_ok = b1_exsh_delta >= 0.30
    b1_diag = arms_out["B1"]["diagnostics"]
    h5_diag = arms_out["H5-only"]["diagnostics"]
    b1_grains_not_dominant = (b1_diag["grain_net_pnl_usd"] >= 0.0) or (
        b1_diag["grain_loss_share_of_losers"] < 0.50
    )
    b1_not_zc_volume_trick = (
        b1_diag["zc_net_pnl_usd"] >= 0.0
        or (b1_diag["zc_fills"] > 0 and b1_diag["zc_net_pnl_per_fill"] > h5_diag["zc_net_pnl_per_fill"] + 5.0)
        or (b1_diag["zc_fills"] == 0 and b1_diag["grain_net_pnl_usd"] >= 0.0)
    )
    b1_pass = bool(b1_margin_ok and b1_grains_not_dominant and b1_not_zc_volume_trick)

    c1_exsh_delta = round(wf_c1.pooled_excess_sharpe - wf_h6.pooled_excess_sharpe, 3)
    c1_margin_ok = c1_exsh_delta >= 0.30
    c1_turnover_ok = wf_c1.total_fills <= wf_h6.total_fills
    c1_pass = bool(c1_margin_ok and c1_turnover_ok)

    bc_pre_holdout_positive = wf_bc.pooled_excess_sharpe >= 0.0
    open_holdout_authorized = bool(bc_pre_holdout_positive)

    verdict = {
        "B1_delta_vs_H5_exsh": b1_exsh_delta,
        "B1_margin_ge_030": b1_margin_ok,
        "B1_grains_not_dominant_loss": b1_grains_not_dominant,
        "B1_not_zc_volume_trick": b1_not_zc_volume_trick,
        "B1_pass": b1_pass,
        "kill_B": not b1_pass,
        "C1_delta_vs_H6_exsh": c1_exsh_delta,
        "C1_margin_ge_030": c1_margin_ok,
        "C1_fills": wf_c1.total_fills,
        "H6_fills": wf_h6.total_fills,
        "C1_turnover_le_H6": c1_turnover_ok,
        "C1_pass": c1_pass,
        "kill_C": not c1_pass,
        "Base_pooled_exsh": wf_base.pooled_excess_sharpe,
        "B1_plus_C1_pooled_exsh": wf_bc.pooled_excess_sharpe,
        "B1_plus_C1_delta_vs_Base_exsh": round(wf_bc.pooled_excess_sharpe - wf_base.pooled_excess_sharpe, 3),
        "B1_plus_C1_pre_holdout_ge_zero": bc_pre_holdout_positive,
        "open_holdout_authorized": open_holdout_authorized,
        "pivot_to_option_a_breadth": not open_holdout_authorized,
        "holdout_window_reserved": wf_bc.holdout_window,
    }
    return {
        "prereg_doc": "docs/PREREGISTRATION_G_B1_C1.md",
        "dataset": dataset_label,
        "preset": base_cfg.preset,
        "margin_model": base_cfg.margin_model,
        "starting_equity": base_cfg.starting_equity,
        "fractional": base_cfg.fractional,
        "next_open_fills": base_cfg.next_open_fills,
        "n_folds": n_folds,
        "purge_days": purge_days,
        "holdout_days_reserved": holdout_days,
        "min_active_roots_for_oos": min_active_roots_for_oos,
        "arms": arms_out,
        "verdict": verdict,
    }


def run_multi_asset_validation(
    bundle: UniverseWarmupBundle,
    base_cfg: BacktestConfig,
    *,
    n_folds: int = 5,
    purge_days: int = 5,
    holdout_days: int = 756,
    min_active_roots_for_oos: int = 4,
    dataset_label: str = "licensed_multi_asset_cme31",
    trial_registry: TrialRegistry | None = None,
    n_trials: int | None = DEFAULT_MIN_TRIALS_FLOOR,
    register_arms: bool = False,
) -> dict[str, Any]:
    """Option A pre-registered multi-asset breadth evaluation under Step G machinery.

    Evaluates three nested arms strictly on pre-holdout folds (leaving the tail ``holdout_days``
    unopened unless pre-holdout gates clear):
      * ``Arm_A_commodities17``: 17 physical commodities (carry + trend)
      * ``Arm_B_financials14``: 14 financial futures (equities/FX/rates, trend-only)
      * ``Arm_C_cme31``: full 31-market CME Group multi-asset book
    """
    eff_trials = max(DEFAULT_MIN_TRIALS_FLOOR, int(n_trials)) if n_trials is not None else DEFAULT_MIN_TRIALS_FLOOR
    available = {r for r, bars in bundle.bars_by_root.items() if bars and r in SPECS}
    tactical_off = ("H1", "H3", "H2b")
    base_dis = tuple(dict.fromkeys((*base_cfg.disable_hyps, *tactical_off)))
    arm_defs: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
        (
            "Arm_A_commodities17",
            tuple(r for r in COMMODITY_17_ROOTS if r in available),
            base_dis,
        ),
        (
            "Arm_B_financials14",
            tuple(r for r in FINANCIAL_14_ROOTS if r in available),
            tuple(dict.fromkeys((*base_dis, "H5"))),
        ),
        (
            "Arm_C_cme31",
            tuple(r for r in CME_31_ROOTS if r in available),
            base_dis,
        ),
    ]

    arms_out: dict[str, dict[str, Any]] = {}
    for arm_name, roots_arm, dis_hyps in arm_defs:
        if not roots_arm:
            arms_out[arm_name] = {"skipped": True, "reason": "no_bars_in_bundle", "roots": []}
            continue
        cfg_arm = replace(
            base_cfg,
            label=f"{base_cfg.preset} [{arm_name}]",
            active_roots=roots_arm,
            disable_hyps=dis_hyps,
        )
        wf = run_walk_forward_backtest(
            bundle,
            cfg_arm,
            n_folds=n_folds,
            purge_days=purge_days,
            dataset_label=dataset_label,
            holdout_days=holdout_days,
            min_active_roots_for_oos=min(min_active_roots_for_oos, len(roots_arm)),
            trial_registry=trial_registry if register_arms else None,
            n_trials=eff_trials,
            register_trial=register_arms,
        )
        by_root = wf.attribution.get("by_root", {})
        by_sector: dict[str, dict[str, Any]] = {}
        for r in roots_arm:
            sec = SPECS[r].sector
            entry = by_sector.setdefault(sec, {"gross_pnl_usd": 0.0, "net_pnl_usd": 0.0, "cost_usd": 0.0, "fills": 0})
            ri = by_root.get(r, {})
            entry["gross_pnl_usd"] = round(entry["gross_pnl_usd"] + float(ri.get("gross_pnl_usd", 0.0)), 2)
            entry["net_pnl_usd"] = round(entry["net_pnl_usd"] + float(ri.get("net_pnl_usd", 0.0)), 2)
            entry["cost_usd"] = round(entry["cost_usd"] + float(ri.get("cost_usd", 0.0)), 2)
            entry["fills"] += int(ri.get("fills", 0))
        active_traded = [
            r for r in roots_arm if int(by_root.get(r, {}).get("fills", 0)) > 0
        ]
        arms_out[arm_name] = {
            "skipped": False,
            "roots": list(roots_arm),
            "n_roots": len(roots_arm),
            "n_active_traded": len(active_traded),
            "by_sector": by_sector,
            "walk_forward": wf.as_dict(),
        }

    arm_c = arms_out.get("Arm_C_cme31", {})
    arm_c_wf = arm_c.get("walk_forward") or {}
    c_exsh = float(arm_c_wf.get("pooled_excess_sharpe", 0.0)) if not arm_c.get("skipped") else None
    c_psr = float(arm_c_wf.get("pooled_psr_gt_zero", 0.0)) if not arm_c.get("skipped") else None
    return {
        "option": "A_multi_asset_breadth",
        "dataset": dataset_label,
        "preset": base_cfg.preset,
        "margin_model": base_cfg.margin_model,
        "starting_equity": base_cfg.starting_equity,
        "fractional": base_cfg.fractional,
        "next_open_fills": base_cfg.next_open_fills,
        "direction_variant": base_cfg.direction_variant,
        "n_folds": n_folds,
        "purge_days": purge_days,
        "holdout_days_reserved": holdout_days,
        "arms": arms_out,
        "verdict": {
            "Arm_C_cme31_pooled_exsh": c_exsh,
            "Arm_C_cme31_pooled_psr": c_psr,
            "pre_holdout_positive": (c_exsh is not None and c_exsh >= 0.0),
            "holdout_window_reserved": arm_c_wf.get("holdout_window", ""),
        },
    }

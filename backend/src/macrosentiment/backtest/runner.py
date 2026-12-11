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

import math
import sqlite3
import statistics
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from statistics import NormalDist
from typing import Any

from macrosentiment.config import STRATEGY_PROFILES, Settings
from macrosentiment.core.commodity import ET, SPECS, UNIVERSE_ORDER
from macrosentiment.core.features import CommodityBar
from macrosentiment.core.oos_gate import OOSGateReport, evaluate_oos_gate
from macrosentiment.core.regime import Regime, RegimeMachine, RegimeParams, quantile_remap_params
from macrosentiment.core.risk import REGIME_MULTIPLIER
from macrosentiment.core.sentiment_gate import evaluate_sentiment
from macrosentiment.data.commodities_feed import UniverseWarmupBundle
from macrosentiment.engine import Engine, Hub
from macrosentiment.sentinel.challenger import _params as _sentinel_params
from macrosentiment.sentinel.challenger import replay_book
from macrosentiment.store import Store

_NORM = NormalDist()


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


def _sharpe_and_psr(daily_excess_rets: Sequence[float]) -> tuple[float, float]:
    """Annualised Sharpe on daily excess returns + Probabilistic Sharpe Ratio P(SR > 0)."""
    n = len(daily_excess_rets)
    if n < 5:
        return 0.0, 0.5
    mu = statistics.fmean(daily_excess_rets)
    sd = statistics.stdev(daily_excess_rets)
    if sd <= 1e-12:
        return 0.0, 0.5
    sr_daily = mu / sd
    sr_ann = sr_daily * math.sqrt(252.0)
    # Bailey & López de Prado (2012) PSR accounting for sample skewness & excess kurtosis
    m3 = statistics.fmean((r - mu) ** 3 for r in daily_excess_rets) / (sd**3)
    m4 = statistics.fmean((r - mu) ** 4 for r in daily_excess_rets) / (sd**4)
    denom_sq = max(1e-9, 1.0 - m3 * sr_daily + ((m4 - 1.0) / 4.0) * (sr_daily**2))
    z = sr_daily * math.sqrt(n - 1) / math.sqrt(denom_sq)
    return sr_ann, _NORM.cdf(z)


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
    calmar = (cagr / abs(max_dd)) if abs(max_dd) > 1e-9 else 0.0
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


def _daily_bars_by_root(bundle: UniverseWarmupBundle, min_settle_check: int = 60) -> dict[str, list[CommodityBar]]:
    out: dict[str, list[CommodityBar]] = {}
    for root in UNIVERSE_ORDER:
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
                prefer_micro=True,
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
                require_oos_gate_for_live=False,
            )
            store = Store(settings.db_path)
            eng = Engine(settings, store, hub=Hub())
            eng.broker.roll_cost_mult = max(0.0, float(cfg.roll_cost_mult))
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

            daily_map = _daily_bars_by_root(bundle, min_settle_check=cfg.cal_days)
            oos_by_day: dict[date, dict[str, CommodityBar]] = {}
            carry_bars_active = 0
            carry_bars_total = 0

            for root in UNIVERSE_ORDER:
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

                ft_hist = list(slot.features.f_tilde_history)
                fr_hist = list(slot.features.f_raw_history)
                fv_hist = list(slot.features.f_vel_history)
                gt_hist = list(slot.features.g_tilde_history)
                nz = next((i for i, v in enumerate(ft_hist) if abs(v) > 1e-9), len(ft_hist))
                base_p = RegimeParams()
                remapped = replace(
                    quantile_remap_params(
                        ft_hist[nz:],
                        fr_hist[nz:],
                        fv_hist[nz:],
                        gt_hist[nz:],
                        base=base_p,
                        min_obs=120,
                    ),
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

                slot.regime = RegimeMachine(remapped, start=oos_bars[0].ts, initial_state=Regime.CALM)
                for b in oos_bars:
                    carry_bars_total += 1
                    if abs(b.f2 - b.f1) > 1e-6 or abs(b.f3 - b.f1) > 1e-6:
                        carry_bars_active += 1
                    oos_by_day.setdefault(b.ts.astimezone(ET).date(), {})[root] = b

            sorted_days = sorted(oos_by_day)
            daily_eq: list[tuple[datetime, float]] = []
            h56_daily_ex: list[float] = []
            h3_daily_ex: list[float] = []
            prev_h56_cum = 0.0
            prev_h3_cum = 0.0
            prev_eq = cfg.starting_equity
            fills_seen = 0
            cum_realized_by_sleeve: dict[str, float] = {"H5+H6": 0.0, "H3": 0.0, "other": 0.0}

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

            for d_key in sorted_days:
                day_slice = {r: [b] for r, b in oos_by_day[d_key].items()}
                neg_roots_today = [r for r, bl in day_slice.items() if bl[0].close <= 0.0]
                negative_bars_processed += len(neg_roots_today)
                eng.step_bars(day_slice, broadcast=False, commit=False)

                for nr in neg_roots_today:
                    if abs(eng.slots[nr].target_contracts) > 1e-9:
                        nonzero_targets_during_negative += 1

                eq = eng.broker.equity()
                if not math.isfinite(eq):
                    all_outputs_finite = False
                if eng.market_time is not None:
                    daily_eq.append((eng.market_time, eq))

                for fl in eng.broker.fills[fills_seen:]:
                    net_f = fl.realized_pnl - fl.commission
                    if fl.sleeve == "direction" or fl.hypothesis in ("H5+H6", "H5", "H6"):
                        cum_realized_by_sleeve["H5+H6"] += net_f
                    elif fl.hypothesis == "H3":
                        cum_realized_by_sleeve["H3"] += net_f
                    else:
                        cum_realized_by_sleeve["other"] += net_f
                fills_seen = len(eng.broker.fills)

                unrl_h56 = sum(
                    p.unrealized_pnl
                    for p in eng.broker.positions.values()
                    if p.sleeve == "direction" or p.hypothesis in ("H5+H6", "H5", "H6")
                )
                unrl_h3 = sum(p.unrealized_pnl for p in eng.broker.positions.values() if p.hypothesis == "H3")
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

            pnl_by_root: dict[str, float] = {r: 0.0 for r in UNIVERSE_ORDER}
            for fl in eng.broker.fills:
                pnl_by_root[fl.root] = pnl_by_root.get(fl.root, 0.0) + fl.realized_pnl - fl.commission
            for pos in eng.broker.positions.values():
                pnl_by_root[pos.root] = pnl_by_root.get(pos.root, 0.0) + pos.unrealized_pnl
            pnl_by_root = {r: round(v, 2) for r, v in sorted(pnl_by_root.items(), key=lambda kv: -kv[1])}

            pnl_by_sleeve = {
                "H5+H6": round(prev_h56_cum, 2),
                "H3": round(prev_h3_cum, 2),
                "other": round(cum_realized_by_sleeve["other"], 2),
            }

            h56_sharpe, _ = _sharpe_and_psr(h56_daily_ex)
            h3_sharpe, _ = _sharpe_and_psr(h3_daily_ex)
            h56_ex_ret_pct = (prev_h56_cum / cfg.starting_equity) * 100.0
            h3_ex_ret_pct = (prev_h3_cum / cfg.starting_equity) * 100.0

            h56_trades = sum(1 for fl in eng.broker.fills if fl.sleeve == "direction")
            h3_trades = sum(1 for t in eng.broker.closed_trades if t.hypothesis == "H3")
            stop_exits = sum(1 for t in eng.broker.closed_trades if "stop" in t.exit_reason)

            # De-duplicated explicit execution costs: non-roll commissions + roll costs + non-roll fill slippage
            roll_comm = sum(fl.commission for fl in eng.broker.fills if fl.hypothesis == "ROLL")
            fill_slip_usd = sum(
                abs(fl.qty) * fl.slippage_pts * SPECS[fl.root].exec_point_value(True)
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
            daily_ex_rets = [
                (eq_vals[i] / eq_vals[i - 1] - 1.0) - rf_daily
                for i in range(1, len(eq_vals))
                if eq_vals[i - 1] > 0
            ]

            tot_reg = max(1, sum(regime_counts.values()))
            reg_pct = {k: round(v / tot_reg * 100.0, 1) for k, v in regime_counts.items()}
            oos_win = f"{sorted_days[0]} -> {sorted_days[-1]}" if sorted_days else "empty"
            carry_pct = round((carry_bars_active / carry_bars_total * 100.0), 1) if carry_bars_total > 0 else 0.0
            carry_active = carry_pct >= 80.0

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
            }
            return res, daily_ex_rets, trace
    finally:
        REGIME_MULTIPLIER[Regime.ANXIETY] = orig_anx


def run_stitched_backtest(
    bundle: UniverseWarmupBundle,
    cfg: BacktestConfig,
    *,
    dataset_label: str = "stitched_cme_historical",
) -> BacktestResult:
    """Run a strict zero-lookahead stitched historical backtest on ``bundle``."""
    res, _, _ = _run_window(bundle, cfg, dataset_label=dataset_label)
    return res


def run_walk_forward_backtest(
    bundle: UniverseWarmupBundle,
    cfg: BacktestConfig,
    *,
    n_folds: int = 5,
    purge_days: int = 5,
    dataset_label: str = "stitched_cme_historical",
) -> WalkForwardResult:
    """Purged expanding-window walk-forward CV across ``n_folds`` (default >= 5) non-overlapping OOS folds.

    Each fold calibrates regime quantile thresholds strictly on data ending ``purge_days`` sessions before
    the test fold starts, advances causal feature buffers across the purge gap without trading, and starts
    fresh at ``cfg.starting_equity`` so fold-level Excess Sharpe, exposure, costs, and drawdowns are clean.
    """
    if n_folds < 2:
        raise ValueError("n_folds must be >= 2")
    purge = max(0, int(purge_days))
    daily_map = _daily_bars_by_root(bundle, min_settle_check=cfg.cal_days)
    all_dates = sorted({b.ts.astimezone(ET).date() for bars in daily_map.values() for b in bars})
    min_train = max(60, cfg.cal_days)
    oos_start_idx = min_train + purge
    if len(all_dates) <= oos_start_idx + n_folds * 10:
        raise ValueError(
            f"insufficient history ({len(all_dates)} sessions) for {n_folds} purged folds "
            f"(min_train={min_train}, purge={purge})"
        )

    oos_dates = all_dates[oos_start_idx:]
    fold_len = len(oos_dates) // n_folds
    folds: list[FoldResult] = []
    pooled_ex: list[float] = []
    any_carry_active = False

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
        res, daily_ex, _ = _run_window(
            bundle,
            fold_cfg,
            dataset_label=dataset_label,
            train_end_date=train_e_date,
            oos_start_date=oos_s_date,
            oos_end_date=oos_e_date,
        )
        any_carry_active = any_carry_active or res.h5_carry_active
        pooled_ex.extend(daily_ex)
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
            )
        )

    sharpes = [f.excess_sharpe for f in folds]
    pooled_sr, pooled_psr = _sharpe_and_psr(pooled_ex)
    eff_anx = REGIME_MULTIPLIER[Regime.ANXIETY] if cfg.anxiety_mult is None else float(cfg.anxiety_mult)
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
        total_oos_days=sum(f.oos_days for f in folds),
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
        worst_max_dd_pct=round(min(f.max_dd_pct for f in folds), 2),
        mean_avg_gross_x=round(statistics.fmean(f.avg_gross_x for f in folds), 3),
        peak_max_gross_x=round(max(f.max_gross_x for f in folds), 2),
        total_fees=round(sum(f.fees for f in folds), 2),
        total_roll_costs=round(sum(f.roll_costs for f in folds), 2),
        total_cost_usd=round(sum(f.total_cost_usd for f in folds), 2),
        total_fills=sum(f.fills for f in folds),
        h5_carry_active=any_carry_active,
        folds=folds,
    )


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
            prefer_micro=True,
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

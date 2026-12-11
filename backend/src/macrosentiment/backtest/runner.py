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
from datetime import datetime
from pathlib import Path
from statistics import NormalDist
from typing import Any

from macrosentiment.config import STRATEGY_PROFILES, Settings
from macrosentiment.core.commodity import ET, UNIVERSE_ORDER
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
    oos_gate: OOSGateReport | None = None

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.oos_gate is not None:
            d["oos_gate"] = self.oos_gate.as_dict()
        return d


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


def run_stitched_backtest(
    bundle: UniverseWarmupBundle,
    cfg: BacktestConfig,
    *,
    dataset_label: str = "stitched_cme_historical",
) -> BacktestResult:
    """Run a strict zero-lookahead stitched historical backtest on ``bundle``."""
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

            # 1. Strict causal calibration per commodity on first `cal_days` daily bars
            oos_by_day: dict = {}
            for root in UNIVERSE_ORDER:
                slot = eng.slots[root]
                bars = bundle.bars_by_root.get(root, [])
                daily = [b for b in bars if b.session_close]
                settle_only = [b for b in daily if b.bar_of_day == 77]
                if len(settle_only) > cfg.cal_days:
                    daily = settle_only
                if len(daily) <= cfg.cal_days:
                    continue
                cal_bars = daily[: cfg.cal_days]
                oos_bars = daily[cfg.cal_days :]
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
                # Skip leading feature-warmup zeros so quantile remapping never collapses panic_enter to ~0.4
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
                    max_gap_min=10_080,  # 7d tolerance for daily sessions + holiday weekends
                    confirm_min=1_440,  # 1 trading session confirmation
                    min_state_min=2_880,  # 2 sessions min state dwell
                    panic_exit_dwell_min=2_880,  # 2 calm sessions to exit PANIC
                )
                slot.regime = RegimeMachine(remapped, start=oos_bars[0].ts, initial_state=Regime.CALM)
                for b in oos_bars:
                    oos_by_day.setdefault(b.ts.astimezone(ET).date(), {})[root] = b

            sorted_days = sorted(oos_by_day)
            daily_eq: list[tuple[datetime, float]] = []
            # Component daily excess-return streams (mark-to-market trading delta / prev_equity)
            h56_daily_ex: list[float] = []
            h3_daily_ex: list[float] = []
            prev_h56_cum = 0.0
            prev_h3_cum = 0.0
            prev_eq = cfg.starting_equity
            fills_seen = 0
            cum_realized_by_sleeve: dict[str, float] = {"H5+H6": 0.0, "H3": 0.0, "other": 0.0}

            max_margin_util = 0.0
            max_gross_x = 0.0
            breaker_trips = 0
            halt_wait = 0
            prev_brk = eng.breaker.state.value
            regime_counts = {"calm": 0, "anxiety": 0, "panic": 0, "euphoria": 0}

            for d_key in sorted_days:
                day_slice = {r: [b] for r, b in oos_by_day[d_key].items()}
                eng.step_bars(day_slice, broadcast=False, commit=False)

                eq = eng.broker.equity()
                if eng.market_time is not None:
                    daily_eq.append((eng.market_time, eq))

                # Accumulate realized fill PnL net of commissions by sleeve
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
                    max_margin_util = max(max_margin_util, eng.broker.initial_margin_used(eng._regimes_map()) / eq)
                    max_gross_x = max(max_gross_x, eng.broker.gross_notional() / eq)

                for r in day_slice:
                    st_r = eng.slots[r].regime.state.value
                    if st_r in regime_counts:
                        regime_counts[st_r] += 1

                b_state = eng.breaker.state.value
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

            # True fill-level + unrealized PnL per root & sleeve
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

            snap_pf = eng.snapshot().portfolio
            ledgers = {r["id"]: r for r in eng.ledgers.summary(eng.broker.equity(), len(eng.broker.closed_trades))}
            tbill_ret = round(float(ledgers.get("tbill_cash", {}).get("return_pct", 0.0)), 2)
            no_fear_ret = round(float(ledgers.get("no_fear_twin", {}).get("return_pct", 0.0)), 2)
            no_trim_ret = round(float(ledgers.get("no_trim_twin", {}).get("return_pct", 0.0)), 2)
            passive_ret = round(float(ledgers.get("passive_roll", {}).get("return_pct", 0.0)), 2)

            m = _equity_metrics(daily_eq, cfg.starting_equity, cfg.tbill_rate)
            tot_reg = max(1, sum(regime_counts.values()))
            reg_pct = {k: round(v / tot_reg * 100.0, 1) for k, v in regime_counts.items()}
            oos_win = f"{sorted_days[0]} -> {sorted_days[-1]}" if sorted_days else "empty"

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

            locked_final = eng.breaker.state.value == "locked"
            n_fills = len(eng.broker.fills)
            n_closed = len(eng.broker.closed_trades)
            eng.close()
            store.close()

            return BacktestResult(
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
                oos_gate=gate,
            )
    finally:
        REGIME_MULTIPLIER[Regime.ANXIETY] = orig_anx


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

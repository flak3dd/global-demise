"""Sizing, circuit breaker, fear sizing, and commodity account checks (spec v3.2 §7)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from macrosentiment.config import DEFAULT_FEAR_KAPPA
from macrosentiment.core.commodity import SPECS
from macrosentiment.core.regime import Regime
from macrosentiment.core.risk import (
    BreakerState,
    CircuitBreaker,
    loss_streak_limit,
    position_size,
)
from macrosentiment.core.sizing_c import (
    apply_timing,
    check_min_account,
    effective_n,
    grain_gap_sigma,
    m_fear,
    sector_corr_multiplier,
    target_contracts,
    target_contracts_detailed,
    vol_forecast,
)


def test_position_size_profile_a():
    assert position_size(25_000, 0.005, 6.0, 2.0, 1.0, 6.0, m_regime=0.35) == 3


@pytest.mark.parametrize("atr", [0.0, -1.0, float("nan"), float("inf")])
def test_position_size_invalid_inputs(atr):
    assert position_size(100_000, 0.005, atr, 2.0, 1.0, 6.0, m_regime=1.0) == 0


def test_gap_cap_scales_with_corr_and_event():
    base = dict(
        equity=120_000,
        risk_frac=0.02,
        stop_atr=2.0,
        k_stop=1.5,
        point_value=5.0,
        daily_atr=60.0,
        m_regime=1.0,
    )
    assert position_size(**base) == 2
    assert position_size(**base, m_corr=0.5, m_event=0.5) == 0


def test_loss_streak_limit():
    assert loss_streak_limit(0.40) == 10
    assert loss_streak_limit(0.55) == 6


def test_losing_streak_cannot_graduate_probation(t0):
    cb = CircuitBreaker()
    cb.update(t0, 94.0, 100.0)
    cb.update(t0 + timedelta(hours=25), 94.0, 100.0)
    assert cb.state is BreakerState.PROBATION
    eq = 94.0
    for i in range(1, 11):
        eq -= 0.18
        cb.update(t0 + timedelta(days=20 + i), eq, rolling_20d_peak=eq, trade_closed=True)
    assert cb.state is BreakerState.PROBATION
    cb.update(t0 + timedelta(days=35), 95.0, 95.0, trade_closed=True)
    assert cb.state is BreakerState.NORMAL


def test_daily_loss_stop_and_cme_session_reset(t0):
    cb = CircuitBreaker()
    cb.new_session(250_000.0)
    cb.update(t0, 244_500.0, 250_000.0)  # -2.2% intraday drop -> 2% daily stop tripped
    assert cb.daily_stopped is True
    assert cb.risk_scale() == 0.0
    assert cb.record_opportunity() is False
    assert cb.starvation_share == 1.0
    # Next CME 18:00 ET session boundary resets daily stop while preserving HWM
    cb.new_session(244_500.0)
    assert cb.daily_stopped is False
    assert cb.risk_scale() == 1.0
    assert cb.record_opportunity() is True
    assert cb.starvation_share == 0.5


def test_staircase_bleed_locks_on_hwm(t0):
    cb = CircuitBreaker()
    eq, seen = 100.0, []
    for period in range(12):
        peak = eq
        eq *= 0.975
        seen.append(cb.update(t0 + timedelta(days=20 * period), eq, peak))
    assert BreakerState.RISK_HALVED in seen
    assert cb.state is BreakerState.LOCKED and cb.risk_scale() == 0.0
    cb.manual_reset(95.0, reviewer="operator", note="Pilot audit reset")
    assert cb.state is BreakerState.PROBATION


def test_nan_equity_locks(t0):
    cb = CircuitBreaker()
    assert cb.update(t0, float("nan"), 100.0) is BreakerState.LOCKED


def test_breaker_snapshot_roundtrip(t0):
    cb = CircuitBreaker()
    cb.update(t0, 94.0, 100.0)
    cb.record_opportunity()
    clone = CircuitBreaker.from_snapshot(cb.snapshot())
    assert clone.state is BreakerState.HALTED
    assert clone.cooldown_until == cb.cooldown_until
    assert clone.opportunities_starved == 1


def test_v32_sizing_c_invariants():
    assert m_fear(-1.0) == 1.0 and m_fear(2.0, kappa=0.5) == 0.5 and m_fear(10.0) == 0.35
    assert m_fear(2.0) == pytest.approx(1.0 / (1.0 + 2.0 * DEFAULT_FEAR_KAPPA))
    assert vol_forecast(0.20, 0.30) == 0.25 and vol_forecast(0.20, None) == 0.20

    kw = dict(
        equity=250_000,
        sigma_target_ann=0.10,
        sigma_fc_ann=0.16,
        price=2_000,
        point_value=10,
        n_eff=4,
        stop_atr=30,
        k_stop=2.0,
        daily_atr=30,
        risk_frac=0.005,
        margin_per_contract=2_000,
        margin_available=50_000,
    )
    assert target_contracts(direction=1.0, **kw) == 1
    assert target_contracts(direction=-1.0, **kw) == -1
    assert target_contracts(direction=0.4, **kw) == 0
    assert target_contracts(direction=1.0, **{**kw, "price": -37.63}) == 0

    whole, frac, binding = target_contracts_detailed(direction=0.4, **kw)
    assert whole == 0 and frac > 0 and "lot_rounding" in binding

    assert apply_timing(4, 8, fear_rising=True) == 4
    assert apply_timing(4, 2, fear_rising=True) == 2
    assert apply_timing(4, -3, fear_rising=True) == 0
    assert apply_timing(8, 9, fear_rising=False) == 8

    # Grain gap sigma enforces >= 2 daily limits
    zc = SPECS["ZC"]
    assert grain_gap_sigma(zc, daily_atr=10.0) == 7.0  # 2 * 35 / 10 = 7.0 > 3.0
    assert effective_n(0.25, 2) == pytest.approx(1.6)
    assert sector_corr_multiplier([Regime.PANIC, Regime.ANXIETY], Regime.PANIC) == 0.5

    # Spec §7.2: MGC H1 on $250k with ATR_1d=30, PV=10, k=2, r=0.15% needs ~$1.14M -> h1_tradeable=False
    chk = check_min_account(equity=250_000.0, point_value=10.0, daily_atr=30.0)
    assert not chk.h1_tradeable
    assert chk.h1_min_equity > 1_100_000.0

"""Regression + adversarial tests for the hardened RegimeMachine (spec v3.1 §4)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from macrosentiment.core.regime import Regime, RegimeMachine, RegimeParams


def m(t0, minutes):
    return t0 + timedelta(minutes=minutes)


def test_sawtooth_never_confirms(t0):
    rm = RegimeMachine(RegimeParams(), t0)
    for step in range(1, 50):
        f = 1.1 if step % 2 else 0.2
        st, tr = rm.update(m(t0, 5 * step), f=f, f_vel=0.0, g=0.0)
        assert st is Regime.CALM and tr is None


def test_single_blip_tolerated(t0):
    rm = RegimeMachine(RegimeParams(), t0)
    for i, f in enumerate([1.1, 1.1, 0.9, 1.1, 1.1, 1.1, 1.1, 1.1], start=1):
        st, tr = rm.update(m(t0, 5 * i), f=f, f_vel=0.0, g=0.0)
    assert st is Regime.ANXIETY and tr is not None and tr.rule == "anxiety_enter"


def test_defensive_exit_not_delayed_by_min_state(t0):
    rm = RegimeMachine(RegimeParams(), t0)
    for minute in range(5, 40, 5):
        st, _ = rm.update(m(t0, minute), f=-0.2, f_vel=0.0, g=2.0)
    assert st is Regime.EUPHORIA
    entered = m(t0, 35)
    for minute in range(5, 35, 5):
        st, _ = rm.update(entered + timedelta(minutes=minute), 1.6, 0.0, 2.0, True)
        assert st is Regime.EUPHORIA
    st, tr = rm.update(entered + timedelta(minutes=35), 1.6, 0.0, 2.0, True)
    assert st is Regime.ANXIETY and tr is not None


def test_panic_shock_is_immediate_even_after_gap(t0):
    rm = RegimeMachine(RegimeParams(), t0)
    st, tr = rm.update(t0 + timedelta(hours=65), f=2.4, f_vel=0.5, g=0.0)
    assert st is Regime.PANIC and tr is not None and tr.rule == "panic_shock_override"


def test_gap_does_not_count_as_dwell(t0):
    rm = RegimeMachine(RegimeParams(), t0)
    rm.update(m(t0, 5), f=1.1, f_vel=0.0, g=0.0)
    st, _ = rm.update(t0 + timedelta(hours=65), f=1.1, f_vel=0.0, g=0.0)
    assert st is Regime.CALM


def test_structural_stress_blocks_calm(t0):
    rm = RegimeMachine(RegimeParams(), t0)
    for minute in range(5, 100, 5):
        rm.update(m(t0, minute), 1.2, 0.0, 0.0, True)
    assert rm.state is Regime.ANXIETY
    for minute in range(100, 300, 5):
        rm.update(m(t0, minute), 0.2, 0.0, 0.0, True)
    assert rm.state is Regime.ANXIETY


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_non_finite_inputs_fail_closed(t0, bad):
    rm = RegimeMachine(RegimeParams(), t0)
    with pytest.raises(ValueError):
        rm.update(m(t0, 5), f=bad, f_vel=0.0, g=0.0)


def test_non_monotonic_timestamps_rejected(t0):
    rm = RegimeMachine(RegimeParams(), t0)
    rm.update(m(t0, 5), 0.0, 0.0, 0.0)
    with pytest.raises(ValueError):
        rm.update(m(t0, 1), 0.0, 0.0, 0.0)


def test_snapshot_roundtrip(t0):
    rm = RegimeMachine(RegimeParams(), t0, initial_state=Regime.ANXIETY, initial_active_min=45)
    rm.update(m(t0, 5), 1.2, 0.0, 0.0)
    clone = RegimeMachine.from_snapshot(RegimeParams(), rm.snapshot())
    assert clone.state is Regime.ANXIETY
    assert clone.active_in_state_min == pytest.approx(rm.active_in_state_min)


def test_pending_required_min_exposed(t0):
    rm = RegimeMachine(RegimeParams(), t0)
    assert rm.pending_required_min is None
    rm.update(m(t0, 5), f=1.1, f_vel=0.0, g=0.0)
    assert rm.pending_target is Regime.ANXIETY and rm.pending_required_min == 30.0
    rm.update(m(t0, 10), f=0.0, f_vel=0.0, g=0.0)
    rm.update(m(t0, 15), f=0.0, f_vel=0.0, g=0.0)
    assert rm.pending_required_min is None

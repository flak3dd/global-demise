"""Appendix A property-based tests: v3.1.1 inherited invariants (1–8) + v3.2 commodity invariants (9–15)."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from macrosentiment.core.commodity import (
    MONTH_CODES,
    SPECS,
    first_notice_date,
    held_contract,
    last_trade_date,
    roll_date,
    seasonal_norm,
    stitch,
)
from macrosentiment.core.panic_kind import PanicKind, PanicKindTracker
from macrosentiment.core.pit import ET, cot_available_ts
from macrosentiment.core.regime import Regime, RegimeMachine, RegimeParams
from macrosentiment.core.risk import BreakerState, CircuitBreaker, position_size
from macrosentiment.core.sizing_c import apply_timing, target_contracts

roots = st.sampled_from(sorted(SPECS))
days = st.dates(min_value=date(2008, 1, 1), max_value=date(2035, 12, 31))
hols = st.sets(st.dates(min_value=date(2008, 1, 1), max_value=date(2036, 6, 30)), max_size=40)


# ---- Inherited v3.1.1 properties (1–8) ----------------------------------------------------


@settings(max_examples=200, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.floats(-3.0, 4.5),
            st.floats(-3.0, 4.0),
            st.floats(-3.0, 4.0),
            st.booleans(),
            st.integers(min_value=5, max_value=30),
        ),
        min_size=1,
        max_size=60,
    )
)
def test_prop_1_to_5_regime_edges_gaps_and_snapshot(steps):
    """Properties 1–5: legal edges (never PANIC -> CALM), gap clearing, lossless snapshot."""
    t = datetime(2026, 1, 5, 14, 0, tzinfo=UTC)
    rm = RegimeMachine(RegimeParams(), start=t)
    for f, fv, g, stress, dt_min in steps:
        t += timedelta(minutes=dt_min)
        prev = rm.state
        curr, tr = rm.update(t, f, fv, g, stress)
        if tr is not None:
            assert not (tr.prev is Regime.PANIC and tr.curr is Regime.CALM)
            assert tr.prev is prev and tr.curr is curr
        if dt_min > rm.p.max_gap_min and curr is not Regime.PANIC:
            assert rm.pending_elapsed_min == 0.0
    restored = RegimeMachine.from_snapshot(None, rm.snapshot())
    assert restored.snapshot() == rm.snapshot()


@settings(max_examples=200, deadline=None)
@given(
    st.lists(
        st.tuples(st.floats(50_000.0, 400_000.0), st.booleans()),
        min_size=1,
        max_size=50,
    )
)
def test_prop_7_breaker_scale_and_locked_absorbing(path):
    """Property 7: breaker scale in {0, 0.5, 1.0} and LOCKED is absorbing without manual_reset."""
    cb = CircuitBreaker()
    t = datetime(2026, 1, 5, 14, 0, tzinfo=UTC)
    peak = 250_000.0
    locked_seen = False
    for eq, closed in path:
        t += timedelta(hours=6)
        peak = max(peak, eq)
        st_now = cb.update(t, eq, peak, trade_closed=closed)
        assert cb.risk_scale() in (0.0, 0.5, 1.0)
        if locked_seen:
            assert st_now is BreakerState.LOCKED
        if st_now is BreakerState.LOCKED:
            locked_seen = True


@settings(max_examples=250, deadline=None)
@given(
    st.floats(25_000.0, 5_000_000.0),
    st.floats(0.001, 0.02),
    st.floats(0.5, 100.0),
    st.floats(1.0, 4.0),
    st.sampled_from([10.0, 50.0, 100.0, 1000.0]),
    st.floats(0.35, 1.0),
    st.floats(0.5, 1.0),
)
def test_prop_8_position_size_within_stop_and_gap_budgets(eq, rf, atr, k, pv, mr, mcb):
    """Property 8: position_size never breaches either stop-risk or gap-loss budget."""
    u = position_size(eq, rf, atr, k, pv, atr, mr, mcb)
    assert isinstance(u, int) and u >= 0
    assert u * k * atr * pv <= eq * rf * mcb * mr + 1e-6
    assert u * 3.0 * atr * pv <= eq * 0.02 * mcb + 1e-6


# ---- New v3.2 commodity properties (9–15) -------------------------------------------------


@settings(max_examples=350, deadline=None)
@given(roots, days, st.integers(min_value=2, max_value=10), hols)
def test_never_hold_into_notice_or_expiry(root, d, buf, hol):
    """9. Held contract is in cycle and d is >= buf business days before min(FND, LTD)."""
    spec, hol_set = SPECS[root], frozenset(hol)
    y, m = held_contract(spec, d, buf, hol_set)
    assert MONTH_CODES[m - 1] in spec.cycle
    fnd = first_notice_date(spec, y, m, hol_set)
    ltd = last_trade_date(spec, y, m, hol_set)
    deadline = min(ltd, fnd) if fnd else ltd
    assert d < roll_date(spec, y, m, buf, hol_set) < deadline


@settings(max_examples=200, deadline=None)
@given(
    roots,
    st.dates(min_value=date(2010, 1, 1), max_value=date(2030, 1, 1)),
    st.lists(st.floats(-0.03, 0.03), min_size=5, max_size=90),
    st.floats(-0.2, 0.2),
)
def test_stitch_returns_never_contain_roll_gaps(root, d0, rets, gap):
    """10. Every return is the held contract's own return; Panama diffs equal point P&L."""
    spec = SPECS[root]
    ds = [d0 + timedelta(days=i) for i in range(len(rets) * 2)]
    ds = [d for d in ds if d.weekday() < 5][: len(rets)]
    contracts = sorted({held_contract(spec, d) for d in ds})
    prices: dict[tuple[int, int], dict[date, float]] = {}
    for j, c in enumerate(contracts):
        lvl, px = 100.0 * (1.0 + gap) ** j, {}
        for d, r in zip(ds, rets, strict=False):
            lvl *= 1.0 + r * (1.0 + 0.3 * j)
            px[d] = lvl
        prices[c] = px
    rows, jmax = stitch(spec, prices, ds), len(contracts) - 1
    for (t0, t1), row in zip(zip(ds, ds[1:], strict=False), rows, strict=False):
        h = held_contract(spec, t0)
        assert math.isclose(row["ret"], prices[h][t1] / prices[h][t0] - 1.0, abs_tol=1e-12)
        assert abs(row["ret"]) <= 0.03 * (1.0 + 0.3 * jmax) + 1e-9
    for a, b in zip(rows, rows[1:], strict=False):
        assert math.isclose(b["panama"] - a["panama"], b["pnl_pts"], abs_tol=1e-9)


@settings(max_examples=350, deadline=None)
@given(
    st.floats(1e4, 1e7),
    st.floats(-1.0, 1.0),
    st.floats(0.02, 0.3),
    st.floats(0.05, 1.5),
    st.floats(0.5, 5000.0),
    st.sampled_from([10.0, 50.0, 100.0, 1000.0, 5000.0]),
    st.floats(1.0, 8.0),
    st.floats(0.01, 200.0),
    st.floats(0.5, 4.0),
    st.floats(1e-4, 0.01),
    st.floats(100.0, 20000.0),
    st.floats(0.0, 5e5),
    st.floats(0.05, 1.0),
    st.floats(0.05, 1.0),
)
def test_target_never_exceeds_any_budget(eq, d_score, st_, sfc, px, pv, n, atr, k, rf, mpc, mav, mf, mcb):
    """11. |units| <= vol target, stop/gap cap, and margin cap; sign follows D; whole units."""
    u = target_contracts(eq, d_score, st_, sfc, px, pv, n, atr, k, atr, rf, mpc, mav, m_fear_c=mf, m_cb=mcb)
    assert isinstance(u, int)
    if u != 0:
        assert (u > 0) == (d_score > 0)
    a = abs(u)
    assert a <= position_size(eq, rf, atr, k, pv, atr, 1.0, mcb)
    assert a * mpc <= mav + 1e-6
    assert a * px * pv <= eq * abs(d_score) * (st_ / sfc) / n * mf * mcb * (1.0 + 1e-9) + 1e-6


@settings(max_examples=250, deadline=None)
@given(st.dates(min_value=date(2009, 1, 1), max_value=date(2035, 1, 1)), hols)
def test_cot_never_visible_before_friday_release(d, hol):
    """12. COT (as-of Tuesday) is never available before that week's Friday 15:30 ET."""
    tue = d + timedelta(days=(1 - d.weekday()) % 7)
    ts, _ = cot_available_ts(tue, frozenset(hol))
    local = ts.astimezone(ET)
    assert local.date() >= tue + timedelta(days=3)
    assert (local.date(), local.hour, local.minute) >= (tue + timedelta(days=3), 15, 30)


@settings(max_examples=250, deadline=None)
@given(st.lists(st.sampled_from(list(PanicKind)), min_size=1, max_size=30))
def test_panic_kind_never_flips_supply_demand(seq):
    """13. Once labelled, an episode keeps its label; any contradiction blocks H1."""
    t, first = PanicKindTracker(), None
    for k in seq:
        lab = t.update("ep", k)
        if first is None and lab is not PanicKind.UNCLASSIFIED:
            first = lab
        if first is not None:
            assert lab is first
    eligible = {PanicKind.DEMAND_COLLAPSE, PanicKind.MACRO_LIQUIDATION}
    # DEMAND_COLLAPSE <-> MACRO_LIQUIDATION broadening is not a conflict; any contradiction with SUPPLY_SHOCK is.
    if first is not None and any(
        k not in (first, PanicKind.UNCLASSIFIED) and not (first in eligible and k in eligible) for k in seq
    ):
        assert not t.h1_eligible("ep")


@settings(max_examples=250, deadline=None)
@given(st.lists(st.floats(-50.0, 50.0), min_size=8, max_size=8), st.floats(-1e3, 1e3))
def test_seasonal_norm_ignores_current_year(vals, perturb):
    """14. Changing the current year's value never changes its own seasonal norm."""
    hist = [(date(2018 + i, 6, 1), date(2018 + i, 6, 3), 22, v) for i, v in enumerate(vals)]
    as_of = date(2025, 6, 10)
    a = seasonal_norm(hist, as_of, 22)
    hist[-1] = (hist[-1][0], hist[-1][1], 22, perturb)
    assert a == seasonal_norm(hist, as_of, 22)


@settings(max_examples=350, deadline=None)
@given(st.integers(-50, 50), st.integers(-50, 50))
def test_rising_fear_never_adds_risk(cur, tgt):
    """15. While fear is rising the book never increases |position| and never flips sign."""
    out = apply_timing(cur, tgt, fear_rising=True)
    assert abs(out) <= abs(cur)
    assert out == 0 or cur == 0 or (out > 0) == (cur > 0)

"""Commodity feature engine, causal standardisation, skew-sign, and negative-price tests (v3.2 §3)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

from macrosentiment.core.commodity import SPECS
from macrosentiment.core.features import (
    CommodityBar,
    CommodityFeatureEngine,
    ImpulseScaler,
    RollingOLSResidual,
    RollingZ,
    validate_commodity_bar,
)


def _make_bar(
    root: str = "CL",
    ts: datetime = datetime(2026, 6, 1, 18, 30, tzinfo=UTC),
    px: float = 75.0,
    f3: float = 73.0,
    iv30: float | None = 32.0,
    rr25: float | None = 1.5,
    news: float = 0.0,
    session_close: bool = True,
    held_ret_1d: float | None = 0.005,
) -> CommodityBar:
    hi = px + 0.8
    lo = px - 0.8
    return CommodityBar(
        ts=ts,
        root=root,
        held_contract=f"{root}Z26",
        second_contract=f"{root}F27",
        third_contract=f"{root}G27",
        open=px - 0.1,
        high=hi,
        low=lo,
        close=px,
        volume=15_000.0,
        panama_open=px - 0.1,
        panama_high=hi,
        panama_low=lo,
        panama_close=px,
        f1=px,
        f2=0.5 * (px + f3),
        f3=f3,
        tau1=0.08,
        tau2=0.16,
        tau3=0.25,
        front_month=ts.month,
        held_ret_1d=held_ret_1d,
        pnl_pts_1d=0.4,
        iv30_pct=iv30,
        iv_term_ratio=1.02,
        rr25=rr25,
        iv_live=True,
        cot_mm_net_pct_oi=0.18,
        open_interest=350_000.0,
        etf_flow_20d=0.012,
        rb_price=2.35 if root == "CL" else None,
        ho_price=2.45 if root == "CL" else None,
        vix=19.5,
        news_impulse=news,
        bar_of_day=12,
        session_close=session_close,
    )


def test_rolling_z_and_ols_strictly_causal():
    rz = RollingZ(window=20, min_periods=5)
    for x in (1.0, 2.0, 3.0, 4.0, 5.0):
        rz.push(x)
    # Outlier at t is scored against [1..5] BEFORE pushing
    z_before = rz.score(100.0)
    assert z_before == 6.0  # winsorised at clip=6.0

    ols = RollingOLSResidual(window=50, min_periods=5)
    for i in range(1, 10):
        ols.push(float(i), 2.0 * float(i) + 1.0)
    assert abs(ols.residual(10.0, 21.0)) < 1e-9
    assert ols.residual(10.0, 23.5) == 2.5


def test_impulse_scaler_preserves_zero_arrival():
    sc = ImpulseScaler(min_active=3)
    assert sc.update(0.0, 0) == 0.0
    for _ in range(5):
        assert sc.update(0.5, 0) > 0.0
    assert sc.update(0.0, 0) == 0.0


def test_five_year_percentiles_require_five_year_history():
    """Review §6 regression: a 1260-day window must not accept a 30-day minimum.

    With ``daily_min`` (30) shared by the 5-year scorers, a "5y 90th percentile" was computed from ~6 weeks of
    data, pinning ``structural_stress`` on for 54.7% of pilot bars and corrupting every multiplier that consumes
    it. The 5-year distributions now gate on ``daily_min_5y`` (3 years) and simply return ``None`` before that.
    """
    from macrosentiment.core.features import CommodityFeatureParams

    p = CommodityFeatureParams()
    assert p.daily_min_5y >= 3 * 252, "a '5y percentile' needs at least 3y of sessions before it is quoted"
    assert p.daily_min_5y < 1260, "but it must become available before the window is exactly full"

    eng = CommodityFeatureEngine(SPECS["GC"])
    assert len(eng._iv_5y) == 0
    for i in range(60):  # ~3 months of bars: enough for the 30-day scorers, not for the 5y ones
        eng.update(_make_bar("GC", ts=datetime(2026, 6, 1, 18, 30, tzinfo=UTC) + timedelta(days=i), px=2000.0 + i))
    assert len(eng._iv_5y) == 60
    assert not eng._iv_5y.ready and eng._iv_5y.quantile(0.90) is None
    assert not eng._term_5y.ready and not eng._macro_dxy_5y.ready and not eng._macro_tips_5y.ready


def test_negative_wti_price_guard():
    # WTI 2020-04-20 settled at -$37.63: valid bar, non_positive_price=True, direction=0.0
    neg_bar = _make_bar("CL", px=-37.63, f3=20.0, held_ret_1d=math.nan)
    assert validate_commodity_bar(neg_bar) == []
    eng = CommodityFeatureEngine(SPECS["CL"])
    feats = eng.update(neg_bar)
    assert feats.non_positive_price is True
    assert feats.direction == 0.0
    assert math.isfinite(feats.f) and math.isfinite(feats.f_tilde)


def test_skew_sign_flips_between_crude_and_copper():
    cl_eng = CommodityFeatureEngine(SPECS["CL"])  # s_c = +1
    hg_eng = CommodityFeatureEngine(SPECS["HG"])  # s_c = -1
    t0 = datetime(2025, 1, 2, 19, 30, tzinfo=UTC)
    # OLS needs 30 prior pairs before it emits residuals, and the residual z-scorer 30 more: warm up 70 sessions.
    for d in range(70):
        rr = -1.0 + 0.05 * (d % 7)
        cl_eng.update(_make_bar("CL", ts=t0 + timedelta(days=d), rr25=rr))
        hg_eng.update(_make_bar("HG", ts=t0 + timedelta(days=d), rr25=rr))

    # Positive call skew spike (+4.0): bullish fear for CL (+), relief for HG (-)
    f_cl = cl_eng.update(_make_bar("CL", ts=t0 + timedelta(days=75), rr25=4.0))
    f_hg = hg_eng.update(_make_bar("HG", ts=t0 + timedelta(days=75), rr25=4.0))
    assert f_cl.signed_rr25_z > 0.0
    assert f_hg.signed_rr25_z < 0.0


def test_direction_book_carry_and_trend_contain_no_fear_sign():
    eng_calm = CommodityFeatureEngine(SPECS["CL"])
    eng_fear = CommodityFeatureEngine(SPECS["CL"])
    t0 = datetime(2025, 1, 2, 19, 30, tzinfo=UTC)
    for d in range(45):
        px = 70.0 * (1.004**d)
        b = _make_bar("CL", ts=t0 + timedelta(days=d), px=px, f3=px * 0.96, held_ret_1d=0.004)
        eng_calm.update(b)
        eng_fear.update(b)

    # Spike news_impulse on eng_fear -> raises f_fast/f_tilde, NEVER changes carry_comp or flips D_c negative
    f_calm = eng_calm.update(_make_bar("CL", ts=t0 + timedelta(days=46), px=85.0, f3=81.0, news=0.0))
    f_shock = eng_fear.update(_make_bar("CL", ts=t0 + timedelta(days=46), px=85.0, f3=81.0, news=4.5))
    assert f_shock.news_shock > f_calm.news_shock
    assert f_shock.carry_comp == f_calm.carry_comp > 0.0
    assert f_shock.direction > 0.0 and f_calm.direction > 0.0


def test_daily_session_close_resets_panama_day_range():
    eng = CommodityFeatureEngine(SPECS["GC"])
    t0 = datetime(2025, 1, 2, 19, 30, tzinfo=UTC)
    # Price trends from 3000 -> 3500 over 30 sessions, but each single session has a $20 high-low range
    feats = None
    for d in range(30):
        px = 3000.0 + d * 15.0
        b = CommodityBar(
            ts=t0 + timedelta(days=d),
            root="GC",
            held_contract="GCZ26",
            second_contract="GCG27",
            third_contract="GCJ27",
            open=px - 5.0,
            high=px + 10.0,
            low=px - 10.0,
            close=px,
            volume=10_000.0,
            panama_open=px - 5.0,
            panama_high=px + 10.0,
            panama_low=px - 10.0,
            panama_close=px,
            f1=px,
            f2=px * 1.005,
            f3=px * 1.01,
            tau1=0.1,
            tau2=0.25,
            tau3=0.45,
            front_month=12,
            held_ret_1d=0.005,
            bar_of_day=77,
            session_close=True,
            active_session=True,
        )
        feats = eng.update(b)
    assert feats is not None and feats.atr_1d is not None
    assert 18.0 <= feats.atr_1d <= 30.0

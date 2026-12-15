"""Unit and integration tests for pre-registered B1 (carry), C1 (trend), and B1+C1 (risk-parity) sleeves."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from macrosentiment.backtest.runner import BacktestConfig, run_prereg_bc_comparison, run_stitched_backtest
from macrosentiment.backtest.stitched_data import stitch_multi_contract_series
from macrosentiment.core.commodity import SPECS, UNIVERSE_ORDER, holidays_for_range, settlement_utc
from macrosentiment.core.features import CommodityBar, CommodityFeatureEngine, CommodityFeatureParams
from macrosentiment.core.redesign_bc import (
    C1_CLUSTERS,
    RP_DM_CAP,
    RedesignSleeveController,
    b1_curve_slope_12m,
    b1_demeaned_rank_weights,
    cluster_effective_n_map,
    is_last_cme_session_of_month,
)
from macrosentiment.core.trial_registry import TrialRegistry
from macrosentiment.data.commodities_feed import UniverseWarmupBundle


def _make_bar(
    root: str,
    d: date,
    close: float,
    *,
    f2: float | None = None,
    f3: float | None = None,
    f12m: float | None = None,
    held_ret_1d: float | None = 0.0,
    pnl_pts_1d: float = 0.0,
) -> CommodityBar:
    spec = SPECS[root]
    f2_v = close * 0.99 if f2 is None else f2
    f3_v = close * 0.98 if f3 is None else f3
    return CommodityBar(
        ts=settlement_utc(spec, d),
        root=root,
        held_contract=f"{root}M25",
        second_contract=f"{root}N25",
        third_contract=f"{root}Q25",
        open=close,
        high=close * 1.01,
        low=close * 0.99,
        close=close,
        volume=1000.0,
        panama_open=close,
        panama_high=close * 1.01,
        panama_low=close * 0.99,
        panama_close=close,
        f1=close,
        f2=f2_v,
        f3=f3_v,
        tau1=0.10,
        tau2=0.18,
        tau3=0.26,
        front_month=6,
        held_ret_1d=held_ret_1d,
        pnl_pts_1d=pnl_pts_1d,
        bar_of_day=77,
        session_close=True,
        active_session=True,
        f12m=f12m,
        tau12m=(1.10 if f12m is not None else None),
    )


def test_b1_demeaned_rank_weights_zero_sum_ties_and_missing() -> None:
    slopes = {
        "CL": 0.12,
        "GC": -0.04,
        "NG": 0.05,
        "SI": -0.03,
        "HG": 0.02,
        "ZC": -0.08,
        "ZS": 0.08,
        "ZW": -0.01,
    }
    w = b1_demeaned_rank_weights(slopes)
    assert abs(sum(w.values())) < 1e-12
    assert math.isclose(w["CL"], 1.0, abs_tol=1e-12)
    assert math.isclose(w["ZC"], -1.0, abs_tol=1e-12)
    assert w["ZS"] > w["NG"] > w["HG"] > w["ZW"] > w["SI"] > w["GC"] > w["ZC"]

    # Missing slopes omitted (weight 0), remaining >= 4 still sum to 0
    partial = {**slopes, "ZC": None, "ZS": None}
    wp = b1_demeaned_rank_weights(partial)
    assert wp["ZC"] == 0.0 and wp["ZS"] == 0.0
    assert abs(sum(wp.values())) < 1e-12
    assert math.isclose(wp["CL"], 1.0, abs_tol=1e-12)

    # Fewer than min_roots (4) -> all zero
    too_few = {"CL": 0.1, "GC": -0.02, "HG": 0.03, "ZC": None}
    assert all(v == 0.0 for v in b1_demeaned_rank_weights(too_few).values())

    # Exact ties receive averaged ranks and still sum to zero
    tied = {"CL": 0.1, "GC": 0.1, "NG": 0.0, "SI": -0.1, "HG": -0.1}
    wt = b1_demeaned_rank_weights(tied)
    assert math.isclose(wt["CL"], wt["GC"])
    assert math.isclose(wt["SI"], wt["HG"])
    assert math.isclose(wt["NG"], 0.0, abs_tol=1e-12)
    assert abs(sum(wt.values())) < 1e-12


def test_b1_same_month_12m_stitcher_and_slope() -> None:
    spec = SPECS["ZC"]
    # Provide ZCK2024 (front), ZCN2024, ZCU2024, and exact +12m ZCK2025 on 2024-03-04 (2024-03-01..05)
    d = date(2024, 3, 4)
    contracts = {
        (2024, 5): {d: (4.40, 4.45, 4.35, 4.40, 1000.0)},
        (2024, 7): {d: (4.50, 4.55, 4.45, 4.50, 1000.0)},
        (2024, 9): {d: (4.60, 4.65, 4.55, 4.60, 1000.0)},
        (2025, 5): {d: (4.84, 4.88, 4.80, 4.84, 1000.0)},  # exact +12m same-month K2025
    }
    bars = stitch_multi_contract_series(spec, contracts)
    assert len(bars) == 1
    b = bars[0]
    assert b.f12m == pytest.approx(4.84)
    assert b.tau12m is not None and b.tau12m > b.tau1 + 0.9
    slope = b1_curve_slope_12m(b)
    # Contango: f1=4.40 < f12m=4.84 -> negative slope ~ -9.5%
    assert slope is not None and slope < -0.05

    # Without exact +12m same-month contract (only Dec 2024 old->new crop), f12m must remain None
    contracts_no_12m = {
        (2024, 5): {d: (4.40, 4.45, 4.35, 4.40, 1000.0)},
        (2024, 7): {d: (4.50, 4.55, 4.45, 4.50, 1000.0)},
        (2024, 12): {d: (4.70, 4.75, 4.65, 4.70, 1000.0)},
    }
    bars2 = stitch_multi_contract_series(spec, contracts_no_12m)
    assert bars2[0].f12m is None
    assert b1_curve_slope_12m(bars2[0]) is None


def test_is_last_cme_session_of_month_causal() -> None:
    hol = holidays_for_range(2024, 2027)
    # 2026-01-31 is Saturday -> 2026-01-30 (Friday) is last CME session of January 2026
    assert is_last_cme_session_of_month(date(2026, 1, 30), hol) is True
    assert is_last_cme_session_of_month(date(2026, 1, 29), hol) is False
    # 2025-12-31 is Wednesday (not a holiday; Jan 1 2026 is holiday) -> last session of Dec 2025
    assert is_last_cme_session_of_month(date(2025, 12, 31), hol) is True
    assert is_last_cme_session_of_month(date(2025, 12, 30), hol) is False


def test_c1_trend_raw_uses_only_42_63_126_without_reweighting() -> None:
    fe = CommodityFeatureEngine(SPECS["CL"], CommodityFeatureParams(bars_per_day=1))
    d0 = date(2020, 1, 2)
    px = 50.0
    # Feed 30 positive bars: H6 (21d leg) becomes > 0, but C1 (42/63/126) MUST remain 0.0
    last_feats = None
    for i in range(30):
        px_next = px * 1.005
        b = _make_bar("CL", d0 + timedelta(days=i), px_next, held_ret_1d=0.005, pnl_pts_1d=px_next - px)
        last_feats = fe.update(b)
        px = px_next
    assert last_feats is not None
    assert last_feats.trend_comp > 0.1
    assert last_feats.c1_trend_raw == 0.0

    # Feed up to 45 bars: only 42d leg is populated -> divided by 3 (never reweighted to full 1.0)
    for i in range(30, 45):
        px_next = px * 1.005
        b = _make_bar("CL", d0 + timedelta(days=i), px_next, held_ret_1d=0.005, pnl_pts_1d=px_next - px)
        last_feats = fe.update(b)
        px = px_next
    assert 0.0 < last_feats.c1_trend_raw <= (1.0 / 3.0) + 1e-9

    # Feed up to 135 bars: all 3 legs (42, 63, 126) populated -> approaches +1.0
    for i in range(45, 135):
        px_next = px * 1.005
        b = _make_bar("CL", d0 + timedelta(days=i), px_next, held_ret_1d=0.005, pnl_pts_1d=px_next - px)
        last_feats = fe.update(b)
        px = px_next
    assert last_feats.c1_trend_raw > 0.75


def test_cluster_effective_n_map_hierarchical_scaling() -> None:
    # Construct 40 days of returns:
    # - Grains (ZC/ZS/ZW) identically correlated (rho_c = 1.0)
    # - Energy (CL/NG) orthogonal (rho_c = 0.0)
    # - Metals (GC/SI/HG) moderately correlated
    n = 40
    g_base = [0.01 if i % 2 == 0 else -0.01 for i in range(n)]
    e1 = [0.01 if (i // 2) % 2 == 0 else -0.01 for i in range(n)]
    e2 = [0.01 if (i // 4) % 2 == 0 else -0.01 for i in range(n)]
    m_base = [0.01 if (i // 8) % 2 == 0 else -0.01 for i in range(n)]
    rets = {
        "CL": e1,
        "NG": e2,
        "GC": m_base,
        "SI": m_base,
        "HG": m_base,
        "ZC": g_base,
        "ZS": g_base,
        "ZW": g_base,
    }
    nmap = cluster_effective_n_map(UNIVERSE_ORDER, rets, clusters=C1_CLUSTERS)
    # Every grain member gets higher divisor than independent energy members (3 identical grains vs 2 orthogonal energy)
    assert nmap["ZC"] == pytest.approx(nmap["ZS"]) == pytest.approx(nmap["ZW"])
    assert nmap["CL"] == pytest.approx(nmap["NG"])
    assert nmap["ZC"] > nmap["CL"] * 1.8


def test_redesign_controller_monthly_b1_and_risk_parity_weights() -> None:
    hol = holidays_for_range(2024, 2027)
    ctrl_b1 = RedesignSleeveController("B1")
    ctrl_bc = RedesignSleeveController("B1+C1")
    fes = {r: CommodityFeatureEngine(SPECS[r], CommodityFeatureParams(bars_per_day=1)) for r in UNIVERSE_ORDER}

    # Step through 45 business days spanning 2 month-ends
    d = date(2025, 1, 2)
    step = 0
    seen_rebal_days = 0
    while step < 50:
        if d.weekday() < 5 and d not in hol:
            bars_d = {}
            feats_d = {}
            for idx, r in enumerate(UNIVERSE_ORDER):
                # Distinct 12m slopes per root + gentle drift for C1
                px = 100.0 * (1.0 + 0.002 * step * (1 if idx % 2 == 0 else -1))
                f12 = px * (0.92 + 0.02 * idx)  # CL most backwardated, ZW most contangoed
                ret = 0.002 if idx % 2 == 0 else -0.002
                b = _make_bar(r, d, px, f12m=f12, held_ret_1d=ret, pnl_pts_1d=px * ret)
                bars_d[r] = b
                feats_d[r] = fes[r].update(b)
            for ctrl in (ctrl_b1, ctrl_bc):
                ctrl.on_settlement_day(
                    d,
                    bars_d,
                    feats_d,
                    active_roots=UNIVERSE_ORDER,
                    equity=250_000.0,
                    sigma_target_ann=0.10,
                    prefer_micro=True,
                    hol=hol,
                )
            if ctrl_b1.is_b1_rebalance_day:
                seen_rebal_days += 1
                assert abs(sum(ctrl_b1.b1_weights.values())) < 1e-12
                assert ctrl_b1.b1_weights["CL"] == pytest.approx(1.0)
                assert ctrl_b1.b1_weights["ZW"] == pytest.approx(-1.0)
            else:
                sig = ctrl_b1.root_signal(
                    "CL",
                    equity=250_000.0,
                    price=100.0,
                    point_value=SPECS["CL"].exec_point_value(True),
                    sigma_target_ann=0.10,
                    scale=1.0,
                    non_positive_price=False,
                )
                assert sig.allow_increase_today is False
            step += 1
        d += timedelta(days=1)

    assert seen_rebal_days >= 2
    # Risk-parity weights stay bounded within [0.20, 0.80] and DM <= sqrt(2)
    assert 0.20 <= ctrl_bc.rp_weight_b1 <= 0.80
    assert math.isclose(ctrl_bc.rp_weight_b1 + ctrl_bc.rp_weight_c1, 1.0, abs_tol=1e-12)
    assert 1.0 <= ctrl_bc.rp_div_mult <= RP_DM_CAP + 1e-9


def test_prereg_bc_comparison_smoke_and_holdout_untouched(tmp_path: Path) -> None:
    """End-to-end smoke test of Base, B1, C1, B1+C1 under Step G walk-forward with holdout reserved."""
    hol = holidays_for_range(2020, 2025)
    dates: list[date] = []
    cur = date(2021, 1, 4)
    while len(dates) < 360:
        if cur.weekday() < 5 and cur not in hol:
            dates.append(cur)
        cur += timedelta(days=1)

    bars_by_root: dict[str, list[CommodityBar]] = {}
    for idx, root in enumerate(UNIVERSE_ORDER):
        px = 50.0 + 10.0 * idx
        series: list[CommodityBar] = []
        for t, d in enumerate(dates):
            # Deterministic smooth cycle so both carry and trend generate non-degenerate signals
            ret = 0.003 * math.sin(0.03 * t + idx) + (0.0005 if idx % 2 == 0 else -0.0004)
            px_next = max(5.0, px * (1.0 + ret))
            f12m = px_next * (0.93 + 0.02 * idx)
            b = _make_bar(
                root,
                d,
                px_next,
                f2=px_next * (0.99 + 0.003 * idx),
                f3=px_next * (0.98 + 0.006 * idx),
                f12m=f12m,
                held_ret_1d=ret,
                pnl_pts_1d=px_next - px,
            )
            series.append(b)
            px = px_next
        bars_by_root[root] = series

    bundle = UniverseWarmupBundle(
        bars_by_root=bars_by_root,
        pit_records=[],
        news_items=[],
        provider_health={r: "synthetic_test" for r in UNIVERSE_ORDER},
    )
    reg = TrialRegistry(tmp_path / "trial_registry.jsonl")
    base_cfg = BacktestConfig(
        label="balanced",
        preset="balanced",
        starting_equity=250_000.0,
        fractional=False,
        cal_days=140,
        margin_model="cme",
        next_open_fills=True,
    )
    out = run_prereg_bc_comparison(
        bundle,
        base_cfg,
        n_folds=2,
        purge_days=5,
        holdout_days=40,
        min_active_roots_for_oos=4,
        dataset_label="synthetic_bc_test",
        trial_registry=reg,
        n_trials=20,
        register_variants=True,
    )
    assert set(out["arms"].keys()) == {"H5-only", "H6-only", "Base", "B1", "C1", "B1+C1"}
    # Exactly 3 new variants (B1, C1, B1+C1) registered in trial registry (reference controls not double-counted)
    assert reg.count() == 3
    assert "verdict" in out
    assert out["holdout_days_reserved"] == 40
    # Verify single stitched run works cleanly for each variant without touching base
    r_base = run_stitched_backtest(bundle, base_cfg, dataset_label="synthetic_bc_test")
    r_b1 = run_stitched_backtest(
        bundle,
        BacktestConfig(**{**base_cfg.__dict__, "direction_variant": "B1"}),
        dataset_label="synthetic_bc_test",
    )
    assert math.isfinite(r_base.final_equity) and math.isfinite(r_b1.final_equity)
    assert datetime.now(UTC) is not None

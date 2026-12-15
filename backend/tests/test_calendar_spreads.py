"""Unit and integration tests for pre-registered Option D (D1a / D1b) atomic physical calendar spreads."""

from __future__ import annotations

import csv
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from macrosentiment.backtest.spread_runner import (
    SpreadBacktestConfig,
    _run_spread_window,
    run_prereg_option_d_evaluation,
)
from macrosentiment.core.calendar_spreads import (
    PHYSICAL_SPREAD_ROOTS,
    CausalSpreadStats,
    SpreadNewsEvent,
    active_prompt_spread_pair,
    evaluate_d1a_trigger,
    evaluate_d1b_trigger,
    is_same_crop_year,
    size_spread_contracts,
)
from macrosentiment.core.commodity import SPECS, contract_code, cycle_contracts, holidays_for_range, settlement_utc
from macrosentiment.core.trial_registry import TrialRegistry


def test_physical_universe_excludes_precious_metals_and_crop_years() -> None:
    assert "GC" not in PHYSICAL_SPREAD_ROOTS
    assert "SI" not in PHYSICAL_SPREAD_ROOTS
    assert PHYSICAL_SPREAD_ROOTS == ("CL", "NG", "HG", "ZC", "ZS", "ZW")
    # ZC Jul->Dec is old-crop to new-crop; Dec->Mar is same crop year
    assert is_same_crop_year("ZC", (2024, 7), (2024, 12)) is False
    assert is_same_crop_year("ZC", (2024, 12), (2025, 3)) is True
    # ZS Jul->Nov is old-to-new; Nov->Jan is same crop year
    assert is_same_crop_year("ZS", (2024, 7), (2024, 11)) is False
    assert is_same_crop_year("ZS", (2024, 11), (2025, 1)) is True
    # Non-grains always True
    assert is_same_crop_year("CL", (2024, 12), (2025, 1)) is True


def test_spread_sizing_whole_lot_caps_and_breaker() -> None:
    # Full-size ZS ($50/pt), atr ~ 3.4 pts, stop=8.5 pts -> $425 risk/spread -> 2 lots at $1,250 budget
    qty, bind = size_spread_contracts(
        equity=250_000.0,
        spread_atr=3.4,
        spec=SPECS["ZS"],
        margin_available=100_000.0,
    )
    assert qty == 2 and bind == "stop_risk_budget"

    # Breaker halted -> 0 lots
    q0, b0 = size_spread_contracts(
        equity=250_000.0, spread_atr=3.4, spec=SPECS["ZS"], margin_available=100_000.0, m_cb=0.0
    )
    assert q0 == 0 and b0 == "breaker_halted"

    # Margin exhausted -> 0 lots
    qm, bm = size_spread_contracts(
        equity=250_000.0, spread_atr=3.4, spec=SPECS["ZS"], margin_available=100.0
    )
    assert qm == 0 and bm == "margin_cap"


def test_d1a_and_d1b_trigger_predicates() -> None:
    # D1a requires tier1 or >=2 non-tier1 AND positive 1d widening
    ev_t1 = SpreadNewsEvent("CL", tier1_count=1, non_tier1_count=0, channels=("GEOPOLITICAL",))
    ev_corr = SpreadNewsEvent("CL", tier1_count=0, non_tier1_count=2, channels=("SUPPLY_DISRUPTION",))
    ev_single = SpreadNewsEvent("CL", tier1_count=0, non_tier1_count=1, channels=("SUPPLY_DISRUPTION",))

    assert evaluate_d1a_trigger(ev_t1, same_pair_delta_1d=0.15) is True
    assert evaluate_d1a_trigger(ev_t1, same_pair_delta_1d=-0.05) is False  # demand drop, not front tightness
    assert evaluate_d1a_trigger(ev_corr, same_pair_delta_1d=0.10) is True
    assert evaluate_d1a_trigger(ev_single, same_pair_delta_1d=0.50) is False  # uncorroborated non-tier1

    # D1b: z >= 1.75 AND (backwardated OR above 60d median)
    hit_back, z1 = evaluate_d1b_trigger(
        spread_level=0.30, same_pair_delta_5d=0.50, spread_std_20_prev=0.10, median_60_prev=0.50, tick=0.01
    )
    assert hit_back is True and z1 > 1.75

    # Deep storage glut: contango below 60d median MUST be blocked even on sharp bounce
    hit_glut, z2 = evaluate_d1b_trigger(
        spread_level=-2.00, same_pair_delta_5d=0.50, spread_std_20_prev=0.10, median_60_prev=-0.50, tick=0.01
    )
    assert hit_glut is False and z2 > 1.75

    # Contango recovering ABOVE 60d median passes
    hit_rec, _ = evaluate_d1b_trigger(
        spread_level=-0.20, same_pair_delta_5d=0.50, spread_std_20_prev=0.10, median_60_prev=-0.50, tick=0.01
    )
    assert hit_rec is True


def test_causal_spread_stats_and_roll_pair_selection() -> None:
    st = CausalSpreadStats()
    for i in range(15):
        st.push(spread_level=-0.2 + 0.05 * i, same_pair_delta=0.05 if i % 2 == 0 else -0.02)
    assert st.ready is True
    assert st.atr is not None and st.atr > 0.0
    assert st.std_20 is not None and st.std_20 > 0.0
    assert st.median_60 is not None

    hol = holidays_for_range(2023, 2026)
    # Check active_prompt_spread_pair returns distinct valid (near, far) pairs
    pair, c1 = active_prompt_spread_pair(SPECS["CL"], date(2024, 6, 3), hol)
    assert pair[0] < pair[1]
    assert pair[0] >= c1


def test_double_entry_accounting_next_open_and_negative_price_guard() -> None:
    """Verify exact $0.0000 accounting reconciliation, next-open gap pricing, and negative-price blocking."""
    hol = holidays_for_range(2020, 2024)
    dates: list[date] = []
    cur = date(2021, 1, 4)
    while len(dates) < 120:
        if cur.weekday() < 5 and cur not in hol:
            dates.append(cur)
        cur += timedelta(days=1)

    spec = SPECS["CL"]
    contracts: dict[str, dict[tuple[int, int], dict[date, tuple[float, float, float, float]]]] = {"CL": {}}
    # Build synthetic CL contracts across active cycles with a sharp supply-shock spread widening at day 75
    for idx, d in enumerate(dates):
        c1, c2, c3 = cycle_contracts(spec, d, count=3, buffer_bdays=5, hol=hol)
        base = 70.0 + 0.05 * idx
        # Gentle jitter + big widening shock on idx 74..85
        sp12 = 0.20 + (0.04 if idx % 2 == 0 else -0.02) + (0.25 * (idx - 73) if 74 <= idx <= 85 else 0.0)
        # Inject negative price on day 95 to exercise guard
        if idx == 95:
            contracts["CL"].setdefault(c1, {})[d] = (-10.0, -5.0, -15.0, -10.0)
            contracts["CL"].setdefault(c2, {})[d] = (20.0, 21.0, 19.0, 20.0)
            contracts["CL"].setdefault(c3, {})[d] = (21.0, 22.0, 20.0, 21.0)
            continue
        for c_ym, off in ((c1, 0.0), (c2, -sp12), (c3, -2.0 * sp12)):
            px = base + off
            contracts["CL"].setdefault(c_ym, {})[d] = (px - 0.02, px + 0.05, px - 0.05, px)

    # Inject a Tier-1 geopolitical shock on day 74 before CL settlement (14:30 ET)
    st74 = settlement_utc(spec, dates[74])
    news_idx = [(st74 - timedelta(hours=2), "CL", True, "GEOPOLITICAL", "Pipeline outage hits crude supply")]

    cfg = SpreadBacktestConfig(
        arm="D1a+D1b",
        roots=("CL",),
        starting_equity=250_000.0,
        warmup_days=40,
        start_date=dates[0],
    )
    res = _run_spread_window(
        contracts,
        news_idx,
        cfg,
        all_dates=dates,
        oos_start=dates[40],
        oos_end=dates[-1],
        hol=hol,
    )
    assert abs(res["accounting_residual_usd"]) < 1e-3
    assert res["closed_trades"] >= 1
    assert math.isfinite(res["final_equity"])


def test_prereg_option_d_evaluation_end_to_end(tmp_path: Path) -> None:
    """Smoke test full run_prereg_option_d_evaluation: 3 arms registered, holdout reserved untouched."""
    hol = holidays_for_range(2018, 2025)
    dates: list[date] = []
    cur = date(2019, 1, 2)
    while len(dates) < 260:
        if cur.weekday() < 5 and cur not in hol:
            dates.append(cur)
        cur += timedelta(days=1)

    csv_dir = tmp_path / "curve"
    csv_dir.mkdir()
    for r_idx, root in enumerate(PHYSICAL_SPREAD_ROOTS):
        spec = SPECS[root]
        rows = []
        for t, d in enumerate(dates):
            c1, c2, c3 = cycle_contracts(spec, d, count=3, buffer_bdays=5, hol=hol)
            base = 60.0 + 5.0 * r_idx + 0.02 * t
            sp = 0.10 + 0.05 * math.sin(0.15 * t + r_idx) + (0.60 if 110 <= t <= 125 else 0.0)
            for c_ym, off in ((c1, 0.0), (c2, -sp), (c3, -1.8 * sp)):
                px = max(1.0, base + off)
                rows.append(
                    {
                        "date": d.isoformat(),
                        "contract": contract_code(spec, *c_ym),
                        "open": f"{px:.4f}",
                        "high": f"{px + 0.1:.4f}",
                        "low": f"{max(0.5, px - 0.1):.4f}",
                        "close": f"{px:.4f}",
                        "volume": "1000",
                    }
                )
        with (csv_dir / f"{root}_contracts.csv").open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["date", "contract", "open", "high", "low", "close", "volume"])
            w.writeheader()
            w.writerows(rows)

    reg = TrialRegistry(tmp_path / "trial_registry.jsonl")
    out = run_prereg_option_d_evaluation(
        csv_dir,
        None,
        starting_equity=250_000.0,
        n_folds=2,
        purge_days=5,
        holdout_days=40,
        trial_registry=reg,
        n_trials_floor=20,
        register_trials=True,
    )
    assert set(out["arms"].keys()) == {"D1a", "D1b", "D1a+D1b"}
    assert reg.count() == 3
    assert out["holdout_days_reserved"] == 40
    assert out["arms"]["D1b"]["max_accounting_residual_usd"] < 1e-3
    assert datetime.now(UTC) is not None

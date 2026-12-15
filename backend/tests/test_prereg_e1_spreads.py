"""Unit tests for frozen Program E1 core and pre-holdout walk-forward runner."""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path

import pytest
from macrosentiment.backtest.e1_runner import load_preholdout_contracts_e1
from macrosentiment.core.commodity import SPECS, holidays_for_range
from macrosentiment.core.roll_basis_spreads import (
    E1_PRE_HOLDOUT_END,
    OpenSignedSpreadPosition,
    close_signed_spread_position,
    cme_month_business_days,
    compute_basis_momentum_weights,
    compute_held_leg_log_return,
    evaluate_e1_verdicts,
    gsci_roll_pair_for_month,
    is_same_crop_year_e1,
    select_e1b_pair,
)


def test_cme_business_day_calendar_handles_thanksgiving_christmas_and_bank_holidays() -> None:
    hol = holidays_for_range(2022, 2024)
    # October 2023: Columbus Day (Oct 9) is a federal bank holiday ONLY; CME trades normally.
    oct_bds = cme_month_business_days(2023, 10, hol)
    assert date(2023, 10, 9) in oct_bds
    assert oct_bds[0] == date(2023, 10, 2)  # BD 1
    assert oct_bds[5] == date(2023, 10, 9)  # BD 6 (Columbus Day included!)

    # November 2023: Thanksgiving (Nov 23) excluded; Black Friday (Nov 24) included as CME session.
    nov_bds = cme_month_business_days(2023, 11, hol)
    assert date(2023, 11, 23) not in nov_bds
    assert date(2023, 11, 24) in nov_bds
    assert date(2023, 11, 10) in nov_bds  # Veterans Day observed: CME trades

    # December 2023: Christmas (Dec 25) excluded.
    dec_bds = cme_month_business_days(2023, 12, hol)
    assert date(2023, 12, 25) not in dec_bds
    assert dec_bds[0] == date(2023, 12, 1)


def test_gsci_roll_pair_schedule() -> None:
    # CL rolls every month: in March 2023 rolls Apr -> May
    assert gsci_roll_pair_for_month("CL", 2023, 3) == ((2023, 4), (2023, 5))
    # CL in Dec 2023 rolls Jan 2024 -> Feb 2024
    assert gsci_roll_pair_for_month("CL", 2023, 12) == ((2024, 1), (2024, 2))
    # ZC active months H(3),K(5),N(7),U(9),Z(12): rolls in Feb, Apr, Jun, Aug, Nov
    assert gsci_roll_pair_for_month("ZC", 2023, 2) == ((2023, 3), (2023, 5))
    assert gsci_roll_pair_for_month("ZC", 2023, 11) == ((2023, 12), (2024, 3))
    assert gsci_roll_pair_for_month("ZC", 2023, 3) is None
    # Non-GSCI root returns None
    assert gsci_roll_pair_for_month("PL", 2023, 3) is None


def test_held_leg_log_return_on_seam_day_never_mixes_contracts() -> None:
    d0 = date(2023, 2, 20)
    d1 = date(2023, 2, 21)  # roll seam day: c_prev=(2023,3), c_cur=(2023,5)
    # Deliberately give c_cur a huge price jump vs c_prev (+50%) to prove no cross-contract leak!
    bars = {
        (2023, 3): {
            d0: (100.0, 101.0, 99.0, 100.0),
            d1: (101.0, 102.0, 100.0, 102.0),  # true outgoing return = ln(102/100)
        },
        (2023, 5): {
            d0: (150.0, 151.0, 149.0, 150.0),
            d1: (150.0, 151.0, 149.0, 150.0),
        },
    }
    ret, missing = compute_held_leg_log_return(bars, (2023, 3), (2023, 5), d0, d1)
    assert missing is False
    assert math.isclose(ret, math.log(102.0 / 100.0), rel_tol=1e-12)

    # Fallback when outgoing contract missing/non-positive on d1 uses incoming contract cleanly
    bars_neg = {
        (2023, 3): {d0: (10.0, 10.0, 10.0, 10.0), d1: (-37.63, 1.0, -40.0, -37.63)},
        (2023, 5): {d0: (20.0, 21.0, 19.0, 20.0), d1: (20.0, 22.0, 19.5, 21.0)},
    }
    ret2, miss2 = compute_held_leg_log_return(bars_neg, (2023, 3), (2023, 5), d0, d1)
    assert miss2 is False
    assert math.isclose(ret2, math.log(21.0 / 20.0), rel_tol=1e-12)

    # Both unavailable -> (0.0, True)
    ret3, miss3 = compute_held_leg_log_return({}, (2023, 3), (2023, 5), d0, d1)
    assert ret3 == 0.0 and miss3 is True


def test_basis_momentum_weights_zero_sum_unit_l1_and_min_roots() -> None:
    assert compute_basis_momentum_weights({"CL": 0.1, "NG": -0.1}, min_roots=6) == {}
    scores = {"CL": 0.05, "NG": -0.02, "RB": 0.05, "HO": 0.12, "ZC": -0.08, "ZS": 0.01}
    w = compute_basis_momentum_weights(scores, min_roots=6)
    assert set(w) == set(scores)
    assert math.isclose(sum(w.values()), 0.0, abs_tol=1e-12)
    assert math.isclose(sum(abs(v) for v in w.values()), 1.0, rel_tol=1e-12)
    assert w["HO"] > w["CL"] == w["RB"] > w["ZS"] > w["NG"] > w["ZC"]


def test_crop_year_hygiene_includes_ke_and_excludes_bridge_pairs() -> None:
    assert is_same_crop_year_e1("KE", (2023, 3), (2023, 5)) is True
    assert is_same_crop_year_e1("KE", (2023, 5), (2023, 7)) is False  # old->new wheat crop bridge!
    assert is_same_crop_year_e1("ZC", (2023, 7), (2023, 9)) is False  # old->new corn crop bridge!
    hol = holidays_for_range(2023, 2024)
    # In May 2023, ZC front pair is Jul->Sep (bridge); select_e1b_pair must skip bridge to Sep->Dec (same crop)
    pair = select_e1b_pair(SPECS["ZC"], date(2023, 5, 1), date(2023, 6, 1), hol)
    assert pair == ((2023, 9), (2023, 12))


def test_signed_spread_short_and_long_double_entry_accounting() -> None:
    # Short spread (-1): entry raw=1.00, exit raw=0.60 -> gross = +0.40 * 1000 * 2 = +$800
    spec = SPECS["CL"]
    pos = OpenSignedSpreadPosition(
        sleeve="E1a",
        root="CL",
        near=(2023, 4),
        far=(2023, 5),
        side=-1,
        trigger="E1a_P1_preroll_short",
        entry_date=date(2023, 3, 1),
        planned_exit_date=date(2023, 3, 8),
        qty=2,
        raw_entry_open=1.00,
        entry_slip_pts=spec.tick,  # 0.01
        entry_spread=1.00 - spec.tick,  # 0.99 (adverse for short)
        entry_comm_usd=9.0,  # 2 * $4.50
        entry_spread_atr=0.10,
        stop_atr_mult=3.0,
        mark_spread=0.80,
        margin_usd=3300.0,
        days_held=5,
    )
    tr, cash_delta = close_signed_spread_position(
        pos, exit_date=date(2023, 3, 8), raw_exit_open=0.60, exit_reason="scheduled_roll_exit", stressed_exit=False
    )
    assert tr.gross_pnl_usd == 800.0
    assert tr.slippage_usd == 40.0  # (0.01 + 0.01) * 1000 * 2
    assert tr.commission_usd == 18.0  # 9 + 9
    assert tr.net_pnl_usd == 742.0  # 800 - 40 - 18
    # Cash had already paid entry_comm ($9), so cash_delta - entry_comm == net_pnl
    assert math.isclose(cash_delta - pos.entry_comm_usd, tr.net_pnl_usd, abs_tol=1e-9)


def test_holdout_firewall_blocks_post_2023_12_12_load(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="holdout firewall"):
        load_preholdout_contracts_e1(tmp_path, ("CL",), max_date=date(2023, 12, 13))

    # Even if CSV contains holdout rows, loader drops every date > E1_PRE_HOLDOUT_END
    csv_f = tmp_path / "CL_contracts.csv"
    csv_f.write_text(
        "date,contract,open,high,low,close,volume\n"
        "2023-12-12,CLF2024,70.0,71.0,69.0,70.5,1000\n"
        "2023-12-13,CLF2024,71.0,72.0,70.0,71.5,1000\n",
        encoding="utf-8",
    )
    loaded = load_preholdout_contracts_e1(tmp_path, ("CL",))
    dates = list(loaded["CL"][(2024, 1)].keys())
    assert dates == [E1_PRE_HOLDOUT_END]


def test_verdict_single_tier_rule_blocks_stage1_only_and_enforces_single_winner() -> None:
    # Stage-1 viability (+0.45, PSR 0.92) MUST NOT open holdout!
    primary = {
        "E1a": {
            "pooled_excess_sharpe": 0.45,
            "pooled_psr_gt_zero": 0.92,
            "positive_folds": 4,
            "pnl_by_year": {"2019": 100, "2020": 100, "2021": 100, "2022": -50, "2023": 100},
            "net_pnl_ex_2022_usd": 400.0,
            "by_sector": {"energy": {"net_pnl_usd": 200.0}, "grains": {"net_pnl_usd": 150.0}},
            "lomo_drop_top1": {"pooled_excess_sharpe": 0.30, "net_pnl_usd": 200.0},
        },
        "E1b": {
            "pooled_excess_sharpe": -0.10,
            "pooled_psr_gt_zero": 0.30,
            "positive_folds": 2,
            "pnl_by_year": {"2019": -100},
            "net_pnl_ex_2022_usd": -100.0,
            "max_root_rt_per_year": 12.0,
            "by_sector": {"energy": {"net_pnl_usd": -100.0}},
            "lomo_drop_top1": {"pooled_excess_sharpe": -0.20, "net_pnl_usd": -150.0},
        },
        "E1a+E1b": {
            "pooled_excess_sharpe": 0.30,
            "pooled_psr_gt_zero": 0.85,
            "positive_folds": 3,
            "pnl_by_year": {"2019": 50},
            "net_pnl_ex_2022_usd": 50.0,
            "by_sector": {"energy": {"net_pnl_usd": 50.0}},
            "lomo_drop_top1": {"pooled_excess_sharpe": 0.10, "net_pnl_usd": 20.0},
        },
    }
    v = evaluate_e1_verdicts(primary)
    assert v["arms"]["E1a"]["stage1_viability_pass"] is True
    assert v["arms"]["E1a"]["clears_holdout_gate"] is False
    assert v["arms"]["E1b"]["killed"] is True
    assert v["holdout_authorized"] is False
    assert v["authorized_arm"] is None

    # If E1a clears all 5 holdout criteria (+0.55, PSR 0.96, LOMO +0.30) while combined does not beat it -> ONLY E1a authorized
    primary["E1a"]["pooled_excess_sharpe"] = 0.55
    primary["E1a"]["pooled_psr_gt_zero"] = 0.96
    v2 = evaluate_e1_verdicts(primary)
    assert v2["holdout_authorized"] is True
    assert v2["authorized_arm"] == "E1a"

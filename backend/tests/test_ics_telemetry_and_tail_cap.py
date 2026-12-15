"""Unit tests for spread tail-gap cap invariant and passive ICS slippage telemetry collector."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from macrosentiment.core.calendar_spreads import (
    size_spread_contracts,
    spread_tail_gap_cap_lots,
)
from macrosentiment.core.commodity import SPECS
from macrosentiment.core.roll_basis_spreads import size_e1_spread_lots
from macrosentiment.data.ics_telemetry import (
    build_ics_sample,
    record_ics_samples,
    summarize_ics_telemetry,
)


def test_spread_tail_gap_cap_prevents_abqaiq_ho_and_silver_efp_blowups() -> None:
    # HO before Abqaiq (2019-09-03): calm spread_atr=0.0008 would otherwise allow 10 lots -> -$22k (-8.9% DD).
    # With outright_price=$1.90, 1.5% outright shock = 0.0285 ($1,197/spread) -> capped to 4 lots at 2% ($5k) gap cap!
    gap_ho = spread_tail_gap_cap_lots(
        equity=250_000.0,
        spread_atr=0.0008,
        spec=SPECS["HO"],
        outright_price=1.90,
    )
    assert gap_ho == 4

    qty_ho, bind_ho = size_e1_spread_lots(
        equity=250_000.0,
        spread_atr=0.0008,
        spread_std_20=0.0008,
        spec=SPECS["HO"],
        margin_available=100_000.0,
        vol_share=0.5,
        stop_atr_mult=3.5,
        max_lots=10,
        outright_price=1.90,
    )
    assert qty_ho == 4 and bind_ho == "tail_gap_cap"

    # SI before Aug-2020 EFP squeeze: calm spread_atr=0.015 ($75/spread) allowed 6 lots -> -$16.1k (-6.4% DD).
    # With outright_price=$24.50, 1.5% shock = 0.3675 ($1,837.5/spread) -> capped to 2 lots!
    qty_si, bind_si = size_spread_contracts(
        equity=250_000.0,
        spread_atr=0.015,
        spec=SPECS["SI"],
        margin_available=100_000.0,
        outright_price=24.50,
    )
    assert qty_si == 2 and bind_si == "tail_gap_cap"

    # Expanding historical spread shock also binds cleanly when larger than outright_shock
    qty_hist, bind_hist = size_spread_contracts(
        equity=250_000.0,
        spread_atr=0.015,
        spec=SPECS["SI"],
        margin_available=100_000.0,
        outright_price=24.50,
        max_hist_shock_pts=0.55,  # $2,750/spread -> max 1 lot at $5,000 gap budget
    )
    assert qty_hist == 1 and bind_hist == "tail_gap_cap"


def test_ics_telemetry_honest_l1_vs_last_only_and_summary(tmp_path: Path) -> None:
    db = tmp_path / "ics.sqlite3"
    t1 = datetime(2026, 12, 15, 16, 0, tzinfo=UTC)  # 11:00 ET -> RTH
    t2 = datetime(2026, 12, 15, 16, 5, tzinfo=UTC)

    # 1. True L1 Barchart sample (CL tick=0.01, pv=$1,000): F1 bid/ask 75.88/75.90 (2 ticks), F2 75.51/75.53 (2 ticks)
    # Two-leg crossing half-spread = 0.5 * (0.02 + 0.02) = 0.02 = 2.0 ticks ($20/spread)
    s_l1 = build_ics_sample(
        root="CL",
        source="barchart_l1",
        now_utc=t1,
        f1_contract="CLF27",
        f2_contract="CLG27",
        f1_last=75.89,
        f1_bid=75.88,
        f1_ask=75.90,
        f1_vol=145_000.0,
        f2_last=75.52,
        f2_bid=75.51,
        f2_ask=75.53,
        f2_vol=125_000.0,
        native_ics_bid=0.36,
        native_ics_ask=0.37,  # native ICS 1-tick wide -> 0.5 tick ($5) half-spread!
        leg_ts_skew_s=1.2,
    )
    assert s_l1.l1_bid_ask_available is True
    assert s_l1.session_kind == "rth"
    assert s_l1.two_leg_half_spread_ticks == 2.0
    assert s_l1.two_leg_half_spread_usd == 20.0
    assert s_l1.native_ics_half_spread_ticks == 0.5
    assert s_l1.native_ics_half_spread_usd == 5.0

    # 2. CNBC last-only sample MUST NOT fabricate bid/ask
    s_cnbc = build_ics_sample(
        root="CL",
        source="cnbc_last_only",
        now_utc=t2,
        f1_contract="@CL.1",
        f2_contract="@CL.2",
        f1_last=75.92,
        f2_last=75.53,
        leg_ts_skew_s=3.0,
    )
    assert s_cnbc.l1_bid_ask_available is False
    assert s_cnbc.two_leg_half_spread_ticks is None
    assert s_cnbc.native_ics_half_spread_ticks is None
    assert s_cnbc.spread_last == 0.39  # jump of 0.02 (2 ticks) from 0.37

    assert record_ics_samples(db, [s_l1, s_cnbc]) == 2
    summary = summarize_ics_telemetry(db)
    assert summary["total_samples"] == 2
    cl = summary["by_root"]["CL"]
    assert cl["samples"] == 2
    assert cl["l1_samples"] == 1
    assert cl["two_leg_half_spread_ticks"]["p50"] == 2.0
    assert cl["native_ics_half_spread_ticks"]["p50"] == 0.5
    assert cl["intraday_step_jump_ticks_p50"] == 2.0

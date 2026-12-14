"""Tests for stitched roll-adjusted backtester, drift-free synthetic feed, ANXIETY rebalance & OOS live gate."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from macrosentiment.api.app import create_app
from macrosentiment.backtest.runner import BacktestConfig, run_stitched_backtest
from macrosentiment.backtest.stitched_data import (
    load_contracts_from_csv_dir,
    parse_contract_symbol,
    stitch_continuous_roll_adjusted,
    stitch_multi_contract_series,
)
from macrosentiment.config import DEFAULT_FEAR_FLOOR, DEFAULT_FEAR_KAPPA, Settings
from macrosentiment.core.commodity import SPECS, add_bdays, cycle_contracts, holidays_for_range
from macrosentiment.core.oos_gate import (
    OOSGateReport,
    check_live_trading_allowed,
    evaluate_oos_gate,
)
from macrosentiment.core.pit import PITRecord, cot_available_ts
from macrosentiment.core.regime import Regime
from macrosentiment.core.risk import REGIME_MULTIPLIER
from macrosentiment.core.sizing_c import m_fear
from macrosentiment.data.commodities_feed import SyntheticCommodityFeed, UniverseWarmupBundle
from macrosentiment.engine import Engine, EngineError, Hub
from macrosentiment.store import Store


def test_parse_contract_symbol_variants():
    assert parse_contract_symbol("CLZ24") == ("CL", 2024, 12)
    assert parse_contract_symbol("@CLZ24") == ("CL", 2024, 12)
    assert parse_contract_symbol("MCLF2027") == ("CL", 2027, 1)
    assert parse_contract_symbol("MGCG26") == ("GC", 2026, 2)
    assert parse_contract_symbol("CH26") == ("ZC", 2026, 3)
    assert parse_contract_symbol("ZWN25") == ("ZW", 2025, 7)
    assert parse_contract_symbol("INVALID") is None


def test_rebalanced_anxiety_and_preserved_fear_protection():
    assert REGIME_MULTIPLIER[Regime.PANIC] == pytest.approx(0.35)
    assert 0.85 <= REGIME_MULTIPLIER[Regime.ANXIETY] <= 1.00
    assert REGIME_MULTIPLIER[Regime.ANXIETY] == pytest.approx(0.90)
    assert REGIME_MULTIPLIER[Regime.CALM] == pytest.approx(1.0)
    # M_fear protection remains intact (default kappa/floor: max(floor, 1 / (1 + kappa * f_tilde)))
    assert m_fear(0.0) == pytest.approx(1.0)
    assert m_fear(1.0) == pytest.approx(1.0 / (1.0 + DEFAULT_FEAR_KAPPA))
    assert m_fear(2.0) == pytest.approx(1.0 / (1.0 + 2.0 * DEFAULT_FEAR_KAPPA))
    assert m_fear(5.0) == pytest.approx(max(DEFAULT_FEAR_FLOOR, 1.0 / (1.0 + 5.0 * DEFAULT_FEAR_KAPPA)))
    assert m_fear(1.0, kappa=0.5) == pytest.approx(1.0 / 1.5)
    assert m_fear(50.0) == pytest.approx(DEFAULT_FEAR_FLOOR)  # floor


def test_stitch_multi_contract_eliminates_roll_splice_jumps():
    spec = SPECS["CL"]
    hol = holidays_for_range(2024, 2027)
    # Build 60 consecutive business days spanning at least two CME CL roll dates.
    days: list[date] = []
    d = date(2025, 1, 2)
    for _ in range(60):
        days.append(d)
        d = add_bdays(d, 1, hol)

    # Every individual contract moves +0.50/day, with a massive +5.00 contango step per month.
    # A naive stitch would inject a +5.00 spike on roll day; Panama stitching must produce +0.50 cleanly.
    all_contracts: set[tuple[int, int]] = set()
    for dt in days:
        all_contracts.update(cycle_contracts(spec, dt, count=4, hol=hol))
    contracts: dict[tuple[int, int], dict[date, tuple[float, float, float, float, float]]] = {}
    for idx, dt in enumerate(days):
        for cy, cm in all_contracts:
            month_offset = (cy - 2025) * 12 + cm
            px = 70.0 + 5.0 * month_offset + 0.50 * idx
            contracts.setdefault((cy, cm), {})[dt] = (px - 0.1, px + 0.2, px - 0.2, px, 10_000.0)

    pit_avail, _ = cot_available_ts(date(2025, 1, 7))
    pit = [
        PITRecord(
            series="cot_mm_net_CL",
            event_ts=datetime(2025, 1, 7, 21, 0, tzinfo=UTC),
            publish_ts=pit_avail,
            available_ts=pit_avail,
            value=0.18,
        )
    ]
    bars = stitch_multi_contract_series(spec, contracts, pit_records=pit, hol=hol)
    assert len(bars) == 60
    roll_bars = [b for b in bars if b.rolled_today]
    assert len(roll_bars) >= 2
    # Latest bar satisfies CME Panama convention panama_close == close
    assert bars[-1].panama_close == pytest.approx(bars[-1].close)
    # Every single session (including roll days!) records exact +0.50 held PnL and continuous Panama step
    for prev_b, b in zip(bars[:-1], bars[1:], strict=True):
        assert b.pnl_pts_1d == pytest.approx(0.50, abs=1e-6)
        assert (b.panama_close - prev_b.panama_close) == pytest.approx(0.50, abs=1e-6)
        assert b.f2 > b.f1 and b.f3 > b.f2  # observed contango curve preserved
    # PIT COT is invisible before Friday 15:30 ET (2025-01-10) and visible after
    pre_release = [b for b in bars if b.ts < pit_avail]
    post_release = [b for b in bars if b.ts >= pit_avail]
    assert all(b.cot_mm_net_pct_oi is None for b in pre_release)
    assert all(b.cot_mm_net_pct_oi == pytest.approx(0.18) for b in post_release)


def test_stitch_continuous_strips_roll_date_overnight_gap():
    spec = SPECS["CL"]
    hol = holidays_for_range(2024, 2027)
    days: list[date] = []
    d = date(2025, 1, 2)
    for _ in range(45):
        days.append(d)
        d = add_bdays(d, 1, hol)

    # Simulate continuous front-month feed that jumps +$4.00 overnight on CME roll date while intraday move is +$0.20
    cont: dict[date, tuple[float, float, float, float, float]] = {}
    px = 75.0
    prev_c1: tuple[int, int] | None = None
    for dt in days:
        c1 = cycle_contracts(spec, dt, count=1, hol=hol)[0]
        rolled = prev_c1 is not None and prev_c1 != c1
        op = px + 4.0 if rolled else px
        cl = op + 0.20
        cont[dt] = (op, cl + 0.1, op - 0.1, cl, 5000.0)
        px = cl
        prev_c1 = c1

    bars, stats = stitch_continuous_roll_adjusted(spec, cont, hol=hol)
    assert stats["roll_events"] >= 1
    assert bars[-1].panama_close == pytest.approx(bars[-1].close)
    for prev_b, b in zip(bars[:-1], bars[1:], strict=True):
        # Overnight +4.00 splice jump must be completely removed from held_ret_1d and Panama continuity
        assert b.pnl_pts_1d == pytest.approx(0.20, abs=1e-6)
        assert (b.panama_close - prev_b.panama_close) == pytest.approx(0.20, abs=1e-6)


def test_load_contracts_from_csv_dir(tmp_path: Path):
    # Create two individual contract CSV files in a directory
    (tmp_path / "GCJ25.csv").write_text(
        "date,open,high,low,close,volume\n"
        "2025-02-03,2800,2810,2795,2805,1000\n"
        "2025-02-04,2805,2820,2800,2815,1200\n",
        encoding="utf-8",
    )
    (tmp_path / "GCM25.csv").write_text(
        "date,open,high,low,close,volume\n"
        "2025-02-03,2820,2830,2815,2825,900\n"
        "2025-02-04,2825,2840,2820,2835,1100\n",
        encoding="utf-8",
    )
    bundle, meta = load_contracts_from_csv_dir(tmp_path)
    assert "GC" in meta.roots
    bars = bundle.bars_by_root["GC"]
    assert len(bars) == 2
    assert bars[0].f1 == pytest.approx(2805.0)
    assert bars[0].f2 == pytest.approx(2825.0)


def test_synthetic_feed_is_drift_free():
    feed = SyntheticCommodityFeed(seed=123)
    bundle = feed.warmup_universe(warmup_days=260)
    # Across 8 commodities × ~259 daily returns (~2,072 samples), zero-drift martingale mean return is ~0.
    all_rets = [
        b.held_ret_1d
        for bars in bundle.bars_by_root.values()
        for b in bars
        if b.held_ret_1d is not None and b.session_close
    ]
    assert len(all_rets) > 1500
    mean_daily = sum(all_rets) / len(all_rets)
    # Old upward drift was ~+0.00015/5m bar; symmetric zero-drift mean over 2,000+ daily bars stays well within ±0.002
    assert abs(mean_daily) < 0.002


def test_oos_gate_evaluation_and_live_enforcement(tmp_path: Path):
    # 1. Passing H5+H6, unproven H3 (<10 OOS trades)
    rep_h56_only = evaluate_oos_gate(
        dataset="cme_5y",
        oos_window="2023-01-01 -> 2026-12-01",
        oos_days=500,
        strategy_profile="balanced",
        anxiety_mult=0.90,
        portfolio_excess_sharpe=0.72,
        portfolio_return_pct=28.0,
        tbill_return_pct=12.0,
        fear_ablation_pct=3.5,
        max_dd_pct=-6.4,
        h56_excess_sharpe=0.75,
        h56_excess_return_pct=15.0,
        h56_trades=95,
        h3_excess_sharpe=0.0,
        h3_excess_return_pct=0.0,
        h3_trades=0,
        signal_suite_passed=True,
    )
    assert rep_h56_only.approved_for_live is True
    assert rep_h56_only.components["H5+H6"].passed is True
    assert rep_h56_only.components["H3"].passed is False

    # Save & reload roundtrip (save() populates signature_mode/integrity_sha256)
    gate_file = tmp_path / "oos_gate.json"
    saved_rep = rep_h56_only.save(gate_file)
    reloaded = OOSGateReport.load(gate_file)
    assert reloaded == saved_rep

    # Live check passes for H5+H6 alone, blocks when H3 is enabled
    ok_56, blockers_56 = check_live_trading_allowed(reloaded, enabled_hypotheses={"H5", "H6"})
    assert ok_56 is True and blockers_56 == []
    ok_h3, blockers_h3 = check_live_trading_allowed(reloaded, enabled_hypotheses={"H5", "H6", "H3"})
    assert ok_h3 is False and any("H3" in b for b in blockers_h3)

    # 1b. signal_suite_passed=None must block approval and live trading
    rep_no_suite = evaluate_oos_gate(
        dataset="cme_5y",
        oos_window="2023-01-01 -> 2026-12-01",
        oos_days=500,
        strategy_profile="balanced",
        anxiety_mult=0.90,
        portfolio_excess_sharpe=0.72,
        portfolio_return_pct=28.0,
        tbill_return_pct=12.0,
        fear_ablation_pct=3.5,
        max_dd_pct=-6.4,
        h56_excess_sharpe=0.75,
        h56_excess_return_pct=15.0,
        h56_trades=95,
        h3_excess_sharpe=0.0,
        h3_excess_return_pct=0.0,
        h3_trades=0,
        signal_suite_passed=None,
    )
    assert rep_no_suite.approved_for_live is False
    ok_ns, blockers_ns = check_live_trading_allowed(rep_no_suite, enabled_hypotheses={"H5", "H6"})
    assert ok_ns is False and any("signal_suite_passed=None" in b for b in blockers_ns)

    # 2. Failing H5+H6 blocks live trading completely
    rep_fail = evaluate_oos_gate(
        dataset="cme_5y",
        oos_window="2023-01-01 -> 2026-12-01",
        oos_days=500,
        strategy_profile="balanced",
        anxiety_mult=0.90,
        portfolio_excess_sharpe=-0.12,
        portfolio_return_pct=8.0,
        tbill_return_pct=12.0,
        fear_ablation_pct=1.0,
        max_dd_pct=-11.0,
        h56_excess_sharpe=-0.15,
        h56_excess_return_pct=-4.0,
        h56_trades=80,
        h3_excess_sharpe=-0.20,
        h3_excess_return_pct=-1.0,
        h3_trades=15,
    )
    assert rep_fail.approved_for_live is False
    ok_fail, blockers_fail = check_live_trading_allowed(rep_fail, enabled_hypotheses={"H5", "H6"})
    assert ok_fail is False and len(blockers_fail) >= 1


def test_engine_enforces_oos_gate_in_live_mode_and_exposes_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from macrosentiment.config import config_hash
    from macrosentiment.core.oos_gate import current_code_commit

    missing_gate = tmp_path / "missing_oos_gate.json"
    monkeypatch.setenv("MSA_OOS_GATE_SIGNING_KEY", "unit-test-gate-key")
    monkeypatch.delenv("MSA_OOS_GATE_SIGNING_KEY_FILE", raising=False)
    monkeypatch.delenv("MSA_BURNIN_SIGNING_KEY_FILE", raising=False)

    # Paper mode is NEVER blocked even without a gate file, and exposes /api/oos-gate read-only
    paper_settings = Settings(
        db_path=tmp_path / "paper.sqlite3",
        feed="synthetic",
        active_roots=("CL",),
        warmup_days=10,
        autostart=False,
        execution_adapter="paper",
        oos_gate_path=missing_gate,
    )
    paper_eng = Engine(paper_settings, Store(paper_settings.db_path), hub=Hub())
    paper_eng.start()
    assert paper_eng.status == "running"
    with TestClient(create_app(paper_settings, engine=paper_eng)) as client:
        gate_resp = client.get("/api/oos-gate").json()
        assert gate_resp["enforced"] is False
        assert gate_resp["present"] is False
        assert gate_resp["live_trading_allowed"] is False
        snap_gate = client.get("/api/state").json()["engine"]["oos_gate"]
        assert snap_gate["enforced"] is False

    # Live adapter ("ibkr") with missing gate file: start() raises EngineError and autostart stays paused
    live_settings = Settings(
        db_path=tmp_path / "live_blocked.sqlite3",
        feed="synthetic",
        active_roots=("CL",),
        warmup_days=10,
        autostart=True,
        execution_adapter="ibkr",
        oos_gate_path=missing_gate,
    )
    live_eng = Engine(live_settings, Store(live_settings.db_path), hub=Hub())
    assert live_eng.hypotheses["H3"].enabled is False  # unproven H3 auto-disabled on live boot
    live_eng.warmup()
    assert live_eng.status == "paused"  # autostart refused by OOS gate!
    with pytest.raises(EngineError, match="OOS excess-Sharpe gate"):
        live_eng.start()

    cur_sha = current_code_commit()
    cur_cfg_hash = config_hash(live_eng._build_config_snapshot())

    # Write a passing H5+H6 gate WITHOUT HMAC: live start() must reject unsigned artifacts
    pass_h56 = evaluate_oos_gate(
        dataset="cme_5y",
        oos_window="2022 -> 2026",
        oos_days=600,
        strategy_profile="balanced",
        anxiety_mult=0.90,
        portfolio_excess_sharpe=0.65,
        portfolio_return_pct=25.0,
        tbill_return_pct=12.0,
        fear_ablation_pct=2.5,
        max_dd_pct=-5.5,
        h56_excess_sharpe=0.68,
        h56_excess_return_pct=13.0,
        h56_trades=120,
        h3_excess_sharpe=0.0,
        h3_excess_return_pct=0.0,
        h3_trades=0,
        signal_suite_passed=True,
        code_commit=cur_sha,
        config_hash=cur_cfg_hash,
    )
    pass_h56.save(missing_gate, signing_key=b"")
    with pytest.raises(EngineError, match="HMAC-SHA256"):
        live_eng.start()

    # Mismatched config_hash must also be blocked even when HMAC-signed
    bad_cfg = evaluate_oos_gate(
        dataset="cme_5y",
        oos_window="2022 -> 2026",
        oos_days=600,
        strategy_profile="balanced",
        anxiety_mult=0.90,
        portfolio_excess_sharpe=0.65,
        portfolio_return_pct=25.0,
        tbill_return_pct=12.0,
        fear_ablation_pct=2.5,
        max_dd_pct=-5.5,
        h56_excess_sharpe=0.68,
        h56_excess_return_pct=13.0,
        h56_trades=120,
        h3_excess_sharpe=0.0,
        h3_excess_return_pct=0.0,
        h3_trades=0,
        signal_suite_passed=True,
        code_commit=cur_sha,
        config_hash="0000000000000000",
    )
    bad_cfg.save(missing_gate)
    with pytest.raises(EngineError, match="config_hash mismatch"):
        live_eng.start()

    # Properly HMAC-signed + commit/config-bound H5+H6 gate: live start() succeeds, enabling H3 stays blocked
    pass_h56.save(missing_gate)
    live_eng.start()
    assert live_eng.status == "running"
    with pytest.raises(EngineError, match="H3 blocked for live"):
        live_eng.set_hypothesis("H3", True)

    # Once H3 also passes OOS excess Sharpe > 0 with >= 10 trades, enabling H3 succeeds
    pass_both = evaluate_oos_gate(
        dataset="cme_5y",
        oos_window="2022 -> 2026",
        oos_days=600,
        strategy_profile="balanced",
        anxiety_mult=0.90,
        portfolio_excess_sharpe=0.80,
        portfolio_return_pct=31.0,
        tbill_return_pct=12.0,
        fear_ablation_pct=2.5,
        max_dd_pct=-5.5,
        h56_excess_sharpe=0.68,
        h56_excess_return_pct=13.0,
        h56_trades=120,
        h3_excess_sharpe=0.45,
        h3_excess_return_pct=4.5,
        h3_trades=22,
        signal_suite_passed=True,
        code_commit=cur_sha,
        config_hash=cur_cfg_hash,
    )
    pass_both.save(missing_gate)
    live_eng.set_hypothesis("H3", True)
    assert live_eng.hypotheses["H3"].enabled is True


def test_oos_gate_tamper_hmac_and_live_account_bypass_prevention(tmp_path: Path):
    from dataclasses import replace as dc_replace

    gate_file = tmp_path / "oos_gate.json"
    rep = evaluate_oos_gate(
        dataset="cme_5y",
        oos_window="2022 -> 2026",
        oos_days=600,
        strategy_profile="balanced",
        anxiety_mult=0.90,
        portfolio_excess_sharpe=0.80,
        portfolio_return_pct=31.0,
        tbill_return_pct=12.0,
        fear_ablation_pct=2.5,
        max_dd_pct=-5.5,
        h56_excess_sharpe=0.68,
        h56_excess_return_pct=13.0,
        h56_trades=120,
        h3_excess_sharpe=0.0,
        h3_excess_return_pct=0.0,
        h3_trades=0,
        signal_suite_passed=True,
    )
    key = b"test-secret-signing-key"
    signed = rep.save(gate_file, signing_key=key)

    # Valid HMAC passes
    ok_signed, reasons_signed = check_live_trading_allowed(
        signed, enabled_hypotheses={"H5", "H6"}, signing_key=key, require_hmac=True
    )
    assert ok_signed is True and reasons_signed == []

    # Tampering with a metric invalidates integrity_sha256 & HMAC
    tampered = dc_replace(signed, portfolio_excess_sharpe=9.99)
    ok_tampered, reasons_tampered = check_live_trading_allowed(
        tampered, enabled_hypotheses={"H5", "H6"}, signing_key=key, require_hmac=True
    )
    assert ok_tampered is False and any("integrity_sha256" in r for r in reasons_tampered)

    # Missing HMAC when signing key is active is blocked
    unsigned = rep.save(gate_file, signing_key=None)
    ok_unsigned, reasons_unsigned = check_live_trading_allowed(
        unsigned, enabled_hypotheses={"H5", "H6"}, signing_key=key, require_hmac=True
    )
    assert ok_unsigned is False and any("HMAC-SHA256" in r for r in reasons_unsigned)

    # MSA_REQUIRE_OOS_GATE=0 (require_oos_gate_for_live=False) is ONLY allowed on IBKR paper accounts (DU*/DF*)
    missing_gate = tmp_path / "missing.json"
    ibkr_paper_settings = Settings(
        db_path=tmp_path / "ibkr_paper.sqlite3",
        feed="synthetic",
        active_roots=("CL",),
        warmup_days=10,
        autostart=False,
        execution_adapter="ibkr",
        broker_account_id="DU1234567",
        require_oos_gate_for_live=False,
        oos_gate_path=missing_gate,
    )
    paper_ibkr_eng = Engine(ibkr_paper_settings, Store(ibkr_paper_settings.db_path), hub=Hub())
    paper_ibkr_eng.start()
    assert paper_ibkr_eng.status == "running"

    # Reusing MSA_REQUIRE_OOS_GATE=0 on a live U* account MUST still enforce the OOS gate!
    ibkr_live_settings = Settings(
        db_path=tmp_path / "ibkr_live.sqlite3",
        feed="synthetic",
        active_roots=("CL",),
        warmup_days=10,
        autostart=False,
        execution_adapter="ibkr",
        broker_account_id="U1234567",
        require_oos_gate_for_live=False,
        oos_gate_path=missing_gate,
    )
    live_ibkr_eng = Engine(ibkr_live_settings, Store(ibkr_live_settings.db_path), hub=Hub())
    with pytest.raises(EngineError, match="OOS excess-Sharpe gate"):
        live_ibkr_eng.start()


def test_unreadable_signing_key_file_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from macrosentiment.core.oos_gate import OOSGateKeyError, resolve_oos_gate_signing_key

    bad_key_file = tmp_path / "does_not_exist.key"
    monkeypatch.setenv("MSA_OOS_GATE_SIGNING_KEY_FILE", str(bad_key_file))
    with pytest.raises(OOSGateKeyError, match="not readable"):
        resolve_oos_gate_signing_key()

    empty_key_file = tmp_path / "empty.key"
    empty_key_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("MSA_OOS_GATE_SIGNING_KEY_FILE", str(empty_key_file))
    with pytest.raises(OOSGateKeyError, match="empty"):
        resolve_oos_gate_signing_key()

    # check_live_trading_allowed catches OOSGateKeyError and returns blocked (never unsigned pass)
    rep = evaluate_oos_gate(
        dataset="cme_5y",
        oos_window="2022 -> 2026",
        oos_days=600,
        strategy_profile="balanced",
        anxiety_mult=0.90,
        portfolio_excess_sharpe=0.80,
        portfolio_return_pct=31.0,
        tbill_return_pct=12.0,
        fear_ablation_pct=2.5,
        max_dd_pct=-5.5,
        h56_excess_sharpe=0.68,
        h56_excess_return_pct=13.0,
        h56_trades=120,
        h3_excess_sharpe=0.0,
        h3_excess_return_pct=0.0,
        h3_trades=0,
        signal_suite_passed=True,
    )
    ok, reasons = check_live_trading_allowed(rep, enabled_hypotheses={"H5", "H6"}, require_hmac=True)
    assert ok is False and any("empty" in r for r in reasons)


def test_stitched_backtest_runner_smoke():
    # Fast causal smoke run over 320 daily stitched sessions (60d cal + 260d OOS)
    feed = SyntheticCommodityFeed(seed=7)
    bundle = feed.warmup_universe(warmup_days=320)
    daily_only = {
        r: [b for b in bars if b.session_close]
        for r, bars in bundle.bars_by_root.items()
    }
    univ = UniverseWarmupBundle(
        bars_by_root=daily_only,
        pit_records=[],
        news_items=[],
        provider_health={"source": "unit_test_stitched"},
        option_surfaces={},
        ticks_by_root={},
    )
    cfg = BacktestConfig(
        label="Balanced Smoke",
        preset="balanced",
        active_roots=("CL", "GC"),
        starting_equity=100_000.0,
        cal_days=60,
        anxiety_mult=0.90,
    )
    res = run_stitched_backtest(univ, cfg, dataset_label="unit_test_stitched")
    assert res.oos_days >= 252
    assert math.isfinite(res.excess_sharpe_vs_tbill)
    assert res.oos_gate is not None
    assert "H5+H6" in res.oos_gate.components and "H3" in res.oos_gate.components


def test_next_open_fills_gap_adjusts_book_and_twins():
    from dataclasses import replace as dc_replace

    feed = SyntheticCommodityFeed(seed=7)
    bundle = feed.warmup_universe(warmup_days=320)
    # Inject deterministic +0.50 overnight gap on every OOS session open after bar[60]
    gapped_daily: dict[str, list[Any]] = {}
    for r, bars in bundle.bars_by_root.items():
        daily = [b for b in bars if b.session_close]
        out_bars = []
        for idx, b in enumerate(daily):
            if idx >= 61:
                out_bars.append(dc_replace(b, open=daily[idx - 1].close + 0.50))
            else:
                out_bars.append(b)
        gapped_daily[r] = out_bars

    univ = UniverseWarmupBundle(
        bars_by_root=gapped_daily,
        pit_records=[],
        news_items=[],
        provider_health={"source": "unit_test_next_open"},
        option_surfaces={},
        ticks_by_root={},
    )
    base_cfg = BacktestConfig(
        label="SameClose",
        preset="balanced",
        active_roots=("CL", "GC"),
        starting_equity=100_000.0,
        cal_days=60,
        anxiety_mult=0.90,
        next_open_fills=False,
    )
    close_res = run_stitched_backtest(univ, base_cfg, dataset_label="unit_test_next_open")
    open_res = run_stitched_backtest(
        univ,
        dc_replace(base_cfg, label="NextOpen", next_open_fills=True),
        dataset_label="unit_test_next_open",
    )
    assert close_res.fills > 0 and open_res.fills == close_res.fills
    assert open_res.final_equity != close_res.final_equity
    # Twins must also be gap-adjusted in next-open mode (not pinned to same-close twin cash)
    close_no_fear = round(close_res.total_ret_pct - close_res.fear_ablation_pct, 2)
    open_no_fear = round(open_res.total_ret_pct - open_res.fear_ablation_pct, 2)
    close_no_trim = round(close_res.total_ret_pct - close_res.trim_ablation_pct, 2)
    open_no_trim = round(open_res.total_ret_pct - open_res.trim_ablation_pct, 2)
    assert open_no_fear != close_no_fear
    assert open_no_trim != close_no_trim

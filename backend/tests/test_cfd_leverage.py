"""CFD leverage & percentage margin schedule tests (20:1 / 5% Gold, 10:1 / 10% Other Commodities)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from macrosentiment.broker.futures_paper import FuturesPaperBroker, ParallelLedgerSuite, stressed_margin
from macrosentiment.config import DEFAULT_CFD_PORTFOLIO_LEVERAGE_CAP, Settings, max_gross_leverage
from macrosentiment.core.commodity import SPECS, UNIVERSE_ORDER
from macrosentiment.core.regime import Regime
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store


def test_cfd_margin_rates_and_max_leverage():
    gc = SPECS["GC"]
    assert gc.cfd_margin_rate == pytest.approx(0.05)
    assert gc.cfd_max_leverage == pytest.approx(20.0)
    assert gc.margin_for_price(3_800.0, prefer_micro=True, margin_model="cfd") == pytest.approx(0.05 * 3_800.0 * 10.0)

    for root in ("CL", "NG", "SI", "HG", "ZC", "ZS", "ZW"):
        spec = SPECS[root]
        assert spec.cfd_margin_rate == pytest.approx(0.10), root
        assert spec.cfd_max_leverage == pytest.approx(10.0), root
        pv = spec.exec_point_value(True)
        assert spec.margin_for_price(100.0, prefer_micro=True, margin_model="cfd") == pytest.approx(0.10 * 100.0 * pv)

    assert max_gross_leverage("cfd") == pytest.approx(DEFAULT_CFD_PORTFOLIO_LEVERAGE_CAP)
    assert max_gross_leverage("cfd", cfd_portfolio_cap=20.0) == pytest.approx(20.0)
    assert max_gross_leverage("cme") == pytest.approx(3.0)


def test_stressed_margin_cfd_vs_cme():
    gc = SPECS["GC"]
    cl = SPECS["CL"]
    # CFD mode uses exact 5% (Gold) / 10% (Others) regardless of Panic/Anxiety stress
    assert stressed_margin(gc, Regime.PANIC, True, price=3_800.0, margin_model="cfd") == pytest.approx(1_900.0)
    assert stressed_margin(cl, Regime.PANIC, True, price=80.0, margin_model="cfd") == pytest.approx(800.0)
    # Legacy CME mode preserves fixed USD schedule with 1.5x Anxiety/Panic multiplier
    assert stressed_margin(gc, Regime.CALM, True, price=3_800.0, margin_model="cme") == pytest.approx(1_150.0)
    assert stressed_margin(gc, Regime.PANIC, True, price=3_800.0, margin_model="cme") == pytest.approx(1_725.0)


def test_broker_and_engine_report_cfd_margins_and_20x_cap(tmp_path):
    broker = FuturesPaperBroker(starting_equity=10_000.0, prefer_micro=True, lot_step=0.001, margin_model="cfd")
    t0 = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
    broker.rebalance_direction_book(
        ts=t0,
        root="GC",
        contract="GCG27",
        target_qty=0.1,  # 0.1 MGC * 10 oz * $3,800 = $3,800 notional -> 5% = $190
        ref_price=3_800.0,
        atr_1d=50.0,
        regime=Regime.CALM,
    )
    broker.rebalance_direction_book(
        ts=t0,
        root="CL",
        contract="CLF27",
        target_qty=0.2,  # 0.2 MCL * 100 bbl * $80 = $1,600 notional -> 10% = $160
        ref_price=80.0,
        atr_1d=2.0,
        regime=Regime.CALM,
    )
    used = broker.initial_margin_used({"GC": Regime.PANIC, "CL": Regime.ANXIETY})
    # Fill slippage shifts entry slightly, so verify against exact position notionals * (5% GC / 10% CL)
    gc_notional = broker.positions["direction:GC"].notional_usd
    cl_notional = broker.positions["direction:CL"].notional_usd
    assert used == pytest.approx(0.05 * gc_notional + 0.10 * cl_notional, rel=1e-6)

    # Engine snapshot reports 5.0x default CFD portfolio gross_notional_cap while preserving 20:1 GC / 10:1 other specs
    s_cfd = Settings(
        db_path=tmp_path / "cfd.sqlite3",
        feed="synthetic",
        starting_equity=10_000.0,
        active_roots=UNIVERSE_ORDER,
        warmup_days=50,
        autostart=False,
        fractional=True,
        margin_model="cfd",
    )
    eng = Engine(s_cfd, Store(s_cfd.db_path), hub=Hub())
    eng.warmup()
    snap = eng.snapshot()
    assert snap.engine.margin_model == "cfd"
    assert snap.portfolio.gross_notional_cap == pytest.approx(
        DEFAULT_CFD_PORTFOLIO_LEVERAGE_CAP * snap.portfolio.equity, abs=1.0
    )
    for root in UNIVERSE_ORDER:
        cs = snap.commodities[root]
        expected_rate = 0.05 if root == "GC" else 0.10
        expected_lev = 20.0 if root == "GC" else 10.0
        assert cs.margin_rate == pytest.approx(expected_rate)
        assert cs.max_leverage == pytest.approx(expected_lev)
        assert cs.margin_per_contract == pytest.approx(expected_rate * cs.close * cs.point_value, abs=0.02)
    eng.close()
    eng.store.close()

    suite = ParallelLedgerSuite(starting_equity=10_000.0, prefer_micro=True, lot_step=0.001, margin_model="cfd")
    assert suite.margin_model == "cfd"

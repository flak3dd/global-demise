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
    assert any(r.id == "cfd_realistic" for r in snap.portfolio.ledgers)


def test_cfd_edge_cost_spread_widening_and_swap_drag():
    from macrosentiment.core.edge_cost import (
        cfd_spread_bps,
        estimate_direction_edge_cost,
        estimate_tactical_edge_cost,
    )

    ng = SPECS["NG"]
    assert cfd_spread_bps(ng, Regime.CALM) < cfd_spread_bps(ng, Regime.EUPHORIA)
    assert cfd_spread_bps(ng, Regime.EUPHORIA) < cfd_spread_bps(ng, Regime.ANXIETY)
    assert cfd_spread_bps(ng, Regime.ANXIETY) < cfd_spread_bps(ng, Regime.PANIC)

    # Undated CFD carries OTC spread + 3% p.a. dealer swap markup over 21-day hold (0 separate CME commission).
    undated = estimate_direction_edge_cost(
        spec=ng,
        regime=Regime.CALM,
        price=3.0,
        vol_fc_ann=0.35,
        direction=0.20,
        cur_qty=0.0,
        target_qty=0.5,
        prefer_micro=True,
        lot_step=0.001,
        gate_enabled=True,
        margin_model="cfd",
        cfd_dated=False,
    )
    dated = estimate_direction_edge_cost(
        spec=ng,
        regime=Regime.CALM,
        price=3.0,
        vol_fc_ann=0.35,
        direction=0.20,
        cur_qty=0.0,
        target_qty=0.5,
        prefer_micro=True,
        lot_step=0.001,
        gate_enabled=True,
        margin_model="cfd",
        cfd_dated=True,
    )
    cme = estimate_direction_edge_cost(
        spec=ng,
        regime=Regime.CALM,
        price=3.0,
        vol_fc_ann=0.35,
        direction=0.20,
        cur_qty=0.0,
        target_qty=0.5,
        prefer_micro=True,
        lot_step=0.001,
        gate_enabled=True,
        margin_model="cme",
    )
    assert undated.margin_model == "cfd"
    assert undated.commission_usd == 0.0
    assert undated.spread_usd > 0.0
    assert undated.financing_usd > 0.0
    assert dated.financing_usd == 0.0
    assert undated.total_cost_usd > dated.total_cost_usd
    assert undated.total_cost_usd > cme.total_cost_usd

    # Moderate conviction in Anxiety clears CME commission+slip but gets suppressed by undated CFD spread+swap
    weak_cme = estimate_direction_edge_cost(
        spec=SPECS["ZC"],
        regime=Regime.ANXIETY,
        price=450.0,
        vol_fc_ann=0.22,
        direction=0.45,
        cur_qty=0.0,
        target_qty=0.5,
        prefer_micro=True,
        lot_step=0.001,
        gate_enabled=True,
        margin_model="cme",
    )
    weak_cfd = estimate_direction_edge_cost(
        spec=SPECS["ZC"],
        regime=Regime.ANXIETY,
        price=450.0,
        vol_fc_ann=0.22,
        direction=0.45,
        cur_qty=0.0,
        target_qty=0.5,
        prefer_micro=True,
        lot_step=0.001,
        gate_enabled=True,
        margin_model="cfd",
        cfd_dated=False,
    )
    assert weak_cme.suppressed is False
    assert weak_cfd.suppressed is True

    # Tactical CFD estimate includes 5-day financing when undated, 0 when dated
    tac_undated = estimate_tactical_edge_cost(
        spec=SPECS["CL"],
        regime=Regime.CALM,
        price=75.0,
        qty=1.0,
        stop_atr=1.5,
        k_stop=2.0,
        target_r=2.0,
        margin_model="cfd",
        cfd_dated=False,
    )
    tac_dated = estimate_tactical_edge_cost(
        spec=SPECS["CL"],
        regime=Regime.CALM,
        price=75.0,
        qty=1.0,
        stop_atr=1.5,
        k_stop=2.0,
        target_r=2.0,
        margin_model="cfd",
        cfd_dated=True,
    )
    assert tac_undated.financing_usd > 0.0
    assert tac_dated.financing_usd == 0.0


def test_cfd_mco_buffer_cap_enforced_in_engine(tmp_path):
    """Internal MCO safety buffer caps initial margin at equity / cfd_min_mco_buffer."""
    from dataclasses import replace

    s = Settings(
        db_path=tmp_path / "mco_buf.sqlite3",
        feed="synthetic",
        starting_equity=10_000.0,
        active_roots=("CL", "GC"),
        warmup_days=50,
        autostart=False,
        fractional=True,
        margin_model="cfd",
        cfd_max_portfolio_leverage=10.0,
        cfd_min_mco_buffer=10.0,  # strict 10x buffer -> max $1,000 total margin on $10k equity
    )
    eng = Engine(s, Store(s.db_path), hub=Hub())
    eng.warmup()
    eng.broker.positions.clear()
    t0 = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
    # Pre-load GC using ~$988 margin (leaving only ~$12 headroom under 10x buffer on $10k equity,
    # tighter than single-name stop risk so cfd_mco_buffer_cap is strictly the binding constraint).
    eng.broker.rebalance_direction_book(
        ts=t0,
        root="GC",
        contract="GCG27",
        target_qty=0.52,  # 0.52 * 10 * 3800 * 5% ≈ $988 margin
        ref_price=3_800.0,
        atr_1d=50.0,
        regime=Regime.CALM,
    )
    slot_cl = eng.slots["CL"]
    assert slot_cl.last_feats is not None and slot_cl.last_bar is not None
    slot_cl.last_feats = replace(
        slot_cl.last_feats,
        direction=1.0,
        vol_fc_ann=0.15,
        f_tilde=0.0,
        f_vel=0.0,
        atr_1d=1.5,
    )
    slot_cl.regime.state = Regime.CALM
    regimes = {r: Regime.CALM for r in eng.slots}
    timed, _, binding, _, _ = eng._compute_root_target("CL", eng.broker.equity(), 1.5, regimes)
    px_cl = eng._mark_price_for("CL") or slot_cl.last_bar.close
    cl_margin = abs(timed) * SPECS["CL"].margin_for_price(px_cl, prefer_micro=True, margin_model="cfd")
    gc_margin = abs(eng.broker.positions["direction:GC"].qty) * SPECS["GC"].margin_for_price(
        eng.broker.positions["direction:GC"].mark_price, prefer_micro=True, margin_model="cfd"
    )
    assert gc_margin + cl_margin <= eng.broker.equity() / s.cfd_min_mco_buffer + 1.0
    assert binding == "cfd_mco_buffer_cap"
    eng.close()
    eng.store.close()


def test_cfd_realistic_twin_zero_tbill_swap_spread_and_50pct_mco():
    from macrosentiment.broker.futures_paper import CFD_REALISTIC_LEDGER_ID

    # 1. Flat CFD realistic ledger earns 0% T-bill interest (strictly lags tbill_cash)
    flat_suite = ParallelLedgerSuite(starting_equity=10_000.0, prefer_micro=True, lot_step=0.001, margin_model="cfd")
    for _ in range(5):
        flat_suite.on_daily_settlement(
            active_roots=("CL",),
            prices={"CL": 80.0},
            contracts={"CL": "CLF27"},
            directions={"CL": 0.0},
            rv_anns={"CL": 0.25},
            vol_fc_anns={"CL": 0.25},
            f_tildes={"CL": 0.0},
            fear_risings={"CL": False},
            atr_1ds={"CL": 2.0},
            regimes={"CL": Regime.CALM},
            m_cb=1.0,
            m_corrs={"CL": 1.0},
            m_events={"CL": 1.0},
            n_eff=1.0,
        )
    assert flat_suite.cfd_realistic.cash == pytest.approx(10_000.0)
    assert flat_suite.tbill_cash.cash > 10_000.0

    # 2. Active undated CFD realistic ledger pays OTC spread on entry + daily overnight swap markup
    active_suite = ParallelLedgerSuite(starting_equity=50_000.0, prefer_micro=True, lot_step=0.001, margin_model="cfd")
    for _ in range(3):
        active_suite.on_daily_settlement(
            active_roots=("CL",),
            prices={"CL": 80.0},
            contracts={"CL": "CLF27"},
            directions={"CL": 0.90},
            rv_anns={"CL": 0.28},
            vol_fc_anns={"CL": 0.28},
            f_tildes={"CL": 0.1},
            fear_risings={"CL": False},
            atr_1ds={"CL": 2.0},
            regimes={"CL": Regime.CALM},
            m_cb=1.0,
            m_corrs={"CL": 1.0},
            m_events={"CL": 1.0},
            n_eff=1.0,
        )
    assert active_suite.cfd_realistic.positions.get("CL", 0.0) > 0.0
    assert active_suite.cfd_realistic.cumulative_spread_cost > 0.0
    assert active_suite.cfd_realistic.cumulative_swap_cost > 0.0
    cfd_row = next(r for r in active_suite.summary(50_000.0, 1) if r["id"] == CFD_REALISTIC_LEDGER_ID)
    assert cfd_row["swap_cost"] > 0.0
    assert cfd_row["spread_cost"] > 0.0
    assert cfd_row["mco_liquidations"] == 0

    # 3. Dated CFD twin incurs zero overnight swap
    dated_suite = ParallelLedgerSuite(
        starting_equity=50_000.0, prefer_micro=True, lot_step=0.001, margin_model="cfd", cfd_dated=True
    )
    for _ in range(3):
        dated_suite.on_daily_settlement(
            active_roots=("CL",),
            prices={"CL": 80.0},
            contracts={"CL": "CLF27"},
            directions={"CL": 0.90},
            rv_anns={"CL": 0.28},
            vol_fc_anns={"CL": 0.28},
            f_tildes={"CL": 0.1},
            fear_risings={"CL": False},
            atr_1ds={"CL": 2.0},
            regimes={"CL": Regime.CALM},
            m_cb=1.0,
            m_corrs={"CL": 1.0},
            m_events={"CL": 1.0},
            n_eff=1.0,
        )
    assert dated_suite.cfd_realistic.positions.get("CL", 0.0) > 0.0
    assert dated_suite.cfd_realistic.cumulative_swap_cost == 0.0

    # 4. Statutory 50% Margin Close-Out triggers forced liquidation on severe adverse mark
    mco_suite = ParallelLedgerSuite(starting_equity=10_000.0, prefer_micro=True, lot_step=0.001, margin_model="cfd")
    # Open a leveraged 5x long CL position ($50,000 notional -> $5,000 initial margin -> 50% MCO threshold = $2,500)
    mco_suite.cfd_realistic.set_target("CL", "CLF27", 6.25, 80.0, Regime.CALM, prefer_micro=True)
    assert mco_suite.cfd_realistic.mco_liquidations == 0
    # Drop CL from $80 to $67 (-$13 * 6.25 * 100 = -$8,125 PnL -> equity < $2,093.75 = 50% of new margin $4,187.50)
    mco_suite.mark_bar("CL", "CLF27", 67.0, 10_000.0)
    assert mco_suite.cfd_realistic.mco_liquidations == 1
    assert mco_suite.cfd_realistic.positions.get("CL", 0.0) == 0.0
    assert mco_suite.cfd_realistic.cash >= 0.0


def test_cfd_broker_charges_spread_not_commission_and_pays_no_tbill():
    """CFD economics: no exchange commission, half-spread in the fill price, financing debit, 0% T-bill yield."""
    from macrosentiment.broker.futures_paper import cfd_spread_bps

    cfd = FuturesPaperBroker(starting_equity=10_000.0, lot_step=0.001, margin_model="cfd")
    cme = FuturesPaperBroker(starting_equity=10_000.0, lot_step=0.001, margin_model="cme")
    spec = SPECS["CL"]
    assert cfd.commission(spec, 1.0) == 0.0
    assert cme.commission(spec, 1.0) > 0.0
    ts = datetime(2026, 11, 20, 19, 30, tzinfo=UTC)
    f_cfd, _ = cfd.rebalance_direction_book(
        ts=ts, root="CL", contract="CLZ26", target_qty=0.05, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )
    f_cme, _ = cme.rebalance_direction_book(
        ts=ts, root="CL", contract="CLZ26", target_qty=0.05, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )
    assert f_cfd is not None and f_cme is not None
    assert f_cfd.price > f_cme.price  # buyer pays half the OTC spread on top of the slippage ticks
    assert f_cfd.slippage_pts >= 0.5 * (cfd_spread_bps(spec, Regime.CALM) / 10_000.0) * 80.0
    assert cfd.accrue_daily_tbill() == 0.0 and cme.accrue_daily_tbill() > 0.0
    cash_before = cfd.cash
    fin = cfd.accrue_daily_cfd_financing()
    assert fin > 0.0 and cfd.cash == pytest.approx(cash_before - fin)
    assert cme.accrue_daily_cfd_financing() == 0.0
    dated = FuturesPaperBroker(starting_equity=10_000.0, lot_step=0.001, margin_model="cfd", cfd_dated=True)
    assert dated.accrue_daily_cfd_financing() == 0.0

"""Fractional-contract mode (MSA_FRACTIONAL): small accounts trade every market in lot-step fractions."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from macrosentiment.broker.futures_paper import FuturesPaperBroker, ParallelLedgerSuite, fee_per_contract
from macrosentiment.config import DEFAULT_MIN_TRADE_NOTIONAL, STRATEGY_PROFILES, Settings
from macrosentiment.core.commodity import SPECS, UNIVERSE_ORDER
from macrosentiment.core.regime import Regime
from macrosentiment.core.risk import floor_to_step, position_size
from macrosentiment.core.sizing_c import apply_timing, target_contracts_detailed
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store

T0 = datetime(2026, 11, 20, 19, 30, tzinfo=UTC)
CL_10K = dict(
    equity=10_000.0, direction=0.4, sigma_target_ann=0.30, sigma_fc_ann=0.35, price=87.61, point_value=100.0,
    n_eff=3.0, stop_atr=2.0, k_stop=3.0, daily_atr=2.0, risk_frac=0.015, margin_per_contract=1_200.0,
    margin_available=3_000.0, m_fear_c=0.6,
)  # fmt: skip


def _frac_broker(**kw) -> FuturesPaperBroker:
    base = dict(starting_equity=10_000.0, lot_step=0.001, min_trade_notional=100.0, min_commission=0.10)
    base.update(kw)
    return FuturesPaperBroker(**base)


def test_floor_to_step_rounds_toward_zero_without_float_noise():
    assert floor_to_step(0.0399999, 0.001) == 0.039
    assert floor_to_step(-0.0411, 0.001) == -0.041
    assert floor_to_step(0.003, 0.001) == 0.003  # 0.003 / 0.001 = 2.9999… in floats
    assert floor_to_step(0.0004, 0.001) == 0.0


def test_fractional_sizing_keeps_size_under_every_cap():
    whole, frac, binding = target_contracts_detailed(**CL_10K)
    assert whole == 0 and binding.startswith("lot_rounding")  # whole lots: $10k floors to 0
    q, frac_f, b_f = target_contracts_detailed(**CL_10K, lot_step=0.001)
    assert q > 0 and q == floor_to_step(frac, 0.001) and frac_f == pytest.approx(frac)
    assert b_f == binding.split("(")[1].rstrip(")")  # same binding cap, no rounding prefix
    # Each cap still binds: a tighter stop budget shrinks the fractional target to the stop cap
    q_stop, _, b_stop = target_contracts_detailed(**{**CL_10K, "risk_frac": 0.0001}, lot_step=0.001)
    raw_stop = 10_000.0 * 0.0001 * 1.0 / (3.0 * 2.0 * 100.0)
    assert b_stop == "stop_cap" and q_stop == floor_to_step(raw_stop, 0.001) < q
    q_m, _, b_m = target_contracts_detailed(**{**CL_10K, "margin_available": 12.0}, lot_step=0.001)
    assert b_m == "margin_cap" and q_m == pytest.approx(0.01)
    # Whole-lot helpers are ignored in fractional mode (nothing to round up)
    q2, _, _ = target_contracts_detailed(**CL_10K, lot_step=0.001, min_lot_frac=0.01, hold_qty=1, hold_frac=0.75)
    assert q2 == q
    short, _, _ = target_contracts_detailed(**{**CL_10K, "direction": -0.4}, lot_step=0.001)
    assert short == -q
    assert position_size(10_000.0, 0.015, 2.0, 3.0, 100.0, 2.0, 1.0) == 0
    assert position_size(10_000.0, 0.015, 2.0, 3.0, 100.0, 2.0, 1.0, lot_step=0.001) == pytest.approx(0.25)


def test_fractional_band_uses_lot_step_floor():
    assert apply_timing(0.040, 0.044, False, band=0.15, min_change=0.001) == 0.040  # 10% < 15% band
    assert apply_timing(0.040, 0.050, False, band=0.15, min_change=0.001) == 0.050
    assert apply_timing(0.040, 0.0, False, band=0.15, min_change=0.001) == 0.0  # exits always pass
    assert apply_timing(0, 0.05, False, band=0.15) == 0  # whole-lot default: < 1 lot never trades


def test_fractional_pnl_matches_notional_move_and_commission_scales():
    b = _frac_broker()
    spec = SPECS["CL"]
    pv = spec.exec_point_value(True)  # MCL: 100 bbl
    fill, _ = b.rebalance_direction_book(
        ts=T0, root="CL", contract="CLZ26", target_qty=0.0397, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )
    assert fill is not None and fill.qty == 0.039  # rounded down to the lot step
    assert fill.commission == pytest.approx(0.10)  # 0.039 × $0.85 = $0.033 → $0.10 floor
    pos = b.positions["direction:CL"]
    assert pos.notional_usd == pytest.approx(0.039 * 80.0 * pv)
    pos.mark_price = pos.entry_price + 2.5
    assert pos.unrealized_pnl == pytest.approx(0.039 * 2.5 * pv)  # = notional change
    cash0 = b.cash
    close, n = b.rebalance_direction_book(
        ts=T0 + timedelta(days=1), root="CL", contract="CLZ26", target_qty=0, ref_price=pos.mark_price,
        atr_1d=2.0, regime=Regime.CALM,
    )  # fmt: skip
    assert n == 1 and close is not None and close.qty == -0.039
    gross = (close.price - pos.entry_price) * 0.039 * pv
    assert close.realized_pnl == pytest.approx(gross - 0.10)
    assert b.cash - cash0 == pytest.approx(gross - 0.10)
    # A large fractional fill pays the proportional fee, not the floor
    assert b.commission(spec, 2.5) == pytest.approx(2.5 * fee_per_contract(spec, True))
    # Margin scales with quantity (CFD 5% for Gold; legacy CME keeps fixed exec_margin)
    b_cfd = _frac_broker(margin_model="cfd")
    b_cfd.rebalance_direction_book(
        ts=T0, root="GC", contract="GCZ26", target_qty=0.05, ref_price=3_900.0, atr_1d=40.0, regime=Regime.CALM
    )
    gc_pos = b_cfd.positions["direction:GC"]
    assert b_cfd.direction_margin_used({"GC": Regime.CALM}) == pytest.approx(0.05 * gc_pos.notional_usd)

    b_cme = FuturesPaperBroker(
        starting_equity=10_000.0, prefer_micro=True, lot_step=0.001, min_trade_notional=100.0, min_commission=0.10,
        margin_model="cme",
    )
    b_cme.rebalance_direction_book(
        ts=T0, root="GC", contract="GCZ26", target_qty=0.05, ref_price=3_900.0, atr_1d=40.0, regime=Regime.CALM
    )
    assert b_cme.direction_margin_used({"GC": Regime.CALM}) == pytest.approx(0.05 * SPECS["GC"].exec_margin(True))


def test_minimum_trade_size_skips_dust_but_never_blocks_exits():
    b = _frac_broker()
    fill, _ = b.rebalance_direction_book(  # 0.01 MCL × $80 × 100 = $80 < $100 minimum
        ts=T0, root="CL", contract="CLZ26", target_qty=0.01, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )
    assert fill is None and "direction:CL" not in b.positions
    b.rebalance_direction_book(
        ts=T0, root="CL", contract="CLZ26", target_qty=0.05, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )
    add, _ = b.rebalance_direction_book(  # +0.005 = $40 resize → skipped
        ts=T0, root="CL", contract="CLZ26", target_qty=0.055, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )
    assert add is None and b.direction_position("CL") == 0.05
    flip, _ = b.rebalance_direction_book(  # flip into a $40 short ⇒ just close
        ts=T0, root="CL", contract="CLZ26", target_qty=-0.005, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )
    assert flip is not None and b.direction_position("CL") == 0
    b.rebalance_direction_book(
        ts=T0, root="CL", contract="CLZ26", target_qty=0.02, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )  # $160 opens
    out, _ = b.rebalance_direction_book(  # exit of a sub-minimum remainder still goes through
        ts=T0, root="CL", contract="CLZ26", target_qty=0, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )
    assert out is not None and b.direction_position("CL") == 0


def test_fractional_roll_trim_and_snapshot_round_trip():
    b = _frac_broker()
    b.rebalance_direction_book(
        ts=T0, root="CL", contract="CLZ26", target_qty=0.5, ref_price=70.0, atr_1d=2.0, regime=Regime.CALM
    )
    fill, status = b.apply_overlay_trim(ts=T0, root="CL", hypothesis="H2a", ref_price=70.0, atr_1d=2.0,
                                        regime=Regime.CALM, frac=0.10, max_cum=0.30)  # fmt: skip
    assert status == "filled" and fill is not None and fill.qty == pytest.approx(-0.05)
    assert b.direction_position("CL") == pytest.approx(0.45)
    assert b.positions["direction:CL"].trimmed_qty == pytest.approx(0.05)
    tiny = _frac_broker()
    tiny.rebalance_direction_book(
        ts=T0, root="CL", contract="CLZ26", target_qty=0.05, ref_price=70.0, atr_1d=2.0, regime=Regime.CALM
    )
    # An 8% cut (balanced default) of 0.05 contracts is 0.004 ($28 at $70 x PV 100): under MSA_MIN_TRADE_NOTIONAL
    # ($100), but it is a *de-risking* fill, so it is exempt from the USD filter and goes through (review §5: the
    # filter rejected every trim, leaving 0 overlay trims executed vs 42 below_min_trim).
    tiny_fill, tiny_status = tiny.apply_overlay_trim(ts=T0, root="CL", hypothesis="H2a", ref_price=70.0, atr_1d=2.0,
                                                    regime=Regime.CALM)  # fmt: skip
    assert tiny_status == "filled" and tiny_fill is not None and tiny_fill.qty == pytest.approx(-0.004)
    assert tiny.direction_position("CL") == pytest.approx(0.046)
    # Quantity rounding is still enforced independently of the USD filter: with the filter off, a trim that rounds
    # to 0 lots is skipped (spec §7.1 never rounds 0 up to 1).
    zero = _frac_broker(min_trade_notional=0.0)
    zero.rebalance_direction_book(
        ts=T0, root="CL", contract="CLZ26", target_qty=0.005, ref_price=70.0, atr_1d=2.0, regime=Regime.CALM
    )
    assert zero.direction_position("CL") == pytest.approx(0.005)
    assert zero.apply_overlay_trim(ts=T0, root="CL", hypothesis="H2a", ref_price=70.0, atr_1d=2.0,
                                   regime=Regime.CALM)[1] == "below_min_trim"  # fmt: skip
    rec = b.execute_calendar_roll(ts=T0, root="CL", to_contract="CLF27", near_price=70.0, far_price=70.4, atr_1d=2.0)
    assert rec is not None and rec.qty == pytest.approx(0.45)
    assert rec.roll_cost_usd == pytest.approx(2 * 0.45 * 0.85 + 0.45 * 0.01 * 100.0)
    assert b.positions["direction:CL"].contract == "CLF27"
    restored = FuturesPaperBroker.from_snapshot(b.snapshot())
    assert restored.lot_step == 0.001 and restored.direction_position("CL") == pytest.approx(0.45)
    assert restored.equity() == pytest.approx(b.equity())


def test_whole_lot_mode_is_unchanged():
    assert Settings().fractional is False  # dataclass default: whole lots (tests and regression runs)
    b = FuturesPaperBroker(starting_equity=10_000.0)
    assert b.quantize(0.97) == 0 and b.commission(SPECS["CL"], 3) == pytest.approx(3 * 0.85)
    fill, _ = b.rebalance_direction_book(
        ts=T0, root="CL", contract="CLZ26", target_qty=1, ref_price=1.0, atr_1d=0.1, regime=Regime.CALM
    )
    assert fill is not None and fill.qty == 1 and isinstance(fill.qty, int)  # no minimum notional in whole lots
    led = ParallelLedgerSuite(starting_equity=10_000.0)
    assert all(not bk.fractional for bk in led.profile_books.values())
    assert all(bk.fractional for bk in ParallelLedgerSuite(lot_step=0.001).profile_books.values())


def test_from_env_fractional_default_on_and_override(monkeypatch):
    for k in ("MSA_FRACTIONAL", "MSA_LOT_STEP", "MSA_MIN_TRADE_NOTIONAL", "MSA_MIN_COMMISSION"):
        monkeypatch.delenv(k, raising=False)
    s = Settings.from_env()
    assert s.fractional and (s.lot_step, s.min_trade_notional, s.min_commission) == (
        0.001,
        DEFAULT_MIN_TRADE_NOTIONAL,
        0.10,
    )
    assert DEFAULT_MIN_TRADE_NOTIONAL == 300.0
    monkeypatch.setenv("MSA_FRACTIONAL", "0")
    assert Settings.from_env().fractional is False


def test_intervention_stats_separates_operator_from_system_exits():
    """Review §4.4: operator flattens must be visible and separable from strategy attribution."""
    b = _frac_broker()
    assert b.intervention_stats() == {
        "closed_trades": 0,
        "operator_flatten": 0,
        "system_exits": 0,
        "intervention_rate": 0.0,
        "operator_net_pnl": 0.0,
        "system_net_pnl": 0.0,
    }
    for i, target in enumerate((0.05, 0.04)):
        b.rebalance_direction_book(
            ts=T0 + timedelta(minutes=i), root="CL", contract="CLZ26", target_qty=target, ref_price=70.0,
            atr_1d=2.0, regime=Regime.CALM,
        )  # fmt: skip
    b.flatten_all(T0 + timedelta(minutes=5), {"CL": 71.0}, {}, "operator_flatten")
    st = b.intervention_stats()
    assert st["closed_trades"] == 1 and st["operator_flatten"] == 1 and st["system_exits"] == 0
    assert st["intervention_rate"] == pytest.approx(1.0)
    assert st["operator_net_pnl"] == pytest.approx(b.closed_trades[0].net_pnl)
    assert st["system_net_pnl"] == pytest.approx(0.0)
    # A system exit is attributed to the strategy, not the operator.
    b.rebalance_direction_book(
        ts=T0 + timedelta(minutes=6), root="GC", contract="GCG27", target_qty=-0.05, ref_price=2500.0,
        atr_1d=30.0, regime=Regime.CALM,
    )  # fmt: skip
    b.flatten_all(T0 + timedelta(minutes=7), {"GC": 2490.0}, {}, "daily_settlement_rebalance")
    st2 = b.intervention_stats()
    assert (st2["closed_trades"], st2["operator_flatten"], st2["system_exits"]) == (2, 1, 1)
    assert st2["intervention_rate"] == pytest.approx(0.5)
    assert st2["system_net_pnl"] != pytest.approx(0.0)


def _engine(tmp_path: Path, fractional: bool) -> Engine:
    s = Settings(
        db_path=tmp_path / f"f{int(fractional)}.sqlite3", world_db_path=tmp_path / "w.sqlite3", feed="synthetic",
        starting_equity=10_000.0, active_roots=UNIVERSE_ORDER, warmup_days=120, sigma_target_ann=0.30,
        book_risk_frac=0.015, seed=7, conflicts_enabled=False, fractional=fractional,
        min_trade_notional=100.0,  # this test pins lot-step reach across all 8 markets; live default is $300
        profile=replace(STRATEGY_PROFILES["balanced"], entry_threshold=0.0, rebalance_band=0.15),
    )  # fmt: skip
    e = Engine(s, Store(s.db_path), hub=Hub())
    e.warmup()
    return e


def test_profile_shadows_size_in_fractional_mode(tmp_path):
    """Fractional mode must reach every shadow book, not just the twins.

    ``ShadowSleeveBook.quantize`` earlier truncated to whole contracts when no lot step was configured, which
    silently flattened the strategy-profile shadows in fractional runs (they size in lot steps but keep their own
    no-trade threshold). This pins the invariant that every non-cash ledger actually trades.
    """
    eng = _engine(tmp_path, True)
    for _ in range(400):
        b, n, _ = eng._syn_feed.next_bars()
        eng.step_bars(b, n, broadcast=False)
    books = {
        "no_fear": eng.ledgers.no_fear,
        "no_trim": eng.ledgers.no_trim,
        "passive_roll": eng.ledgers.passive_roll,
        "fractional_shadow": eng.ledgers.fractional_shadow,
        **{f"profile_{k}": b for k, b in eng.ledgers.profile_books.items()},
    }
    flat = [n for n, b in books.items() if b.trades == 0]
    assert not flat, f"ledgers never traded in fractional mode: {flat}"
    assert eng.ledgers.tbill_cash.trades == 0  # the cash hurdle stays flat by construction


def test_10k_account_trades_all_eight_markets_only_in_fractional_mode(tmp_path):
    frac = _engine(tmp_path, True)
    whole = _engine(tmp_path, False)
    assert frac.lot_step == 0.001 and whole.lot_step is None
    for root in UNIVERSE_ORDER:
        sf, sw = frac.slots[root], whole.slots[root]
        assert sw.target_contracts == 0  # $10k: every whole-lot target floors to 0
        if abs(sf.fractional_target) >= 0.001:
            assert sf.target_contracts != 0, root
            assert (sf.target_contracts > 0) == (sf.fractional_target > 0)
            # Held position inside the symmetric rebalance_band may stay within 1/(1-band) of current raw target
            band_bound = abs(sf.fractional_target) / max(1e-6, 1.0 - frac.profile.rebalance_band) + frac.lot_step
            assert abs(sf.target_contracts) <= band_bound + 1e-9  # never above caps + no-trade band
    held = {r for r in UNIVERSE_ORDER if frac.broker.direction_position(r) != 0}
    assert held == set(UNIVERSE_ORDER)
    assert whole.broker.positions == {} and whole.broker.fills == []
    snap = frac.snapshot()
    assert all(isinstance(c.target_contracts, float) for c in snap.commodities.values())
    assert any(not float(p.qty).is_integer() for p in snap.portfolio.positions)
    gross = sum(p.notional_usd for p in frac.broker.positions.values())
    assert 0 < gross <= 3.0 * frac.broker.equity()

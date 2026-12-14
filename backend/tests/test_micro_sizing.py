"""Micro-contract sizing: lots are denominated in the exec (micro) contract end to end (v3.2.1).

Root-cause note (Nov 2026): the live CL/GC ``fractional_target`` values (0.56-0.61, -0.20) are already
in MCL / MGC lots, not full-size contracts. They round to 0 because today's vol / stop caps allow
less than one micro at $250k, not because the micro conversion is skipped.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from macrosentiment.broker.futures_paper import FuturesPaperBroker, fee_per_contract
from macrosentiment.config import Settings
from macrosentiment.core.commodity import SPECS, exec_contract_code
from macrosentiment.core.regime import Regime
from macrosentiment.core.sizing_c import (
    check_min_account,
    min_equity_for_one_lot,
    target_contracts_detailed,
)
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store

EQ = 250_633.0


def _size(pv: float, margin: float, **kw):
    base = dict(
        equity=EQ,
        direction=0.5,
        sigma_target_ann=0.10,
        sigma_fc_ann=0.25,
        price=87.61,
        point_value=pv,
        n_eff=2.0,
        stop_atr=1.2,
        k_stop=3.0,
        daily_atr=1.2,
        risk_frac=0.006,
        margin_per_contract=margin,
        margin_available=200_000.0,
    )
    base.update(kw)
    return target_contracts_detailed(**base)


def _calm_inputs_for_full_frac(target_full: float) -> dict:
    """Pick |direction| so the full-size (CL, pv=1000) vol target is exactly ``target_full`` contracts."""
    price, sig_t, sig_fc, n_eff = 87.61, 0.10, 0.25, 2.0
    d = target_full * price * 1_000 / (EQ * (sig_t / sig_fc) / n_eff)
    # quiet tape (ATR 0.6) so the vol target, not the stop cap, binds
    return {"direction": d, "price": price, "sigma_fc_ann": sig_fc, "stop_atr": 0.6, "daily_atr": 0.6}


def test_cl_0559_full_size_target_becomes_5_mcl():
    kw = _calm_inputs_for_full_frac(0.559)
    spec = SPECS["CL"]
    w_full, f_full, b_full = _size(spec.point_value, spec.initial_margin, **kw)
    w_mic, f_mic, b_mic = _size(spec.exec_point_value(True), spec.exec_margin(True), **kw)
    assert w_full == 0 and b_full == "lot_rounding (vol_target)"
    assert f_full == pytest.approx(0.559, abs=1e-6)
    assert f_mic == pytest.approx(5.59, abs=1e-5)  # exactly 10x: MCL = 1/10 CL
    assert 5 <= w_mic <= 6 and b_mic == "vol_target"


def test_gc_short_full_size_target_becomes_2_mgc():
    spec = SPECS["GC"]
    price = 3887.6
    d = -0.217 * price * spec.point_value / (EQ * (0.10 / 0.12) / 2.0)
    kw = dict(direction=d, price=price, sigma_fc_ann=0.12, stop_atr=15.0, daily_atr=15.0)
    w_full, _, _ = _size(spec.point_value, spec.initial_margin, **kw)
    w_mic, f_mic, _ = _size(spec.exec_point_value(True), spec.exec_margin(True), **kw)
    assert w_full == 0
    assert f_mic == pytest.approx(-2.17, abs=1e-4) and w_mic == -2


def test_live_cl_state_is_already_in_micro_lots_and_stop_cap_binds():
    """Reconstruction of the 14 Nov 2026 live CL snapshot (Anxiety, ATR 3.80, sigma_fc 46%)."""
    w, f, b = _size(
        100.0,
        990.0,
        direction=0.4366,
        sigma_fc_ann=0.4624,
        stop_atr=3.797,
        daily_atr=3.797,
        m_regime=0.65,
        m_corr=0.707,
    )
    assert f == pytest.approx(0.607, abs=0.005)  # MCL lots, as reported by /api/state
    assert w == 0 and b == "lot_rounding (stop_cap)"
    # One MCL risks 3 x 3.80 x $100 = $1,139 vs a $691 stop budget -> needs ~ $413k equity today.
    assert min_equity_for_one_lot(EQ, f, b) == pytest.approx(EQ / f, abs=1.0)
    assert 400_000 < EQ / f < 425_000
    # The min-equity gate is computed with the MICRO point value (full size would be 10x).
    chk_3 = check_min_account(equity=EQ, point_value=100.0, daily_atr=3.797, book_k_stop=3.0)
    assert chk_3.book_min_equity == pytest.approx(542_429, rel=1e-3)
    # Default book_k_stop=4.0 aligns with balanced profile dir_k_stop=4.0
    chk = check_min_account(equity=EQ, point_value=100.0, daily_atr=3.797)
    assert chk.book_min_equity == pytest.approx(chk_3.book_min_equity * (4.0 / 3.0), rel=1e-6)
    assert check_min_account(equity=EQ, point_value=1_000.0, daily_atr=3.797).book_min_equity == pytest.approx(
        10 * chk.book_min_equity
    )


@settings(max_examples=300, deadline=None)
@given(
    direction=st.floats(-1.0, 1.0).filter(lambda x: abs(x) > 1e-3),
    sig_fc=st.floats(0.05, 1.2),
    atr=st.floats(0.2, 8.0),
    m_reg=st.sampled_from([0.35, 0.5, 0.65, 1.0]),
    m_corr=st.floats(0.2, 1.0),
    m_cb=st.floats(0.1, 1.0),
    margin_avail=st.floats(500.0, 300_000.0),
    micro=st.booleans(),
)
def test_caps_are_applied_before_rounding(direction, sig_fc, atr, m_reg, m_corr, m_cb, margin_avail, micro):
    spec = SPECS["CL"]
    pv, mpc, price = spec.exec_point_value(micro), spec.exec_margin(micro), 87.61
    w, f, _ = _size(
        pv,
        mpc,
        direction=direction,
        sigma_fc_ann=sig_fc,
        stop_atr=atr,
        daily_atr=atr,
        m_regime=m_reg,
        m_corr=m_corr,
        m_cb=m_cb,
        margin_available=margin_avail,
    )
    scale = m_reg * m_corr * m_cb
    vt = EQ * abs(direction) * (0.10 / sig_fc) / 2.0 * scale / (price * pv)
    stop = EQ * 0.006 * m_cb * m_reg * m_corr / (3.0 * atr * pv)
    gap = EQ * 0.02 * m_cb * m_corr / (3.0 * atr * pv)
    marg = margin_avail / mpc
    assert abs(w) <= math.floor(min(vt, stop, gap, marg) + 1e-9)  # never rounds up past any cap
    assert abs(f) == pytest.approx(min(vt, stop, gap, marg), rel=1e-9)
    assert w == 0 or (w > 0) == (direction > 0)


def test_micro_pnl_fees_and_ticks_are_one_tenth_of_full_size():
    t0 = datetime(2026, 11, 20, 19, 30, tzinfo=UTC)
    out = {}
    for micro in (True, False):
        br = FuturesPaperBroker(starting_equity=250_000.0, prefer_micro=micro)
        br.rebalance_direction_book(
            ts=t0, root="CL", contract="CLF27", target_qty=10, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
        )
        br.rebalance_direction_book(
            ts=t0 + timedelta(hours=6),
            root="CL",
            contract="CLF27",
            target_qty=0,
            ref_price=82.0,
            atr_1d=2.0,
            regime=Regime.CALM,
        )
        (tr,) = br.closed_trades
        out[micro] = tr
    mic, full = out[True], out[False]
    assert mic.exec_symbol == "MCL" and full.exec_symbol == "CL"
    assert mic.qty == full.qty == 10
    assert mic.gross_pnl == pytest.approx(full.gross_pnl / 10.0, rel=1e-9)
    assert SPECS["CL"].exec_tick_value(True) == pytest.approx(SPECS["CL"].tick_value / 10.0)
    assert fee_per_contract(SPECS["CL"], True) < fee_per_contract(SPECS["CL"], False)
    for root, micro_sym in (("CL", "MCL"), ("GC", "MGC"), ("HG", "MHG")):
        s = SPECS[root]
        assert s.exec_symbol(True) == micro_sym
        assert s.exec_point_value(True) == pytest.approx(s.point_value / 10.0)
    assert SPECS["SI"].exec_point_value(True) == pytest.approx(SPECS["SI"].point_value / 5.0)  # SIL = 1,000 oz
    assert SPECS["NG"].micro is None  # no micro NG listed in this universe -> full size


def test_exec_contract_uses_micro_symbol_with_same_listed_month():
    assert exec_contract_code(SPECS["CL"], "CLF27", True) == "MCLF27"
    assert exec_contract_code(SPECS["GC"], "GCG27", True) == "MGCG27"
    assert exec_contract_code(SPECS["CL"], "CLF27", False) == "CLF27"
    assert exec_contract_code(SPECS["NG"], "NGF27", True) == "NGF27"


def _engine(tmp: Path, micro: bool) -> Engine:
    s = Settings(db_path=tmp / f"m{int(micro)}.sqlite3", feed="synthetic", prefer_micro=micro, autostart=False,
        starting_equity=250_000.0,
    )
    eng = Engine(s, Store(s.db_path), hub=Hub())
    eng.warmup()
    for _ in range(200):
        bars, news, _ = eng._syn_feed.next_bars()  # type: ignore[union-attr]
        eng.step_bars(bars, news, broadcast=False)
    return eng


def test_engine_micro_trades_at_250k_and_full_size_path_unchanged(tmp_path):
    mic = _engine(tmp_path, True)
    full = _engine(tmp_path, False)
    sm, sf = mic.snapshot(), full.snapshot()
    cm, cf = sm.commodities["CL"], sf.commodities["CL"]
    # micro: lots + units are MCL, full-size equivalents are exposed
    assert cm.exec_symbol == "MCL" and cm.point_value == 100.0 and cm.lot_ratio == pytest.approx(0.1)
    assert cm.exec_contract.startswith("MCL")
    assert cm.fractional_target_full == pytest.approx(cm.fractional_target * 0.1, abs=1e-3)
    assert any(f.exec_symbol == "MCL" for f in mic.broker.fills)  # micros actually trade at $250k
    # full-size path: unchanged semantics (exec = root, ratio 1, full equivalents identical)
    assert cf.exec_symbol == "CL" and cf.point_value == 1_000.0 and cf.lot_ratio == 1.0
    assert cf.exec_contract == cf.held_contract
    assert cf.fractional_target_full == pytest.approx(cf.fractional_target, abs=1e-3)
    assert all(f.exec_symbol in ("CL", "GC") for f in full.broker.fills)

"""Whole-run equity curve (`Engine.equity_history`, `/api/equity`): recording and downsampling."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from macrosentiment.config import Settings
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store


def _engine(tmp_path) -> Engine:
    settings = Settings(
        db_path=tmp_path / "eq.sqlite3",
        feed="synthetic",
        starting_equity=250_000.0,
        active_roots=("CL",),
        autostart=False,
    )
    return Engine(settings, Store(settings.db_path), hub=Hub())


def test_record_equity_replaces_same_ts_and_ignores_stale(tmp_path):
    eng = _engine(tmp_path)
    t0 = datetime(2026, 11, 13, 15, 0, tzinfo=UTC)
    eng._record_equity(t0, 250_000.0, {"tbill_cash": 250_000.0})
    eng._record_equity(t0, 250_010.0, {"tbill_cash": 250_001.0})  # same ts -> replace
    eng._record_equity(t0 - timedelta(minutes=5), 1.0, {})  # out of order -> ignored
    eng._record_equity(t0 + timedelta(minutes=5), 250_020.0, {})
    hist = eng.equity_history()
    assert [p.equity for p in hist.points] == [250_010.0, 250_020.0]
    assert hist.points[0].ledgers == {"tbill_cash": 250_001.0}
    assert hist.downsampled is False and hist.total_points == 2


def test_downsampling_keeps_extremes_and_endpoints(tmp_path):
    eng = _engine(tmp_path)
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    n = 10_000
    for i in range(n):
        eq = 250_000.0 + (i % 97)
        if i == 4_321:
            eq = 200_000.0  # deepest trough
        if i == 7_654:
            eq = 300_000.0  # highest peak
        eng._record_equity(t0 + timedelta(minutes=5 * i), eq, {})
    hist = eng.equity_history(max_points=200)
    assert hist.downsampled is True and hist.total_points == n
    assert len(hist.points) <= 200
    values = [p.equity for p in hist.points]
    assert min(values) == 200_000.0 and max(values) == 300_000.0
    assert hist.points[0].ts == t0
    assert hist.points[-1].ts == t0 + timedelta(minutes=5 * (n - 1))
    ts = [p.ts for p in hist.points]
    assert ts == sorted(ts) and len(set(ts)) == len(ts)


def test_step_ticks_marks_open_positions_and_triggers_intrabar_stops(tmp_path):
    from macrosentiment.data.commodities_feed import RawPriceTick

    eng = _engine(tmp_path)
    eng.warmup()
    assert len(eng.equity_curve) > 60  # includes 60 intraday 5m warmup bars, not just daily settlements

    cl_ticks = eng.ticks_for("CL", limit=500)
    assert len(cl_ticks) >= 250  # 60 x 5m warmup bars -> >= 300 1-minute sub-ticks
    tick_ts = [tp.ts for tp in cl_ticks]
    assert tick_ts == sorted(tick_ts) and len(set(tick_ts)) == len(tick_ts)

    # Ensure a known open direction position on CL to verify live tick mark-to-market & protective stop
    slot_cl = eng.slots["CL"]
    assert slot_cl.last_bar is not None
    contract = slot_cl.last_bar.held_contract
    base_px = slot_cl.last_bar.close
    t_base = (eng.market_time or datetime(2026, 6, 15, 18, 0, tzinfo=UTC)) + timedelta(seconds=10)
    fill_open, _ = eng.broker.rebalance_direction_book(
        ts=t_base,
        root="CL",
        contract=contract,
        target_qty=2,
        ref_price=base_px,
        atr_1d=1.5,
        regime=slot_cl.regime.state,
        reason="test_open_long",
    )
    if fill_open is not None:
        eng._record_fill(fill_open, pos_qty_after=2)

    pos = eng.broker.positions["direction:CL"]
    eq_before = eng.broker.equity()
    stop_px = pos.stop_price

    # 1. Tick +$1.00 higher -> mark-to-market equity, f1/f2/f3, change_pct, HWM & twin ledgers update live
    snap_before = eng.snapshot()
    f2_spread = snap_before.commodities["CL"].f2 - snap_before.commodities["CL"].f1
    gc_bar = eng.slots["GC"].last_bar
    assert gc_bar is not None
    gc_before_f1 = snap_before.commodities["GC"].f1

    t1 = t_base + timedelta(seconds=3)
    new_cl_px = round(pos.mark_price + 1.0, 2)
    new_gc_px = round(gc_bar.close + 2.5, 2)
    eng.step_ticks(
        {
            "CL": RawPriceTick(ts=t1, root="CL", contract=contract, price=new_cl_px, volume=25.0),
            "GC": RawPriceTick(ts=t1, root="GC", contract=gc_bar.held_contract, price=new_gc_px, volume=10.0),
        }
    )
    eq_after = eng.broker.equity()
    assert eq_after > eq_before
    snap = eng.snapshot()
    assert snap.commodities["CL"].close == round(new_cl_px, 4)
    assert snap.commodities["CL"].f1 == round(new_cl_px, 4)
    assert abs((snap.commodities["CL"].f2 - snap.commodities["CL"].f1) - f2_spread) < 1e-3
    assert snap.commodities["GC"].close == round(new_gc_px, 4)
    assert snap.commodities["GC"].f1 == round(new_gc_px, 4)
    assert snap.commodities["GC"].f1 != gc_before_f1
    assert snap.portfolio.equity == round(eq_after, 2)
    assert snap.breaker.hwm >= round(eq_after, 2)
    assert eng.ticks_for("CL", limit=1)[-1].equity == round(eq_after, 2)

    # 2. Tick breaches disaster stop intra-bar -> position closes and records FillView + TradeView
    t2 = t1 + timedelta(seconds=3)
    fills_before = len(eng.fills)
    trades_before = len(eng.trades)
    eng.step_ticks({"CL": RawPriceTick(ts=t2, root="CL", contract=contract, price=stop_px - 0.50, volume=80.0)})
    assert "direction:CL" not in eng.broker.positions
    assert len(eng.fills) == fills_before + 1
    assert len(eng.trades) == trades_before + 1
    stop_fill = eng.fills[-1]
    assert stop_fill.root == "CL"
    assert stop_fill.pos_qty_after == 0
    assert "stop" in stop_fill.reason

    # 3. Open H1 tactical position on 2nd contract -> ticks on front-month still mark 2nd contract P&L live
    second_c = slot_cl.last_bar.second_contract
    f2_ref = slot_cl.last_bar.f2
    t3 = t2 + timedelta(seconds=3)
    tac_fill = eng.broker.open_tactical(
        ts=t3,
        root="CL",
        contract=second_c,
        hypothesis="H1",
        lock_key="CL:panic:test",
        qty=1,
        ref_price=f2_ref,
        stop_atr=1.5,
        k_stop=2.0,
        target_r=2.0,
        horizon_ts=t3 + timedelta(hours=24),
        regime=slot_cl.regime.state,
    )
    assert tac_fill is not None
    eq_tac_0 = eng.broker.equity()
    t4 = t3 + timedelta(seconds=3)
    eng.step_ticks(
        {"CL": RawPriceTick(ts=t4, root="CL", contract=contract, price=slot_cl.last_bar.close + 1.25, volume=15.0)}
    )
    snap_tac = eng.snapshot()
    tac_pos_view = next(p for p in snap_tac.portfolio.positions if p.sleeve == "tactical" and p.root == "CL")
    assert tac_pos_view.mark_price > f2_ref
    assert eng.broker.equity() > eq_tac_0


"""Futures paper broker, margin calls, calendar rolls, limit locks, and twin ledgers (v3.2 §7–§11)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from macrosentiment.broker.futures_paper import FuturesPaperBroker, ParallelLedgerSuite, fee_per_contract
from macrosentiment.core.commodity import SPECS
from macrosentiment.core.regime import Regime
from macrosentiment.core.risk import concentration_cap
from macrosentiment.core.signals import Episode, EpisodeLocks, EpisodeTracker, decluster


def test_episode_merge_and_universe_declustering():
    t0 = datetime(2026, 3, 1, 14, 0, tzinfo=UTC)
    tr = EpisodeTracker("CL", "panic")
    id1 = tr.update(t0, True)
    assert id1 == "CL:panic:1"
    tr.update(t0 + timedelta(hours=4), False)
    # Re-entering within 24h merges into the same episode ID
    assert tr.update(t0 + timedelta(hours=18), True) == "CL:panic:1"
    tr.update(t0 + timedelta(hours=20), False)
    # Re-entering >24h later opens episode 2
    assert tr.update(t0 + timedelta(hours=50), True) == "CL:panic:2"

    # Universe-wide decluster merges overlapping CL + GC + NG episodes within [open, close + 2d]
    eps = [
        Episode("CL:panic:1", "CL", "panic", t0, t0 + timedelta(days=1)),
        Episode("NG:panic:1", "NG", "panic", t0 + timedelta(hours=12), t0 + timedelta(days=2)),
        Episode("GC:panic:1", "GC", "panic", t0 + timedelta(days=10), t0 + timedelta(days=11)),
    ]
    clusters = decluster(eps, now=t0 + timedelta(days=15))
    assert len(clusters) == 2
    assert len(clusters[0]) == 2 and len(clusters[1]) == 1


def test_episode_locks_reserve_consume_release():
    now = datetime(2026, 5, 1, 15, 0, tzinfo=UTC)
    locks = EpisodeLocks()
    assert locks.can_enter("H1", "CL:panic:1", now)[0]
    locks.reserve("H1", "CL:panic:1")
    assert not locks.can_enter("H1", "CL:panic:1", now)[0]
    locks.release("H1", "CL:panic:1")  # zero fill -> released!
    assert locks.can_enter("H1", "CL:panic:1", now)[0]
    locks.consume("H1", "CL:panic:1")
    assert not locks.can_enter("H1", "CL:panic:1", now)[0]


def test_calendar_roll_and_10pct_overlay_trims():
    t0 = datetime(2026, 11, 20, 19, 30, tzinfo=UTC)
    broker = FuturesPaperBroker(starting_equity=250_000.0, prefer_micro=True)

    # Open 12 MCL contracts long at $70.00
    fill, closed_cnt = broker.rebalance_direction_book(
        ts=t0,
        root="CL",
        contract="CLZ26",
        target_qty=12,
        ref_price=70.00,
        atr_1d=2.0,
        regime=Regime.CALM,
    )
    assert fill is not None and closed_cnt == 0
    assert broker.direction_position("CL") == 12

    # Roll CLZ26 -> CLF27 via calendar spread: 0 closed trades for probation, stop re-pegged
    roll = broker.execute_calendar_roll(
        ts=t0 + timedelta(days=1),
        root="CL",
        to_contract="CLF27",
        near_price=71.00,
        far_price=71.50,
        atr_1d=2.0,
    )
    assert roll is not None and roll.state == "BRACKET_REPEGGED"
    assert broker.positions["direction:CL"].contract == "CLF27"
    assert len(broker.closed_trades) == 0  # rolls never count as closed trades!

    # 3 successive 10% trims of 12 contracts -> 1 contract each (max_cum 30% = floor(3.6) = 3)
    for step in range(3):
        f_trim, status = broker.apply_overlay_trim(
            ts=t0 + timedelta(days=2, hours=step),
            root="CL",
            hypothesis="H2a",
            ref_price=72.00,
            atr_1d=2.0,
            regime=Regime.EUPHORIA,
            frac=0.10,
            max_cum=0.30,
        )
        assert status == "filled" and f_trim is not None
    assert broker.direction_position("CL") == 9
    # 4th trim blocked by 30% cumulative cap!
    f4, status4 = broker.apply_overlay_trim(
        ts=t0 + timedelta(days=2, hours=4),
        root="CL",
        hypothesis="H4a",
        ref_price=72.00,
        atr_1d=2.0,
        regime=Regime.EUPHORIA,
        frac=0.10,
        max_cum=0.30,
    )
    assert f4 is None and status4.startswith("cum_trim_cap")


def test_below_min_trim_and_gap_through_stop_and_limit_lock():
    t0 = datetime(2026, 7, 10, 15, 0, tzinfo=UTC)
    broker = FuturesPaperBroker(starting_equity=250_000.0, prefer_micro=True)

    # 5 MGC contracts -> 10% trim = floor(0.5) = 0 -> skipped with below_min_trim
    broker.rebalance_direction_book(
        ts=t0,
        root="GC",
        contract="GCQ26",
        target_qty=5,
        ref_price=2400.0,
        atr_1d=30.0,
        regime=Regime.CALM,
    )
    f_trim, status = broker.apply_overlay_trim(
        ts=t0 + timedelta(hours=1),
        root="GC",
        hypothesis="H2a",
        ref_price=2410.0,
        atr_1d=30.0,
        regime=Regime.EUPHORIA,
    )
    assert f_trim is None and status == "below_min_trim"

    # Gap-through stop: disaster stop is around 2400 - 90 = 2310; bar opens at 2280 -> fills near 2280!
    fills, closed = broker.on_bar_mark_and_stops(
        ts=t0 + timedelta(days=1),
        root="GC",
        contract="GCQ26",
        open_px=2280.0,
        high_px=2285.0,
        low_px=2275.0,
        close_px=2278.0,
        regime=Regime.PANIC,
    )
    assert closed == 1 and len(fills) == 1
    assert fills[0].price <= 2280.0  # gap-through fill + Panic slippage, NOT 2310!

    # Grain limit-lock: marks at shadow price (close - daily_limit) and halts stop fills
    broker.rebalance_direction_book(
        ts=t0,
        root="ZC",
        contract="ZCZ26",
        target_qty=2,
        ref_price=450.0,
        atr_1d=10.0,
        regime=Regime.CALM,
    )
    fills_zc, closed_zc = broker.on_bar_mark_and_stops(
        ts=t0 + timedelta(days=1),
        root="ZC",
        contract="ZCZ26",
        open_px=415.0,
        high_px=415.0,
        low_px=415.0,
        close_px=415.0,
        regime=Regime.PANIC,
        limit_locked=True,
    )
    assert closed_zc == 0 and fills_zc == []
    # Shadow mark = 415.0 - 35.0 = 380.0
    assert broker.positions["direction:ZC"].mark_price == pytest.approx(380.0)


def test_twins_size_like_the_live_book_on_a_small_account():
    """Review §3.5 regression: the §11.1 ablation twins must not degenerate into all-cash ledgers.

    ``ShadowSleeveBook`` floors toward zero, so on a $10k account whole-lot sizing pins every twin to exactly one
    distinct equity value per daily settlement (T-bill accrual only) and the central v3.2 test silently becomes
    "strategy vs cash". This asserts each twin both takes a position and produces a richer equity path than the
    settlement count, which is the property the ablation depends on.
    """
    suite = ParallelLedgerSuite(starting_equity=10_000.0, prefer_micro=True, lot_step=0.001)
    assert suite.no_fear.lot_step == pytest.approx(0.001) and suite.no_fear.min_delta == pytest.approx(0.005)
    assert suite.no_trim.fractional and suite.passive_roll.fractional
    assert suite.tbill_cash.lot_step is None  # the cash hurdle stays flat by construction

    def settle(px_cl: float, px_gc: float) -> None:
        suite.on_daily_settlement(
            active_roots=("CL", "GC"),
            prices={"CL": px_cl, "GC": px_gc},
            contracts={"CL": "CLF27", "GC": "GCG27"},
            directions={"CL": 0.65, "GC": 0.50},
            rv_anns={"CL": 0.28, "GC": 0.15},
            vol_fc_anns={"CL": 0.32, "GC": 0.17},
            f_tildes={"CL": 1.2, "GC": 0.4},
            fear_risings={"CL": False, "GC": False},
            atr_1ds={"CL": 2.1, "GC": 32.0},
            regimes={"CL": Regime.ANXIETY, "GC": Regime.CALM},
            m_cb=1.0,
            m_corrs={"CL": 1.0, "GC": 1.0},
            m_events={"CL": 1.0, "GC": 1.0},
            n_eff=1.7,
            sigma_target=0.10,
            book_risk_frac=0.006,
        )

    settle(72.0, 2500.0)
    for book in (suite.no_fear, suite.no_trim, suite.passive_roll):
        assert any(q != 0 for q in book.positions.values()), f"{book.name} never opened a position"
    # A moving market must move each comparison twin, not just the settlement counter.
    for px_cl, px_gc in ((73.0, 2520.0), (70.5, 2480.0), (75.0, 2560.0)):
        settle(px_cl, px_gc)
        suite.mark_bar("CL", "CLF27", px_cl, 10_100.0)
        suite.mark_bar("GC", "GCG27", px_gc, 10_100.0)
    for book in (suite.no_fear, suite.no_trim, suite.passive_roll):
        assert book.trades > 0
        # Distinct equity marks exceed the 4 settlement events + 12 marks could produce by accrual alone.
        assert book.cash != pytest.approx(suite.starting_equity), f"{book.name} equity never moved"
    assert suite.no_fear.cash != pytest.approx(suite.no_trim.cash)  # fear layer is a real treatment


def test_twins_are_unchanged_in_whole_lot_mode():
    """The fix is scoped to fractional mode: whole-lot twins keep their original construction."""
    suite = ParallelLedgerSuite(starting_equity=250_000.0, prefer_micro=True)
    assert suite.no_fear.lot_step is None and suite.no_fear.min_delta is None
    assert not suite.no_fear.fractional and not suite.passive_roll.fractional


def test_concentration_cap_enforces_sector_and_name_limits():
    sector_of = {"CL": "energy", "NG": "energy", "GC": "metals", "SI": "metals", "HG": "metals"}
    kw = dict(sector_of=sector_of, risk_budget=1_000.0)
    # Single-name cap: 20% of the risk budget, regardless of what else is held.
    assert concentration_cap(900.0, root="CL", root_risk={"GC": 400.0}, **kw) == pytest.approx(200.0)
    # Sector cap: energy may hold 40% in total, so a fresh NG gets only the 200 left after CL's 200.
    assert concentration_cap(900.0, root="NG", root_risk={"CL": 200.0}, **kw) == pytest.approx(200.0)
    assert concentration_cap(900.0, root="NG", root_risk={"CL": 350.0}, **kw) == pytest.approx(50.0)
    # A saturated sector gets no new risk at all.
    assert concentration_cap(900.0, root="NG", root_risk={"CL": 400.0}, **kw) == 0.0
    # Small requests pass through untouched; a missing budget disables the cap.
    assert concentration_cap(50.0, root="CL", root_risk={"GC": 400.0}, **kw) == pytest.approx(50.0)
    assert concentration_cap(900.0, root="CL", root_risk={"GC": 400.0}, sector_of=sector_of,
                             risk_budget=0.0) == pytest.approx(900.0)  # fmt: skip


def test_parallel_ledger_suite_runs_all_six_ledgers():
    suite = ParallelLedgerSuite(starting_equity=250_000.0, prefer_micro=True)
    suite.on_daily_settlement(
        active_roots=("CL", "GC"),
        prices={"CL": 72.0, "GC": 2500.0},
        contracts={"CL": "CLF27", "GC": "GCG27"},
        directions={"CL": 0.65, "GC": 0.50},
        rv_anns={"CL": 0.28, "GC": 0.15},
        vol_fc_anns={"CL": 0.32, "GC": 0.17},
        f_tildes={"CL": 1.2, "GC": 0.4},
        fear_risings={"CL": False, "GC": False},
        atr_1ds={"CL": 2.1, "GC": 32.0},
        regimes={"CL": Regime.ANXIETY, "GC": Regime.CALM},
        m_cb=1.0,
        m_corrs={"CL": 1.0, "GC": 1.0},
        m_events={"CL": 1.0, "GC": 1.0},
        n_eff=1.7,
    )
    suite.mark_bar("CL", "CLF27", 73.5, 251_200.0)
    rows = suite.summary(full_equity=251_200.0, full_trades=2)
    assert [r["id"] for r in rows] == [
        "full_v32",
        "no_fear_twin",
        "no_trim_twin",
        "passive_roll",
        "tbill_cash",
        "fractional_shadow",
        "profile_active",
        "profile_patient",
        "cfd_realistic",
        "whole_contract_realistic",
    ]
    assert suite.tbill_cash.cash > 250_000.0


def _settle(suite, *, direction=0.65, entry_ok=None):
    suite.on_daily_settlement(
        active_roots=("CL",),
        prices={"CL": 72.0},
        contracts={"CL": "CLF27"},
        directions={"CL": direction},
        rv_anns={"CL": 0.28},
        vol_fc_anns={"CL": 0.32},
        f_tildes={"CL": 0.2},
        fear_risings={"CL": False},
        atr_1ds={"CL": 2.1},
        regimes={"CL": Regime.CALM},
        m_cb=1.0,
        m_corrs={"CL": 1.0},
        m_events={"CL": 1.0},
        n_eff=1.7,
        entry_ok=entry_ok,
    )


def test_whole_contract_realistic_shadow_is_whole_lots_with_slippage_floor():
    from macrosentiment.broker.futures_paper import (
        REALISTIC_LEDGER_ID,
        REALISTIC_SLIP_FLOOR_TICKS,
        SLIPPAGE_TICKS,
    )

    big = ParallelLedgerSuite(starting_equity=5_000_000.0, prefer_micro=True, lot_step=0.001)  # live book fractional
    _settle(big)
    pos = big.whole_realistic.positions.get("CL", 0.0)
    assert pos != 0 and float(pos).is_integer()  # whole contracts even when the live book is fractional
    spec = SPECS["CL"]
    pv = spec.exec_point_value(True)
    spent = 5_000_000.0 * (1 + 0.0425 / 252) - big.whole_realistic.cash  # tbill accrues first, then costs
    expected = abs(pos) * (fee_per_contract(spec, True) + REALISTIC_SLIP_FLOOR_TICKS * spec.tick * pv)
    assert spent == pytest.approx(expected, rel=1e-6)
    assert SLIPPAGE_TICKS[Regime.CALM] < REALISTIC_SLIP_FLOOR_TICKS  # strictly more pessimistic than the regime table
    assert big.summary(5_000_000.0, 0)[-1]["id"] == REALISTIC_LEDGER_ID

    small = ParallelLedgerSuite(starting_equity=10_000.0, prefer_micro=True, lot_step=0.001)
    _settle(small)
    assert small.whole_realistic.positions.get("CL", 0.0) == 0.0  # one lot too big: honest "can't trade it" result
    assert small.whole_realistic.trades == 0

    gated = ParallelLedgerSuite(starting_equity=5_000_000.0, prefer_micro=True)
    _settle(gated, entry_ok={"CL": False})
    assert gated.whole_realistic.positions.get("CL", 0.0) == 0.0  # sentiment gate blocks new risk here too

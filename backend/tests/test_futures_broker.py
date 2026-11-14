"""Futures paper broker, margin calls, calendar rolls, limit locks, and twin ledgers (v3.2 §7–§11)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from macrosentiment.broker.futures_paper import FuturesPaperBroker, ParallelLedgerSuite
from macrosentiment.core.regime import Regime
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
    )
    assert f4 is None and status4 == "cum_trim_cap_30pct"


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
    ]
    assert suite.tbill_cash.cash > 250_000.0

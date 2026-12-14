"""Restart safety: breaker / locks / hypothesis toggles / open paper positions survive an engine restart."""

from __future__ import annotations

import pytest

from macrosentiment import engine_state
from macrosentiment.config import PROFILE_ENV, Settings
from macrosentiment.core.risk import BreakerState
from macrosentiment.core.signals import EpisodeLocks
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("MSA_STRATEGY_PROFILE", *PROFILE_ENV.values()):
        monkeypatch.delenv(var, raising=False)


def _boot(tmp_path, roots=("CL", "GC", "ZC")):
    s = Settings(db_path=tmp_path / "r.sqlite3", feed="synthetic", active_roots=roots, warmup_days=120, autostart=False)
    store = Store(s.db_path)
    eng = Engine(s, store, hub=Hub())
    eng.warmup()
    return eng, store


def test_kill_switch_lock_survives_restart(tmp_path):
    a, store_a = _boot(tmp_path)
    assert a.live_since is not None
    a.kill()
    assert a.breaker.state is BreakerState.LOCKED
    store_a.close()

    b, store_b = _boot(tmp_path)
    assert b.breaker.state is BreakerState.LOCKED  # a restart cannot clear a LOCKED breaker
    assert b.breaker.risk_scale() == 0.0
    assert b.status == "killed"
    assert any(e.kind == "state_restored" for e in b.events)
    store_b.close()


def test_halted_breaker_hwm_toggles_locks_and_positions_restore(tmp_path):
    a, store_a = _boot(tmp_path)
    a.breaker.state = BreakerState.HALTED
    hwm_target = max(a.broker.equity(), 123_456.0) + 50_000.0
    a.breaker.hwm = hwm_target
    a.set_hypothesis("H5", False)  # operator turns the carry leg off (also forces a persist)
    a.locks.consume("H1", "CL:panic:7")
    a.locks.start_cooldown("H3", "GC", a.market_time)
    a._persist_state(force=True)
    store_a.commit()
    pos_a = {
        k: (p.qty, p.stop_price, p.entry_price, p.contract, p.hypothesis)
        for k, p in a.broker.positions.items()
    }
    cash_a, fees_a = a.broker.cash, a.broker.cumulative_fees
    store_a.close()

    b, store_b = _boot(tmp_path)
    assert b.breaker.state is BreakerState.HALTED
    assert b.breaker.hwm == pytest.approx(hwm_target)
    assert b.hypotheses["H5"].enabled is False and b.hypotheses["H6"].enabled is True
    assert ("H1", "CL:panic:7") in b.locks._consumed
    assert ("H3", "GC") in b.locks._cooldown_until
    assert {
        k: (p.qty, p.stop_price, p.entry_price, p.contract, p.hypothesis) for k, p in b.broker.positions.items()
    } == pos_a
    assert b.broker.cash == pytest.approx(cash_a)
    assert b.broker.cumulative_fees == pytest.approx(fees_a)
    store_b.close()


def test_restore_never_loosens(tmp_path):
    a, store_a = _boot(tmp_path)
    store_a.close()
    store = Store(tmp_path / "r.sqlite3")
    saved = store.get_state(engine_state.STATE_KEY)
    assert saved and saved["version"] == engine_state.STATE_VERSION
    # Saved says NORMAL + H5 enabled; a warm-up that already produced HALTED must stay HALTED, H2b stays research-only
    store.close()
    eng, st = _boot(tmp_path)
    eng.breaker.state = BreakerState.HALTED
    notes = engine_state.restore(eng, saved)
    assert eng.breaker.state is BreakerState.HALTED
    assert any("more restrictive" in n for n in notes)
    assert eng.hypotheses["H2b"].enabled is False
    st.close()


def test_restore_skips_wrong_version_feed_or_missing(tmp_path):
    eng, st = _boot(tmp_path)
    assert engine_state.restore(eng, None)[0].startswith("no saved")
    assert "skipped" in engine_state.restore(eng, {"version": 999})[0]
    assert "skipped" in engine_state.restore(eng, {"version": 1, "feed": "live"})[0]
    st.close()


def test_state_is_not_written_during_warmup_replay(tmp_path):
    s = Settings(
        db_path=tmp_path / "w.sqlite3", feed="synthetic", active_roots=("CL",), warmup_days=60, autostart=False
    )
    store = Store(s.db_path)
    eng = Engine(s, store, hub=Hub())
    assert eng.live_since is None
    eng._persist_state(force=True)
    assert store.get_state(engine_state.STATE_KEY) is None  # replay must never overwrite durable state
    store.close()


def test_lock_union_semantics():
    locks = EpisodeLocks()
    locks.consume("H1", "CL:panic:1")
    clone = EpisodeLocks.from_snapshot(locks.snapshot())
    assert ("H1", "CL:panic:1") in clone._consumed


def test_live_bars_after_restore_do_not_fault(tmp_path):
    """Regression (go-live 2026-12-07): restored regime machines must accept the first live bars after warm-up."""
    a, store_a = _boot(tmp_path)
    for slot in a.slots.values():
        slot.regime.state = type(slot.regime.state).PANIC  # most restrictive: forces the restore path on restart
    a._persist_state(force=True)
    store_a.commit()
    store_a.close()
    b, store_b = _boot(tmp_path)
    for _ in range(120):
        bars, news, _ = b._syn_feed.next_bars()  # type: ignore[union-attr]
        b.step_bars(bars, news, broadcast=False)  # raised ValueError("Timestamps must be monotonic.") before the fix
    store_b.close()


def test_restored_regime_clock_stays_on_replay_clock(tmp_path):
    """The saved ``last_ts`` (capture time) may be *later* than the replay clock; the next live bar must not fault."""
    from datetime import timedelta

    from macrosentiment.core.regime import Regime

    eng, st = _boot(tmp_path)
    m = eng.slots["CL"].regime
    replay_clock = m._last_ts
    assert replay_clock is not None
    m.state = Regime.CALM
    saved = {
        "version": engine_state.STATE_VERSION,
        "feed": "synthetic",
        "saved_wall_ts": replay_clock.isoformat(),
        "slots": {
            "CL": {
                "regime": {
                    "state": "panic",
                    "active_in_state_min": 500.0,
                    "last_ts": (replay_clock + timedelta(minutes=10)).isoformat(),  # later than the replay clock
                }
            }
        },
    }
    engine_state.restore(eng, saved)
    assert m.state is Regime.PANIC and m._last_ts == replay_clock
    m.update(replay_clock + timedelta(minutes=1), 0.1, 0.0, 0.0)  # raised "Timestamps must be monotonic." before
    st.close()

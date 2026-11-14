"""Conflict trading channel (capped, point-in-time ΔF on fear), persistent outlook log, SQLite locking, start-up.

All offline: CFR pages come from saved fixtures; the engine runs the deterministic synthetic replay.
"""

from __future__ import annotations

import socket
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from macrosentiment.config import Settings
from macrosentiment.core.conflict_channel import (
    CAP,
    ConflictChannel,
    ConflictObservation,
    WorseningChange,
    fear_pressure,
)
from macrosentiment.core.outlook import ForecastLog, OutlookInputs, compute_outlook
from macrosentiment.core.sizing_c import m_fear
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store
from tests.test_world import FakeWeb, _tracker

T0 = datetime(2026, 7, 1, tzinfo=UTC)


# ---- channel unit behaviour ----------------------------------------------------------------------


def test_channel_bounded_point_in_time_and_off_is_zero():
    ch = ConflictChannel(enabled=True, weight=0.15)
    ch.load(
        [ConflictObservation(T0, {"CL": 0.8, "HG": 0.3}), ConflictObservation(T0 + timedelta(days=2), {"CL": 1.0})],
        [WorseningChange(T0 + timedelta(days=1), "war-yemen", {"CL": 1.0, "NG": 0.3})],
    )
    # Before anything was available → exactly zero (no lookahead).
    assert ch.fear_add("CL", T0 - timedelta(seconds=1)) == 0.0
    assert ch.fear_add("CL", T0) == pytest.approx(0.15 * 0.8)
    assert ch.fear_add("HG", T0) == pytest.approx(0.15 * 0.3)
    assert ch.fear_add("ZC", T0) == 0.0  # unexposed market
    # Worsening bump only from its own available_ts, decaying; total never exceeds the cap.
    assert ch.fear_add("NG", T0 + timedelta(hours=23)) == 0.0
    assert 0.0 < ch.fear_add("NG", T0 + timedelta(days=1, hours=1)) <= 0.05 * 0.3
    for h in range(0, 24 * 12, 3):
        v = ch.fear_add("CL", T0 + timedelta(hours=h))
        assert 0.0 <= v <= CAP + 1e-12
    c = ch.contribution("CL", T0 + timedelta(days=2, hours=1))
    assert c.capped and c.delta_f == CAP
    # Stale observations (> 7 days) stop counting.
    assert ch.fear_add("CL", T0 + timedelta(days=20)) == 0.0
    # A huge weight is still capped.
    big = ConflictChannel(enabled=True, weight=5.0)
    big.load([ConflictObservation(T0, {"CL": 1.0})])
    assert big.fear_add("CL", T0) == CAP
    off = ConflictChannel(enabled=False)
    off.load([ConflictObservation(T0, {"CL": 1.0})])
    assert off.fear_add("CL", T0) == 0.0


def test_fear_pressure_supply_side_counts_more_than_demand():
    sup = fear_pressure([(90.0, {"CL": 0.8}, {"CL": 1})])
    dem = fear_pressure([(90.0, {"CL": 0.8}, {"CL": -1})])
    assert 0 < dem["CL"] < sup["CL"] <= 1
    assert fear_pressure([(35.0, {"CL": 1.0}, {"CL": 1})])["CL"] == 0.0  # below the quiet floor


# ---- engine: flag off identical, flag on bounded & directional, PIT --------------------------------


def _settings(tmp: Path, name: str, enabled: bool, world: Path | None) -> Settings:
    return Settings(
        db_path=tmp / name / "main.sqlite3",
        feed="synthetic",
        active_roots=("CL", "GC"),
        warmup_days=50,
        autostart=False,
        history_len=5000,
        world_db_path=world,
        conflict_trading_enabled=enabled,
    )


def _world_db(tmp: Path, days: list[datetime]) -> Path:
    """CFR fixture data fetched on each of ``days`` (each refresh = one PIT observation/snapshot)."""
    d = tmp / "cfr"
    d.mkdir(parents=True, exist_ok=True)
    clock = [days[0]]
    tr, _ = _tracker(d, FakeWeb(), clock)
    for day in days:
        clock[0] = day
        assert tr.refresh(force=True)
    tr.close()
    return d / "world.sqlite3"


def _run(s: Settings) -> Engine:
    eng = Engine(s, Store(s.db_path), hub=Hub())
    eng.warmup()
    for _ in range(60):  # a little forward replay too
        bars, news, _ = eng._syn_feed.next_bars()  # type: ignore[union-attr]
        eng.step_bars(bars, news, broadcast=False)
    return eng


def _ftilde(eng: Engine, root: str) -> dict[datetime, float]:
    return {b.ts: b.f_tilde for b in eng.slots[root].history}


@pytest.fixture(scope="module")
def engines(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("chan")
    start = datetime(2026, 7, 1, 12, tzinfo=UTC)
    world = _world_db(tmp, [start + timedelta(days=3 * i) for i in range(20)])
    base = _run(_settings(tmp, "base", True, None))  # no conflict data at all
    off = _run(_settings(tmp, "off", False, world))
    on = _run(_settings(tmp, "on", True, world))
    return base, off, on, start


def test_flag_off_is_identical_to_no_conflict_data(engines):
    base, off, _, _ = engines
    assert off.broker.equity() == base.broker.equity()
    assert len(off.trades) == len(base.trades) and [t.net_pnl for t in off.trades] == [t.net_pnl for t in base.trades]
    targets = {r: s.target_contracts for r, s in off.slots.items()}
    assert targets == {r: s.target_contracts for r, s in base.slots.items()}
    for r in ("CL", "GC", "NG", "ZC"):
        assert _ftilde(off, r) == _ftilde(base, r)
        assert off.slots[r].last_feats.conflict_f == 0.0  # type: ignore[union-attr]


def test_flag_on_raises_fear_within_cap_and_trims_sizing(engines):
    base, _, on, start = engines
    view = on.world.channel_view(on.market_time)
    exposed = sorted(r for r, v in view.roots.items() if v.delta_f > 0)
    unexposed = sorted(r for r, v in view.roots.items() if v.delta_f == 0 and v.pressure == 0)
    assert "CL" in exposed and unexposed  # fixtures: Yemen (Worsening, Gulf supply) → CL; Ukraine → grains/NG
    for r in exposed:
        b, o = _ftilde(base, r), _ftilde(on, r)
        diffs = {ts: o[ts] - b[ts] for ts in b if ts in o}
        after = [d for ts, d in diffs.items() if ts >= start + timedelta(hours=1)]
        assert after and max(after) > (0.01 if r == "CL" else 0.0), r  # fear goes up for exposed markets …
        assert all(-1e-3 <= d <= CAP + 1e-3 for d in diffs.values()), r  # … never down, never above the cap
        f = on.slots[r].last_feats
        assert f is not None and 0.0 < f.conflict_f <= CAP
        assert m_fear(f.f_tilde) <= m_fear(f.f_tilde - f.conflict_f)  # sizing multiplier can only shrink
    snap = on.snapshot()
    cl = snap.commodities["CL"]
    assert 0 < cl.conflict_df <= CAP and cl.m_fear <= cl.m_fear_ex_conflict <= 1.0
    for r in unexposed:  # markets no conflict maps onto: untouched
        assert _ftilde(on, r) == _ftilde(base, r) and snap.commodities[r].conflict_df == 0.0
    assert view.enabled and view.roots["CL"].delta_f > 0 and all(v.delta_f <= CAP for v in view.roots.values())


def test_point_in_time_no_lookahead(engines):
    base, _, on, start = engines
    for r in ("CL", "NG", "ZW"):
        b, o = _ftilde(base, r), _ftilde(on, r)
        before = [ts for ts in b if ts < start and ts in o]
        assert before, "replay must contain bars before the first CFR observation"
        assert all(o[ts] == b[ts] for ts in before), r


def test_data_fetched_after_the_replay_never_leaks_back(tmp_path):
    # Fetched "now" (Nov 2026): after every synthetic bar → identical trading even with the channel on.
    world = _world_db(tmp_path, [datetime.now(UTC)])
    a = _run(_settings(tmp_path, "a", True, world))
    b = _run(_settings(tmp_path, "b", True, None))
    assert a.broker.equity() == b.broker.equity() and len(a.trades) == len(b.trades)
    assert _ftilde(a, "CL") == _ftilde(b, "CL")


# ---- persistent outlook track record ----------------------------------------------------------------


def _inp(px: float) -> OutlookInputs:
    return OutlookInputs("CL", px, px, 32.0, 0.28, 0.5, 0.2, 0.3, 0.5, 0.2, 0.1)


def test_forecast_log_survives_restart_and_scores_pending(tmp_path):
    db = tmp_path / "w.sqlite3"
    t = datetime(2026, 11, 1, tzinfo=UTC)
    log1 = ForecastLog(db, feed="live", session="s1")
    assert log1.maybe_log(t, t, compute_outlook(_inp(70.0)), 70.0, inputs={"conflict_df": 0.1})
    log1.flush()
    log1.close()  # "restart" before anything matured

    log2 = ForecastLog(db, feed="live", session="s2")
    assert log2.reloaded_pending == 2 and log2.track_record("CL")["pending"] == 2
    assert log2.score("CL", t + timedelta(days=1), 70.5) == 1  # 1d matures; 5d still pending
    log2.flush()
    # Replaying the same history (live warm-up) never duplicates a forecast.
    assert not log2.maybe_log(t, t, compute_outlook(_inp(70.0)), 70.0)
    log2.close()

    log3 = ForecastLog(db, feed="live", session="s3")
    rec = log3.track_record("CL")
    h1 = next(h for h in rec["horizons"] if h["horizon"] == "1d")
    assert h1["n"] == 1 and rec["pending"] == 1 and rec["n_sessions"] == 1 and rec["persistent"]
    assert log3.score("CL", t + timedelta(days=8), 71.0) == 1
    log3.flush()
    log3.close()

    # Feeds are kept apart: a synthetic session sees none of the live record.
    syn = ForecastLog(db, feed="synthetic", session="x")
    assert syn.track_record("CL")["horizons"][0]["n"] == 0 and syn.reloaded_pending == 0
    syn.close()
    row = sqlite3.connect(db).execute("SELECT inputs, scored_ts FROM outlook_forecasts WHERE horizon='1d'").fetchone()
    assert '"conflict_df": 0.1' in row[0] and row[1] is not None


# ---- SQLite locking & start-up hygiene ----------------------------------------------------------------


def test_tracker_waits_for_a_locked_db_instead_of_failing(tmp_path):
    clock = [datetime(2026, 11, 14, tzinfo=UTC)]
    tr, _ = _tracker(tmp_path, FakeWeb(), clock)
    other = sqlite3.connect(tmp_path / "world.sqlite3", check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")  # a second process holding the write lock

    def release() -> None:
        time.sleep(1.0)
        other.commit()

    th = threading.Thread(target=release)
    th.start()
    assert tr.refresh() is True and tr.health.startswith(("ok", "partial"))
    th.join()
    tr.close()
    other.close()


def test_outlook_log_commits_so_tracker_can_write(tmp_path):
    db = tmp_path / "world.sqlite3"
    log = ForecastLog(db, feed="synthetic", session="s")
    t = datetime(2026, 11, 1, tzinfo=UTC)
    log.maybe_log(t, t, compute_outlook(_inp(70.0)), 70.0)
    log.flush()  # the world step flushes every time; no write transaction may stay open
    tr, _ = _tracker(tmp_path, FakeWeb(), [t])
    assert tr.refresh() is True
    tr.close()
    log.close()


def test_main_refuses_busy_port_before_opening_dbs(tmp_path, monkeypatch):
    import macrosentiment.__main__ as entry

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    monkeypatch.setenv("MSA_PORT", str(port))
    monkeypatch.setenv("MSA_DB_PATH", str(tmp_path / "x" / "main.sqlite3"))
    called = []
    monkeypatch.setattr(entry, "create_app", lambda *a, **k: called.append(1))
    try:
        assert entry.port_in_use("127.0.0.1", port)
        with pytest.raises(SystemExit) as ei:
            entry.main()
        assert "already in use" in str(ei.value.code)
        assert not called and not (tmp_path / "x").exists()
    finally:
        srv.close()
    assert not entry.port_in_use("127.0.0.1", port)

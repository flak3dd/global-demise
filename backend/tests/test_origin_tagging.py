"""Live-vs-replay provenance tags: additive migration, warm-up rows = replay, post-warm-up rows = live."""

from __future__ import annotations

import sqlite3

import pytest

from macrosentiment.config import PROFILE_ENV, Settings
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("MSA_STRATEGY_PROFILE", *PROFILE_ENV.values()):
        monkeypatch.delenv(var, raising=False)


LEGACY = """
CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL DEFAULT
  (strftime('%Y-%m-%dT%H:%M:%fZ','now')), config TEXT NOT NULL);
CREATE TABLE fills (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL, ts TEXT NOT NULL,
  symbol TEXT NOT NULL, qty REAL NOT NULL, price REAL NOT NULL, commission REAL NOT NULL, reason TEXT NOT NULL,
  tag TEXT NOT NULL);
CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL, data TEXT NOT NULL);
CREATE TABLE equity (run_id INTEGER NOT NULL, ts TEXT NOT NULL, equity REAL NOT NULL, PRIMARY KEY (run_id, ts));
INSERT INTO runs (config) VALUES ('{}');
INSERT INTO fills (run_id, ts, symbol, qty, price, commission, reason, tag) VALUES (1,'t','CL',1,70,1,'r','H5');
INSERT INTO trades (run_id, data) VALUES (1, '{}');
INSERT INTO equity (run_id, ts, equity) VALUES (1,'t',10000);
"""


def test_migration_is_additive_and_leaves_legacy_rows_untagged(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    con = sqlite3.connect(path)
    con.executescript(LEGACY)
    con.commit()
    con.close()
    store = Store(path)
    for table in ("fills", "trades", "equity"):
        assert store.counts_by_origin(table) == {"untagged": 1}  # nothing rewritten
    store.close()
    Store(path).close()  # idempotent second open


def test_new_rows_carry_origin_and_config_hash(tmp_path):
    store = Store(tmp_path / "t.sqlite3")
    store.start_run({})
    store.config_hash = "abc123"
    store.add_fill("t", "CL", 1, 70.0, 1.0, "r", "H5")
    store.origin = "live"
    store.add_fill("t2", "CL", -1, 71.0, 1.0, "r", "H5")
    store.add_trade({"id": "x"})
    store.add_equity("t2", 10000.0)
    store.commit()
    assert store.counts_by_origin("fills") == {"replay": 1, "live": 1}
    assert store.counts_by_origin("trades") == {"live": 1}
    assert store.recent_trades(origin="live") == [{"id": "x"}]
    assert store.recent_trades(origin="replay") == []
    row = store._db.execute("SELECT config_hash FROM equity").fetchone()
    assert row[0] == "abc123"
    store.close()


def test_warmup_rows_are_replay_and_later_rows_are_live(tmp_path):
    s = Settings(
        db_path=tmp_path / "e.sqlite3", feed="synthetic", active_roots=("CL", "GC", "ZC"),
        warmup_days=120, autostart=False,
    )
    store = Store(s.db_path)
    eng = Engine(s, store, hub=Hub())
    assert store.origin == "replay" and store.config_hash == eng.config_hash
    eng.warmup()
    assert store.origin == "live"
    assert store.counts_by_origin("equity").get("replay", 0) > 0  # warm-up wrote replay-tagged equity rows
    assert "live" not in store.counts_by_origin("fills")  # nothing live yet
    for _ in range(300):
        bars, news, _ = eng._syn_feed.next_bars()  # type: ignore[union-attr]
        eng.step_bars(bars, news, broadcast=False)
    store.commit()
    eq = store.counts_by_origin("equity")
    assert eq.get("live", 0) > 0 and eq.get("replay", 0) > 0
    assert set(eq) <= {"replay", "live"}
    assert set(store.counts_by_origin("fills")) <= {"replay", "live"}
    store.close()

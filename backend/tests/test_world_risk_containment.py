"""World-risk hardening items 2 and 4: contained event shocks, degraded CFR gate mode, provenance, study toggle."""

from __future__ import annotations

import dataclasses
from datetime import timedelta

import pytest

from macrosentiment.config import PROFILE_ENV, Settings
from macrosentiment.core.features import CommodityFeatureEngine
from macrosentiment.core.sentiment_gate import evaluate_sentiment
from macrosentiment.data.sentiment_live import ScoredNewsItem
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("MSA_STRATEGY_PROFILE", *PROFILE_ENV.values()):
        monkeypatch.delenv(var, raising=False)


def _boot(tmp_path, **kw):
    s = Settings(db_path=tmp_path / "w.sqlite3", feed="synthetic", active_roots=("CL", "GC", "ZC"), warmup_days=120,
                 autostart=False, **kw)  # fmt: skip
    store = Store(s.db_path)
    eng = Engine(s, store, hub=Hub())
    eng.warmup()
    return eng, store


def _item(eng, roots, relevant, fp=None, item_id="wrtest-1"):
    ts = eng.market_time + timedelta(minutes=1)
    return ScoredNewsItem(
        item_id=item_id, source="fed_press", tier1=True, publish_ts=ts, available_ts=ts, headline="test",
        sandboxed_prompt="", channel="CREDIT_LIQUIDITY_STRESS", commodities=tuple(roots),
        fear_pressure=fp or {r: 0.9 for r in roots}, price_direction={r: 1 for r in roots}, urgency=0.95,
        is_rumor=False, is_retraction=False, cluster_id="nc-9", relevant=tuple(relevant),
    )  # fmt: skip


def test_defaults_are_the_contained_settings():
    s = Settings()
    assert s.event_shock_mode == "contain" and s.event_shock_max_roots == 1
    assert s.h3_require_relevance and s.h3_require_tier1
    assert s.conflict_gate_mode == "global"  # unchanged global block unless degraded mode is opted into
    assert s.regime_calibration_guard and s.world_risk_inputs


def test_irrelevant_tier1_item_never_moves_regime_and_is_logged(tmp_path):
    eng, store = _boot(tmp_path)
    before = {r: s.regime.state for r, s in eng.slots.items()}
    eng.step_bars({}, new_news=[_item(eng, ("CL", "GC", "SI", "HG"), ())], broadcast=False)
    assert {r: s.regime.state for r, s in eng.slots.items()} == before
    assert eng._event_hold == {}
    rows = store._db.execute(
        "SELECT root, reason FROM prov_suppressed WHERE kind='event_shock' AND ref_id='wrtest-1'"
    ).fetchall()
    assert sorted(rows) == sorted((r, "no_explicit_commodity_relevance") for r in ("CL", "GC", "SI", "HG"))
    store.close()


def test_one_item_cannot_hit_multiple_roots_and_hold_is_reduce_only(tmp_path):
    eng, store = _boot(tmp_path)
    before = {r: s.regime.state for r, s in eng.slots.items()}
    breaker_before = eng.breaker.state
    ni = _item(eng, ("CL", "GC"), ("CL", "GC"), fp={"CL": 0.9, "GC": 0.5})
    eng.step_bars({}, new_news=[ni], broadcast=False)
    assert set(eng._event_hold) == {"CL"}  # capped at one root: the highest fear pressure
    assert {r: s.regime.state for r, s in eng.slots.items()} == before  # no forced PANIC
    assert eng.breaker.state is breaker_before  # risk controls untouched
    cap = store._db.execute(
        "SELECT root FROM prov_suppressed WHERE reason='multi_root_cap' AND ref_id='wrtest-1'"
    ).fetchall()
    assert cap == [("GC",)]
    t = ni.available_ts + timedelta(minutes=5)
    assert eng._gate_entry(eng.slots["CL"], t, "direction") is None  # new risk blocked on CL
    gc = eng._gate_entry(eng.slots["GC"], t, "direction")
    assert gc is None or gc.ok  # GC is not held by this item
    assert not eng._event_hold_active("CL", ni.available_ts + timedelta(minutes=61))
    store.close()


def test_off_mode_suppresses_everything(tmp_path):
    eng, store = _boot(tmp_path, event_shock_mode="off")
    eng.step_bars({}, new_news=[_item(eng, ("CL",), ("CL",))], broadcast=False)
    assert eng._event_hold == {}
    rows = store._db.execute("SELECT reason FROM prov_suppressed WHERE ref_id='wrtest-1'").fetchall()
    assert rows == [("event_shock_disabled",)]
    store.close()


def _gate(eng, mode, last_df):
    slot = eng.slots["CL"]
    return evaluate_sentiment(
        "CL", slot.last_bar, slot.last_feats, slot.regime.state.value, live=True, news_live_source=False,
        conflict_enabled=True, conflict_asof=None, conflict_value=None, conflict_gate_mode=mode,
        conflict_last_known_df=last_df, conflict_material_df=0.05,
    )  # fmt: skip


def test_cfr_gate_global_mode_blocks_and_degraded_mode_is_scoped(tmp_path):
    eng, store = _boot(tmp_path)
    assert "conflict_channel" in _gate(eng, "global", 0.0).blocking
    deg = _gate(eng, "per_root", 0.01)
    assert "conflict_channel" not in deg.blocking and deg.checks["conflict_channel"].status == "degraded"
    assert "conflict_channel" in _gate(eng, "per_root", 0.12).blocking  # material exposure stays blocked
    assert "conflict_channel" in _gate(eng, "per_root", None).blocking  # unknown exposure stays blocked
    store.close()


def test_provenance_schema_and_fill_link_column(tmp_path):
    eng, store = _boot(tmp_path)
    tabs = {r[0] for r in store._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"prov_news", "prov_cfr", "prov_bar_inputs", "prov_suppressed", "prov_feed_health"} <= tabs
    cols = {r[1] for r in store._db.execute("PRAGMA table_info(fills)")}
    assert "decision_id" in cols
    ni = _item(eng, ("CL",), ("CL",))
    eng._persist_news(ni)
    row = store._db.execute(
        "SELECT classifier_version, relevant, cluster_id FROM prov_news WHERE item_id='wrtest-1'"
    ).fetchone()
    assert row == ("msa-news.v2", '["CL"]', "nc-9")
    store.close()


def test_bar_provenance_is_written_live_with_decision_id(tmp_path):
    eng, store = _boot(tmp_path)
    slot = eng.slots["CL"]
    bar = dataclasses.replace(slot.last_bar, ts=eng.market_time + timedelta(minutes=5))
    eng._record_bar_provenance(slot, bar, slot.last_feats)
    did = eng._last_decision["CL"]
    row = store._db.execute("SELECT root, calibration_status, thresholds FROM prov_bar_inputs WHERE decision_id=?",
                            (did,)).fetchone()  # fmt: skip
    assert row is not None and row[0] == "CL" and "anx_enter" in row[2]
    store.close()


def test_world_risk_toggle_zeroes_only_conflict_and_news(tmp_path):
    eng, store = _boot(tmp_path, world_risk_inputs=False)
    assert eng._conflict_add("CL", eng.market_time) == 0.0
    bar = dataclasses.replace(eng.slots["CL"].last_bar, news_impulse=3.0)
    fe = CommodityFeatureEngine(eng.slots["CL"].spec)
    out = fe.update(bar, 0.0, news_impulse_override=0.0)
    assert out.news_shock == 0.0 and out.conflict_f == 0.0
    store.close()

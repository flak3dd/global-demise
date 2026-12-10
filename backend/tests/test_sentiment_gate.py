"""Pre-trade sentiment gate: every enabled sentiment input fresh before NEW risk; exits never blocked."""

from __future__ import annotations

import dataclasses
import sqlite3
from datetime import timedelta

import pytest

from macrosentiment.config import Settings
from macrosentiment.core.sentiment_gate import SIGNALS, evaluate_sentiment
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store


@pytest.fixture(scope="module")
def warm_engine(tmp_path_factory):
    d = tmp_path_factory.mktemp("gate")
    s = Settings(
        db_path=d / "g.sqlite3", world_db_path=d / "w.sqlite3", feed="synthetic", active_roots=("CL", "GC"),
        warmup_days=60, autostart=True, sigma_target_ann=0.18, book_risk_frac=0.011, conflicts_enabled=False,
        starting_equity=250_000.0,
    )  # fmt: skip
    eng = Engine(s, Store(s.db_path), hub=Hub())
    eng.warmup()
    for _ in range(400):
        b, n, _ = eng._syn_feed.next_bars()
        eng.step_bars(b, n, broadcast=False)
    return eng


def _rep(eng, root="CL", **bar_changes):
    slot = eng.slots[root]
    bar = dataclasses.replace(slot.last_bar, **bar_changes)
    return bar, slot.last_feats, slot


def test_all_fresh_passes_and_every_signal_is_reported(warm_engine):
    bar, feats, slot = _rep(warm_engine)
    rep = evaluate_sentiment("CL", bar, feats, slot.regime.state.value, live=True)
    assert rep.ok, rep.blocking
    assert set(rep.checks) == {s.key for s in SIGNALS}
    assert "stop" not in rep.summary()  # engine cooldown logic keys on "stop" in fill reasons


def test_stale_or_missing_inputs_block(warm_engine):
    bar, feats, slot = _rep(warm_engine, iv_asof=None)
    old = bar.ts - timedelta(hours=7)
    b_iv = dataclasses.replace(bar, iv_asof=old)
    rep = evaluate_sentiment("CL", b_iv, feats, "calm", live=True)
    assert not rep.ok and rep.checks["fear_iv30"].status == "stale" and "fear_iv30" in rep.blocking
    b_cot = dataclasses.replace(bar, cot_mm_net_pct_oi=None)
    assert evaluate_sentiment("CL", b_cot, feats, "calm", live=True).checks["greed_cot"].status == "missing"
    b_cot_old = dataclasses.replace(bar, cot_asof=bar.ts - timedelta(days=18))
    assert "greed_cot" in evaluate_sentiment("CL", b_cot_old, feats, "calm", live=True).blocking
    f_nan = dataclasses.replace(feats, f_tilde=float("nan"))
    assert "fear_composite" in evaluate_sentiment("CL", bar, f_nan, "calm", live=True).blocking
    # Live wires: stale after 15 min of failed polls; n/a during warm-up replay
    stale_news = evaluate_sentiment(
        "CL",
        bar,
        feats,
        "calm",
        live=True,
        news_live_source=True,
        now=bar.ts,
        news_ok_at=bar.ts - timedelta(minutes=20),
    )
    assert stale_news.checks["news_wires"].status == "stale" and not stale_news.ok
    replay = evaluate_sentiment("CL", bar, feats, "calm", live=False, news_live_source=True)
    assert replay.checks["news_wires"].status == "n/a" and replay.ok
    # Conflict channel: required only when it can trade
    cf = evaluate_sentiment("CL", bar, feats, "calm", live=True, conflict_enabled=True, conflict_asof=None)
    assert "conflict_channel" in cf.blocking
    # Informational inputs never block
    no_vix = evaluate_sentiment("CL", dataclasses.replace(bar, vix=None), feats, "calm", live=True)
    assert no_vix.ok and no_vix.checks["macro_vix_dxy"].status == "missing"


def test_roots_without_iv_source_are_not_blocked_by_iv(warm_engine):
    bar, feats, slot = _rep(warm_engine, root="HG")
    rep = evaluate_sentiment("HG", dataclasses.replace(bar, iv30_pct=None), feats, "calm", live=True)
    assert rep.checks["fear_iv30"].status == "n/a" and "fear_iv30" not in rep.blocking


def test_engine_gate_blocks_new_risk_but_never_exits(warm_engine):
    eng = warm_engine
    orig = eng._sentiment_report

    def stale_report(slot):
        rep = orig(slot)
        if rep is not None:
            rep.checks["fear_iv30"].status = "stale"
        return rep

    calls: list[tuple[int, int]] = []
    orig_reb = eng.broker.rebalance_direction_book
    orig_tac = eng.broker.open_tactical

    def spy_reb(**kw):
        calls.append((eng.broker.direction_position(kw["root"]), kw["target_qty"]))
        return orig_reb(**kw)

    def no_tac(**kw):  # pragma: no cover - must never be reached while blocked
        raise AssertionError("tactical entry while sentiment gate blocked")

    eng._sentiment_report = stale_report  # type: ignore[method-assign]
    eng.broker.rebalance_direction_book = spy_reb  # type: ignore[method-assign]
    eng.broker.open_tactical = no_tac  # type: ignore[method-assign]
    try:
        held_before = {r: eng.broker.direction_position(r) for r in ("CL", "GC")}
        for _ in range(1500):
            b, n, _ = eng._syn_feed.next_bars()
            eng.step_bars(b, n, broadcast=False)
    finally:
        eng._sentiment_report = orig  # type: ignore[method-assign]
        eng.broker.rebalance_direction_book = orig_reb  # type: ignore[method-assign]
        eng.broker.open_tactical = orig_tac  # type: ignore[method-assign]
    for cur, tgt in calls:
        assert abs(tgt) <= abs(cur) and (tgt == 0 or cur == 0 or (tgt > 0) == (cur > 0)), (cur, tgt)
    assert any(ev.kind == "sentiment_gate" for ev in eng.events)
    snap = eng.slots["CL"]
    assert snap.signals is not None and "fear_iv30" in snap.signals.blocking
    if any(held_before.values()):
        assert calls, "existing positions should still be managed (reduced/closed) while gated"


def test_risk_increasing_fills_record_signals(warm_engine):
    con = sqlite3.connect(warm_engine.settings.db_path)
    reasons = [r[0] for r in con.execute("SELECT reason FROM fills")]
    tagged = [r for r in reasons if " |sig " in r]
    assert tagged, "risk-increasing fills must carry the sentiment inputs considered"
    assert all("iv:" in r and "cot:" in r and "stop" not in r.split(" |sig ")[1] for r in tagged)


def test_api_state_exposes_signal_status(warm_engine):
    st = warm_engine.snapshot()
    cl = st.commodities["CL"]
    assert cl.signals and set(cl.signals["fear_iv30"]) >= {"status", "value", "age_min", "limit_min", "required"}
    assert st.engine.strategy_profile == "balanced" and st.engine.profile["size_mult"] == 1.0
    assert {lg.id for lg in st.portfolio.ledgers} >= {"profile_active", "profile_patient"}

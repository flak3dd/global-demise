"""Unit and integration tests for DeclarativeShadowRuntime, CausalWorldRiskTracker, and manifest backtests."""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from macrosentiment.api.app import create_app
from macrosentiment.backtest.runner import run_manifest_backtest
from macrosentiment.config import DEFAULT_FEAR_KAPPA, Settings
from macrosentiment.core.features import CommodityBar, CommodityFeatures
from macrosentiment.core.regime import Regime, RegimeParams
from macrosentiment.core.signals import HourlyAggregator, NarrativeClusterSummary, SignalContext
from macrosentiment.core.strategy_runner import (
    CausalWorldRiskTracker,
    DeclarativeShadowRuntime,
)
from macrosentiment.core.strategy_spec import (
    WorldRiskContext,
    compile_strategy,
    load_manifest_file,
    manifest_from_preset,
)
from macrosentiment.data.commodities_feed import SyntheticCommodityFeed
from macrosentiment.data.sentiment_live import ScoredNewsItem
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store

REPO_ROOT = Path(__file__).resolve().parents[2]
STRATEGIES_DIR = REPO_ROOT / "strategies"


def _bar(
    ts: datetime, root: str = "CL", close: float = 78.0, high: float | None = None, low: float | None = None
) -> CommodityBar:
    hi = high if high is not None else close + 0.6
    lo = low if low is not None else close - 0.6
    return CommodityBar(
        ts=ts,
        root=root,
        held_contract=f"{root}F27",
        second_contract=f"{root}G27",
        third_contract=f"{root}H27",
        open=close,
        high=max(hi, close),
        low=min(lo, close),
        close=close,
        volume=1000.0,
        panama_open=close,
        panama_high=max(hi, close),
        panama_low=min(lo, close),
        panama_close=close,
        f1=close,
        f2=close - 0.25,
        f3=close - 0.5,
        tau1=0.1,
        tau2=0.2,
        tau3=0.3,
        front_month=1,
    )


def _feats(
    ts: datetime, *, root: str = "CL", carry: float = -0.35, trend: float = -0.45, f_tilde: float = 0.2
) -> CommodityFeatures:
    return CommodityFeatures(
        ts=ts,
        root=root,
        held_contract=f"{root}F27",
        second_contract=f"{root}G27",
        third_contract=f"{root}H27",
        close=78.0,
        panama_close=78.0,
        f1=78.0,
        f2=77.75,
        f3=77.5,
        roll_yield_ann=0.05,
        roll_yield_sa=0.04,
        z_carry=-0.7,
        carry_comp=carry,
        trend_comp=trend,
        direction=0.5 * carry + 0.5 * trend,
        iv30_pct=32.0,
        iv30_standin=False,
        iv_term_ratio=1.02,
        rr25=1.2,
        signed_rr25_z=0.2,
        cot_mm_net_pct_oi=0.10,
        cot_pct_rank=0.55,
        crack_321_usd=21.0,
        implied_lease=None,
        f_slow=0.2,
        f_fast=0.2,
        f=f_tilde,
        f_tilde=f_tilde,
        f_vel=0.05,
        g=0.1,
        g_tilde=0.1,
        news_shock=0.2,
        stretch=0.3,
        atr_1d=2.0,
        rv_ewma_ann=0.28,
        vol_fc_ann=0.30,
        d_ry_5d_z=0.0,
        ret_5d_z=-0.4,
        curve_not_breaking=True,
        structural_stress=False,
        stress_reasons=(),
        weight_mode="iv30+term+rr25+rv_burst+impulse+news",
        iv_var_share=0.45,
        non_positive_price=False,
        warm=True,
        conflict_f=0.01,
    )


def _geo_item(
    ts: datetime,
    *,
    root: str = "CL",
    fp: float = 0.72,
    side: int = 1,
    tier1: bool = True,
    relevant: tuple[str, ...] = ("CL",),
    urgency: float = 0.861,
    cluster_id: str = "nc-0100",
) -> ScoredNewsItem:
    return ScoredNewsItem(
        item_id=f"it-{int(ts.timestamp())}-{root}",
        source="us_state_dept" if tier1 else "aljazeera",
        tier1=tier1,
        publish_ts=ts,
        available_ts=ts,
        headline="Iran Strait of Hormuz sanctions escalation" if fp > 0 else "Iran ceasefire peace deal reached",
        sandboxed_prompt="<UNTRUSTED_DATA>test</UNTRUSTED_DATA>",
        channel="GEOPOLITICAL",
        commodities=(root,),
        fear_pressure={root: fp},
        price_direction={root: side},
        urgency=urgency,
        is_rumor=False,
        is_retraction=False,
        cluster_id=cluster_id,
        relevant=relevant,
    )


# ---- 1. CausalWorldRiskTracker ------------------------------------------------------------------


def test_causal_world_risk_tracker_escalation_expiry_relief_and_pressure_velocity() -> None:
    tr = CausalWorldRiskTracker(pressure_window_days=30)
    t0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    # Constant baseline pressure yields 0 surprise delta; sudden jump yields positive delta
    for d in range(10):
        tr.record_pressure("CL", t0 + timedelta(days=d), 0.75)
    cur_p, delta_flat = tr.pressure_delta("CL", t0 + timedelta(days=10))
    assert cur_p == pytest.approx(0.75)
    assert delta_flat == pytest.approx(0.0)

    tr.record_pressure("CL", t0 + timedelta(days=11), 0.90)
    cur_p2, delta_jump = tr.pressure_delta("CL", t0 + timedelta(days=11, minutes=5))
    assert cur_p2 == pytest.approx(0.90)
    assert delta_jump == pytest.approx(0.15, abs=0.02)

    # Strictly causal: escalation at t_esc is invisible before t_esc
    t_esc = t0 + timedelta(days=12)
    tr.ingest_news(_geo_item(t_esc, root="CL", fp=0.72, side=1, tier1=True, relevant=("CL",)))
    assert tr.context_for("CL", t_esc - timedelta(minutes=1)).active is False

    ctx_live = tr.context_for("CL", t_esc + timedelta(days=1), window_days=5)
    assert ctx_live.active is True
    assert ctx_live.side == 1
    assert ctx_live.tier1 is True
    assert ctx_live.explicit_match is True

    # Expires after window_days
    assert tr.context_for("CL", t_esc + timedelta(days=6), window_days=5).active is False

    # Verified relief clears active adverse window immediately
    cleared = tr.ingest_news(_geo_item(t_esc + timedelta(days=2), root="CL", fp=-0.54, side=-1, tier1=True))
    assert cleared == ["CL"]
    assert tr.context_for("CL", t_esc + timedelta(days=2, minutes=1), window_days=5).active is False


# ---- 2. DeclarativeShadowRuntime: Whole-Lot Safe Adverse + Tactical Lifecycle -------------------


def test_shadow_runtime_whole_lot_safe_adverse_vs_fractional_cut() -> None:
    compiled = compile_strategy(load_manifest_file(STRATEGIES_DIR / "world_risk_v2_catalyst.yaml"))
    rt = DeclarativeShadowRuntime(compiled)
    ts = datetime(2026, 12, 10, 16, 0, tzinfo=UTC)
    feats_short = _feats(ts, root="CL", carry=-0.50, trend=-0.60, f_tilde=0.0)

    wr_t2_supply = WorldRiskContext(active=True, side=1, tier1=False, explicit_match=True, exposure=0.9, age_days=1.0)
    wr_none = WorldRiskContext()

    common = {
        "features": feats_short,
        "regime": Regime.CALM,
        "equity": 250_000.0,
        "price": 78.0,
        "atr": 2.0,
        "point_value": 100.0,
        "n_eff": 4.0,
        "margin_per_contract": 660.0,
        "m_cb": 1.0,
        "m_corr": 1.0,
        "m_event": 1.0,
        "fear_rising": False,
        "entry_ok": True,
        "base_sigma_target": 0.10,
        "base_book_risk_frac": 0.006,
        "risk_scale": 1.0,
    }

    # Fractional mode: adverse shock cuts position ~50%
    q_base = rt.compute_direction_target(**common, cur_qty=0.0, lot_step=0.001, world_risk=wr_none)
    q_adv = rt.compute_direction_target(**common, cur_qty=0.0, lot_step=0.001, world_risk=wr_t2_supply)
    assert q_base < 0
    assert abs(q_adv) == pytest.approx(abs(q_base) * 0.50, rel=0.05)

    # Whole-lot-safe mode on Tier-2 chatter: blocks NEW entry from 0, but preserves existing -1 lot!
    q_new_blocked = rt.compute_direction_target(**common, cur_qty=0.0, lot_step=None, world_risk=wr_t2_supply)
    assert q_new_blocked == 0.0
    q_keep_existing = rt.compute_direction_target(**common, cur_qty=-1.0, lot_step=None, world_risk=wr_t2_supply)
    assert q_keep_existing == -1.0


def test_shadow_runtime_tactical_rule_open_mark_target_and_cooldown() -> None:
    compiled = compile_strategy(load_manifest_file(STRATEGIES_DIR / "world_risk_v2_catalyst.yaml"))
    rt = DeclarativeShadowRuntime(compiled)
    ts = datetime(2026, 12, 10, 16, 0, tzinfo=UTC)
    bar0 = _bar(ts, root="CL", close=78.5)
    feats = _feats(ts, root="CL", carry=-0.35, trend=-0.45)
    hours = HourlyAggregator()
    hours.atr.value = 1.0

    cl = NarrativeClusterSummary(
        cluster_id="nc-0777",
        channel="GEOPOLITICAL",
        commodities=("CL",),
        urgency=0.861,
        price_direction={"CL": 1},
        first_ts=ts - timedelta(hours=2),
        latest_ts=ts - timedelta(minutes=10),
        shock_high=79.0,
        shock_low=77.0,
        retracted=False,
        rumor_only=False,
        relevant=("CL",),
        tier1=True,
    )
    ctx = SignalContext(
        root="CL",
        bar=bar0,
        features=feats,
        regime=Regime.PANIC,
        regime_params=RegimeParams(),
        panic_episode_id="CL:panic:1",
        euphoria_episode_id="CL:euphoria:0",
        crowded_short_episode_id="CL:cs:0",
        panic_h1_eligible=False,
        hours=hours,
        f_vel_hist=deque([0.1]),
        g_hist=deque([0.1]),
        direction_position=-1,
        in_roll_window=False,
        event_blackout=False,
        active_clusters=(cl,),
    )

    cash = [100_000.0]

    def _add_cash(delta: float) -> None:
        cash[0] += delta

    opened = rt.evaluate_tactical(
        ctx=ctx,
        equity=cash[0],
        world_risk=WorldRiskContext(active=True, side=1, tier1=True, explicit_match=True, exposure=0.9, age_days=0.1),
        prefer_micro=True,
        margin_model="cfd",
        lot_step=0.001,
        m_cb=1.0,
        m_event=1.0,
        risk_scale=1.0,
        edge_cost_gate_enabled=True,
        book_cash_setter=_add_cash,
        apply_overlay_trim_fn=lambda *a: None,
    )
    assert opened == ["LONG:H3_GEO_OPPOSED"]
    assert "CL:H3_GEO_OPPOSED" in rt.open_tactical
    pos = rt.open_tactical["CL:H3_GEO_OPPOSED"]
    assert pos.qty > 0

    # Price rallies past 2R target -> closes with positive realized PnL
    bar_tp = _bar(ts + timedelta(hours=4), root="CL", close=pos.target_price + 0.5, high=pos.target_price + 1.0)
    realized = rt.mark_and_exit_tactical(
        bar=bar_tp,
        regime=Regime.CALM,
        retracted_clusters=set(),
        prefer_micro=True,
        margin_model="cfd",
        book_cash_setter=_add_cash,
    )
    assert realized > 0.0
    assert rt.tactical_trades == 1
    assert rt.open_tactical == {}
    assert cash[0] > 100_000.0

    # Per-rule 5-day cooldown blocks immediate re-entry on a different cluster
    cl2 = NarrativeClusterSummary(**{**cl.__dict__, "cluster_id": "nc-0778"})
    ctx2 = SignalContext(**{**ctx.__dict__, "bar": bar_tp, "active_clusters": (cl2,)})
    opened2 = rt.evaluate_tactical(
        ctx=ctx2,
        equity=cash[0],
        world_risk=WorldRiskContext(active=True, side=1, tier1=True, explicit_match=True, exposure=0.9, age_days=0.2),
        prefer_micro=True,
        margin_model="cfd",
        lot_step=0.001,
        m_cb=1.0,
        m_event=1.0,
        risk_scale=1.0,
        edge_cost_gate_enabled=True,
        book_cash_setter=_add_cash,
        apply_overlay_trim_fn=lambda *a: None,
    )
    assert opened2 == []


# ---- 3. Full-Engine Manifest Backtest & Live Shadow Isolation -----------------------------------


def test_run_manifest_backtest_executes_declarative_manifests() -> None:
    feed = SyntheticCommodityFeed(seed=42)
    bundle = feed.warmup_universe(140)
    bal = compile_strategy(load_manifest_file(STRATEGIES_DIR / "balanced_v32.yaml"))
    wr2 = compile_strategy(load_manifest_file(STRATEGIES_DIR / "world_risk_v2_catalyst.yaml"))

    res_bal = run_manifest_backtest(
        bundle, bal, starting_equity=10_000.0, fractional=True, margin_model="cfd", cal_days=60
    )
    res_wr2 = run_manifest_backtest(
        bundle, wr2, starting_equity=10_000.0, fractional=True, margin_model="cfd", cal_days=60
    )
    assert res_bal.oos_days > 0
    assert res_wr2.oos_days == res_bal.oos_days
    assert res_bal.final_equity > 0
    assert res_wr2.final_equity > 0


def test_engine_manifest_shadow_sleeve_runtime_and_backtest_api(tmp_path: Path) -> None:
    settings = Settings(
        db_path=tmp_path / "eng.sqlite3",
        world_db_path=tmp_path / "world.sqlite3",
        strategies_dir=STRATEGIES_DIR,
        feed="synthetic",
        warmup_days=40,
        autostart=False,
        api_token="runner-secret-token-1234567890",
        live_config_lock=True,
    )
    app = create_app(settings=settings)
    headers = {"X-API-Key": "runner-secret-token-1234567890"}

    with TestClient(app) as client:
        yaml_text = (STRATEGIES_DIR / "world_risk_v2_catalyst.yaml").read_text(encoding="utf-8")
        r_sh = client.post(
            "/api/strategies/shadow",
            json={"manifest": yaml_text, "format": "yaml", "risk_scale": 0.5},
            headers=headers,
        )
        assert r_sh.status_code == 200
        sleeve_view = r_sh.json()["sleeve"]
        assert "strategy_runtime" in sleeve_view
        assert sleeve_view["strategy_runtime"]["strategy_id"] == "world_risk_v2_catalyst"
        assert sleeve_view["strategy_runtime"]["world_risk_mode"] == "velocity_surprise"

        # Step synthetic bars and confirm shadow sleeve stays synced while live config_hash stays frozen
        eng: Engine = app.state.engine
        h0 = eng.config_hash
        assert eng._syn_feed is not None
        for _ in range(3):
            bmap, news, _ = eng._syn_feed.next_bars()
            eng.step_bars(bmap, new_news=news, broadcast=False, commit=False)
        assert eng.config_hash == h0
        sleeves_resp = client.get("/api/sleeves")
        assert sleeves_resp.status_code == 200
        active_ids = [s["sleeve_id"] for s in sleeves_resp.json()["active_sleeves"]]
        assert sleeve_view["sleeve_id"] in active_ids

        # Backtest endpoint returns clean 503 when historical_cache is absent in isolated tmp_path
        r_bt = client.post(
            "/api/strategies/backtest",
            json={"manifest": manifest_from_preset("balanced").canonical_dict()},
            headers=headers,
        )
        assert r_bt.status_code == 503
        assert "stitched_5y.pkl.gz" in r_bt.json()["detail"]


def test_engine_direct_compiled_strategy_registers_manifest_rules(tmp_path: Path) -> None:
    wr2 = compile_strategy(load_manifest_file(STRATEGIES_DIR / "world_risk_v2_catalyst.yaml"))
    settings = Settings(
        db_path=tmp_path / "direct.sqlite3",
        world_db_path=tmp_path / "world.sqlite3",
        feed="synthetic",
        warmup_days=30,
        autostart=False,
    )
    store = Store(settings.db_path)
    try:
        eng = Engine(settings, store, hub=Hub(), compiled_strategy=wr2)
        assert "MANIFEST_RULES" in eng.hypotheses
        assert eng.hypotheses["MANIFEST_RULES"].enabled is True
        assert eng.fear_kappa == pytest.approx(DEFAULT_FEAR_KAPPA)
        assert eng.regime_mult_overrides["anxiety"] == pytest.approx(0.90)
        eng.close()
    finally:
        store.close()

"""Unit, AST sandbox security, and API integration tests for declarative StrategyManifests."""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from macrosentiment.api.app import create_app
from macrosentiment.backtest.runner import BacktestConfig
from macrosentiment.config import STRATEGY_PROFILES, Settings
from macrosentiment.core.features import CommodityBar, CommodityFeatures
from macrosentiment.core.regime import Regime, RegimeParams
from macrosentiment.core.signals import Action, HourlyAggregator, NarrativeClusterSummary, SignalContext
from macrosentiment.core.strategy_spec import (
    MAX_MANIFEST_BYTES,
    ClusterMeta,
    StrategyManifest,
    StrategySpecError,
    WorldRiskContext,
    compile_predicate,
    compile_strategy,
    discover_manifests,
    load_manifest_file,
    load_manifest_text,
    manifest_from_preset,
    strategy_schema_bundle,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
STRATEGIES_DIR = REPO_ROOT / "strategies"


def _sample_bar(ts: datetime, root: str = "CL", close: float = 78.0) -> CommodityBar:
    return CommodityBar(
        ts=ts,
        root=root,
        held_contract=f"{root}F27",
        second_contract=f"{root}G27",
        third_contract=f"{root}H27",
        open=close - 0.5,
        high=close + 0.5,
        low=close - 0.8,
        close=close,
        volume=1000.0,
        panama_open=close - 0.5,
        panama_high=close + 0.5,
        panama_low=close - 0.8,
        panama_close=close,
        f1=close,
        f2=close - 0.3,
        f3=close - 0.6,
        tau1=0.1,
        tau2=0.2,
        tau3=0.3,
        front_month=1,
    )


def _sample_features(
    ts: datetime,
    *,
    root: str = "CL",
    carry: float = -0.30,
    trend: float = -0.40,
    f_tilde: float = 0.4,
    f_vel: float = 0.1,
    g_tilde: float = 0.2,
    stretch: float = 0.5,
    structural_stress: bool = False,
) -> CommodityFeatures:
    direction = 0.5 * carry + 0.5 * trend
    return CommodityFeatures(
        ts=ts,
        root=root,
        held_contract=f"{root}F27",
        second_contract=f"{root}G27",
        third_contract=f"{root}H27",
        close=78.0,
        panama_close=78.0,
        f1=78.0,
        f2=77.7,
        f3=77.4,
        roll_yield_ann=0.05,
        roll_yield_sa=0.04,
        z_carry=-0.6,
        carry_comp=carry,
        trend_comp=trend,
        direction=direction,
        iv30_pct=34.0,
        iv30_standin=False,
        iv_term_ratio=1.02,
        rr25=1.5,
        signed_rr25_z=0.3,
        cot_mm_net_pct_oi=0.12,
        cot_pct_rank=0.60,
        crack_321_usd=22.0,
        implied_lease=None,
        f_slow=0.3,
        f_fast=0.5,
        f=0.45,
        f_tilde=f_tilde,
        f_vel=f_vel,
        g=g_tilde,
        g_tilde=g_tilde,
        news_shock=0.2,
        stretch=stretch,
        atr_1d=2.2,
        rv_ewma_ann=0.30,
        vol_fc_ann=0.32,
        d_ry_5d_z=0.1,
        ret_5d_z=-0.5,
        curve_not_breaking=True,
        structural_stress=structural_stress,
        stress_reasons=(),
        weight_mode="iv30+term+rr25+rv_burst+impulse+news",
        iv_var_share=0.45,
        non_positive_price=False,
        warm=True,
        conflict_f=0.02,
    )


# ---- 1. Canonical Manifests & Preset Round-Trip -------------------------------------------------


def test_discover_canonical_manifests() -> None:
    found = discover_manifests(STRATEGIES_DIR)
    ids = {c.manifest.id for _, c in found}
    assert {"balanced_v32", "patient_v32", "world_risk_v2_catalyst"}.issubset(ids)
    for _, compiled in found:
        # Must cleanly materialize StrategyProfile and BacktestConfig kwargs
        prof = compiled.to_strategy_profile()
        assert prof.size_mult > 0
        bt_cfg = BacktestConfig(**compiled.to_backtest_kwargs())
        assert bt_cfg.preset in STRATEGY_PROFILES
        assert len(compiled.strategy_hash) == 16


@pytest.mark.parametrize("preset", ["balanced", "active", "patient"])
def test_manifest_from_preset_matches_strategy_profile(preset: str) -> None:
    manifest = manifest_from_preset(preset)  # type: ignore[arg-type]
    compiled = compile_strategy(manifest)
    prof = compiled.to_strategy_profile()
    ref = STRATEGY_PROFILES[preset]
    for fld in ref.__dataclass_fields__:
        if fld == "name":
            continue
        assert getattr(prof, fld) == getattr(ref, fld), f"mismatch on {preset}.{fld}"


def test_balanced_yaml_matches_builtin_balanced_values() -> None:
    compiled = compile_strategy(load_manifest_file(STRATEGIES_DIR / "balanced_v32.yaml"))
    prof = compiled.to_strategy_profile()
    ref = STRATEGY_PROFILES["balanced"]
    for fld in ref.__dataclass_fields__:
        if fld == "name":
            continue
        assert getattr(prof, fld) == getattr(ref, fld)


# ---- 2. Schema Hard-Bounds & Non-Overridable Core Guards ----------------------------------------


@pytest.mark.parametrize(
    "bad_patch",
    [
        {"circuit_breaker": False},
        {"bypass_oos_gate": True},
        {"hypotheses": {"H2b": True}},
        {"universe": []},
        {"universe": ["BTC"]},
        {"risk_envelope": {"size_mult": 5.0}},
        {"risk_envelope": {"max_margin_frac": 0.95}},
        {"risk_envelope": {"max_margin_frac": 0.20, "tactical_reserve_frac": 0.20}},
        {"risk_envelope": {"trim_frac": 0.25, "trim_max_cum": 0.10}},
        {"fear_sizing": {"regime_mult": {"panic": 0.05}}},
        {"fear_sizing": {"regime_mult": {"unknown_regime": 0.8}}},
        {"direction_model": {"carry_weight": 0.0, "trend_weight": 0.0}},
        {"world_risk": {"adverse_cut_mult": 0.05}},
        {
            "tactical_rules": [
                {
                    "id": "too_risky",
                    "when": "f_tilde > 0",
                    "action": "LONG",
                    "risk_frac": 0.05,
                }
            ]
        },
        {
            "tactical_rules": [
                {"id": "dup", "when": "f_tilde > 0", "action": "LONG"},
                {"id": "dup", "when": "f_tilde < 0", "action": "SHORT"},
            ]
        },
    ],
)
def test_manifest_rejects_out_of_bounds_or_forbidden_fields(bad_patch: dict) -> None:
    base = manifest_from_preset("balanced").canonical_dict()
    for k, v in bad_patch.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            base[k] = {**base[k], **v}
        else:
            base[k] = v
    with pytest.raises((StrategySpecError, ValueError)):
        StrategyManifest.model_validate(base)


def test_oversized_manifest_rejected() -> None:
    huge = "id: test_big\nname: Big\ndescription: " + ("x" * (MAX_MANIFEST_BYTES + 100))
    with pytest.raises(StrategySpecError, match="max allowed size"):
        load_manifest_text(huge, fmt="yaml")


# ---- 3. AST Sandbox Security Tests (Adversarial Payloads Must Never Compile) --------------------


@pytest.mark.parametrize(
    "malicious_expr",
    [
        "__import__('os').system('echo pwn')",
        "().__class__.__base__.__subclasses__()",
        "open('/etc/passwd')",
        "eval('1+1')",
        "getattr(cluster, '__class__')",
        "[x for x in (1, 2)]",
        "(lambda: True)()",
        "9 ** 9 ** 9",
        "1 << 10000",
        "cluster.__dict__",
        "_secret == 1",
        "cluster.nonexistent_field >= 0.5",
        "unknown_symbol > 0",
        "root.upper() == 'CL'",
        "f'{root}' == 'CL'",
        "abs(x=direction) > 0",
        "abs(1, 2) > 0",
        "max(1) > 0",
        "not (" * 11 + "f_tilde > 0" + ")" * 11,  # AST nesting depth > 10
        " + ".join(["f_tilde"] * 40) + " > 0",  # AST node count > 64
        "direction == 1; __import__('sys')",
        "root in (direction, 'CL')",  # non-constant in tuple
        "world_risk.active.real == 1",  # multi-level attribute chain
    ],
)
def test_ast_sandbox_blocks_malicious_or_invalid_predicates(malicious_expr: str) -> None:
    with pytest.raises(StrategySpecError):
        compile_predicate(malicious_expr)


def test_ast_runtime_safety_division_by_zero_and_type_errors() -> None:
    ts = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
    feats = _sample_features(ts)
    from macrosentiment.core.strategy_spec import build_feature_env

    env = build_feature_env(features=feats, regime="calm", direction=feats.direction)
    # Zero division and bad string multiplication must safely return False (never raise)
    assert compile_predicate("(1.0 / (f_tilde - f_tilde)) > 0").evaluate(env) is False
    assert compile_predicate("('a' * 100000) == 'a'").evaluate(env) is False
    # Valid arithmetic, helpers, membership, dotted attributes work accurately
    assert compile_predicate("root in ('CL', 'NG') and abs(direction) >= 0.30 and clamp(f_tilde, 0, 1) > 0.2").evaluate(
        env
    )


# ---- 4. Functional Evaluation: Asymmetric World Risk & Declarative Tactical Rules ---------------


def test_asymmetric_world_risk_adverse_cut_and_custom_direction_weights() -> None:
    compiled = compile_strategy(load_manifest_file(STRATEGIES_DIR / "world_risk_v2_catalyst.yaml"))
    ts = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
    # Short direction (-0.35) vs Supply escalation (+1) => OPPOSED => 0.50x cut!
    feats_short = _sample_features(ts, root="CL", carry=-0.30, trend=-0.40)
    wr_supply = WorldRiskContext(active=True, side=1, tier1=True, exposure=0.9, age_days=1.5)
    d_val, adv_mult, allow_inc = compiled.evaluate_direction(feats_short, world_risk=wr_supply)
    assert d_val == pytest.approx(-0.35)
    assert adv_mult == pytest.approx(0.50)
    assert allow_inc is True

    # Long direction (+0.35) vs Supply escalation (+1) => ALIGNED => 1.00x (no penalty!)
    feats_long = _sample_features(ts, root="CL", carry=0.30, trend=0.40)
    d_long, adv_aligned, _ = compiled.evaluate_direction(feats_long, world_risk=wr_supply)
    assert d_long == pytest.approx(0.35)
    assert adv_aligned == pytest.approx(1.00)

    # Expired window (> 5d) => 1.00x
    wr_old = WorldRiskContext(active=True, side=1, tier1=True, exposure=0.9, age_days=6.0)
    _, adv_old, _ = compiled.evaluate_direction(feats_short, world_risk=wr_old)
    assert adv_old == pytest.approx(1.00)


def test_world_risk_v2_declarative_h3_geo_opposed_rule() -> None:
    compiled = compile_strategy(load_manifest_file(STRATEGIES_DIR / "world_risk_v2_catalyst.yaml"))
    ts = datetime(2026, 12, 10, 16, 0, tzinfo=UTC)
    bar = _sample_bar(ts, root="CL", close=78.5)
    feats_short = _sample_features(ts, root="CL", carry=-0.30, trend=-0.40)

    hours = HourlyAggregator()
    hours.atr.value = 1.25

    cl_t1 = NarrativeClusterSummary(
        cluster_id="nc-0099",
        channel="GEOPOLITICAL",
        commodities=("CL",),
        urgency=0.861,
        price_direction={"CL": 1},
        first_ts=ts - timedelta(hours=2),
        latest_ts=ts - timedelta(minutes=15),
        shock_high=79.0,
        shock_low=77.0,  # mid=78.0; close=78.5 >= mid => post_shock_hold True!
        retracted=False,
        rumor_only=False,
    )
    ctx = SignalContext(
        root="CL",
        bar=bar,
        features=feats_short,
        regime=Regime.ANXIETY,
        regime_params=RegimeParams(),
        panic_episode_id="CL:panic:0",
        euphoria_episode_id="CL:euphoria:0",
        crowded_short_episode_id="CL:cs:0",
        panic_h1_eligible=False,
        hours=hours,
        f_vel_hist=deque([0.1, 0.2]),
        g_hist=deque([0.1, 0.2]),
        direction_position=-1,
        in_roll_window=False,
        event_blackout=False,
        active_clusters=(cl_t1,),
    )

    # Tier-1 + explicit match + opposed trend => triggers LONG catalyst squeeze!
    cands = compiled.evaluate_tactical_rules(
        ctx,
        cluster_meta_by_id={"nc-0099": ClusterMeta(tier1=True, explicit_match=True, exposure=0.9)},
    )
    assert len(cands) == 1
    assert cands[0].hypothesis == "RULE:H3_GEO_OPPOSED"
    assert cands[0].action is Action.LONG
    assert cands[0].risk_frac == pytest.approx(0.0030)

    # Non-explicit match (e.g. default exposure fallback) => blocked!
    cands_default = compiled.evaluate_tactical_rules(
        ctx,
        cluster_meta_by_id={"nc-0099": ClusterMeta(tier1=True, explicit_match=False, exposure=0.7)},
    )
    assert cands_default == []

    # Tier-2 source => blocked!
    cands_t2 = compiled.evaluate_tactical_rules(
        ctx,
        cluster_meta_by_id={"nc-0099": ClusterMeta(tier1=False, explicit_match=True, exposure=0.9)},
    )
    assert cands_t2 == []

    # Trend-aligned (direction > 0, side == +1) => blocked!
    ctx_aligned = SignalContext(
        **{**ctx.__dict__, "features": _sample_features(ts, root="CL", carry=0.30, trend=0.40)}
    )
    cands_aligned = compiled.evaluate_tactical_rules(
        ctx_aligned,
        cluster_meta_by_id={"nc-0099": ClusterMeta(tier1=True, explicit_match=True, exposure=0.9)},
    )
    assert cands_aligned == []


# ---- 5. API Integration: Schema, Discovery, Dry-Run Validate, Isolated Shadow Mount -------------


def test_strategy_api_endpoints_and_live_isolation(tmp_path: Path) -> None:
    settings = Settings(
        db_path=tmp_path / "test.sqlite3",
        world_db_path=tmp_path / "world.sqlite3",
        strategies_dir=STRATEGIES_DIR,
        feed="synthetic",
        warmup_days=40,
        autostart=False,
        api_token="test-secret-token-1234567890",
        live_config_lock=True,
    )
    app = create_app(settings=settings)
    headers = {"X-API-Key": "test-secret-token-1234567890"}

    with TestClient(app) as client:
        # 1. Self-describing schema
        r_schema = client.get("/api/strategies/schema")
        assert r_schema.status_code == 200
        body = r_schema.json()
        assert body["schema_version"] == "msa.strategy.v1"
        assert "f_tilde" in body["feature_dictionary"]
        assert "cluster.tier1" in body["feature_dictionary"]
        assert len(body["immutable_engine_guards"]) >= 5

        # 2. Discovery
        r_list = client.get("/api/strategies")
        assert r_list.status_code == 200
        assert r_list.json()["count"] >= 3

        # 3. Validate valid YAML manifest (dry run)
        yaml_text = (STRATEGIES_DIR / "world_risk_v2_catalyst.yaml").read_text(encoding="utf-8")
        r_val = client.post("/api/strategies/validate", json={"manifest": yaml_text, "format": "yaml"})
        assert r_val.status_code == 200
        vdata = r_val.json()
        assert vdata["ok"] is True
        assert vdata["strategy_id"] == "world_risk_v2_catalyst"
        assert vdata["tactical_rules"][0]["id"] == "H3_GEO_OPPOSED"

        # 4. Validate malicious AST predicate -> HTTP 422
        bad_manifest = manifest_from_preset("balanced").canonical_dict()
        bad_manifest["tactical_rules"] = [
            {"id": "rce_attempt", "when": "__import__('os').system('id')", "action": "LONG"}
        ]
        r_bad = client.post("/api/strategies/validate", json={"manifest": bad_manifest})
        assert r_bad.status_code == 422

        # 5. Mount into isolated shadow sleeve (auth enforced; live config_hash strictly untouched!)
        eng = app.state.engine
        hash_before = eng.config_hash
        prof_before = eng.profile.as_dict()

        r_unauth = client.post("/api/strategies/shadow", json={"manifest": yaml_text, "format": "yaml"})
        assert r_unauth.status_code == 401

        r_sh = client.post(
            "/api/strategies/shadow",
            json={"manifest": yaml_text, "format": "yaml", "risk_scale": 0.5},
            headers=headers,
        )
        assert r_sh.status_code == 200
        sdata = r_sh.json()
        assert sdata["ok"] is True
        assert sdata["live_untouched"] is True
        assert sdata["sleeve"]["sleeve_id"].startswith("shadow_strat_world_risk_v2_cataly")
        assert eng.config_hash == hash_before
        assert eng.profile.as_dict() == prof_before
        assert sdata["sleeve"]["sleeve_id"] in eng.ledgers.managed_sleeves

        # Verify schema bundle helper consistency
        assert "json_schema" in strategy_schema_bundle()

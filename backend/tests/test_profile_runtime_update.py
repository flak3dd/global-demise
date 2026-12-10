"""Runtime strategy-profile slider adjustments: POST /api/profile, bounds, live sync, reset."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from macrosentiment.api.app import create_app
from macrosentiment.config import (
    PROFILE_BOUNDS,
    PROFILE_ENV,
    PROFILE_WEIGHT_GROUPS,
    STRATEGY_PROFILES,
    Settings,
)
from macrosentiment.engine import Engine, EngineError, Hub
from macrosentiment.store import Store


@pytest.fixture
def clean_profile_env(monkeypatch):
    """No MSA_STRATEGY_PROFILE / MSA_* overrides leaking in from the developer shell."""
    for var in ("MSA_STRATEGY_PROFILE", *PROFILE_ENV.values()):
        monkeypatch.delenv(var, raising=False)


def _make_engine(tmp_path, name: str = "prof"):
    settings = Settings(
        db_path=tmp_path / f"{name}.sqlite3",
        feed="synthetic",
        active_roots=("CL",),
        warmup_days=10,
        autostart=False,
    )
    return settings, Engine(settings, Store(settings.db_path), hub=Hub())


def test_update_profile_syncs_engine_settings_and_broker(tmp_path, clean_profile_env):
    _, eng = _make_engine(tmp_path)
    assert eng.profile == STRATEGY_PROFILES["balanced"]

    prof = eng.update_profile({"size_mult": 1.5, "rebalance_band": 0.05, "hold_frac": None})

    assert prof is eng.profile and eng.settings.profile is prof
    assert (prof.size_mult, prof.rebalance_band, prof.hold_frac) == (1.5, 0.05, None)
    # Settings eff_* sizing multipliers (read every bar) follow the new profile
    assert eng.settings.eff_sigma_target == pytest.approx(eng.settings.sigma_target_ann * 1.5)
    assert eng.settings.eff_book_risk_frac == pytest.approx(eng.settings.book_risk_frac * 1.0)
    # Broker-owned profile knobs (margin caps, disaster stop, trailing stop) follow too
    assert eng.broker.dir_k_stop == prof.dir_k_stop
    assert eng.broker.trail_atr_mult == prof.trail_atr_mult
    assert eng.broker.tactical_reserve_frac == prof.tactical_reserve_frac
    assert eng.broker.max_margin_frac == prof.max_margin_frac
    # Snapshot reports the adjusted values back to the console
    snap = eng.snapshot()
    assert snap.engine.profile["size_mult"] == 1.5
    assert snap.engine.profile["rebalance_band"] == 0.05
    assert snap.engine.profile["hold_frac"] is None


def test_update_profile_rejects_empty_unknown_out_of_bounds_and_non_nullable(tmp_path, clean_profile_env):
    _, eng = _make_engine(tmp_path)
    with pytest.raises(EngineError):
        eng.update_profile({})
    with pytest.raises(EngineError):
        eng.update_profile({"nonsense": 1.0})
    with pytest.raises(EngineError):
        eng.update_profile({"size_mult": 99.0})  # above its slider bound (3.0)
    with pytest.raises(EngineError):
        eng.update_profile({"dir_k_stop": 0.5})  # below its slider bound (1.0)
    with pytest.raises(EngineError):
        eng.update_profile({"trim_frac": None})  # null only allowed for min_lot_frac / hold_frac
    assert eng.profile == STRATEGY_PROFILES["balanced"]  # nothing applied


def test_nullable_helpers_can_be_switched_on_and_off(tmp_path, clean_profile_env):
    _, eng = _make_engine(tmp_path)
    assert eng.profile.hold_frac == pytest.approx(0.50)  # rebalanced default exit hysteresis
    prof = eng.update_profile({"hold_frac": None})
    assert prof.hold_frac is None
    prof = eng.update_profile({"hold_frac": 0.75})
    assert prof.hold_frac == 0.75
    prof = eng.update_profile({"min_lot_frac": 0.4})
    assert prof.min_lot_frac == 0.4


def test_reset_profile_restores_preset_values(tmp_path, clean_profile_env):
    _, eng = _make_engine(tmp_path)
    eng.update_profile({"size_mult": 2.0, "entry_threshold": 0.3, "dir_k_stop": 6.0})
    prof = eng.reset_profile()
    assert prof == STRATEGY_PROFILES["balanced"]
    assert eng.settings.profile == STRATEGY_PROFILES["balanced"]
    assert eng.broker.dir_k_stop == STRATEGY_PROFILES["balanced"].dir_k_stop


def test_profile_slider_api_roundtrip(tmp_path, clean_profile_env):
    settings, eng = _make_engine(tmp_path, "prof_api")
    with TestClient(create_app(settings, engine=eng)) as client:
        st = client.get("/api/state").json()
        assert st["engine"]["profile"]["size_mult"] == 1.0

        r = client.post("/api/profile", json={"size_mult": 1.4, "entry_threshold": 0.1})
        assert r.status_code == 200 and r.json()["ok"] is True
        st = client.get("/api/state").json()["engine"]["profile"]
        assert st["size_mult"] == 1.4 and st["entry_threshold"] == 0.1

        # Pydantic wire validation: out-of-bounds / unknown fields → 422
        assert client.post("/api/profile", json={"size_mult": 99.0}).status_code == 422
        assert client.post("/api/profile", json={"bogus": 1.0}).status_code == 422

        # Nullable helper: on via a value, off via an explicit null
        assert client.post("/api/profile", json={"hold_frac": 0.9}).status_code == 200
        assert client.get("/api/state").json()["engine"]["profile"]["hold_frac"] == 0.9
        assert client.post("/api/profile", json={"hold_frac": None}).status_code == 200
        assert client.get("/api/state").json()["engine"]["profile"]["hold_frac"] is None

        # Reset restores the preset (plus env overrides — none here)
        assert client.post("/api/profile/reset").status_code == 200
        assert client.get("/api/state").json()["engine"]["profile"] == STRATEGY_PROFILES["balanced"].as_dict()


# ---- 3-Slider Influence Weights (margin, risk, tempo — 100-point budget) -------------------------


def test_three_slider_groups_partition_every_profile_field():
    assert tuple(PROFILE_WEIGHT_GROUPS) == ("margin", "risk", "tempo")
    covered = [fld for flds in PROFILE_WEIGHT_GROUPS.values() for fld in flds]
    assert len(covered) == len(PROFILE_BOUNDS)
    assert set(covered) == set(PROFILE_BOUNDS)


def test_uniform_weights_reproduce_configured_profile(tmp_path, clean_profile_env):
    _, eng = _make_engine(tmp_path)
    # Default: 33.33 pts per slider ⇒ effective == base exactly, and snapshot reports all 3 sliders
    assert eng.profile == eng.base_profile == STRATEGY_PROFILES["balanced"]
    snap = eng.snapshot()
    assert snap.engine.profile == STRATEGY_PROFILES["balanced"].as_dict()
    assert snap.engine.profile_effective == STRATEGY_PROFILES["balanced"].as_dict()
    assert set(snap.engine.profile_weights) == {"margin", "risk", "tempo"}
    assert sum(snap.engine.profile_weights.values()) == pytest.approx(100.0, abs=1e-6)
    assert snap.engine.profile_schema == "groups-v1"  # clients gate the 3-slider panel on this flag


def test_weights_blend_and_clamp_without_touching_technical_values(tmp_path, clean_profile_env):
    settings = Settings(
        db_path=tmp_path / "prof_w.sqlite3",
        feed="synthetic",
        active_roots=("CL",),
        warmup_days=10,
        autostart=False,
        profile=STRATEGY_PROFILES["active"],
    )
    eng = Engine(settings, Store(settings.db_path), hub=Hub())
    assert eng.base_profile == STRATEGY_PROFILES["active"]

    # Whole 100-pt budget on margin (f = 100 / (100/3) = 3.0):
    # size_mult = 1.75 + 0.75·2 = 3.25 → clamped to 3.0; max_margin_frac = 0.7 + 0.3·2 = 1.3 → clamped to 0.95;
    # starved risk & tempo sliders (w = 0) move monotonically to their conservative anchors (0.50, 0.35).
    eng.set_profile_weights({"margin": 100.0, "risk": 0.0, "tempo": 0.0})
    assert eng.base_profile == STRATEGY_PROFILES["active"]  # technical values untouched
    assert eng.profile.size_mult == 3.0
    assert eng.profile.max_margin_frac == 0.95
    assert eng.profile.risk_mult == pytest.approx(0.50)
    assert eng.profile.rebalance_band == pytest.approx(0.35)
    assert eng.settings.eff_sigma_target == pytest.approx(eng.settings.sigma_target_ann * 3.0)
    assert eng.broker.max_margin_frac == pytest.approx(0.95)
    assert eng.broker.dir_k_stop == eng.profile.dir_k_stop

    # Split 50/50 across margin & risk (f = 1.5 each ⇒ v + 0.5·d_active), tempo starved (w = 0)
    eng.set_profile_weights({"margin": 50.0, "risk": 50.0, "tempo": 0.0})
    assert eng.base_profile == STRATEGY_PROFILES["active"]
    assert eng.profile.size_mult == pytest.approx(1.75 + 0.75 * 0.5)
    assert eng.profile.risk_mult == pytest.approx(1.75 + 0.75 * 0.5)
    assert eng.profile.tactical_horizon_mult == pytest.approx(2.50)


def test_weight_validation_rejects_over_budget_unknown_and_out_of_range(tmp_path, clean_profile_env):
    _, eng = _make_engine(tmp_path)
    with pytest.raises(EngineError):
        eng.set_profile_weights({"margin": 60.0, "risk": 60.0, "tempo": 0.0})  # Σ = 120 > 100
    with pytest.raises(EngineError):
        eng.set_profile_weights({"margin": 100.0})  # merges over uniform → Σ > 100 without rebalance=True
    with pytest.raises(EngineError):
        eng.set_profile_weights({"margin": -1.0})
    with pytest.raises(EngineError):
        eng.set_profile_weights({"bogus": 5.0})
    assert sum(eng.profile_weights.values()) == pytest.approx(100.0, abs=1e-6)  # unchanged


def test_weights_reset_and_value_updates_compose(tmp_path, clean_profile_env):
    settings = Settings(
        db_path=tmp_path / "prof_c.sqlite3",
        feed="synthetic",
        active_roots=("CL",),
        warmup_days=10,
        autostart=False,
        profile=STRATEGY_PROFILES["active"],
    )
    eng = Engine(settings, Store(settings.db_path), hub=Hub())

    # Value updates change the technical values; slider weights then re-blend around them
    eng.update_profile({"size_mult": 2.0})
    assert eng.base_profile.size_mult == 2.0
    eng.set_profile_weights({"margin": 100.0, "risk": 0.0, "tempo": 0.0})
    assert eng.profile.size_mult == 3.0  # 1 + (2.0 - 1)·3 = 4.0 → clamped to 3.0

    eng.reset_profile_weights()
    assert eng.profile.size_mult == 2.0  # uniform ⇒ exactly the configured value
    assert eng.base_profile == eng.profile


def test_weights_api_roundtrip(tmp_path, clean_profile_env):
    settings, eng = _make_engine(tmp_path, "prof_w_api")
    with TestClient(create_app(settings, engine=eng)) as client:
        st = client.get("/api/state").json()["engine"]
        assert set(st["profile_weights"]) == {"margin", "risk", "tempo"}
        assert sum(st["profile_weights"].values()) == pytest.approx(100.0, abs=1e-6)

        weights = {"margin": 0.0, "risk": 60.0, "tempo": 40.0}
        r = client.post("/api/profile/weights", json={"weights": weights})
        assert r.status_code == 200 and r.json()["ok"] is True
        st = client.get("/api/state").json()["engine"]
        assert st["profile_weights"]["risk"] == 60.0
        assert st["profile_weights"]["tempo"] == 40.0
        assert st["profile"]["h3_min_urgency"] == 0.65  # technical value untouched

        # Value update + risk slider (f = 60 / 33.3333 = 1.8) compose monotonically:
        # dir_k_stop has d_active = -1.75 (higher risk slider ⇒ tighter stop): 4.0 - 1.75·0.8 = 2.6
        client.post("/api/profile", json={"dir_k_stop": 4.0})
        st = client.get("/api/state").json()["engine"]
        assert st["profile"]["dir_k_stop"] == 4.0  # technical value still 4.0
        assert st["profile_effective"]["dir_k_stop"] == pytest.approx(2.6)

        # Over-budget / per-weight bounds / unknown keys are refused by the engine (409)
        assert client.post("/api/profile/weights", json={"weights": {"margin": 101.0}}).status_code == 409
        assert (
            client.post(
                "/api/profile/weights",
                json={"weights": {"margin": 60.0, "risk": 60.0, "tempo": 0.0}},
            ).status_code
            == 409
        )
        assert client.post("/api/profile/weights", json={"weights": {"size_mult": 50.0}}).status_code == 409

        # Reset weights → uniform 33.33 each, effective == technical again
        assert client.post("/api/profile/weights/reset").status_code == 200
        st = client.get("/api/state").json()["engine"]
        assert sum(st["profile_weights"].values()) == pytest.approx(100.0, abs=1e-6)
        assert st["profile_effective"] == st["profile"]


def test_balanced_weights_follow_directional_axis_instead_of_noop(tmp_path, clean_profile_env):
    _, eng = _make_engine(tmp_path, "prof_axis")
    assert eng.base_profile == STRATEGY_PROFILES["balanced"]

    # Double uniform weight (66.67 pts ⇒ f = 2) on margin reaches active margin/size poles (0.70, 1.75),
    # while starved risk (0 pts ⇒ f = 0) moves to conservative anchors (0.50, 5.00) and uniform tempo
    # (33.33 pts ⇒ f = 1) keeps balanced execution parameters unchanged (0.25).
    u = 100.0 / 3.0
    eng.set_profile_weights({"margin": 2.0 * u, "risk": 0.0, "tempo": u})

    assert eng.base_profile == STRATEGY_PROFILES["balanced"]
    assert eng.profile.max_margin_frac == pytest.approx(0.70)
    assert eng.profile.size_mult == pytest.approx(1.75)
    assert eng.profile.risk_mult == pytest.approx(0.50)
    assert eng.profile.dir_k_stop == pytest.approx(5.00)
    assert eng.profile.rebalance_band == pytest.approx(0.25)


def test_auto_rebalance_locked_pins_and_preset_switch_api(tmp_path, clean_profile_env):
    settings, eng = _make_engine(tmp_path, "prof_reb_api")
    with TestClient(create_app(settings, engine=eng)) as client:
        # Pin risk at its initial 33.33-pt share and boost margin to 55 pts via rebalance=True
        init_risk_w = client.get("/api/state").json()["engine"]["profile_weights"]["risk"]
        r = client.post(
            "/api/profile/weights",
            json={"weights": {"margin": 55.0}, "rebalance": True, "locked": ["risk"]},
        )
        assert r.status_code == 200
        st = client.get("/api/state").json()["engine"]
        w = st["profile_weights"]
        assert sum(w.values()) == pytest.approx(100.0, abs=1e-6)
        assert w["margin"] == pytest.approx(55.0, abs=1e-6)
        assert w["risk"] == pytest.approx(init_risk_w, abs=1e-6)
        assert w["tempo"] == pytest.approx(100.0 - 55.0 - init_risk_w, abs=1e-6)
        assert st["profile_effective"]["max_margin_frac"] > 0.55

        # Switch preset live to active without process restart
        r_pre = client.post("/api/profile/preset", json={"profile": "active"})
        assert r_pre.status_code == 200
        st2 = client.get("/api/state").json()["engine"]
        assert st2["strategy_profile"] == "active"
        assert st2["profile"] == STRATEGY_PROFILES["active"].as_dict()

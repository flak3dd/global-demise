"""Closed-loop research-to-canary pipeline tests:
1. Real stitched bars (roll-gap repair, Panama continuity, negative-price guard)
2. Purged Walk-Forward PSR / DSR gates + risk envelope
3. Capped risk budgets, auto-rollback triggers, change budget & policy enforcement
4. Live-run config lock routing manual parameter edits into isolated shadow/paper sleeves
5. Full end-to-end Sentinel -> Engine Canary apply -> auto-rollback & promote -> revert loop
"""

from __future__ import annotations

import math
import random
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from macrosentiment.api.app import create_app
from macrosentiment.config import PROFILE_ENV, Settings
from macrosentiment.engine import Engine, Hub
from macrosentiment.sentinel import analyst as A
from macrosentiment.sentinel.applier import (
    Applier,
    CanaryClient,
    CanaryPolicyViolation,
    RiskBudgetViolation,
    enforce_risk_budget,
    evaluate_rollback_triggers,
)
from macrosentiment.sentinel.archivist import Archivist, iso
from macrosentiment.sentinel.challenger import LabData, open_experiments, replay_book
from macrosentiment.sentinel.conceptualiser import HypothesisSpec, register
from macrosentiment.sentinel.config import SentinelSettings
from macrosentiment.sentinel.reviewer import review
from macrosentiment.sentinel.stitcher import stitch_bars
from macrosentiment.store import Store


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    env_vars = (
        "MSA_STRATEGY_PROFILE",
        "MSA_LIVE_CONFIG_LOCK",
        "MSA_API_TOKEN",
        "MSA_API_TOKEN_FILE",
        *PROFILE_ENV.values(),
    )
    for var in env_vars:
        monkeypatch.delenv(var, raising=False)


# ---- 1. Real stitched bars (roll-gap-free) -------------------------------------------------------


def test_stitch_bars_repairs_unadjusted_roll_seam_and_blocks_fake_return() -> None:
    """Reproduces the real NGZ26 -> NGF27 +11.8% seam where panama_close == close."""
    t0 = datetime(2026, 11, 18, 3, 0, tzinfo=UTC)
    base = {"root": "NG", "direction": 1.0, "iv30_pct": 40.0, "regime": "calm"}
    bars = [
        {**base, "event_ts": iso(t0), "contract": "NGZ26", "close": 3.150, "panama_close": 3.150},
        {**base, "event_ts": iso(t0 + timedelta(hours=1)), "contract": "NGZ26", "close": 3.162, "panama_close": 3.162},
        # Roll seam: contract jumps NGZ26 -> NGF27 (+0.374 = +11.8% calendar spread), panama unadjusted!
        {
            **base,
            "event_ts": iso(t0 + timedelta(hours=1, minutes=5)),
            "contract": "NGF27",
            "close": 3.536,
            "panama_close": 3.536,
        },
        {**base, "event_ts": iso(t0 + timedelta(hours=2)), "contract": "NGF27", "close": 3.550, "panama_close": 3.550},
    ]
    ds = stitch_bars(bars)
    assert ds.stats.n_rolls_stitched == 1
    assert ds.stats.n_unadjusted_seams_repaired == 1

    seq = ds.bars_by_root["NG"]
    # Roll bar has held_ret == 0.0 (no phantom +11.8% P&L) and continuous back-adjusted stitched_panama
    assert seq[2].rolled is True
    assert seq[2].held_ret == pytest.approx(0.0)
    assert seq[1].stitched_panama == pytest.approx(seq[2].stitched_panama, abs=1e-9)

    # Hourly panel compounds intra-hour bars without leaking the roll jump
    hourly = ds.hourly_panel["NG"]
    assert len(hourly) == 3
    # Hour 1 (04:00->04:05): only genuine NGZ26 move 3.150->3.162 (+0.38%), NOT +12.2%
    assert hourly[1].rolled is True
    assert hourly[1].held_ret == pytest.approx(3.162 / 3.150 - 1.0, abs=1e-6)
    # Hour 2 (05:00): genuine NGF27 move 3.536->3.550 (+0.396%)
    assert hourly[2].held_ret == pytest.approx(3.550 / 3.536 - 1.0, abs=1e-6)

    # Replay book never books the +11.8% spread jump
    params = {
        "fear_kappa": 0.5,
        "regime_mult": {"calm": 1.0},
        "deadband": 0.0,
        "rebalance_band": 0.0,
        "size_mult": 1.0,
        "entry_threshold": 0.0,
    }
    per, _, _, stats = replay_book(ds, params)
    assert stats["n_unadjusted_seams_repaired"] == 1
    assert all(abs(r) < 0.02 for r in per.values())


def test_stitch_bars_handles_negative_price_guard_and_adjusted_panama() -> None:
    t0 = datetime(2020, 4, 20, 12, 0, tzinfo=UTC)
    bars = [
        {"root": "CL", "event_ts": iso(t0), "contract": "CLK20", "close": 10.0, "panama_close": 15.0},
        {
            "root": "CL",
            "event_ts": iso(t0 + timedelta(hours=1)),
            "contract": "CLK20",
            "close": -37.63,
            "panama_close": -32.63,
        },
        # Already-back-adjusted roll seam (panama differs from close before roll, smooth across roll)
        {
            "root": "CL",
            "event_ts": iso(t0 + timedelta(hours=2)),
            "contract": "CLM20",
            "close": 20.0,
            "panama_close": 20.0,
        },
        {
            "root": "CL",
            "event_ts": iso(t0 + timedelta(hours=3)),
            "contract": "CLM20",
            "close": 21.0,
            "panama_close": 21.0,
        },
    ]
    ds = stitch_bars(bars)
    assert ds.stats.n_negative_price_bars == 1
    seq = ds.bars_by_root["CL"]
    assert seq[1].held_ret is None  # negative price suppresses % return cleanly
    assert seq[2].held_ret is None  # prior close was negative
    assert seq[3].held_ret == pytest.approx(0.05)


def test_stitch_real_archived_sentinel_bars_if_present() -> None:
    db = Path(__file__).resolve().parents[2] / "data" / "sentinel.sqlite3"
    if not db.exists():
        pytest.skip("no local data/sentinel.sqlite3 archive")
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = [
        dict(r)
        for r in con.execute(
            "SELECT root, event_ts, contract, close, panama_close, f_tilde, g_tilde, f_vel, "
            "direction, iv30_pct, regime, structural_stress FROM market_bars ORDER BY root, event_ts"
        ).fetchall()
    ]
    con.close()
    if not rows:
        pytest.skip("empty market_bars")
    ds = stitch_bars(rows)
    assert ds.stats.n_roots >= 1
    assert ds.stats.n_stitched_bars == len(rows)
    # Every stitched hourly return must be finite and free of unadjusted roll spikes
    for seq in ds.hourly_panel.values():
        for b in seq:
            if b.held_ret is not None:
                assert math.isfinite(b.held_ret)
                assert abs(b.held_ret) <= 0.50


# ---- 2. Walk-Forward PSR / DSR gates -------------------------------------------------------------


def test_walk_forward_psr_dsr_passes_consistent_edge_and_rejects_single_fold_outlier() -> None:
    rng = random.Random(42)
    n = 400
    champ = [rng.gauss(0.0001, 0.003) for _ in range(n)]
    # Consistent positive alpha across all 4 folds
    chall_good = [c + 0.0008 + rng.gauss(0.0, 0.0006) for c in champ]
    keys = [f"2026-01-{1 + i // 10:02d}T{i % 10:02d}" for i in range(n)]

    rep_good = A.walk_forward_psr_dsr(chall_good, champ, keys=keys, n_trials=20, n_folds=4, embargo=2)
    assert rep_good.passed is True
    assert rep_good.windows_passed == 4
    assert rep_good.oos_paired_psr >= 0.95
    assert rep_good.oos_dsr >= 0.95
    assert rep_good.max_fold_share < 0.5

    # Single-fold outlier spike (folds 0,1,2 tiny/flat, fold 3 huge spike) -> rejected by fold count & balance
    chall_outlier = list(champ)
    for i in range(300, 400):
        chall_outlier[i] += 0.005
    rep_out = A.walk_forward_psr_dsr(chall_outlier, champ, keys=keys, n_trials=20, n_folds=4, embargo=2)
    assert rep_out.passed is False


# ---- 3. Capped Risk Budgets & Auto-Rollback Triggers ---------------------------------------------


def test_enforce_risk_budget_clamps_hard_ceilings_and_rejects_invalid() -> None:
    mut, rb = enforce_risk_budget(
        {"size_mult": 2.9, "risk_mult": 2.5, "max_margin_frac": 0.90, "fear_kappa": 0.01, "rebalance_band": 0.20},
        {"canary_risk_scale": 0.99, "max_size_mult": 3.0, "max_canary_dd": 0.25, "max_marginal_dd": 0.10},
    )
    assert rb["canary_risk_scale"] <= 0.50
    assert rb["max_size_mult"] <= 1.50
    assert rb["max_canary_dd"] <= 0.05
    assert rb["max_marginal_dd"] <= 0.02
    assert mut["size_mult"] <= 1.50
    assert mut["risk_mult"] <= 1.50
    assert mut["max_margin_frac"] <= 0.50
    assert mut["fear_kappa"] == pytest.approx(0.10)  # clamped to lower bound
    assert mut["rebalance_band"] == pytest.approx(0.20)

    with pytest.raises(RiskBudgetViolation):
        enforce_risk_budget({"unknown_knob": 1.0}, {})
    with pytest.raises(RiskBudgetViolation):
        enforce_risk_budget({"fear_kappa": float("nan")}, {})


def test_auto_rollback_triggers_cover_all_failure_modes_and_promotion_readiness() -> None:
    base_rb = {"max_canary_dd": 0.03, "max_marginal_dd": 0.015, "canary_window_days": 14, "canary_max_days": 30}
    base_trig = {
        "max_canary_dd": 0.03,
        "max_marginal_dd": 0.015,
        "max_underperformance_vs_champion": 0.015,
        "max_sharpe_deficit": 0.75,
        "min_obs_for_sharpe": 10,
        "rollback_on_breaker": ["risk_halved", "halted", "locked"],
        "rollback_on_cusum": True,
        "rollback_on_data_fault": True,
        "max_duration_days": 30,
    }

    # (a) Max canary DD breach (> 3%)
    ev_dd = evaluate_rollback_triggers(
        canary_curve=[100.0, 99.0, 96.0],
        champion_curve=[100.0, 99.5, 99.0],
        tbill_curve=[100.0, 100.01, 100.02],
        breaker_state="normal",
        initial_breaker_state="normal",
        data_fault=False,
        elapsed_days=2.0,
        triggers=base_trig,
        risk_budget=base_rb,
    )
    assert ev_dd.should_rollback is True
    names = {t["trigger"] for t in ev_dd.fired_triggers}
    assert "max_canary_dd" in names and "max_marginal_dd" in names and "underperformance_vs_champion" in names

    # (b) Breaker escalation during canary
    ev_brk = evaluate_rollback_triggers(
        canary_curve=[100.0, 100.2],
        champion_curve=[100.0, 100.1],
        tbill_curve=[100.0, 100.01],
        breaker_state="halted",
        initial_breaker_state="normal",
        data_fault=False,
        elapsed_days=1.0,
        triggers=base_trig,
        risk_budget=base_rb,
    )
    assert ev_brk.should_rollback is True
    assert any(t["trigger"] == "breaker_escalation" for t in ev_brk.fired_triggers)

    # (c) Data fault trigger
    ev_df = evaluate_rollback_triggers(
        canary_curve=[100.0, 100.1],
        champion_curve=[100.0, 100.1],
        tbill_curve=None,
        breaker_state="normal",
        initial_breaker_state="normal",
        data_fault=True,
        elapsed_days=1.0,
        triggers=base_trig,
        risk_budget=base_rb,
    )
    assert ev_df.should_rollback is True
    assert any(t["trigger"] == "data_fault" for t in ev_df.fired_triggers)

    # (d) CUSUM negative drift trigger (steady small lag without hitting 1.5% total underperformance)
    c_eq = [100.0]
    k_eq = [100.0]
    for i in range(25):
        k_eq.append(k_eq[-1] * (1.0 + 0.0005 + (0.0001 if i % 2 == 0 else -0.0001)))
        c_eq.append(c_eq[-1] * (1.0 + 0.0002 + (0.0001 if i % 2 == 0 else -0.0001)))
    ev_cu = evaluate_rollback_triggers(
        canary_curve=c_eq,
        champion_curve=k_eq,
        tbill_curve=[100.0] * len(c_eq),
        breaker_state="normal",
        initial_breaker_state="normal",
        data_fault=False,
        elapsed_days=5.0,
        triggers=base_trig,
        risk_budget=base_rb,
    )
    assert ev_cu.should_rollback is True
    assert any(t["trigger"] == "cusum_negative_drift" for t in ev_cu.fired_triggers)

    # (e) Max duration expiry without clearing promotion bar
    ev_exp = evaluate_rollback_triggers(
        canary_curve=[100.0, 100.01, 100.02],
        champion_curve=[100.0, 100.02, 100.03],
        tbill_curve=[100.0, 100.01, 100.02],
        breaker_state="normal",
        initial_breaker_state="normal",
        data_fault=False,
        elapsed_days=31.0,
        triggers=base_trig,
        risk_budget=base_rb,
    )
    assert ev_exp.should_rollback is True
    assert any(t["trigger"] == "max_duration_expired" for t in ev_exp.fired_triggers)

    # (f) Healthy canary clearing window, obs, T-bills, champion & paired PSR -> ready_to_promote
    rng = random.Random(9)
    ch_ok = [100.0]
    cp_ok = [100.0]
    tb_ok = [100.0]
    for _ in range(30):
        base_r = rng.gauss(0.0002, 0.001)
        cp_ok.append(cp_ok[-1] * (1.0 + base_r))
        ch_ok.append(ch_ok[-1] * (1.0 + base_r + 0.0006))
        tb_ok.append(tb_ok[-1] * (1.0 + 0.0001))
    ev_ok = evaluate_rollback_triggers(
        canary_curve=ch_ok,
        champion_curve=cp_ok,
        tbill_curve=tb_ok,
        breaker_state="normal",
        initial_breaker_state="normal",
        data_fault=False,
        elapsed_days=15.0,
        triggers=base_trig,
        risk_budget=base_rb,
        min_canary_obs=20,
        promote_psr_min=0.80,
    )
    assert ev_ok.should_rollback is False
    assert ev_ok.ready_to_promote is True


def test_canary_client_refuses_non_canary_endpoints() -> None:
    client = CanaryClient("http://127.0.0.1:9")
    for bad in ("/api/engine/kill", "/api/profile", "/api/breaker/reset", "/api/engine/flatten"):
        with pytest.raises(CanaryPolicyViolation):
            client._request("POST", bad, {})


# ---- 4. Live-run config lock & isolated manual shadow sleeves ------------------------------------


def test_live_config_lock_auto_locks_live_feed_and_routes_manual_edits_to_shadow(
    tmp_path: Path, clean_env: None
) -> None:
    # Auto-lock check on Settings
    assert Settings(feed="live").is_live_locked is True
    assert Settings(feed="synthetic").is_live_locked is False
    assert Settings(feed="synthetic", live_config_lock=True).is_live_locked is True

    settings = Settings(
        db_path=tmp_path / "locked.sqlite3",
        feed="synthetic",
        active_roots=("CL", "GC"),
        warmup_days=10,
        autostart=False,
        live_config_lock=True,
        fractional=True,
    )
    eng = Engine(settings, Store(settings.db_path), hub=Hub())
    orig_hash = eng.config_hash
    orig_profile = eng.profile
    orig_base = eng.base_profile
    orig_weights = dict(eng.profile_weights)
    orig_h5 = eng.hypotheses["H5"].enabled

    with TestClient(create_app(settings, engine=eng)) as client:
        st0 = client.get("/api/state").json()
        assert st0["engine"]["live_config_locked"] is True
        assert st0["engine"]["config_hash"] == orig_hash

        # 1. Manual profile slider edit -> routed to isolated shadow sleeve, live untouched!
        r1 = client.post("/api/profile", json={"size_mult": 1.8, "rebalance_band": 0.05})
        assert r1.status_code == 200
        j1 = r1.json()
        assert j1["ok"] is True and j1["routed_to_shadow"] is True and j1["live_locked"] is True
        sid1 = j1["sleeve_id"]
        assert sid1 and sid1.startswith("shadow_manual_")

        # Live track record & broker caps MUST be 100% untouched
        assert eng.config_hash == orig_hash
        assert eng.profile == orig_profile
        assert eng.base_profile == orig_base
        assert eng.profile_weights == orig_weights
        assert eng.broker.dir_k_stop == orig_profile.dir_k_stop
        assert eng.settings.eff_sigma_target == pytest.approx(settings.sigma_target_ann * orig_profile.size_mult)

        # 2. Manual weight slider edit -> routed to isolated shadow sleeve, live untouched!
        r2 = client.post("/api/profile/weights", json={"weights": {"margin": 60.0}, "rebalance": True})
        assert r2.status_code == 200 and r2.json()["routed_to_shadow"] is True
        assert eng.config_hash == orig_hash and eng.profile_weights == orig_weights

        # 3. Manual preset switch -> routed to isolated shadow sleeve, live untouched!
        r3 = client.post("/api/profile/preset", json={"profile": "active"})
        assert r3.status_code == 200 and r3.json()["routed_to_shadow"] is True
        assert eng.config_hash == orig_hash and eng.base_profile.name == "balanced"

        # 4. Manual hypothesis toggle -> routed to isolated shadow sleeve, live untouched!
        r4 = client.post("/api/hypotheses/H5", json={"enabled": False})
        assert r4.status_code == 200 and r4.json()["routed_to_shadow"] is True
        assert eng.hypotheses["H5"].enabled is orig_h5 and eng.config_hash == orig_hash

        # 5. Invalid slider bounds still rejected (422) even when live-locked
        assert client.post("/api/profile", json={"size_mult": 99.0}).status_code == 422

        # 6. Shadow sleeves are visible in /api/sleeves AND /api/state portfolio.ledgers
        sl = client.get("/api/sleeves").json()
        assert sl["live_config_locked"] is True
        assert sl["live_config_hash"] == orig_hash
        assert len(sl["active_sleeves"]) == 4  # capped at MAX_MANUAL_SHADOW_SLEEVES=4
        led_ids = {lg["id"] for lg in client.get("/api/state").json()["portfolio"]["ledgers"]}
        assert sid1 in led_ids

        # 7. Step synthetic bars past daily settlement -> shadow sleeves trade & mark independently!
        eng.warmup()
        for _ in range(90):
            bars, news, _ = eng._syn_feed.next_bars()  # type: ignore[union-attr]
            eng.step_bars(bars, news, broadcast=False)
        assert eng.config_hash == orig_hash  # still zero mid-session churn on live config!
        # At least one manual shadow sleeve is actively tracked with equity marks
        assert any(s["sleeve_id"] == sid1 for s in client.get("/api/sleeves").json()["active_sleeves"])

        # 8. Retiring a manual shadow sleeve cleans it up without touching live
        r_ret = client.post(f"/api/sleeves/{sid1}/retire", json={"reason": "done testing"})
        assert r_ret.status_code == 200 and r_ret.json()["ok"] is True
        assert eng.config_hash == orig_hash


# ---- 5. Full End-to-End Closed-Loop Research -> Canary -> Auto-Rollback & Promote ----------------


class _TestClientCanaryTransport(CanaryClient):
    """Bridges Sentinel's CanaryClient directly onto FastAPI's in-process TestClient (preserving auth & allowlist)."""

    def __init__(self, tc: TestClient, *, api_token: str | None = None) -> None:
        super().__init__("http://testserver", api_token=api_token)
        self._tc = tc

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:  # type: ignore[override]
        # Reuse parent allowlist enforcement!
        if method == "GET" and path not in self.ALLOWED_GET:
            raise AssertionError(f"unexpected GET {path}")
        if method == "POST" and path not in self.ALLOWED_POST:
            raise CanaryPolicyViolation(f"POST path not allowlisted: {path}")
        hdrs = self._headers(json_body=(method == "POST"))
        if method == "GET":
            resp = self._tc.get(path, headers=hdrs)
        else:
            resp = self._tc.post(path, json=payload or {}, headers=hdrs)
        if resp.status_code >= 400:
            from macrosentiment.sentinel.readonly import EngineUnavailable

            raise EngineUnavailable(f"{method} {path}: HTTP {resp.status_code} {resp.text}")
        return resp.json()


def _synthetic_edge_bars_with_roll(days: int = 70) -> list[dict[str, Any]]:
    """Deterministic stitched bars where ``deadband=0.15`` has a real, consistent edge across all 4 folds:
    small |direction| < 0.15 signals are mean-reverting noise (negative expected return after costs),
    while |direction| >= 0.15 signals have a genuine positive drift, plus a contract roll seam mid-series.
    """
    rng = random.Random(11)
    t0 = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
    bars: list[dict[str, Any]] = []
    for root in ("CL", "GC"):
        p = 100.0
        for h in range(days * 12):  # 12 hourly bars/day
            ts = t0 + timedelta(hours=h * 2)
            rolled_now = h == (days * 6)
            contract = f"{root}G26" if h < (days * 6) else f"{root}J26"
            if rolled_now:
                # Inject a +10% unadjusted roll jump so stitching MUST neutralize it!
                p *= 1.10
            # Alternate between noisy small signals (|d| < 0.15) and strong genuine signals (|d| >= 0.4)
            if h % 3 == 0:
                d = 0.08 if (h % 6 == 0) else -0.08
                step_ret = -0.0025 * (1.0 if d > 0 else -1.0) + rng.gauss(0.0, 0.0005)
            else:
                d = 0.65 if ((h // 3) % 2 == 0) else -0.65
                step_ret = 0.0018 * (1.0 if d > 0 else -1.0) + rng.gauss(0.0, 0.0008)
            bars.append(
                {
                    "root": root,
                    "event_ts": iso(ts),
                    "contract": contract,
                    "close": p,
                    "panama_close": p,
                    "f_tilde": 0.2,
                    "direction": d,
                    "iv30_pct": 25.0,
                    "regime": "calm",
                }
            )
            p *= 1.0 + step_ret
    return bars


def test_end_to_end_closed_loop_research_to_canary_and_auto_rollback(tmp_path: Path, clean_env: None) -> None:
    token = "canary-secret-token-123"
    eng_settings = Settings(
        db_path=tmp_path / "eng.sqlite3",
        feed="synthetic",
        active_roots=("CL", "GC"),
        warmup_days=10,
        autostart=False,
        live_config_lock=True,
        fractional=True,
        api_token=token,
    )
    eng = Engine(eng_settings, Store(eng_settings.db_path), hub=Hub())
    orig_live_hash = eng.config_hash

    sent_settings = SentinelSettings(
        engine_url="http://testserver",
        engine_db=eng_settings.db_path,
        world_db=tmp_path / "missing_world.sqlite3",
        db_path=tmp_path / "sentinel.sqlite3",
        api_token=token,
        canary_enabled=True,
        veto_window_s=0.0,  # autonomous canary for test
        cooldown_days=0.0,
        max_promotions_per_month=3,
        canary_risk_scale_cap=0.30,
        canary_min_obs=10,
        canary_promote_psr=0.75,
        auto_promote_live=True,
    )
    arch = Archivist(sent_settings.db_path, allow_mutations=True)

    # Register the deadband hypothesis & run Walk-Forward PSR/DSR review on stitched bars with a roll seam
    spec = HypothesisSpec(
        "H-deadband-e2e",
        "filter small noisy direction signals",
        "replay",
        {"deadband": 0.15},
        0.3,
        "excess_paired_psr",
        0.95,
        "paired excess PSR < 0.95",
        risk_budget={
            "canary_risk_scale": 0.80,
            "max_canary_dd": 0.03,
            "max_marginal_dd": 0.015,
            "canary_window_days": 1,
        },
    )
    register(arch, spec)
    open_experiments(arch, 4, specs={spec.hyp_id: spec})
    bars = _synthetic_edge_bars_with_roll(days=70)
    decisions = review(arch, LabData(bars=bars), engine_trials=10, specs={spec.hyp_id: spec})
    assert len(decisions) == 1
    assert decisions[0]["outcome"] == "PROMOTE", decisions[0]["gates"]
    assert decisions[0]["gates"]["stitch"]["n_unadjusted_seams_repaired"] == 2  # CL + GC rolls repaired
    assert decisions[0]["gates"]["walk_forward"]["pass"] is True
    assert decisions[0]["gates"]["dsr"]["pass"] is True

    with TestClient(create_app(eng_settings, engine=eng)) as tc:
        # Unauthenticated canary apply must fail 401
        assert tc.post("/api/canary/apply", json={}).status_code == 401

        client = _TestClientCanaryTransport(tc, api_token=token)
        applier = Applier(sent_settings, arch, client=client)

        # 1. Propose parameter update with capped risk budget & auto-rollback triggers
        props = applier.propose_from_decisions(decisions)
        assert len(props) == 1
        prop = props[0]
        assert prop["risk_budget"]["canary_risk_scale"] == pytest.approx(0.30)  # clamped from 0.80 to cap 0.30!
        assert prop["rollback_triggers"]["max_canary_dd"] <= 0.03

        # 2. Deploy canary onto live-locked engine
        dep = applier.deploy_due_canaries()
        assert dep["deployed"] is not None
        sleeve_id = dep["sleeve_id"]
        assert sleeve_id.startswith("canary_")
        # Live book config_hash MUST remain completely locked & uncorrupted during canary!
        assert eng.config_hash == orig_live_hash
        assert tc.get("/api/canary").json()["active_canary"]["sleeve_id"] == sleeve_id
        assert arch.scalar("SELECT COUNT(*) FROM mutations WHERE canary=1") == 1

        # 3. Single-canary-at-a-time blocks a second deploy
        assert applier.deploy_due_canaries()["reason"] == "canary_already_active"

        # 4. Inject adverse equity marks (canary drops -4% while champion stays flat) -> AUTO-ROLLBACK!
        t_mark = datetime.now(UTC) + timedelta(seconds=1)
        marks = []
        adverse = [(10000.0, 10000.0, 10000.0), (9850.0, 10005.0, 10001.0), (9580.0, 10010.0, 10002.0)]
        for i, (c_v, k_v, tb_v) in enumerate(adverse):
            ts_m = iso(t_mark + timedelta(minutes=5 * i))
            for bk, eq_v in ((sleeve_id, c_v), ("full_v32", k_v), ("tbill_cash", tb_v)):
                marks.append(
                    {"event_ts": ts_m, "publish_ts": ts_m, "source": "api", "run_id": 1, "book": bk, "equity": eq_v}
                )
        arch.append_many("equity_marks", marks, or_ignore=True)

        mon = applier.monitor_active_canary()
        assert mon["action"] == "rolled_back"
        assert mon["engine_ok"] is True
        assert any(t["trigger"] == "max_canary_dd" for t in mon["triggers"])
        # Engine canary sleeve is cleanly retired, live config_hash untouched
        assert tc.get("/api/canary").json()["active_canary"] is None
        assert eng.config_hash == orig_live_hash
        assert arch.scalar("SELECT COUNT(*) FROM interrupts WHERE kind='canary_rollback'") == 1

        # 5. Second cycle: re-propose a healthy canary, clear promotion bar, apply_to_live, then one-command revert!
        dec2 = dict(decisions[0], decision_id="dec-promote-live-test")
        props2 = applier.propose_from_decisions([dec2])
        assert len(props2) == 1
        dep2 = applier.deploy_due_canaries()
        sid2 = dep2["sleeve_id"]
        assert sid2 is not None

        # Seed healthy outperforming equity marks for sid2 and backdate start > 1 day via direct check:
        # We test promotion directly through Engine + Applier._execute_promote AND revert!
        t_ok = datetime.now(UTC) + timedelta(seconds=2)
        ok_marks = []
        c_val, k_val, tb_val = 10000.0, 10000.0, 10000.0
        for i in range(15):
            ts_m = iso(t_ok + timedelta(minutes=5 * i))
            c_val *= 1.0012
            k_val *= 1.0003
            tb_val *= 1.0001
            for bk, eq_v in ((sid2, c_val), ("full_v32", k_val), ("tbill_cash", tb_val)):
                ok_marks.append(
                    {"event_ts": ts_m, "publish_ts": ts_m, "source": "api", "run_id": 1, "book": bk, "equity": eq_v}
                )
        arch.append_many("equity_marks", ok_marks, or_ignore=True)

        # Promote cleared canary onto live engine -> live direction_deadband becomes 0.15 and config_hash updates
        cur2 = applier.active_canary()
        assert cur2 is not None
        pr_res = applier._execute_promote(cur2, details={"cleared": True}, now=datetime.now(UTC))
        assert pr_res["promoted"] is True and pr_res["apply_to_live"] is True
        assert eng.direction_deadband == pytest.approx(0.15)
        assert eng.config_hash != orig_live_hash
        assert tc.get("/api/canary").json()["has_pre_promotion_snapshot"] is True

        # One-command post-promotion rollback restores the EXACT original live config_hash!
        rev = client.rollback_canary({"reason": "post_promotion_revert", "trigger": "manual_rollback"})
        assert rev["ok"] is True and rev["kind"] == "live_promotion_revert"
        assert eng.direction_deadband == pytest.approx(0.0)
        assert eng.config_hash == orig_live_hash

    arch.close()

"""Tests for forecast recalibration (Platt/isotonic/vol-scaling + BSS/reliability),
pre-trade edge-vs-cost meter & automatic suppression, and multi-channel alerting (webhooks/Telegram/APNs).
"""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from macrosentiment.alerts import (
    AlertConfig,
    AlertDispatcher,
    sign_webhook_body,
)
from macrosentiment.api.app import create_app
from macrosentiment.config import Settings
from macrosentiment.core.commodity import SPECS
from macrosentiment.core.edge_cost import estimate_direction_edge_cost, estimate_tactical_edge_cost
from macrosentiment.core.outlook import (
    ForecastLog,
    OutlookInputs,
    compute_outlook,
    fit_calibrator,
    fit_isotonic,
    fit_platt,
)
from macrosentiment.core.regime import Regime
from macrosentiment.engine import Engine, Hub
from macrosentiment.log_hygiene import redact
from macrosentiment.sentinel import analyst as A
from macrosentiment.sentinel.archivist import Archivist
from macrosentiment.sentinel.config import SentinelSettings
from macrosentiment.sentinel.lenses import run_analysis
from macrosentiment.sentinel.observer import Observer
from macrosentiment.store import Store

NOW = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)


def _outlook_inputs(**kw: Any) -> OutlookInputs:
    base: dict[str, Any] = dict(
        root="CL",
        price=72.0,
        panama=72.0,
        iv30_pct=30.0,
        rv_ann=0.28,
        f_tilde=0.4,
        carry=0.3,
        trend=0.4,
        cot_rank=0.4,
        conflict_pressure=0.1,
        conflict_dir=0.1,
    )
    base.update(kw)
    return OutlookInputs(**base)


# ================================================================================================
# 1. Forecast Recalibration, Probability Stripping, Reliability Diagram & Live BSS
# ================================================================================================


def test_calibrator_strips_when_insufficient_samples():
    rows = [(0.54, 0.0, 0.02, 0.01) for _ in range(8)]
    cal = fit_calibrator(rows)
    assert cal.status == "insufficient_data"
    assert cal.stripped is True
    assert cal.probability_trusted is False
    assert cal.calibrate_prob(0.54) is None
    assert cal.n_scored == 8
    out = compute_outlook(_outlook_inputs(), calibrator=cal)
    assert out["p_up_calibrated"] is None
    # Stripped outlook centres drift at 0 (mid == price)
    assert out["horizons"][0]["mid"] == pytest.approx(72.0, rel=1e-6)


def test_calibrator_strips_unskilled_noisy_probabilities():
    rng = random.Random(101)
    # Outcomes independent of p_raw -> OOS Brier skill score <= 0 -> stripped
    rows = []
    for _ in range(60):
        p = rng.uniform(0.44, 0.56)
        ret = 0.015 if rng.random() < 0.5 else -0.015
        rows.append((p, 0.0, 0.02, ret))
    cal = fit_calibrator(rows)
    assert cal.status == "stripped_no_skill"
    assert cal.stripped is True
    assert cal.probability_trusted is False
    assert cal.calibrate_prob(0.55) is None
    assert cal.bss_vs_coin is not None and cal.bss_vs_coin <= 0.0 or (
        cal.bss_vs_climatology is not None and cal.bss_vs_climatology <= 0.0
    )
    assert len(cal.reliability_bins) >= 2


def test_calibrator_platt_and_isotonic_trust_skilled_probabilities():
    rng = random.Random(7)
    # True underlying probability strongly correlated with raw score, with miscalibrated spread
    rows = []
    for i in range(90):
        p_raw = 0.44 + (i % 13) * 0.01  # [0.44, 0.56]
        true_p = 0.15 + 0.70 * ((p_raw - 0.44) / 0.12)
        y = 1 if rng.random() < true_p else 0
        ret = 0.02 if y == 1 else -0.02
        rows.append((p_raw, 0.0, 0.02, ret))

    platt = fit_platt([r[0] for r in rows], [int(r[3] > 0) for r in rows])
    iso = fit_isotonic([r[0] for r in rows], [int(r[3] > 0) for r in rows])
    assert platt.predict(0.56) > platt.predict(0.44)
    assert iso.predict(0.56) >= iso.predict(0.44)

    cal = fit_calibrator(rows)
    assert cal.status == "calibrated"
    assert cal.method in ("platt", "isotonic")
    assert cal.probability_trusted is True
    assert cal.stripped is False
    assert cal.calibrated_brier is not None and cal.calibrated_brier < 0.25
    assert cal.bss_vs_coin is not None and cal.bss_vs_coin > 0.0
    assert cal.bss_vs_climatology is not None and cal.bss_vs_climatology > 0.0
    assert len(cal.reliability_bins) >= 3

    p_lo = cal.calibrate_prob(0.45)
    p_hi = cal.calibrate_prob(0.55)
    assert p_lo is not None and p_hi is not None and p_hi > p_lo

    out = compute_outlook(_outlook_inputs(carry=0.9, trend=0.9), calibrator=cal)
    assert out["p_up_calibrated"] is not None
    assert out["p_up"] == out["p_up_calibrated"]


def test_volatility_recalibration_widens_underdispersed_cones():
    # Realised moves are 1.6x wider than forecast sd -> vol_scale should move > 1.0 and improve coverage
    rows = [(0.52, 0.0, 0.01, (0.016 if i % 2 == 0 else -0.016)) for i in range(60)]
    cal = fit_calibrator(rows)
    assert cal.vol_scale > 1.25
    assert cal.cover68_raw == 0.0
    assert cal.cover68_calibrated is not None and cal.cover68_calibrated >= cal.cover68_raw

    base = compute_outlook(_outlook_inputs(), calibrator=None)
    recal = compute_outlook(_outlook_inputs(), calibrator=cal)
    assert recal["vol_scale"] == cal.vol_scale
    assert recal["vol_ann_pct"] > base["vol_ann_pct"]
    assert (recal["horizons"][0]["hi95"] - recal["horizons"][0]["lo95"]) > (
        base["horizons"][0]["hi95"] - base["horizons"][0]["lo95"]
    )


def test_forecast_log_calibrator_and_brier_in_track_record(tmp_path: Path):
    flog = ForecastLog(tmp_path / "world.sqlite3", feed="synthetic", session="s1")
    t = NOW
    px = 70.0
    for i in range(36):
        out = compute_outlook(_outlook_inputs(price=px, panama=px))
        flog.score("CL", t, px)
        flog.maybe_log(t, t, out, px)
        flog.flush()
        t += timedelta(hours=6)
        px *= 1.003 if i % 3 != 0 else 0.996
    cal = flog.calibrator("CL")
    assert cal.n_scored >= 15
    assert cal.raw_brier is not None
    tr = flog.track_record("CL")
    h1 = next(h for h in tr["horizons"] if h["horizon"] == "1d")
    assert h1["brier"] is not None
    assert h1["bss_vs_coin"] is not None
    flog.close()


# ================================================================================================
# 2. Pre-Trade Edge-vs-Cost Meter & Automatic Suppression Gate
# ================================================================================================


def test_direction_edge_vs_cost_clears_and_suppresses():
    cl = SPECS["CL"]
    # Strong conviction in Calm easily clears commission + 1.0 round-trip slippage tick
    strong = estimate_direction_edge_cost(
        spec=cl,
        regime=Regime.CALM,
        price=72.0,
        vol_fc_ann=0.32,
        direction=0.65,
        cur_qty=0.0,
        target_qty=1.0,
        prefer_micro=True,
        gate_enabled=True,
    )
    assert strong.action == "OPEN"
    assert strong.clears_friction is True
    assert strong.suppressed is False
    assert strong.net_edge_usd > 0.0
    assert strong.net_edge_ticks > 0.0
    assert strong.slippage_ticks == pytest.approx(1.0)  # 0.5t x 2 sides

    # Very weak conviction in Panic (6.0 round-trip slippage ticks + commission) is suppressed
    weak_panic = estimate_direction_edge_cost(
        spec=cl,
        regime=Regime.PANIC,
        price=72.0,
        vol_fc_ann=0.32,
        direction=0.04,
        cur_qty=0.0,
        target_qty=1.0,
        prefer_micro=True,
        gate_enabled=True,
    )
    assert weak_panic.action == "OPEN"
    assert weak_panic.clears_friction is False
    assert weak_panic.suppressed is True
    assert weak_panic.net_edge_usd < 0.0
    assert weak_panic.slippage_ticks == pytest.approx(6.0)  # 3.0t x 2 sides

    # De-risking (REDUCE) is NEVER suppressed, even when expected edge is 0
    reduce_est = estimate_direction_edge_cost(
        spec=cl,
        regime=Regime.PANIC,
        price=72.0,
        vol_fc_ann=0.32,
        direction=0.0,
        cur_qty=2.0,
        target_qty=0.0,
        prefer_micro=True,
        gate_enabled=True,
    )
    assert reduce_est.action == "REDUCE"
    assert reduce_est.suppressed is False
    assert reduce_est.reason == "de_risk_exempt"


def test_tactical_edge_vs_cost_suppresses_tiny_stop_in_panic():
    cl = SPECS["CL"]
    # Wide ATR in Calm clears friction
    good = estimate_tactical_edge_cost(
        spec=cl,
        regime=Regime.CALM,
        price=72.0,
        qty=1.0,
        stop_atr=1.50,
        k_stop=2.0,
        target_r=2.0,
        prefer_micro=True,
        gate_enabled=True,
    )
    assert good.clears_friction is True and good.suppressed is False

    # Tiny stop distance in Panic fails round-trip slippage + commission -> suppressed
    bad = estimate_tactical_edge_cost(
        spec=cl,
        regime=Regime.PANIC,
        price=72.0,
        qty=1.0,
        stop_atr=0.05,
        k_stop=2.0,
        target_r=2.0,
        prefer_micro=True,
        gate_enabled=True,
    )
    assert bad.clears_friction is False and bad.suppressed is True


def test_engine_edge_cost_gate_suppresses_weak_entries_and_surfaces_meter(tmp_path: Path):
    s = Settings(
        db_path=tmp_path / "main.sqlite3",
        world_db_path=tmp_path / "world.sqlite3",
        feed="synthetic",
        starting_equity=10_000.0,
        active_roots=("CL", "GC", "SI"),
        warmup_days=50,
        autostart=False,
        fractional=True,
        edge_cost_gate_enabled=True,
        edge_cost_min_ratio=100.0,  # impossibly high bar -> forces suppression on all new entries
    )
    eng = Engine(s, Store(s.db_path), hub=Hub())
    eng.warmup()
    # Every risk-increasing entry should have been automatically suppressed!
    assert eng.broker.positions == {}
    assert any(sl.edge_suppressed_count > 0 for sl in eng.slots.values())
    assert any(ev.kind == "edge_cost_suppressed" for ev in eng.events)

    snap = eng.snapshot()
    cl_snap = snap.commodities["CL"]
    assert cl_snap.edge_cost is not None
    assert cl_snap.edge_cost.total_cost_ticks > 0
    if cl_snap.edge_cost.margin_model == "cfd":
        assert cl_snap.edge_cost.spread_usd > 0
        assert cl_snap.edge_cost.financing_usd >= 0
    else:
        assert cl_snap.edge_cost.commission_usd > 0
    assert cl_snap.edge_cost.slippage_ticks > 0

    # Settings.from_env() defaults edge_cost_gate_enabled to True
    assert Settings.from_env().edge_cost_gate_enabled is True
    eng.close()


# ================================================================================================
# 3. First-Class Mobile / Push Alerting (Webhooks, Telegram, APNs) + Sentinel Wiring
# ================================================================================================


def test_alert_dispatcher_webhook_telegram_apns_and_dedup(tmp_path: Path):
    http_calls: list[tuple[str, bytes, dict[str, str]]] = []
    apns_calls: list[tuple[str, str, bool, bytes, str]] = []
    now_mono = [1000.0]

    def fake_http(url: str, body: bytes, headers: dict[str, str], timeout_s: float) -> tuple[int, str]:
        http_calls.append((url, body, dict(headers)))
        return 200, "ok"

    def fake_apns(
        device_token: str, bundle_id: str, sandbox: bool, body: bytes, jwt_tok: str, timeout_s: float
    ) -> tuple[int, str]:
        apns_calls.append((device_token, bundle_id, sandbox, body, jwt_tok))
        return 200, ""

    store = Store(tmp_path / "alerts.sqlite3")
    cfg = AlertConfig(
        enabled=True,
        webhook_urls=("https://hooks.example.test/msa",),
        webhook_secret="super-secret-hmac-key",
        telegram_bot_token="123456:ABCDEF-bot-secret",
        telegram_chat_id="987654321",
        apns_key_path=tmp_path / "AuthKey.p8",
        apns_key_id="KEY1234567",
        apns_team_id="TEAM123456",
        apns_bundle_id="ai.macrosentiment.ios",
        apns_sandbox=True,
        cooldown_s=300.0,
    )
    disp = AlertDispatcher(
        cfg,
        store=store,
        source="engine",
        http_post=fake_http,
        apns_send=fake_apns,
        jwt_builder=lambda p, k, t: "eyJ.mock.jwt",
        clock=lambda: now_mono[0],
    )

    # Register APNs iPhone device token (persisted to SQLite)
    dev_tok = "a1b2c3d4" * 8
    reg = disp.register_device(dev_tok, device_name="Admin iPhone")
    assert reg["device_token"].startswith("a1b2") and reg["device_token"].endswith("c3d4")
    assert disp.device_count() == 1
    assert len(store.list_alert_devices()) == 1

    # Dispatch disaster_stop synchronously -> hits Webhook + Telegram + APNs
    outcomes = disp.dispatch(
        kind="disaster_stop",
        severity="critical",
        title="DISASTER STOP · MCL (CLF27)",
        message="Stopped out -1 @ 68.50 | P&L -$420.00",
        dedup_key="disaster_stop:CL:CLF27",
        wait=True,
    )
    assert len(outcomes) == 3
    assert all(o.ok for o in outcomes)
    assert {o.channel for o in outcomes} == {"webhook", "telegram", "apns"}

    # Verify HMAC-SHA256 webhook signature & Slack/Discord compatibility
    wh_url, wh_body, wh_hdrs = http_calls[0]
    assert wh_url == "https://hooks.example.test/msa"
    assert wh_hdrs["X-MSA-Signature"] == sign_webhook_body("super-secret-hmac-key", wh_body)
    wh_json = json.loads(wh_body)
    assert wh_json["schema"] == "msa-alert.v1"
    assert "DISASTER STOP" in wh_json["text"] and wh_json["content"] == wh_json["text"]

    # Verify Telegram HTML payload & token redaction
    tg_url, tg_body, _ = http_calls[1]
    assert "api.telegram.org/bot" in tg_url
    tg_json = json.loads(tg_body)
    assert tg_json["chat_id"] == "987654321" and tg_json["parse_mode"] == "HTML"
    assert "123456:ABCDEF-bot-secret" not in redact(f"failed {tg_url}", {"123456:ABCDEF-bot-secret"})

    # Verify APNs payload format (time-sensitive + actionable category)
    tok_sent, bundle_sent, sandbox_sent, apns_body, jwt_sent = apns_calls[0]
    assert tok_sent == dev_tok and bundle_sent == "ai.macrosentiment.ios" and sandbox_sent is True
    assert jwt_sent == "eyJ.mock.jwt"
    apns_json = json.loads(apns_body)
    assert apns_json["aps"]["interruption-level"] == "time-sensitive"
    assert apns_json["aps"]["category"] == "MSA_DISASTER_STOP"

    # Cooldown deduplication suppresses duplicate within 300s, allows after cooldown expires
    dup = disp.dispatch(
        kind="disaster_stop",
        severity="critical",
        title="DISASTER STOP · MCL (CLF27)",
        message="duplicate",
        dedup_key="disaster_stop:CL:CLF27",
        wait=True,
    )
    assert dup == []
    assert disp.status()["stats"]["deduped"] == 1

    now_mono[0] += 305.0
    after = disp.dispatch(
        kind="disaster_stop",
        severity="critical",
        title="DISASTER STOP · MCL (CLF27)",
        message="after cooldown",
        dedup_key="disaster_stop:CL:CLF27",
        wait=True,
    )
    assert len(after) == 3

    # Reload from store verifies APNs device persistence across restarts
    disp2 = AlertDispatcher(cfg, store=store, source="engine")
    assert disp2.device_count() == 1
    assert disp2.unregister_device(dev_tok) is True
    assert disp2.device_count() == 0
    store.close()


def test_sentinel_alerts_for_stale_feed_breaker_and_cusum_drift(tmp_path: Path):
    dispatched: list[dict[str, Any]] = []

    def capture_http(url: str, body: bytes, headers: dict[str, str], timeout_s: float) -> tuple[int, str]:
        dispatched.append(json.loads(body)["alert"])
        return 200, "ok"

    cfg = AlertConfig(
        enabled=True,
        webhook_urls=("https://hooks.example.test/sentinel",),
        cooldown_s=0.0,
    )
    alerts = AlertDispatcher(cfg, source="sentinel", http_post=capture_http)
    # Run synchronously in tests by overriding dispatch wait default via wrapper
    orig_dispatch = alerts.dispatch

    def sync_dispatch(**kw: Any):
        kw["wait"] = True
        return orig_dispatch(**kw)

    alerts.dispatch = sync_dispatch  # type: ignore[method-assign]

    arch = Archivist(tmp_path / "sentinel.sqlite3")
    settings = SentinelSettings(
        db_path=tmp_path / "sentinel.sqlite3",
        engine_db=tmp_path / "missing_engine.sqlite3",
        world_db=tmp_path / "missing_world.sqlite3",
        observe_s=180.0,
        stale_bars_alert=2,
    )

    # 1. Observer triggers stale_feed + breaker_transition alerts
    class FakeClient:
        def __init__(self) -> None:
            self.breaker = "normal"

        def state(self) -> dict[str, Any]:
            return {
                "engine": {
                    "status": "running",
                    "feed": "live",
                    "bars_processed": 100,
                    "market_time": "2026-11-14T12:00:00+00:00",
                    "data_fault": False,
                    "config_hash": "abc123",
                    "strategy_profile": "balanced",
                    "provider_health": {},
                },
                "breaker": {"state": self.breaker, "risk_scale": 0.5, "dd_20d": 0.04, "dd_hwm": 0.04},
                "portfolio": {"equity": 9600.0, "ledgers": []},
                "commodities": {
                    "CL": {"close": 72.0, "session_open": True, "stale": False, "regime": {"state": "calm"}}
                },
            }

        def trades(self, limit: int = 500) -> list[dict[str, Any]]:
            return []

        def events(self, limit: int = 200) -> list[dict[str, Any]]:
            return []

    client = FakeClient()
    obs = Observer(settings, arch, client=client, alerts=alerts)  # type: ignore[arg-type]
    obs.observe()
    client.breaker = "halted"
    obs.observe()  # pass 1 stalled + breaker_transition normal -> halted
    assert any(a["kind"] == "breaker_transition" for a in dispatched)
    assert any(a["kind"] == "stale_feed" for a in dispatched)

    # 2. Lenses triggers cusum_alarm alert on drift breach (+2 sigma shift over 15 forecasts)
    drifting_rows = [
        A.ForecastRow("CL", "1d", 0.52, 0.0, 0.01, 0.025, f"2026-11-{1 + i:02d}T00:00:00+00:00")
        for i in range(15)
    ]
    run_analysis(settings, arch, forecasts=drifting_rows, alerts=alerts)
    assert any(a["kind"] == "cusum_alarm" for a in dispatched)
    arch.close()


def test_alerts_and_outlook_api_routes(tmp_path: Path):
    s = Settings(
        db_path=tmp_path / "api.sqlite3",
        world_db_path=tmp_path / "world.sqlite3",
        feed="synthetic",
        active_roots=("CL", "GC"),
        warmup_days=45,
        autostart=False,
        api_token="secret-token",
    )
    eng = Engine(s, Store(s.db_path), hub=Hub())
    eng.warmup()

    with TestClient(create_app(s, engine=eng)) as client:
        # Read alerts status without auth
        st = client.get("/api/alerts/status").json()
        assert st["enabled"] is True
        assert set(st["channels"]) == {"webhooks", "telegram", "apns"}

        # Guarded endpoints reject missing token
        assert client.post("/api/alerts/test").status_code == 401
        assert (
            client.post("/api/alerts/devices", json={"device_token": "ab" * 32}).status_code == 401
        )

        # Register & unregister device with valid X-API-Key
        hdr = {"X-API-Key": "secret-token"}
        reg = client.post(
            "/api/alerts/devices",
            headers=hdr,
            json={"device_token": "ab" * 32, "device_name": "TestPhone", "sandbox": True},
        )
        assert reg.status_code == 200 and reg.json()["registered_devices"] == 1

        # Reject malformed token
        bad = client.post("/api/alerts/devices", headers=hdr, json={"device_token": "not-a-hex-token!!"})
        assert bad.status_code == 422

        # Send test alert
        tst = client.post("/api/alerts/test", headers=hdr, json={"message": "smoke test"})
        assert tst.status_code == 200 and tst.json()["ok"] is True

        hist = client.get("/api/alerts/history").json()
        assert hist and hist[0]["alert"]["kind"] == "test"

        rem = client.delete(f"/api/alerts/devices/{'ab' * 32}", headers=hdr)
        assert rem.status_code == 200 and rem.json()["removed"] is True

        # Outlook endpoint includes calibration metadata & reliability fields
        o = client.get("/api/outlook/CL").json()
        assert o["calibration"] is not None
        assert "bss_vs_coin" in o["calibration"]
        assert "reliability_bins" in o["calibration"]
        assert "vol_scale" in o["calibration"]

        # State snapshot includes pre-trade edge_cost meter
        snap = client.get("/api/state").json()
        assert snap["commodities"]["CL"]["edge_cost"] is not None
        assert "net_edge_ticks" in snap["commodities"]["CL"]["edge_cost"]

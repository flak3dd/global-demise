"""Tests for Stage 1 scope clarity, 20-session IBKR Paper burn-in tooling, 5-fold purged CV,
ANXIETY decoupling ablation (research-only), and 2x roll-cost + 2020 negative-price stress tests.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from macrosentiment.api.app import create_app
from macrosentiment.backtest.runner import (
    BacktestConfig,
    ValidationCriteria,
    run_anxiety_decoupling_ablation,
    run_signal_validation_suite,
    run_stress_suite,
    run_walk_forward_backtest,
)
from macrosentiment.broker.execution_adapter import IBKRAdapter
from macrosentiment.config import Settings
from macrosentiment.core.burnin import (
    BurnInLedger,
    BurnInThresholds,
    OrderParitySample,
    PreMarketCheck,
    SessionEvidence,
    _cli_main,
)
from macrosentiment.core.commodity import SPECS, UNIVERSE_ORDER
from macrosentiment.core.features import CommodityBar
from macrosentiment.core.regime import Regime
from macrosentiment.core.risk import REGIME_MULTIPLIER, BreakerState
from macrosentiment.core.staged_pilot import PILOT_STAGES
from macrosentiment.data.commodities_feed import UniverseWarmupBundle
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store


def test_stage1_explicitly_labeled_infrastructure_only_with_two_lot_cap() -> None:
    for stage_num in (0, 1):
        lim = PILOT_STAGES[stage_num]
        assert lim.allowed_roots == ("CL", "GC")
        assert lim.max_contracts_per_root == 1
        assert lim.max_total_open_contracts == 2
        assert "INFRASTRUCTURE_ONLY" in lim.purpose
        assert "copper_HG_edge_from_whole_lot_backtest" in lim.does_not_validate
        assert "strategy_alpha_or_excess_sharpe" in lim.does_not_validate


def test_ibkr_adapter_check_realtime_data_guard() -> None:
    def _transport_live(method: str, path: str, payload: dict) -> dict:
        if path == "/iserver/auth/status":
            return {"authenticated": True}
        return {"marketDataType": 1, "realtime": True, "delayed": False}

    def _transport_delayed(method: str, path: str, payload: dict) -> dict:
        if path == "/iserver/auth/status":
            return {"authenticated": True}
        return {"marketDataType": 3, "realtime": False, "delayed": True}

    ib_live = IBKRAdapter(account_id="DU123456", transport=_transport_live)
    # Before connect -> fails closed
    ok0, _ = ib_live.check_realtime_data()
    assert ok0 is False
    ib_live.connect()
    ok1, detail1 = ib_live.check_realtime_data()
    assert ok1 is True and "realtime" in detail1

    ib_del = IBKRAdapter(account_id="DU123456", transport=_transport_delayed)
    ib_del.connect()
    ok2, detail2 = ib_del.check_realtime_data()
    assert ok2 is False and "delayed" in detail2


def test_burnin_20_session_pass_18_plus_2_excused_and_signed_audit_report(tmp_path: Path) -> None:
    store = Store(tmp_path / "burnin.sqlite3")
    ledger = BurnInLedger(store)
    th = BurnInThresholds()
    started = ledger.start(
        operator="ops_lead",
        thresholds=th,
        stage_purpose=PILOT_STAGES[1].purpose,
    )
    assert started["status"] == "IN_PROGRESS"
    assert started["thresholds_digest"] == th.digest()
    assert "INFRASTRUCTURE_ONLY" in started["stage_purpose"]

    # Delayed market data MUST fail premarket gate
    bad_pre = ledger.record_premarket(
        "2026-12-14",
        PreMarketCheck(
            broker_connected=True,
            data_realtime=False,
            feed_age_min=1.0,
            clock_skew_ms=25.0,
            audit_chain_ok=True,
            uncertain_orders=False,
        ),
    )
    assert any("delayed" in f for f in bad_pre)

    # Complete 18 passing sessions (with weekly kill drills < 2000 ms) + 2 excused sessions -> PASSED
    d0 = date(2026, 12, 14)
    for idx in range(20):
        sd = (d0 + timedelta(days=idx)).isoformat()
        if idx in (6, 13):
            verdict = ledger.close_session(
                SessionEvidence(
                    session_date=sd,
                    reconciliation_runs=0,
                    reconciliation_hard_breaches=0,
                    excused_reason="CME exchange holiday",
                )
            )
            assert verdict.status == "EXCUSED"
            continue

        fails = ledger.record_premarket(
            sd,
            PreMarketCheck(
                broker_connected=True,
                data_realtime=True,
                feed_age_min=0.5,
                clock_skew_ms=40.0,
                audit_chain_ok=True,
                uncertain_orders=False,
            ),
        )
        assert fails == []
        drill_ms = 620.0 if (idx in (4, 9, 14, 19)) else None
        order = OrderParitySample(
            root="CL",
            side="BUY",
            status="FILLED",
            intended_price=75.00,
            simulated_price=75.01,
            broker_price=75.01,
            simulated_qty=1.0,
            broker_qty=1.0,
            ack_latency_ms=145.0,
        )
        verdict = ledger.close_session(
            SessionEvidence(
                session_date=sd,
                reconciliation_runs=12,
                reconciliation_hard_breaches=0,
                orders=(order,),
                kill_drill_latency_ms=drill_ms,
                kill_drill_flat_verified=True,
                audit_chain_ok=True,
            )
        )
        assert verdict.status == "PASS"

    summ = ledger.summary()
    assert summ["status"] == "PASSED"
    assert summ["sessions_passed"] == 18
    assert summ["sessions_excused"] == 2
    assert summ["sessions_credited"] == 20
    assert summ["exit_criteria_met"] is True

    # Signed canonical report appended to immutable SHA-256 hash-chained audit_log
    signing_key = b"super-secret-burnin-signing-key"
    rep = ledger.final_report(signer="risk_officer", signing_key=signing_key)
    assert rep["signature_mode"] == "hmac_sha256"
    body = {k: v for k, v in rep.items() if k not in ("sha256", "hmac_sha256", "signature_mode")}
    canonical = json.dumps(body, sort_keys=True, default=str).encode()
    assert rep["sha256"] == hashlib.sha256(canonical).hexdigest()
    assert rep["hmac_sha256"] == hmac.new(signing_key, canonical, hashlib.sha256).hexdigest()

    chain_ok, entries, detail = store.verify_audit_chain()
    assert chain_ok is True and entries >= 22 and detail == "ok"
    assert any(a["kind"] == "burnin_report" for a in store.recent_audit(limit=50))
    store.close()


def test_burnin_halt_rca_resume_and_three_halts_fail(tmp_path: Path) -> None:
    store = Store(tmp_path / "burnin_fail.sqlite3")
    ledger = BurnInLedger(store)
    ledger.start(operator="ops_lead", thresholds=BurnInThresholds(max_halts=3))

    def _ok_pre(sd: str) -> None:
        assert (
            ledger.record_premarket(
                sd,
                PreMarketCheck(
                    broker_connected=True,
                    data_realtime=True,
                    feed_age_min=0.2,
                    clock_skew_ms=10.0,
                    audit_chain_ok=True,
                    uncertain_orders=False,
                ),
            )
            == []
        )

    # Halt 1: reconciliation hard breach -> HALTED_PENDING_RCA
    _ok_pre("2026-12-14")
    v1 = ledger.close_session(
        SessionEvidence(session_date="2026-12-14", reconciliation_runs=5, reconciliation_hard_breaches=1)
    )
    assert v1.status == "HARD_BREACH"
    assert ledger.status == "HALTED_PENDING_RCA"
    with pytest.raises(ValueError):
        ledger.resolve_halt(root_cause="too short", fixed_by="ops")
    ledger.resolve_halt(
        root_cause="Broker fee rounding drift on MCL; aligned reconciliation tolerance and verified flat.",
        fixed_by="ops_lead",
    )
    assert ledger.status == "IN_PROGRESS"

    # Halt 2: kill-switch latency > 2000ms
    _ok_pre("2026-12-15")
    v2 = ledger.close_session(
        SessionEvidence(
            session_date="2026-12-15",
            reconciliation_runs=4,
            reconciliation_hard_breaches=0,
            kill_drill_latency_ms=2_450.0,
        )
    )
    assert v2.status == "HARD_BREACH"
    assert ledger.status == "HALTED_PENDING_RCA"
    ledger.resolve_halt(
        root_cause="IBKR Gateway reconnect stalled cancel loop; tuned retry timeout and verified 650ms drill.",
        fixed_by="ops_lead",
    )

    # Halt 3: 3 consecutive out-of-tolerance adverse slippage orders -> permanent FAILED
    _ok_pre("2026-12-16")
    bad_order = OrderParitySample(
        root="CL",
        side="BUY",
        status="FILLED",
        intended_price=75.00,
        simulated_price=75.01,
        broker_price=75.15,  # 15 ticks >> 1.5x modelled 1-tick floor
        simulated_qty=1.0,
        broker_qty=1.0,
        ack_latency_ms=120.0,
    )
    v3 = ledger.close_session(
        SessionEvidence(
            session_date="2026-12-16",
            reconciliation_runs=4,
            reconciliation_hard_breaches=0,
            orders=(bad_order, bad_order, bad_order),
        )
    )
    assert v3.status == "HARD_BREACH"
    assert ledger.status == "FAILED"
    rep = ledger.final_report(signer="risk_officer")
    assert rep["summary"]["status"] == "FAILED"
    store.close()


def test_burnin_fastapi_endpoints_and_cli(tmp_path: Path) -> None:
    s = Settings(
        db_path=tmp_path / "api_burnin.sqlite3",
        world_db_path=tmp_path / "api_world.sqlite3",
        feed="synthetic",
        starting_equity=25_000.0,
        active_roots=("CL", "GC"),
        warmup_days=40,
        autostart=False,
        api_token="burnin-test-token-1234567890",
    )
    store = Store(s.db_path)
    eng = Engine(s, store, hub=Hub())
    app = create_app(s, engine=eng)
    headers = {"X-API-Key": "burnin-test-token-1234567890"}

    with TestClient(app) as client:
        assert client.get("/api/burnin").json()["status"] == "NOT_STARTED"
        r_start = client.post(
            "/api/burnin/start",
            json={
                "operator": "ops_lead",
                "sandbox": "ibkr_paper",
                "target_sessions": 2,
                "min_passed_sessions": 2,
                "max_excused_sessions": 0,
                "kill_drill_every_n_sessions": 2,
            },
            headers=headers,
        )
        assert r_start.status_code == 200
        assert r_start.json()["status"] == "IN_PROGRESS"

        # Pre-market pass for day 1
        r_pre1 = client.post(
            "/api/burnin/premarket",
            json={
                "session_date": "2026-12-14",
                "broker_connected": True,
                "data_realtime": True,
                "feed_age_min": 0.5,
                "clock_skew_ms": 15.0,
            },
            headers=headers,
        )
        assert r_pre1.status_code == 200 and r_pre1.json()["ok"] is True

        # Trigger a hard breach (recon breach=1) -> automatically halts engine breaker!
        r_breach = client.post(
            "/api/burnin/close-session",
            json={"session_date": "2026-12-14", "reconciliation_runs": 5, "reconciliation_hard_breaches": 1},
            headers=headers,
        )
        assert r_breach.status_code == 200
        assert r_breach.json()["verdict"]["status"] == "HARD_BREACH"
        assert eng.breaker.state is BreakerState.HALTED

        # Resolve halt with substantive RCA
        r_rca = client.post(
            "/api/burnin/resolve-halt",
            json={
                "root_cause": "Simulated reconciliation divergence during API integration drill; verified clean.",
                "fixed_by": "ops_lead",
            },
            headers=headers,
        )
        assert r_rca.status_code == 200 and r_rca.json()["status"] == "IN_PROGRESS"

        # Pass 2 sessions with kill drill -> PASSED -> generate signed report
        for sd, drill in (("2026-12-15", None), ("2026-12-16", 450.0)):
            assert (
                client.post(
                    "/api/burnin/premarket",
                    json={
                        "session_date": sd,
                        "broker_connected": True,
                        "data_realtime": True,
                        "feed_age_min": 0.2,
                        "clock_skew_ms": 10.0,
                    },
                    headers=headers,
                ).json()["ok"]
                is True
            )
            r_ok = client.post(
                "/api/burnin/close-session",
                json={
                    "session_date": sd,
                    "reconciliation_runs": 4,
                    "reconciliation_hard_breaches": 0,
                    "kill_drill_latency_ms": drill,
                },
                headers=headers,
            )
            assert r_ok.status_code == 200 and r_ok.json()["verdict"]["status"] == "PASS"

        rep_out = tmp_path / "burnin_report.json"
        r_rep = client.post(
            "/api/burnin/report",
            json={"signer": "risk_officer", "out_path": str(rep_out)},
            headers=headers,
        )
        assert r_rep.status_code == 200
        assert r_rep.json()["summary"]["status"] == "PASSED"
        assert rep_out.is_file()

    # CLI smoke test against fresh DB
    cli_db = tmp_path / "cli_burnin.sqlite3"
    assert _cli_main(["--db", str(cli_db), "status"]) == 0
    assert _cli_main(["--db", str(cli_db), "start", "--operator", "cli_ops", "--target-sessions", "20"]) == 0
    assert _cli_main(["--db", str(cli_db), "premarket", "--session-date", "2026-12-14", "--broker-connected"]) == 2
    assert (
        _cli_main(
            ["--db", str(cli_db), "premarket", "--session-date", "2026-12-14", "--broker-connected", "--data-realtime"]
        )
        == 0
    )


def _synthetic_multiyear_bundle(n_days: int = 380) -> UniverseWarmupBundle:
    """Deterministic multi-year daily bundle (fast) for 5-fold CV, ablation & stress unit tests."""
    import math

    t0 = datetime(2024, 1, 2, 19, 30, tzinfo=UTC)
    base_px = {"CL": 75.0, "GC": 2400.0, "NG": 3.0, "SI": 28.0, "HG": 4.1, "ZC": 450.0, "ZS": 1150.0, "ZW": 580.0}
    bars_by_root: dict[str, list[CommodityBar]] = {}
    for r_idx, root in enumerate(UNIVERSE_ORDER):
        spec = SPECS[root]
        px = base_px[root]
        rows: list[CommodityBar] = []
        for i in range(n_days):
            ts = t0 + timedelta(days=i)
            # Deterministic oscillating multi-regime price wave (no constant artificial carry drift)
            wave = 0.008 * math.sin(i / 18.0 + r_idx) + 0.004 * math.cos(i / 7.0)
            nxt = max(spec.tick * 10, px * (1.0 + wave))
            hi = max(px, nxt) * 1.008
            lo = min(px, nxt) * 0.992
            c_idx = i // 45
            c_code = f"{root}F{25 + (c_idx % 4)}"
            c2 = f"{root}G{25 + (c_idx % 4)}"
            c3 = f"{root}H{25 + (c_idx % 4)}"
            rows.append(
                CommodityBar(
                    ts=ts,
                    root=root,
                    held_contract=c_code,
                    second_contract=c2,
                    third_contract=c3,
                    open=px,
                    high=hi,
                    low=lo,
                    close=nxt,
                    volume=10_000.0,
                    panama_open=px,
                    panama_high=hi,
                    panama_low=lo,
                    panama_close=nxt,
                    f1=nxt,
                    f2=nxt,
                    f3=nxt,
                    tau1=0.1,
                    tau2=0.25,
                    tau3=0.4,
                    front_month=(ts.month % 12) + 1,
                    held_ret_1d=(nxt / px - 1.0),
                    pnl_pts_1d=(nxt - px),
                    iv30_pct=25.0 + 5.0 * abs(math.sin(i / 25.0)),
                    session_close=True,
                    bar_of_day=77,
                )
            )
            px = nxt
        bars_by_root[root] = rows
    return UniverseWarmupBundle(bars_by_root=bars_by_root, news_items=[], pit_records=[], provider_health={})


def test_walk_forward_five_folds_anxiety_ablation_and_stress_suite() -> None:
    bundle = _synthetic_multiyear_bundle(n_days=260)
    cfg = BacktestConfig(
        label="test_balanced",
        preset="balanced",
        starting_equity=10_000.0,
        fractional=True,
        cal_days=70,
        margin_model="cme",
    )
    orig_anx = REGIME_MULTIPLIER[Regime.ANXIETY]

    # 1. >=5-fold purged walk-forward CV
    wf = run_walk_forward_backtest(bundle, cfg, n_folds=5, purge_days=5, dataset_label="synth_cv")
    assert wf.n_folds == 5
    assert wf.purge_days == 5
    assert len(wf.folds) == 5
    assert wf.h5_carry_active is False
    for f in wf.folds:
        assert f.purge_days == 5
        assert f.oos_days >= 20
        assert f.max_dd_pct <= 0.0
        assert f.avg_gross_x >= 0.0
        assert f.total_cost_usd >= 0.0

    # 2. ANXIETY decoupling ablation (research only; live REGIME_MULTIPLIER restored cleanly)
    abl = run_anxiety_decoupling_ablation(bundle, cfg, n_folds=5, purge_days=5, dataset_label="synth_cv")
    assert abl.research_only is True
    assert abl.baseline_mult == pytest.approx(0.90)
    assert abl.decoupled_mult == pytest.approx(1.00)
    assert REGIME_MULTIPLIER[Regime.ANXIETY] == pytest.approx(orig_anx)
    assert "wf_mean_excess_sharpe_delta" in abl.deltas

    # 3. Stress suite: doubled roll cost + 2020-style repeated negative-price gap-through drill
    stress = run_stress_suite(bundle, cfg, roll_cost_mult=2.0, dataset_label="synth_stress")
    by_name = {sc.name: sc for sc in stress.scenarios}
    assert set(by_name) == {
        "baseline",
        "doubled_roll_cost",
        "negative_price_archive_2020",
        "negative_price_active_long_2020",
    }
    assert by_name["doubled_roll_cost"].roll_costs >= by_name["baseline"].roll_costs
    act = by_name["negative_price_active_long_2020"]
    assert act.stop_exits == 1
    assert act.details["stop_exit_price"] < 0.0
    assert act.negative_bars_processed == 3
    assert act.nonzero_targets_during_negative == 0
    assert act.locked is True
    assert act.final_breaker_state == "locked"
    assert act.all_outputs_finite is True


def test_ibkr_burnin_preflight_script_blocks_live_account_and_passes_clean_paper_env(tmp_path: Path) -> None:
    import importlib.util

    script_path = Path(__file__).resolve().parents[2] / "scripts" / "ibkr_burnin_preflight.py"
    spec = importlib.util.spec_from_file_location("ibkr_burnin_preflight", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    tok_file = tmp_path / "api.token"
    tok_file.write_text("super-strong-burnin-token-1234567890abcd\n", encoding="utf-8")
    tok_file.chmod(0o600)

    # 1. Live account U* MUST fail the paper account guard
    live_env = {
        "MSA_EXECUTION_ADAPTER": "ibkr",
        "MSA_BROKER_ACCOUNT_ID": "U1234567",
        "MSA_LIVE_PILOT_STAGE": "1",
        "MSA_ACTIVE_ROOTS": "CL,GC",
        "MSA_HOST": "127.0.0.1",
        "MSA_API_TOKEN_FILE": str(tok_file),
        "MSA_BURNIN_SIGNING_KEY": "hmac-test-key",
    }
    rep_live = mod.run_preflight(env=live_env, skip_network=True)
    assert rep_live["ready_for_session_1"] is False
    by_name = {c["name"]: c for c in rep_live["checks"]}
    assert by_name["ibkr_account"]["status"] == "FAIL"

    # 2. Including MHG in Stage 1 without reviewed lot-cap revision MUST fail scope check
    mhg_env = dict(live_env, MSA_BROKER_ACCOUNT_ID="DU9876543", MSA_ACTIVE_ROOTS="CL,GC,HG")
    rep_mhg = mod.run_preflight(env=mhg_env, skip_network=True)
    assert rep_mhg["ready_for_session_1"] is False
    assert {c["name"]: c for c in rep_mhg["checks"]}["stage1_scope"]["status"] == "FAIL"

    # 3. Clean IBKR Paper Stage 1 env passes all local preflight checks
    paper_env = dict(live_env, MSA_BROKER_ACCOUNT_ID="DU9876543", MSA_ACTIVE_ROOTS="CL,GC")
    rep_ok = mod.run_preflight(env=paper_env, skip_network=True)
    assert rep_ok["ready_for_session_1"] is True
    assert rep_ok["fail_count"] == 0

    # 4. --write-env-template writes valid template
    tpl = tmp_path / ".env.ibkr_burnin.example"
    assert mod.main(["--write-env-template", str(tpl)]) == 0
    txt = tpl.read_text(encoding="utf-8")
    assert "INFRASTRUCTURE_ONLY" in txt and "DU0000000" in txt


def test_signal_validation_suite_h5_h6_lomo_and_frozen_criteria() -> None:
    bundle = _synthetic_multiyear_bundle(n_days=260)
    cfg = BacktestConfig(
        label="suite_test",
        preset="balanced",
        starting_equity=10_000.0,
        fractional=True,
        cal_days=70,
        margin_model="cme",
    )
    crit = ValidationCriteria(min_oos_days=100)
    suite = run_signal_validation_suite(bundle, cfg, n_folds=5, purge_days=5, criteria=crit, dataset_label="synth")
    assert suite.criteria_digest == crit.digest()
    assert set(suite.arms) == {"H5-only", "H6-only", "H5+H6"}
    assert suite.arms["H5+H6"].walk_forward.n_folds == 5
    # Synthetic bundle has F1==F2==F3 => licensed_f1_f2_f3_carry_coverage MUST fail
    assert suite.passed is False
    assert any("licensed_f1_f2_f3_carry_coverage" in b for b in suite.blockers)
    assert len(suite.lomo) == suite.arms["H5+H6"].concentration.n_active_roots


def test_licensed_curve_ingest_databento_1digit_year_and_audit(tmp_path: Path) -> None:
    import importlib.util
    import sys

    script_path = Path(__file__).resolve().parents[2] / "scripts" / "ingest_licensed_curve.py"
    spec = importlib.util.spec_from_file_location("ingest_licensed_curve", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    # 1-digit Databento year symbol & spread filtering
    assert mod.resolve_contract_symbol("CLK0", date(2020, 4, 20)) == ("CL", "CLK2020")
    assert mod.resolve_contract_symbol("CLZ4-CLF5", date(2024, 10, 1)) is None

    raw_dir = tmp_path / "raw"
    out_dir = tmp_path / "norm"
    raw_dir.mkdir()
    (raw_dir / "glbx_sample.csv").write_text(
        "ts_event,symbol,open,high,low,close,volume\n"
        "2024-01-02T21:00:00Z,CLG4,71.0,72.0,70.5,71.5,10000\n"
        "2024-01-02T21:00:00Z,CLH4,71.4,72.3,70.9,71.9,8000\n"
        "2024-01-02T21:00:00Z,CLJ4,71.7,72.6,71.2,72.2,6000\n"
        "2024-01-02T21:00:00Z,CLG4-CLH4,-0.4,-0.3,-0.5,-0.4,500\n"
        "2024-01-03T21:00:00Z,CLG4,71.5,73.0,71.0,72.5,11000\n"
        "2024-01-03T21:00:00Z,CLH4,71.9,73.3,71.4,72.9,8500\n"
        "2024-01-03T21:00:00Z,CLJ4,72.2,73.6,71.7,73.2,6200\n",
        encoding="utf-8",
    )
    norm_res = mod.normalize_csv_files([raw_dir / "glbx_sample.csv"], out_dir)
    assert norm_res["rows_kept"] == 6 and norm_res["rows_skipped"] == 1
    audit_res = mod.audit_csv_dir(out_dir)
    assert audit_res["roots"]["CL"]["carry_active_pct"] == 100.0
    assert audit_res["licensed_f1_f2_f3_ready"] is False  # only 1 of 8 roots & 2 bars


def test_ibkr_client_portal_http_wire_order_path_and_cme_margin_default(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util
    import sys

    # Settings.from_env() MUST default margin_model='cme' when execution_adapter='ibkr'
    monkeypatch.delenv("MSA_MARGIN_MODEL", raising=False)
    monkeypatch.setenv("MSA_EXECUTION_ADAPTER", "ibkr")
    monkeypatch.setenv("MSA_BROKER_ACCOUNT_ID", "DU123456")
    s_ib = Settings.from_env()
    assert s_ib.margin_model == "cme"
    assert s_ib.fractional is False

    script_path = Path(__file__).resolve().parents[2] / "scripts" / "independent_audit.py"
    spec = importlib.util.spec_from_file_location("independent_audit", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    wire = mod.verify_ibkr_wire_order_path()
    assert wire["all_passed"] is True, f"Failed wire checks: {[c for c in wire['checks'] if not c['passed']]}"
    assert wire["total_checks"] == 9


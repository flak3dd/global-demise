"""Comprehensive Option A multi-asset breadth tests (8 -> 31 CME + 4 ICE Softs = 35 markets)."""

from __future__ import annotations

import csv
import importlib.util
import math
import random
import sys
from collections import deque
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from macrosentiment.backtest.runner import (
    BacktestConfig,
    run_multi_asset_validation,
    run_stitched_backtest,
)
from macrosentiment.backtest.stitched_data import parse_contract_symbol
from macrosentiment.broker.execution_adapter import IBKRClientPortalTransport
from macrosentiment.config import Settings, config_hash, effective_config
from macrosentiment.core.commodity import (
    ALL_35_ROOTS,
    CME_31_ROOTS,
    COMMODITY_17_ROOTS,
    CORE_8_ROOTS,
    FINANCIAL_14_ROOTS,
    ICE_SOFTS_4_ROOTS,
    SPECS,
    UNIVERSE_GROUPS,
    UNIVERSE_ORDER,
    add_bdays,
    contract_code,
    cycle_contracts,
    first_notice_date,
    globex_session_active,
    holidays_for_range,
    last_trade_date,
    roll_date,
    settlement_utc,
)
from macrosentiment.core.features import CommodityBar, CommodityFeatureEngine, CommodityFeatureParams
from macrosentiment.core.pit import scheduled_event_state
from macrosentiment.core.regime import Regime, RegimeParams
from macrosentiment.core.risk import concentration_cap_fracs
from macrosentiment.core.sentiment_gate import evaluate_sentiment
from macrosentiment.core.signals import (
    HourlyAggregator,
    NarrativeClusterSummary,
    SignalContext,
    default_hypotheses,
)
from macrosentiment.core.sizing_c import causal_shrunk_effective_n
from macrosentiment.data.barchart import barchart_contract_code, parse_barchart_price, parse_cbot_32nd
from macrosentiment.data.commodities_feed import SyntheticCommodityFeed, UniverseWarmupBundle
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store


def _load_ingest_module():
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "ingest_licensed_curve.py"
    spec = importlib.util.spec_from_file_location("ingest_licensed_curve_test", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_all_35_specs_registry_and_calendars() -> None:
    assert len(SPECS) == 35
    assert len(CORE_8_ROOTS) == 8
    assert len(COMMODITY_17_ROOTS) == 17
    assert len(FINANCIAL_14_ROOTS) == 14
    assert len(CME_31_ROOTS) == 31
    assert len(ICE_SOFTS_4_ROOTS) == 4
    assert len(ALL_35_ROOTS) == 35
    assert UNIVERSE_ORDER == CORE_8_ROOTS
    assert set(UNIVERSE_GROUPS["cme31"]) == set(CME_31_ROOTS)
    assert set(UNIVERSE_GROUPS["all35"]) == set(ALL_35_ROOTS)

    hol = holidays_for_range(2024, 2030)
    probe_dates = (date(2026, 1, 15), date(2026, 5, 20), date(2026, 11, 10))
    for root in ALL_35_ROOTS:
        spec = SPECS[root]
        assert spec.root == root
        assert spec.exec_point_value(True) > 0.0
        assert spec.exec_point_value(False) > 0.0
        assert spec.margin_for_price(100.0, True, "cme") > 0.0
        if root in FINANCIAL_14_ROOTS:
            assert spec.asset_class in ("equities", "fx", "rates")
            assert spec.signal_mode == "trend_only"
        else:
            assert spec.asset_class == "commodity"
            assert spec.signal_mode == "carry_trend"

        for d in probe_dates:
            contracts = cycle_contracts(spec, d, count=4, hol=hol)
            assert len(contracts) == 4
            ltds = [last_trade_date(spec, y, m, hol=hol) for y, m in contracts]
            r_dates = [roll_date(spec, y, m, hol=hol) for y, m in contracts]
            assert ltds == sorted(ltds) and len(set(ltds)) == 4
            assert r_dates == sorted(r_dates) and len(set(r_dates)) == 4
            # Roll date is strictly on or before LTD and FND (when present)
            for (y, m), ltd, rd in zip(contracts, ltds, r_dates, strict=True):
                assert rd <= ltd
                fnd = first_notice_date(spec, y, m, hol=hol)
                if fnd is not None:
                    assert rd <= fnd
            st = settlement_utc(spec, d)
            assert st.tzinfo is not None

        # Session active checks (Wednesday midday vs Saturday midday)
        assert globex_session_active(spec, datetime(2026, 6, 3, 15, 0, tzinfo=UTC), hol) is True
        assert globex_session_active(spec, datetime(2026, 6, 6, 15, 0, tzinfo=UTC), hol) is False


def test_cbot_32nd_and_digit_prefixed_symbol_parsing() -> None:
    assert parse_cbot_32nd("110-16") == pytest.approx(110.5)
    assert parse_cbot_32nd("110-165") == pytest.approx(110.0 + 16.5 / 32.0)
    assert parse_cbot_32nd("110'162") == pytest.approx(110.0 + 16.25 / 32.0)
    assert parse_cbot_32nd("110-167") == pytest.approx(110.0 + 16.75 / 32.0)
    assert parse_cbot_32nd("110-16+") == pytest.approx(110.0 + 16.5 / 32.0)
    assert parse_barchart_price("103-082", quote_format="cbot_32nd") == pytest.approx(103.0 + 8.25 / 32.0)
    assert parse_barchart_price("435-4", quote_format="cbot_8th") == pytest.approx(435.5)

    # Digit-prefixed CME FX & micro contracts + Barchart root aliases
    assert parse_contract_symbol("6EH26") == ("6E", 2026, 3)
    assert parse_contract_symbol("E6H26") == ("6E", 2026, 3)
    assert parse_contract_symbol("M6EH26") == ("6E", 2026, 3)
    assert parse_contract_symbol("6JM2026") == ("6J", 2026, 6)
    assert parse_contract_symbol("J6M26") == ("6J", 2026, 6)
    assert parse_contract_symbol("M2KH26") == ("RTY", 2026, 3)
    assert parse_contract_symbol("QRH26") == ("RTY", 2026, 3)
    assert barchart_contract_code(SPECS["6E"], 2026, 3) == "E6H26"
    assert barchart_contract_code(SPECS["RTY"], 2026, 3) == "QRH26"
    assert barchart_contract_code(SPECS["ZN"], 2026, 6) == "ZNM26"


def test_trend_only_features_financial_sentiment_and_h3_guards() -> None:
    spec_es = SPECS["ES"]
    fe = CommodityFeatureEngine(spec_es, CommodityFeatureParams(bars_per_day=1))
    d = date(2025, 1, 2)
    hol = holidays_for_range(2024, 2027)
    px = 5200.0
    last_bar = None
    last_feats = None
    for i in range(90):
        d = add_bdays(d, 1, hol)
        prev = px
        px = round(px * (1.0 + 0.004 + (0.001 if i % 2 == 0 else -0.0005)), 2)
        bar = CommodityBar(
            ts=settlement_utc(spec_es, d),
            root="ES",
            held_contract="ESH25",
            second_contract="ESM25",
            third_contract="ESU25",
            open=prev,
            high=max(prev, px) + 8.0,
            low=min(prev, px) - 8.0,
            close=px,
            volume=1_200_000.0,
            panama_open=prev,
            panama_high=max(prev, px) + 8.0,
            panama_low=min(prev, px) - 8.0,
            panama_close=px,
            # Deliberately feed strong artificial backwardation to prove trend_only ignores carry
            f1=px,
            f2=px * 0.94,
            f3=px * 0.88,
            tau1=0.20,
            tau2=0.45,
            tau3=0.70,
            front_month=3,
            held_ret_1d=(px - prev) / prev,
            pnl_pts_1d=px - prev,
            iv30_pct=32.0 if i == 89 else 16.0,
            iv_live=True,
            vix=32.0 if i == 89 else 16.0,
            bar_of_day=77,
            session_close=True,
            active_session=True,
        )
        last_bar = bar
        last_feats = fe.update(bar, 0.0)

    assert last_bar is not None and last_feats is not None
    assert last_feats.carry_comp == 0.0
    assert last_feats.z_carry == 0.0
    assert last_feats.trend_comp > 0.25
    assert last_feats.direction == pytest.approx(last_feats.trend_comp, abs=1e-9)
    assert last_feats.structural_stress is True
    assert "macro_vix_28" in last_feats.stress_reasons
    assert "crack_321" not in last_feats.stress_reasons
    assert "curve_2sigma" not in last_feats.stress_reasons

    # Historical archive sentiment gate must not block financial futures when commodity Disaggregated COT is absent
    rep = evaluate_sentiment("ES", last_bar, last_feats, "calm", live=False, historical_archive=True)
    assert rep.checks["greed_cot"].status == "n/a"
    assert "greed_cot" not in rep.blocking

    # H3 commodity playbook must NOT fire on non-commodity roots
    cl_summary = NarrativeClusterSummary(
        cluster_id="cl-test-1",
        channel="GEOPOLITICAL",
        commodities=("ES", "CL"),
        urgency=0.95,
        price_direction={"ES": -1, "CL": 1},
        first_ts=last_bar.ts - timedelta(minutes=60),
        latest_ts=last_bar.ts - timedelta(minutes=5),
        shock_high=px + 10.0,
        shock_low=px - 10.0,
        retracted=False,
        rumor_only=False,
        tier1=True,
        relevant=("ES", "CL"),
    )
    hours = HourlyAggregator()
    hours.update(last_bar, last_feats.g_tilde)
    ctx = SignalContext(
        root="ES",
        bar=last_bar,
        features=last_feats,
        regime=Regime.ANXIETY,
        regime_params=RegimeParams(),
        panic_episode_id="",
        euphoria_episode_id="",
        crowded_short_episode_id="",
        panic_h1_eligible=False,
        hours=hours,
        f_vel_hist=deque([0.0]),
        g_hist=deque([0.0]),
        direction_position=0,
        in_roll_window=False,
        event_blackout=False,
        active_clusters=[cl_summary],
        credit_stress_active=False,
    )
    h3 = next(h for h in default_hypotheses() if h.id == "H3")
    assert h3.evaluate(ctx) is None

    # PIT scheduled events cover expanded roots: NFP for ES/6E/ZN, EIA for RB/HO, WASDE for ZM/ZL/KE
    nfp_ts = datetime(2026, 6, 5, 12, 30, tzinfo=UTC)  # First Friday of June 2026, 08:30 ET
    for fin_root in ("ES", "6E", "ZN"):
        ev = scheduled_event_state(fin_root, nfp_ts, hol)
        assert ev.blackout is True
    eia_ts = datetime(2026, 6, 3, 14, 30, tzinfo=UTC)  # Wednesday 10:30 ET
    for en_root in ("CL", "RB", "HO"):
        assert scheduled_event_state(en_root, eia_ts, hol).blackout is True


def test_dynamic_concentration_caps_and_causal_shrunk_n_eff() -> None:
    assert concentration_cap_fracs(3) == (0.20, 0.40)
    assert concentration_cap_fracs(8) == (0.20, 0.40)
    assert concentration_cap_fracs(10) == (0.20, 0.40)
    assert concentration_cap_fracs(15) == (0.16, 0.35)
    assert concentration_cap_fracs(20) == (0.12, 0.30)
    assert concentration_cap_fracs(31) == (0.12, 0.30)

    rng = random.Random(1234)
    n_obs = 63
    common_eq = [rng.gauss(0.0, 0.01) for _ in range(n_obs)]
    rets: dict[str, list[float]] = {
        # Tightly correlated equity cluster
        "ES": [v + rng.gauss(0.0, 0.001) for v in common_eq],
        "NQ": [v + rng.gauss(0.0, 0.0015) for v in common_eq],
        "RTY": [v + rng.gauss(0.0, 0.002) for v in common_eq],
        "YM": [v + rng.gauss(0.0, 0.001) for v in common_eq],
        # Independent orthogonal markets
        "CL": [rng.gauss(0.0, 0.02) for _ in range(n_obs)],
        "GC": [rng.gauss(0.0, 0.01) for _ in range(n_obs)],
        "ZC": [rng.gauss(0.0, 0.015) for _ in range(n_obs)],
        "ZN": [rng.gauss(0.0, 0.005) for _ in range(n_obs)],
    }
    roots = tuple(rets.keys())
    divisors, port_neff = causal_shrunk_effective_n(rets, roots)
    assert set(divisors) == set(roots)
    assert 1.0 <= port_neff <= len(roots)
    for eq_r in ("ES", "NQ", "RTY", "YM"):
        for ind_r in ("CL", "GC", "ZC", "ZN"):
            # Correlated equity indices MUST have a larger divisor (smaller individual weight) than orthogonal roots
            assert divisors[eq_r] > divisors[ind_r] * 1.4


def test_ibkr_exchange_disambiguation_and_digit_prefixed_conid() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        sym = request.url.params.get("symbols", "")
        if sym == "SI":
            return httpx.Response(
                200,
                json={
                    "SI": [
                        {"conid": 111001, "expirationDate": "20260729", "exchange": "NSE"},
                        {"conid": 222002, "expirationDate": "20260729", "exchange": "COMEX"},
                    ]
                },
            )
        if sym == "6E":
            return httpx.Response(
                200,
                json={
                    "6E": [
                        {"conid": 333001, "expirationDate": "20260316", "exchange": "CME"},
                        {"conid": 333002, "expirationDate": "20260615", "exchange": "CME"},
                    ]
                },
            )
        if sym == "M6E":
            return httpx.Response(
                200,
                json={
                    "M6E": [
                        {"conid": 444001, "expirationDate": "20260316", "exchange": "GLOBEX"},
                        {"conid": 444002, "expirationDate": "20260615", "exchange": "GLOBEX"},
                    ]
                },
            )
        if sym == "PL":
            return httpx.Response(
                200,
                json={"PL": [{"conid": 555001, "expirationDate": "20260729", "exchange": "MCX"}]},
            )
        return httpx.Response(200, json={})

    client = httpx.Client(base_url="https://127.0.0.1:5000/v1/api", transport=httpx.MockTransport(_handler))
    tr = IBKRClientPortalTransport(base_url="https://127.0.0.1:5000/v1/api", client=client)
    try:
        assert tr.resolve_conid("SI", "SIN26") == 222002
        assert tr.resolve_conid("6E", "6EH26") == 333001
        assert tr.resolve_conid("6E", "6EM26") == 333002
        assert tr.resolve_conid("M6E", "M6EM26") == 444002
        # Wrong exchange only -> fail closed instead of routing to an unintended foreign venue
        assert tr.resolve_conid("PL", "PLN26") is None
    finally:
        client.close()


def test_settings_msa_universe_preserves_core8_config_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("MSA_UNIVERSE", "MSA_ACTIVE_ROOTS", "MSA_SELECTED_ROOT", "MSA_PILOT_CONCENTRATED"):
        monkeypatch.delenv(var, raising=False)
    s_default = Settings.from_env(default_feed="synthetic")
    assert s_default.active_roots == CORE_8_ROOTS
    h_default = config_hash(
        effective_config(
            s_default,
            profile_name="balanced",
            profile_weights={},
            profile_effective=s_default.profile.as_dict(),
            profile_base=s_default.profile.as_dict(),
        )
    )

    monkeypatch.setenv("MSA_UNIVERSE", "core8")
    s_core8 = Settings.from_env(default_feed="synthetic")
    h_core8 = config_hash(
        effective_config(
            s_core8,
            profile_name="balanced",
            profile_weights={},
            profile_effective=s_core8.profile.as_dict(),
            profile_base=s_core8.profile.as_dict(),
        )
    )
    assert h_core8 == h_default

    monkeypatch.setenv("MSA_UNIVERSE", "cme31")
    s_cme31 = Settings.from_env(default_feed="synthetic")
    assert s_cme31.active_roots == CME_31_ROOTS
    assert s_cme31.selected_root == "CL"

    monkeypatch.setenv("MSA_UNIVERSE", "financials14")
    s_fin = Settings.from_env(default_feed="synthetic")
    assert s_fin.active_roots == FINANCIAL_14_ROOTS
    assert s_fin.selected_root == "ES"


def _build_synthetic_bundle(roots: tuple[str, ...], n_days: int = 240, seed: int = 77) -> UniverseWarmupBundle:
    feed = SyntheticCommodityFeed(seed=seed, roots=roots)
    hol = holidays_for_range(2024, 2029)
    bars_by_root: dict[str, list[CommodityBar]] = {r: [] for r in roots}
    d = date(2024, 1, 2)
    for _ in range(n_days):
        d = add_bdays(d, 1, hol)
        dt = datetime(d.year, d.month, d.day, 19, 30, tzinfo=UTC) - feed.ts
        step = feed._step_one_bar(session_close=True, dt=dt)
        for r, b in step.items():
            bars_by_root[r].append(b)
    return UniverseWarmupBundle(
        bars_by_root=bars_by_root,
        pit_records=[],
        news_items=[],
        provider_health={"synthetic_test": f"ok ({len(roots)} roots)"},
        ticks_by_root={r: [] for r in roots},
    )


def test_cme31_end_to_end_engine_snapshot_backtest_and_multi_asset_suite(tmp_path: Path) -> None:
    # 1. Full 31-market live-style Engine warmup + snapshot + capital tier plan
    settings = Settings(
        db_path=tmp_path / "cme31.sqlite3",
        world_db_path=tmp_path / "cme31_world.sqlite3",
        feed="synthetic",
        active_roots=CME_31_ROOTS,
        starting_equity=250_000.0,
        prefer_micro=True,
        fractional=False,
        margin_model="cme",
        warmup_days=50,
        autostart=False,
        conflicts_enabled=False,
    )
    store = Store(settings.db_path)
    eng = Engine(settings, store, hub=Hub())
    try:
        eng.warmup()
        snap = eng.snapshot()
        assert len(snap.commodities) == 31
        assert snap.engine.universe_order == list(CME_31_ROOTS)
        assert snap.commodities["ES"].asset_class == "equities"
        assert snap.commodities["ES"].signal_mode == "trend_only"
        assert snap.commodities["6E"].sector == "fx"
        assert snap.commodities["ZN"].sector == "rates"
        assert snap.commodities["LE"].sector == "livestock"
        assert math.isfinite(snap.engine.n_eff) and snap.engine.n_eff >= 1.0
        plan = eng.capital_tier_plan()
        assert plan.equity == pytest.approx(eng.broker.equity())
        assert len(plan.allocations) == 31
    finally:
        eng.close()
        store.close()

    # 2. Full 31-market stitched backtest (base + B1+C1) and 3-arm multi-asset suite
    bundle = _build_synthetic_bundle(CME_31_ROOTS, n_days=220, seed=99)
    cfg_base = BacktestConfig(
        label="CME31-Base",
        starting_equity=250_000.0,
        fractional=False,
        cal_days=70,
        active_roots=CME_31_ROOTS,
        margin_model="cme",
        next_open_fills=True,
    )
    res_base = run_stitched_backtest(bundle, cfg_base, dataset_label="synthetic_cme31")
    assert res_base.oos_days >= 140
    assert math.isfinite(res_base.final_equity) and res_base.final_equity > 0.0
    assert len(res_base.eligible_roots) == 31
    assert set(res_base.pnl_by_root) == set(CME_31_ROOTS)

    cfg_bc = BacktestConfig(
        label="CME31-B1+C1",
        starting_equity=250_000.0,
        fractional=False,
        cal_days=70,
        active_roots=CME_31_ROOTS,
        margin_model="cme",
        next_open_fills=True,
        direction_variant="B1+C1",
    )
    res_bc = run_stitched_backtest(bundle, cfg_bc, dataset_label="synthetic_cme31")
    assert math.isfinite(res_bc.final_equity) and res_bc.final_equity > 0.0

    suite = run_multi_asset_validation(
        bundle,
        cfg_base,
        n_folds=2,
        purge_days=5,
        holdout_days=20,
        min_active_roots_for_oos=4,
        dataset_label="synthetic_cme31",
    )
    for arm_name, expected_n in (
        ("Arm_A_commodities17", 17),
        ("Arm_B_financials14", 14),
        ("Arm_C_cme31", 31),
    ):
        arm = suite["arms"][arm_name]
        assert arm["skipped"] is False
        assert arm["n_roots"] == expected_n
        assert len(arm["by_sector"]) >= 3
        assert math.isfinite(arm["walk_forward"]["pooled_excess_sharpe"])
    assert suite["verdict"]["holdout_window_reserved"] != ""


def test_ingest_audit_accepts_trend_only_without_carry(tmp_path: Path) -> None:
    mod = _load_ingest_module()
    hol = holidays_for_range(2014, 2027)
    start_d = date(2015, 1, 2)
    end_d = date(2025, 6, 30)
    days: list[date] = []
    cur = start_d
    while cur <= end_d:
        days.append(cur)
        cur = add_bdays(cur, 1, hol)

    # Write CL (carry_trend: requires distinct F1/F2/F3 over >=10y)
    spec_cl = SPECS["CL"]
    with (tmp_path / "CL_contracts.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "contract", "open", "high", "low", "close", "volume"])
        for idx, d in enumerate(days):
            c1, c2, c3 = cycle_contracts(spec_cl, d, count=3, hol=hol)
            base_px = 65.0 + 5.0 * math.sin(idx / 60.0)
            for k, cy_cm in enumerate((c1, c2, c3)):
                px = round(base_px * (1.0 + 0.015 * k), 2)
                w.writerow([d.isoformat(), contract_code(spec_cl, *cy_cm), px, px + 0.5, px - 0.5, px, 10000])

    # Write ES (trend_only: single front contract per day, no F2/F3 carry needed)
    spec_es = SPECS["ES"]
    with (tmp_path / "ES_contracts.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "contract", "open", "high", "low", "close", "volume"])
        for idx, d in enumerate(days):
            c1 = cycle_contracts(spec_es, d, count=1, hol=hol)[0]
            px = round(2500.0 + idx * 1.2, 2)
            w.writerow([d.isoformat(), contract_code(spec_es, *c1), px, px + 10.0, px - 10.0, px, 500000])

    audit = mod.audit_csv_dir(tmp_path, roots=("CL", "ES"))
    assert audit["roots"]["CL"]["status"] == "PASS"
    assert audit["roots"]["ES"]["status"] == "PASS"
    assert audit["roots"]["ES"]["signal_mode"] == "trend_only"
    assert audit["roots"]["CL"]["carry_active_pct"] >= 95.0
    assert audit["licensed_f1_f2_f3_ready"] is True

"""Verification tests for the 9-point institutional remediation plan.

Covers:
1. Daily utilisation telemetry (`realised_vol / target_vol`, `gross_notional / cap`, `underutilized`)
   and per-gate entry block logging (`entry_gate_blocks` + audit log).
2. Honest carry labeling (`H6-only` when `h5_carry_active=False`) & concentrated `CL/GC/HG` pilot.
3. Fractional small-size churn reduction (routine small resizes filtered; exits/trims/pre-event exempt)
   and blocking research-only `active` profile from live capital.
4. Locked `ANXIETY` multiplier at `0.90`.
5. Profile-parity `no_trim_twin` & controlled trim A/B (`run_trim_ablation`).
6. `H3` & `H2b` disabled live, `H1` capped by 10% reserve & 1.5% open-risk cap.
7. `M_fear` (`kappa`, `floor`) CVaR tail-risk gate in Sentinel Reviewer & OOS calibrator.
8. Pre-event existing-position trim (EIA, WASDE, OPEC+, FOMC, NFP on GC/SI only) before live capital.
9. Parameter single source of truth (`_apply_profile` unconditional for `balanced`, `signals.py`
   defaults synced with `STRATEGY_PROFILES["balanced"]`, `PILOT_STARTING_EQUITY = 250_000`).
"""

from __future__ import annotations

import threading
from collections import deque
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from macrosentiment.backtest.runner import BacktestConfig, calibrate_fear_layer_oos, run_trim_ablation
from macrosentiment.broker.futures_paper import FuturesPaperBroker
from macrosentiment.config import (
    DEFAULT_FEAR_KAPPA,
    DEFAULT_MIN_TRADE_NOTIONAL,
    PILOT_CONCENTRATED_ROOTS,
    PILOT_STARTING_EQUITY,
    RESEARCH_ONLY_PROFILES,
    STRATEGY_PROFILES,
    Settings,
)
from macrosentiment.core.commodity import SPECS
from macrosentiment.core.gates import ENTRY_GATE_NAMES, EntryGate, normalize_binding_gate
from macrosentiment.core.oos_gate import check_live_trading_allowed, evaluate_oos_gate
from macrosentiment.core.pit import ET, next_tier_a_event_on_date, scheduled_event_state
from macrosentiment.core.regime import Regime
from macrosentiment.core.risk import REGIME_MULTIPLIER, book_risk_budget_roots, concentration_cap
from macrosentiment.core.signals import (
    Action,
    Candidate,
    H1DemandMacroPanic,
    H2aCrowdedLongTrim,
    H2aSCrowdedShortTrim,
    H4aSwingDivergenceTrim,
    SignalContext,
    SwingDivergence,
    default_hypotheses,
)
from macrosentiment.engine import Engine, Hub, _apply_profile
from macrosentiment.sentinel.analyst import cvar, cvar_tail_comparison
from macrosentiment.sentinel.challenger import EvalResult
from macrosentiment.sentinel.conceptualiser import HypothesisSpec
from macrosentiment.sentinel.reviewer import _risk_envelope
from macrosentiment.store import Store

from .test_burnin_and_validation import _synthetic_multiyear_bundle

BAL = STRATEGY_PROFILES["balanced"]


def test_parameter_single_source_of_truth_and_anxiety_lock() -> None:
    # Item 2 / 3 explicit decisions: $300 minimum fractional notional, kappa 0.50 (single source of truth)
    assert DEFAULT_MIN_TRADE_NOTIONAL == 300.0 and pytest.approx(0.50) == DEFAULT_FEAR_KAPPA
    assert Settings().min_trade_notional == 300.0 and Settings().fear_kappa == pytest.approx(0.50)
    assert FuturesPaperBroker(lot_step=0.001).min_trade_notional == 300.0  # broker default matches Settings
    assert FuturesPaperBroker().min_trade_notional == 0.0  # whole-lot mode has no USD filter

    # Item 4: ANXIETY settled at 0.90 across core.risk and Settings
    assert REGIME_MULTIPLIER[Regime.ANXIETY] == pytest.approx(0.90)
    assert Settings().anxiety_mult == pytest.approx(0.90)

    # Item 9: Single source of truth for pilot equity ($250k) & signals.py defaults == balanced profile
    assert Settings().starting_equity == pytest.approx(PILOT_STARTING_EQUITY)
    assert float(PILOT_STARTING_EQUITY) == 250_000.0
    assert Candidate.__dataclass_fields__["reduce_fraction"].default == pytest.approx(BAL.trim_frac)
    assert Candidate.__dataclass_fields__["max_cum_reduce"].default == pytest.approx(BAL.trim_max_cum)
    assert Candidate.__dataclass_fields__["target_r"].default == pytest.approx(BAL.tactical_target_r)
    assert SignalContext.__dataclass_fields__["h3_min_urgency"].default == pytest.approx(BAL.h3_min_urgency)

    # Verify _apply_profile scales balanced candidates identically to StrategyProfile
    c_tac = Candidate("H1", Action.LONG, "CL", "CLG27", "k", "r", "tactical", 1.0, 2.0)
    applied = _apply_profile(c_tac, BAL)
    assert applied.target_r == pytest.approx(2.5)
    assert applied.k_stop == pytest.approx(2.0 * BAL.tactical_k_stop_mult)
    c_trim = Candidate("H2a", Action.REDUCE, "CL", "CLF27", "k", "r", "overlay")
    applied_trim = _apply_profile(c_trim, BAL)
    assert applied_trim.reduce_fraction == pytest.approx(0.08)
    assert applied_trim.max_cum_reduce == pytest.approx(0.25)

    # Item 6: H2b locked research_only; H1 reserve stays 10% and risk cap 1.0x
    hyps = {h.id: h for h in default_hypotheses()}
    assert hyps["H2b"].enabled is False and hyps["H2b"].research_only is True
    assert BAL.tactical_reserve_frac == pytest.approx(0.10)
    assert BAL.tactical_risk_cap_mult == pytest.approx(1.0)
    assert isinstance(hyps["H1"], H1DemandMacroPanic)
    assert isinstance(hyps["H2a"], H2aCrowdedLongTrim)


def test_concentrated_pilot_roots_env_and_honest_carry_oos_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MSA_ACTIVE_ROOTS", raising=False)
    monkeypatch.setenv("MSA_PILOT_CONCENTRATED", "1")
    s = Settings.from_env()
    assert s.active_roots == PILOT_CONCENTRATED_ROOTS == ("CL", "GC", "HG")

    # Item 2: Without real F1/F2/F3 carry (>=80%), OOS gate must NEVER label result as H5+H6
    rep = evaluate_oos_gate(
        dataset="stitched_free_5y",
        oos_window="2022 -> 2026",
        oos_days=1000,
        strategy_profile="balanced",
        anxiety_mult=0.90,
        portfolio_excess_sharpe=0.49,
        portfolio_return_pct=20.6,
        tbill_return_pct=19.1,
        fear_ablation_pct=4.5,
        max_dd_pct=-0.36,
        h56_excess_sharpe=0.51,
        h56_excess_return_pct=1.5,
        h56_trades=140,
        h3_excess_sharpe=0.0,
        h3_excess_return_pct=0.0,
        h3_trades=0,
        h5_carry_active=False,
        h5_carry_active_pct=10.3,
    )
    assert rep.h5_carry_active is False
    assert "H6-only" in rep.effective_direction_label
    assert "H6-only" in rep.components["H5+H6"].reason

    # Item 3 & Item 8: Active profile & disabled pre-event trim are BOTH blocked from live capital
    assert "active" in RESEARCH_ONLY_PROFILES
    ok_act, reasons_act = check_live_trading_allowed(
        rep, enabled_hypotheses={"H5", "H6"}, strategy_profile="active", pre_event_trim_enabled=True
    )
    assert ok_act is False
    assert any("active" in r for r in reasons_act)

    ok_no_trim, reasons_no_trim = check_live_trading_allowed(
        rep, enabled_hypotheses={"H5", "H6"}, strategy_profile="balanced", pre_event_trim_enabled=False
    )
    assert ok_no_trim is False
    assert any("Pre-event" in r for r in reasons_no_trim)


def test_pre_event_calendar_and_existing_position_trim() -> None:
    # Verify all 4 named Tier-A macro events fire pre_event_trim in [-120m, -15m]
    # 1. EIA Weekly Petroleum (Wed 2026-06-10 10:30 ET -> check 09:30 ET)
    eia_ts = datetime(2026, 6, 10, 9, 30, tzinfo=ET).astimezone(UTC)
    ev_eia = scheduled_event_state("CL", eia_ts)
    assert ev_eia.pre_event_trim is True and ev_eia.tier == "A" and "EIA" in (ev_eia.active_event or "")

    # 2. USDA WASDE (2026-06-11 12:00 ET -> check 11:00 ET on Corn ZC)
    wasde_ts = datetime(2026, 6, 11, 11, 0, tzinfo=ET).astimezone(UTC)
    ev_wasde = scheduled_event_state("ZC", wasde_ts)
    assert ev_wasde.pre_event_trim is True and ev_wasde.tier == "A" and "WASDE" in (ev_wasde.active_event or "")

    # 3. FOMC Rate Decision (2026-06-17 14:00 ET -> check 13:00 ET on Gold GC)
    fomc_ts = datetime(2026, 6, 17, 13, 0, tzinfo=ET).astimezone(UTC)
    ev_fomc = scheduled_event_state("GC", fomc_ts)
    assert ev_fomc.pre_event_trim is True and ev_fomc.tier == "A" and "FOMC" in (ev_fomc.active_event or "")

    # 4. OPEC+ Ministerial (2026-06-01 09:00 ET -> check 08:00 ET on Crude CL)
    opec_ts = datetime(2026, 6, 1, 8, 0, tzinfo=ET).astimezone(UTC)
    ev_opec = scheduled_event_state("CL", opec_ts)
    assert ev_opec.pre_event_trim is True and ev_opec.tier == "A" and "OPEC" in (ev_opec.active_event or "")

    # Next-day helper detects upcoming WASDE on grains
    has_ev, lbl, key = next_tier_a_event_on_date("ZC", date(2026, 6, 11))
    assert has_ev is True and "WASDE" in lbl and "ZC:" in key

    # Broker pre-event trim actively cuts existing whole-lot CL exposure (4 lots -> <= 2 lots)
    broker = FuturesPaperBroker(starting_equity=250_000.0, prefer_micro=True)
    broker.rebalance_direction_book(
        ts=eia_ts, root="CL", contract="CLN26", target_qty=4, ref_price=75.0, atr_1d=2.5, regime=Regime.CALM
    )
    assert broker.direction_position("CL") == 4
    fill, status = broker.apply_pre_event_trim(
        ts=eia_ts, root="CL", event_label="EIA Weekly Petroleum", ref_price=75.0, atr_1d=2.5, regime=Regime.CALM
    )
    assert status == "filled" and fill is not None and fill.qty < 0
    assert broker.direction_position("CL") <= 2

    # Grain limit-lock protection: 1-lot Corn with 2x daily limit exceeding gap budget flattens ahead of WASDE
    broker_g = FuturesPaperBroker(starting_equity=50_000.0, prefer_micro=True)
    broker_g.rebalance_direction_book(
        ts=wasde_ts, root="ZC", contract="ZCN26", target_qty=1, ref_price=450.0, atr_1d=8.0, regime=Regime.CALM
    )
    assert broker_g.direction_position("ZC") == 1
    fill_g, status_g = broker_g.apply_pre_event_trim(
        ts=wasde_ts, root="ZC", event_label="USDA WASDE", ref_price=450.0, atr_1d=8.0, regime=Regime.CALM
    )
    assert status_g == "filled" and fill_g is not None and broker_g.direction_position("ZC") == 0

    # Fractional mode: material exposure (>=20% equity or >1% stressed gap risk) trims cleanly,
    # while tiny dust positions (<1% stressed gap risk) are not churned ahead of weekly releases.
    frac_b = FuturesPaperBroker(starting_equity=10_000.0, lot_step=0.001, min_trade_notional=100.0, min_commission=0.10)
    frac_b.rebalance_direction_book(
        ts=eia_ts, root="CL", contract="CLN26", target_qty=0.02, ref_price=75.0, atr_1d=2.0, regime=Regime.CALM
    )
    fill_dust, status_dust = frac_b.apply_pre_event_trim(
        ts=eia_ts, root="CL", event_label="EIA Weekly Petroleum", ref_price=75.0, atr_1d=2.0, regime=Regime.CALM
    )
    assert fill_dust is None and status_dust == "already_within_pre_event_cap"

    frac_b.rebalance_direction_book(
        ts=eia_ts, root="CL", contract="CLN26", target_qty=0.30, ref_price=75.0, atr_1d=2.0, regime=Regime.CALM
    )
    fill_f, status_f = frac_b.apply_pre_event_trim(
        ts=eia_ts, root="CL", event_label="EIA Weekly Petroleum", ref_price=75.0, atr_1d=2.0, regime=Regime.CALM
    )
    assert status_f == "filled" and fill_f is not None and frac_b.direction_position("CL") <= 0.15 + 1e-9


def test_fractional_routine_shrink_filtered_while_exits_and_trims_always_pass() -> None:
    b = FuturesPaperBroker(starting_equity=10_000.0, lot_step=0.001, min_trade_notional=100.0, min_commission=0.10)
    t0 = datetime(2026, 6, 8, 16, 0, tzinfo=UTC)
    b.rebalance_direction_book(
        ts=t0, root="CL", contract="CLN26", target_qty=0.05, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )
    # Routine tiny daily shrink (-0.005 MCL = $40 < $100) must be skipped to cut small-size churn
    tiny_shrink, _ = b.rebalance_direction_book(
        ts=t0, root="CL", contract="CLN26", target_qty=0.045, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )
    assert tiny_shrink is None and b.direction_position("CL") == pytest.approx(0.05)

    # Explicit overlay trim (8% = -0.004 MCL = $32 < $100) STILL executes because bypass_min_trade=True
    trim_fill, trim_st = b.apply_overlay_trim(
        ts=t0, root="CL", hypothesis="H2a", ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )
    assert trim_st == "filled" and trim_fill is not None
    assert trim_fill.qty == pytest.approx(-0.004)  # balanced 8% single source of truth

    # Full exit to 0 ALWAYS executes regardless of notional
    exit_fill, _ = b.rebalance_direction_book(
        ts=t0, root="CL", contract="CLN26", target_qty=0.0, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )
    assert exit_fill is not None and b.direction_position("CL") == 0.0


def test_daily_utilisation_telemetry_and_gate_block_logging(tmp_path: Path) -> None:
    s = Settings(
        db_path=tmp_path / "util.sqlite3",
        world_db_path=tmp_path / "util_w.sqlite3",
        feed="synthetic",
        starting_equity=10_000.0,
        fractional=False,  # Whole lots on $10k => lot_rounding blocks entries & triggers underutilized flag
        active_roots=("CL", "GC", "HG"),
        warmup_days=90,
        conflicts_enabled=False,
    )
    eng = Engine(s, Store(s.db_path), hub=Hub())
    eng.warmup()
    for _ in range(30 * 78):
        bars, news, _ = eng._syn_feed.next_bars()
        eng.step_bars(bars, news, broadcast=False, commit=False)

    snap = eng.snapshot()
    pf = snap.portfolio
    assert pf.target_vol_ann == pytest.approx(0.10)
    assert pf.vol_utilization_ratio < 0.20
    assert pf.gross_notional_utilization_ratio < 0.20
    assert pf.underutilized is True
    assert len(pf.entry_gate_blocks) > 0
    assert "lot_rounding" in pf.entry_gate_blocks or "watch_only" in pf.entry_gate_blocks
    # Confirm daily utilisation_report events were published
    assert any(ev.kind == "utilisation_report" for ev in eng.events)
    eng.close()
    eng.store.close()


def test_sentinel_cvar_tail_risk_gate_for_fear_layer_mutations() -> None:
    # Champion has 1.0% tail loss; challenger_bad worsens tail loss to 2.5% despite higher mean
    champ = [0.001] * 95 + [-0.010] * 5
    chall_bad = [0.002] * 95 + [-0.025] * 5
    chall_good = [0.0012] * 95 + [-0.006] * 5

    assert cvar(champ, 0.05) == pytest.approx(0.010)
    cmp_bad = cvar_tail_comparison(chall_bad, champ, alpha=0.05)
    assert cmp_bad["tail_risk_ok"] is False and cmp_bad["cvar_reduction_pct"] < 0
    cmp_good = cvar_tail_comparison(chall_good, champ, alpha=0.05)
    assert cmp_good["tail_risk_ok"] is True and cmp_good["cvar_reduction_pct"] > 0

    spec_fear = HypothesisSpec(
        hyp_id="H-FEAR-KAPPA",
        motivation="Test kappa=0.25",
        target="replay",
        mutation={"fear_kappa": 0.25},
        prior=0.5,
        metric="paired_psr",
        threshold=0.70,
        falsification="cvar worsens",
        max_duration_days=30,
    )
    res_bad = EvalResult(
        "H-FEAR-KAPPA",
        "replay",
        100,
        100,
        100,
        [0.001] * 100,
        chall_bad,
        champ,
        {"marginal_dd": 0.0, "turnover_ratio": 1.0},
    )
    env_bad = _risk_envelope(spec_fear, res_bad)
    assert env_bad["cvar_enforced"] is True
    assert env_bad["cvar_ok"] is False
    assert env_bad["pass"] is False

    res_good = EvalResult(
        "H-FEAR-KAPPA",
        "replay",
        100,
        100,
        100,
        [0.001] * 100,
        chall_good,
        champ,
        {"marginal_dd": 0.0, "turnover_ratio": 1.0},
    )
    env_good = _risk_envelope(spec_fear, res_good)
    assert env_good["cvar_enforced"] is True
    assert env_good["cvar_ok"] is True
    assert env_good["pass"] is True

    # Sanity check: SPECS still intact
    assert set(PILOT_CONCENTRATED_ROOTS).issubset(set(SPECS))


# ---- Follow-up direct tests (re-review items 9, 10, 12) -------------------------------------------------------


def _bundle_cfg(**kw) -> BacktestConfig:
    base = dict(
        label="direct", preset="balanced", starting_equity=10_000.0, fractional=True, cal_days=50,
        margin_model="cme", min_trade_notional=100.0,
    )  # fmt: skip
    base.update(kw)
    return BacktestConfig(**base)  # type: ignore[arg-type]


def test_run_trim_ablation_direct() -> None:
    bundle = _synthetic_multiyear_bundle(n_days=140)
    out = run_trim_ablation(bundle, _bundle_cfg(), dataset_label="synth_trim_ab")
    for key in (
        "dataset", "full", "no_trim", "delta_return_pct", "delta_excess_sharpe", "delta_cvar_95_pct",
        "twin_trim_ablation_pct", "keep_trims", "recommendation",
    ):  # fmt: skip
        assert key in out
    assert out["dataset"] == "synth_trim_ab"
    assert out["full"]["label"].endswith("[trims ON]") and out["no_trim"]["label"].endswith("[trims OFF]")
    assert out["delta_return_pct"] == pytest.approx(
        round(out["full"]["total_ret_pct"] - out["no_trim"]["total_ret_pct"], 3), abs=1e-9
    )
    assert out["delta_excess_sharpe"] == pytest.approx(
        round(out["full"]["excess_sharpe_vs_tbill"] - out["no_trim"]["excess_sharpe_vs_tbill"], 3), abs=1e-9
    )
    assert isinstance(out["keep_trims"], bool)
    assert out["recommendation"].startswith("KEEP" if out["keep_trims"] else "DISABLE")


def test_calibrate_fear_layer_oos_direct() -> None:
    bundle = _synthetic_multiyear_bundle(n_days=180)
    out = calibrate_fear_layer_oos(
        bundle, _bundle_cfg(), dataset_label="synth_fear_cal", kappas=(0.35, 0.50), floors=(0.35,),
        n_folds=2, purge_days=2,
    )  # fmt: skip
    rows = out["candidates"]
    assert {(r["fear_kappa"], r["fear_floor"]) for r in rows} == {(0.35, 0.35), (0.5, 0.35)}
    assert [r["loss"] for r in rows] == sorted(r["loss"] for r in rows)
    for r in rows:
        # loss = 10 * CVaR95_pct + 1.5 * |worst-fold DD pct| - 0.50 * pooled WF excess Sharpe (NOT 100x)
        expected = r["cvar_95_pct"] * 10.0 + abs(r["wf_worst_max_dd_pct"]) * 1.5 - r["wf_pooled_excess_sharpe"] * 0.5
        assert r["loss"] == pytest.approx(expected, abs=2e-3)
        assert r["cvar_pass"] == (r["fear_cvar_reduction_pct"] >= 0.0)
    assert out["recommended"] is not None and out["recommended"] in rows
    passing = [r for r in rows if r["cvar_pass"]]
    assert out["any_cvar_pass"] is bool(passing)
    assert out["recommended"]["loss"] == min(r["loss"] for r in (passing or rows))
    assert "10*CVaR95_pct" in out["criterion"]


def test_enforce_margin_call_bypasses_min_trade_notional_in_fractional_mode() -> None:
    b = FuturesPaperBroker(
        starting_equity=10_000.0, lot_step=0.001, min_trade_notional=DEFAULT_MIN_TRADE_NOTIONAL, margin_model="cme"
    )
    t0 = datetime(2026, 6, 8, 16, 0, tzinfo=UTC)
    b.rebalance_direction_book(
        ts=t0, root="CL", contract="CLN26", target_qty=2.5, ref_price=80.0, atr_1d=2.0, regime=Regime.CALM
    )
    assert b.direction_position("CL") == pytest.approx(2.5)
    # Make the USD filter reject every routine resize, then force a margin deficit: only the explicit
    # de-risking bypass (and the liquidation fallback) can make progress; it must terminate.
    b.min_trade_notional = 1_000_000.0
    b.cash = 500.0
    assert b.excess_margin({"CL": Regime.CALM}) < 0.0
    fills = b.enforce_margin_call(t0, {"CL": 80.0}, {"CL": Regime.CALM})
    assert fills, "margin call must produce forced de-risking fills even when below min_trade_notional"
    assert all(f.reason.startswith("margin_call") for f in fills)
    assert b.excess_margin({"CL": Regime.CALM}) >= 0.0 or not b.positions
    assert abs(b.direction_position("CL")) < 2.5


def _trim_ctx(prof, *, regime: Regime, direction_position: float, **kw) -> SimpleNamespace:
    feats = SimpleNamespace(
        stretch=kw.pop("stretch", 3.0), held_contract="CLN26", g_tilde=kw.pop("g_tilde", 0.0),
        f_tilde=0.0, structural_stress=False,
    )  # fmt: skip
    return SimpleNamespace(
        root="CL", regime=regime, direction_position=direction_position, features=feats,
        regime_params=SimpleNamespace(euph_enter_g=1.5), g_hist=deque(kw.pop("g_hist")),
        euphoria_episode_id="CL:euphoria:1", crowded_short_episode_id="CL:cshort:1",
        hours=SimpleNamespace(latest_divergence=kw.pop("div", None)),
        trim_frac=prof.trim_frac, trim_max_cum=prof.trim_max_cum,
    )  # fmt: skip


@pytest.mark.parametrize("name", ["balanced", "patient", "active"])
def test_overlay_trims_follow_active_profile_and_reason_text(name: str) -> None:
    prof = STRATEGY_PROFILES[name]
    pct = f"{int(round(prof.trim_frac * 100))}%"
    long_ctx = _trim_ctx(prof, regime=Regime.EUPHORIA, direction_position=3, g_hist=[1.8, 1.0])
    short_ctx = _trim_ctx(
        prof, regime=Regime.CALM, direction_position=-3, stretch=-3.0, g_tilde=-2.0, g_hist=[-2.0, -1.2]
    )
    div_hi = SwingDivergence("high", datetime(2026, 6, 8, 15, tzinfo=UTC))
    div_ctx = _trim_ctx(prof, regime=Regime.CALM, direction_position=3, g_hist=[0.0], div=div_hi)
    hyps = {h.id: h for h in default_hypotheses()}
    assert isinstance(hyps["H2a-S"], H2aSCrowdedShortTrim) and isinstance(hyps["H4a"], H4aSwingDivergenceTrim)
    for hid, ctx in (("H2a", long_ctx), ("H2a-S", short_ctx), ("H4a", div_ctx)):
        cand = hyps[hid].evaluate(ctx)  # type: ignore[arg-type]
        assert cand is not None and cand.action is Action.REDUCE, hid
        assert cand.reduce_fraction == pytest.approx(prof.trim_frac), hid
        assert cand.max_cum_reduce == pytest.approx(prof.trim_max_cum), hid
        assert pct in cand.reason and "10%" not in cand.reason, (hid, cand.reason)
        # Engine-side scaling agrees with the signal-side value (single source of truth).
        applied = _apply_profile(cand, prof)
        assert (applied.reduce_fraction, applied.max_cum_reduce) == (cand.reduce_fraction, cand.max_cum_reduce)
    assert (STRATEGY_PROFILES["patient"].trim_frac, STRATEGY_PROFILES["patient"].trim_max_cum) == (0.05, 0.20)
    assert (STRATEGY_PROFILES["active"].trim_frac, STRATEGY_PROFILES["active"].trim_max_cum) == (0.15, 0.40)


def test_entry_gate_enum_and_typo_rejection(tmp_path: Path) -> None:
    assert normalize_binding_gate("lot_rounding (vol_target)") is EntryGate.LOT_ROUNDING
    assert normalize_binding_gate("lot_step (vol_target)") is EntryGate.LOT_STEP
    assert normalize_binding_gate("gross_notional_3x_cap") is EntryGate.GROSS_NOTIONAL_CAP
    assert normalize_binding_gate("entry_threshold |D|<0.06") is EntryGate.ENTRY_THRESHOLD
    assert normalize_binding_gate("pilot_stage1_root_blocked") is EntryGate.PILOT_STAGE_CAP
    assert normalize_binding_gate("pilot_max_contracts_per_root(1)") is EntryGate.PILOT_STAGE_CAP
    assert normalize_binding_gate("sector_or_name_cap") is EntryGate.SECTOR_OR_NAME_CAP
    assert normalize_binding_gate("hold_band") is EntryGate.HOLD_BAND
    assert {g.value for g in EntryGate} == ENTRY_GATE_NAMES and "lot_rounding" in ENTRY_GATE_NAMES
    with pytest.raises(ValueError):
        normalize_binding_gate("lot_roundng")  # typo must not silently become a new gate

    s = Settings(
        db_path=tmp_path / "g.sqlite3", world_db_path=tmp_path / "g_w.sqlite3", feed="synthetic",
        starting_equity=10_000.0, fractional=False, active_roots=("CL",), warmup_days=30, conflicts_enabled=False,
    )  # fmt: skip
    eng = Engine(s, Store(s.db_path), hub=Hub())
    ts = datetime(2026, 6, 8, 16, 0, tzinfo=UTC)
    try:
        eng._record_gate_block(ts, "CL", EntryGate.LOT_ROUNDING, "ok")
        eng._record_gate_block(ts, "CL", "min_trade_notional", "str values normalise too")
        assert eng._entry_gate_blocks == {"lot_rounding": 1, "min_trade_notional": 1}
        with pytest.raises(ValueError):
            eng._record_gate_block(ts, "CL", "lot_roundng", "typo")
        assert set(eng._entry_gate_blocks) <= ENTRY_GATE_NAMES  # nothing invented in the logs
    finally:
        eng.close()
        eng.store.close()


def test_concentration_cap_budget_does_not_starve_a_single_trade_on_the_3_root_pilot() -> None:
    assert book_risk_budget_roots(8) == pytest.approx(8.0)
    assert book_risk_budget_roots(len(PILOT_CONCENTRATED_ROOTS)) == pytest.approx(5.0)
    assert book_risk_budget_roots(1) == pytest.approx(5.0)
    eq, r = 250_000.0, 0.006
    one_trade = eq * r  # one full per-trade stop-risk budget
    sector_of = {k: s.sector for k, s in SPECS.items()}
    fixed = concentration_cap(
        one_trade, root="CL", sector_of=sector_of, root_risk={}, risk_budget=eq * r * book_risk_budget_roots(3)
    )
    assert fixed == pytest.approx(one_trade)  # 20% x 5 trades = exactly one full trade
    old = concentration_cap(one_trade, root="CL", sector_of=sector_of, root_risk={}, risk_budget=eq * r * 2.0)
    assert old == pytest.approx(0.4 * one_trade)  # the previous max(n_eff~2, 1) anchor clipped it to 0.4x


def test_store_audit_chain_is_thread_safe(tmp_path: Path) -> None:
    store = Store(tmp_path / "audit.sqlite3")
    store.start_run({"t": "audit"})
    errors: list[BaseException] = []

    def worker(tag: int) -> None:
        try:
            for i in range(40):
                store.append_audit(ts=f"2026-06-08T16:00:{i:02d}+00:00", kind="t", payload={"tag": tag, "i": i})
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    ok, n, msg = store.verify_audit_chain()
    assert ok and n == 240, (ok, n, msg)
    store.close()

"""Strategy profiles (MSA_STRATEGY_PROFILE): pinned balanced values, ordering, env overrides, shadow ledgers."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from types import SimpleNamespace

import pytest

from macrosentiment.broker.futures_paper import ParallelLedgerSuite, gate_increase
from macrosentiment.config import STRATEGY_PROFILES, Settings, profile_from_env
from macrosentiment.core import signals as sig
from macrosentiment.core.regime import Regime
from macrosentiment.core.signals import Action, Candidate, default_hypotheses
from macrosentiment.core.sizing_c import apply_timing, target_contracts_detailed
from macrosentiment.engine import _apply_profile

BAL, ACT, PAT = (STRATEGY_PROFILES[k] for k in ("balanced", "active", "patient"))
CL_KW = dict(  # MCL-like inputs at $250k (price 60, $100/pt, ATR 1.6, 30% vol forecast)
    equity=250_000.0, direction=0.6, sigma_fc_ann=0.30, price=60.0, point_value=100.0, n_eff=1.6,
    stop_atr=1.6, daily_atr=1.6, margin_per_contract=1_100.0, m_fear_c=1.0, m_regime=1.0, m_cb=1.0,
    m_corr=1.0, m_event=1.0,
)  # fmt: skip


def _size(p, base_sigma=0.18, base_risk=0.011, **kw):
    args = {**CL_KW, **kw}
    eq = args["equity"]
    return target_contracts_detailed(
        **args,
        sigma_target_ann=base_sigma * p.size_mult,
        k_stop=p.dir_k_stop,
        risk_frac=base_risk * p.risk_mult,
        margin_available=(p.max_margin_frac - p.tactical_reserve_frac) * eq,
        max_gap_loss_frac=p.max_gap_loss_frac,
        min_lot_frac=p.min_lot_frac,
    )


ENV_KEYS = ["MSA_STRATEGY_PROFILE", "MSA_SIZE_MULT", "MSA_MIN_LOT_FRAC", "MSA_REBALANCE_BAND", "MSA_HOLD_FRAC"]


@pytest.fixture
def clean_env(monkeypatch):
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_balanced_is_default_and_pins_rebalanced_execution_values(clean_env):
    s = Settings.from_env()
    assert s.strategy_profile == "balanced" and s.profile == BAL
    assert Settings().profile == BAL
    assert s.eff_sigma_target == s.sigma_target_ann and s.eff_book_risk_frac == s.book_risk_frac
    # Rebalanced default: patient-style turnover bands, entry filter, and wider stops at ×1.0 size
    assert (BAL.rebalance_band, BAL.h3_min_urgency, BAL.entry_threshold) == (0.25, 0.65, 0.06)
    assert (BAL.min_lot_frac, BAL.hold_frac) == (0.6, 0.50)
    # Core risk caps unchanged: size/risk ×1.0, margin 40%/10%, gap 2%; wider stops (4.0 ATR) & softer trims (8%/25%)
    assert (BAL.size_mult, BAL.risk_mult, BAL.tactical_risk_cap_mult) == (1.0, 1.0, 1.0)
    assert (BAL.dir_k_stop, BAL.trim_frac, BAL.trim_max_cum) == (4.0, 0.08, 0.25)
    assert (BAL.max_margin_frac, BAL.tactical_reserve_frac, BAL.max_gap_loss_frac) == (0.40, 0.10, 0.02)
    assert (BAL.tactical_horizon_mult, BAL.tactical_k_stop_mult, BAL.tactical_target_r, BAL.trail_atr_mult) == (
        1.25,
        1.20,
        2.5,
        2.0,
    )
    # Execution triggers stay ordered active looser than balanced looser than patient
    assert ACT.rebalance_band < BAL.rebalance_band < PAT.rebalance_band
    assert ACT.h3_min_urgency < BAL.h3_min_urgency < PAT.h3_min_urgency
    assert ACT.entry_threshold < BAL.entry_threshold < PAT.entry_threshold == 0.12
    assert (ACT.min_lot_frac, PAT.min_lot_frac) == (0.6, 0.4)
    # Tactical candidates scale cleanly under balanced (wider stops/targets/horizon)
    for hyp in ("H1", "H3"):
        c = Candidate(hyp, Action.LONG, "CL", "CLF27", "k", "r", "tactical", 1.0, 2.0, 2.0, timedelta(days=4))
        b = _apply_profile(c, BAL)
        assert b.k_stop == pytest.approx(c.k_stop * BAL.tactical_k_stop_mult)
        assert b.target_r == pytest.approx(BAL.tactical_target_r)
        assert b.horizon == c.horizon * BAL.tactical_horizon_mult


def test_env_overrides_beat_profile_values(clean_env):
    clean_env.setenv("MSA_STRATEGY_PROFILE", "patient")
    clean_env.setenv("MSA_SIZE_MULT", "0.8")
    clean_env.setenv("MSA_MIN_LOT_FRAC", "none")
    p = profile_from_env()
    assert p.name == "patient" and p.size_mult == 0.8 and p.min_lot_frac is None
    assert p.rebalance_band == PAT.rebalance_band and p.dir_k_stop == PAT.dir_k_stop  # untouched fields
    s = Settings.from_env()
    assert s.eff_sigma_target == pytest.approx(s.sigma_target_ann * 0.8)
    clean_env.setenv("MSA_STRATEGY_PROFILE", "yolo")
    with pytest.raises(ValueError):
        profile_from_env()


def test_profile_ordering_size_frequency_and_holding_time():
    sizes = {p.name: _size(p)[1] for p in (ACT, BAL, PAT)}
    assert sizes["active"] > sizes["balanced"] > sizes["patient"] > 0
    assert ACT.rebalance_band < BAL.rebalance_band < PAT.rebalance_band  # more / fewer rebalances
    assert ACT.h3_min_urgency < BAL.h3_min_urgency < PAT.h3_min_urgency  # lower / higher entry bar
    assert ACT.entry_threshold <= BAL.entry_threshold < PAT.entry_threshold
    assert ACT.dir_k_stop < BAL.dir_k_stop < PAT.dir_k_stop  # tighter / wider stops
    assert ACT.trim_frac > BAL.trim_frac > PAT.trim_frac  # faster / slower trims
    for hyp, days in (("H1", 10), ("H3", 3)):
        c = Candidate(hyp, Action.LONG, "CL", "CLF27", "k", "r", "tactical", 1.0, 2.0, 2.0, timedelta(days=days))
        a, b, p = (_apply_profile(c, x) for x in (ACT, BAL, PAT))
        assert a.horizon < b.horizon < p.horizon
        assert a.k_stop < b.k_stop < p.k_stop and a.target_r < b.target_r < p.target_r
        assert a.risk_frac > b.risk_frac >= p.risk_frac
    # Hard caps: active lifts margin/gap/stop-risk proportionally to its size multiplier, never the 3x notional
    assert ACT.max_margin_frac == pytest.approx(BAL.max_margin_frac * ACT.size_mult)
    assert ACT.max_gap_loss_frac == pytest.approx(BAL.max_gap_loss_frac * ACT.size_mult)
    assert ACT.risk_mult == ACT.size_mult  # stop-risk cap lifted by the same factor
    assert PAT.max_margin_frac == BAL.max_margin_frac and PAT.risk_mult == BAL.risk_mult


def test_min_one_lot_rule_and_hold_band_respect_hard_caps():
    # Fractional 0.6 floors to 0 → patient holds 1 lot (all hard caps allow ≥ 1)
    kw = dict(CL_KW, equity=40_000.0)
    whole, frac, binding = target_contracts_detailed(
        **kw, sigma_target_ann=0.09, k_stop=3.0, risk_frac=0.03, margin_available=12_000.0, min_lot_frac=0.5
    )
    assert 0.5 <= abs(frac) < 1.0 and whole == 1 and binding == "min_one_lot_rule"
    # Same fractional target but a stop cap between 0.5 and 1 lot → stays 0 (the stop cap is a hard limit)
    whole2, frac2, b2 = target_contracts_detailed(
        **kw, sigma_target_ann=0.09, k_stop=3.0, risk_frac=0.01, margin_available=12_000.0, min_lot_frac=0.5
    )
    assert abs(frac2) >= 0.5 and whole2 == 0 and b2.startswith("lot_rounding")
    # Hold band: an existing 3-lot long is kept while vol target ≥ 3 - 0.75 lots
    base = target_contracts_detailed(**CL_KW, sigma_target_ann=0.09, k_stop=3.0, risk_frac=0.02, margin_available=1e6)
    held = target_contracts_detailed(
        **CL_KW, sigma_target_ann=0.09, k_stop=3.0, risk_frac=0.02, margin_available=1e6,
        hold_qty=base[0] + 1, hold_frac=0.75,
    )  # fmt: skip
    expect = base[0] + 1 if abs(base[1]) >= base[0] + 1 - 0.75 else base[0]
    assert held[0] == expect
    # Never holds against the signal
    short = target_contracts_detailed(
        **dict(CL_KW, direction=-0.6), sigma_target_ann=0.09, k_stop=3.0, risk_frac=0.02, margin_available=1e6,
        hold_qty=5, hold_frac=0.75,
    )  # fmt: skip
    assert short[0] <= 0


def test_gate_increase_keeps_exits_and_blocks_new_risk():
    assert gate_increase(0, 3, False) == 0
    assert gate_increase(2, 3, False) == 2
    assert gate_increase(3, 1, False) == 1
    assert gate_increase(3, -2, False) == 0  # flip becomes a close
    assert gate_increase(3, 0, False) == 0
    assert gate_increase(0, 3, True) == 3
    assert apply_timing(1, 0, False, band=PAT.rebalance_band) == 0  # exits always pass the band


def _settle(suite, eq_dir=0.6, entry_ok=None):
    suite.on_daily_settlement(
        active_roots=("CL", "GC"),
        prices={"CL": 60.0, "GC": 2500.0},
        contracts={"CL": "CLF27", "GC": "GCG27"},
        directions={"CL": eq_dir, "GC": eq_dir},
        rv_anns={"CL": 0.30, "GC": 0.15},
        vol_fc_anns={"CL": 0.30, "GC": 0.15},
        f_tildes={"CL": 0.2, "GC": 0.2},
        fear_risings={"CL": False, "GC": False},
        atr_1ds={"CL": 1.6, "GC": 30.0},
        regimes={"CL": Regime.CALM, "GC": Regime.CALM},
        m_cb=1.0,
        m_corrs={"CL": 1.0, "GC": 1.0},
        m_events={"CL": 1.0, "GC": 1.0},
        n_eff=1.6,
        sigma_target=0.18,
        book_risk_frac=0.011,
        entry_ok=entry_ok,
    )


def test_profile_shadow_ledgers_update_and_order():
    suite = ParallelLedgerSuite(starting_equity=250_000.0, prefer_micro=True)
    _settle(suite)
    act = suite.profile_books["active"].positions
    pat = suite.profile_books["patient"].positions
    assert act["CL"] > pat.get("CL", 0.0) >= 0 and act["GC"] >= pat.get("GC", 0.0)
    assert suite.profile_books["active"].trades > 0
    before = suite.profile_books["active"].cash
    suite.mark_bar("CL", "CLF27", 61.0, 250_000.0)
    assert suite.profile_books["active"].cash > before  # long CL marked up
    rows = {r["id"]: r for r in suite.summary(250_000.0, 0)}
    assert {"profile_active", "profile_patient"} <= set(rows)
    # Sentiment gate blocks new profile-shadow risk but not exits
    s2 = ParallelLedgerSuite(starting_equity=250_000.0)
    _settle(s2, entry_ok={"CL": False, "GC": False})
    assert all(b.positions.get("CL", 0.0) == 0.0 for b in s2.profile_books.values())
    _settle(suite, eq_dir=0.0, entry_ok={"CL": False, "GC": False})  # flat signal → exit allowed
    assert suite.profile_books["active"].positions["CL"] == 0.0


def test_patient_entry_threshold_blocks_weak_signals():
    suite = ParallelLedgerSuite(starting_equity=250_000.0)
    _settle(suite, eq_dir=0.10)  # |D| < 0.12 patient threshold
    assert suite.profile_books["patient"].positions.get("CL", 0.0) == 0.0
    assert suite.profile_books["active"].positions.get("CL", 0.0) != 0.0


def test_h3_geopolitical_guard_holds_for_every_profile(monkeypatch):
    monkeypatch.setattr(sig, "post_shock_hold", lambda *a, **k: True)
    h3 = next(h for h in default_hypotheses() if h.id == "H3")

    def ctx(channel, urgency, thr):
        cl = SimpleNamespace(
            commodities=("CL",), urgency=urgency, retracted=False, rumor_only=False, channel=channel,
            price_direction={"CL": 1}, cluster_id="c1",
        )  # fmt: skip
        return SimpleNamespace(
            atr_1h=0.5, in_roll_window=False, event_blackout=False, root="CL", h3_min_urgency=thr,
            features=SimpleNamespace(non_positive_price=False, held_contract="CLF27"), active_clusters=[cl],
            credit_stress_active=False, bar=SimpleNamespace(panama_close=60.0, ts=None),
        )  # fmt: skip

    for p in (ACT, BAL, PAT):
        assert h3.evaluate(ctx("GEOPOLITICAL", 0.99, p.h3_min_urgency)) is None  # conflicts never set direction
    assert h3.evaluate(ctx("POLICY_OPEC", 0.55, ACT.h3_min_urgency)) is not None
    assert h3.evaluate(ctx("POLICY_OPEC", 0.55, BAL.h3_min_urgency)) is None
    assert h3.evaluate(ctx("POLICY_OPEC", 0.70, BAL.h3_min_urgency)) is not None
    assert h3.evaluate(ctx("POLICY_OPEC", 0.70, PAT.h3_min_urgency)) is None


def test_profiles_are_frozen_and_complete():
    for p in STRATEGY_PROFILES.values():
        assert dataclasses.is_dataclass(p)
        with pytest.raises(dataclasses.FrozenInstanceError):
            p.size_mult = 9.0  # type: ignore[misc]


def test_live_risk_knobs_match_the_spec_and_readme():
    """Review §8 regression: the shipped risk settings must equal the documented ones.

    The engine was running ``MSA_SIGMA_TARGET=0.90`` / ``MSA_BOOK_RISK_FRAC=0.045`` from the Makefile while the
    spec, ``Settings`` defaults and README all say 10% / 0.6%. Realised vol came in at 8.18% against a 90% target,
    i.e. the pilot was not the documented system and failed the spec's own budget-utilisation gate. Guarding the
    defaults stops the drift recurring; the Makefile is pinned to these values too.
    """
    from pathlib import Path

    spec = (Path(__file__).resolve().parents[2] / "macrosentiment_v3.2_commodities.md").read_text()
    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text()
    s = Settings.from_env()

    assert s.sigma_target_ann == pytest.approx(0.10), "spec §7.1: sigma* = 10% annualised"
    assert s.book_risk_frac == pytest.approx(0.006)
    assert "`MSA_SIGMA_TARGET` | `0.10`" in readme
    assert "`10%` annualised" in spec

    # The Makefile must not silently override the documented defaults.
    makefile = (Path(__file__).resolve().parents[2] / "Makefile").read_text()
    assert "MSA_SIGMA_TARGET:-0.90" not in makefile
    assert "MSA_BOOK_RISK_FRAC:-0.045" not in makefile
    assert "MSA_SIGMA_TARGET:-0.10" in makefile
    assert "MSA_BOOK_RISK_FRAC:-0.006" in makefile

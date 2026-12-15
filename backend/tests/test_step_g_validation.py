"""Tests for Step G validation machinery: traded folds, attribution, trial registry, holdout lock, watchdog."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from macrosentiment.backtest.runner import (
    BacktestConfig,
    run_holdout_evaluation,
    run_walk_forward_backtest,
)
from macrosentiment.core.holdout import HoldoutAlreadyConsumed, HoldoutLock
from macrosentiment.core.trial_registry import TrialRegistry
from macrosentiment.data.commodities_feed import SyntheticCommodityFeed, UniverseWarmupBundle

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_watchdog():
    path = _REPO_ROOT / "scripts" / "watchdog.py"
    spec = importlib.util.spec_from_file_location("watchdog_mod", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["watchdog_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


def _synthetic_daily_bundle(days: int = 380) -> UniverseWarmupBundle:
    feed = SyntheticCommodityFeed(seed=11)
    raw = feed.warmup_universe(warmup_days=days)
    daily_only = {r: [b for b in bars if b.session_close] for r, bars in raw.bars_by_root.items()}
    return UniverseWarmupBundle(
        bars_by_root=daily_only,
        pit_records=[],
        news_items=[],
        provider_health={"source": "unit_test_step_g"},
        option_surfaces={},
        ticks_by_root={},
    )


def test_step_g_walk_forward_attribution_registry_and_holdout_lock(tmp_path: Path) -> None:
    univ = _synthetic_daily_bundle(days=360)
    # Stagger GC start date by 40 sessions to exercise staggered-entry min_active_roots_for_oos=2
    staggered_bars = dict(univ.bars_by_root)
    staggered_bars["GC"] = staggered_bars["GC"][40:]
    univ_staggered = UniverseWarmupBundle(
        bars_by_root=staggered_bars,
        pit_records=[],
        news_items=[],
        provider_health={"source": "unit_test_step_g_staggered"},
        option_surfaces={},
        ticks_by_root={},
    )

    reg = TrialRegistry(tmp_path / "trial_registry.jsonl")
    cfg = BacktestConfig(
        label="StepG-Smoke",
        preset="balanced",
        active_roots=("CL", "GC"),
        starting_equity=100_000.0,
        cal_days=60,
        anxiety_mult=0.90,
        next_open_fills=True,
    )

    wf = run_walk_forward_backtest(
        univ_staggered,
        cfg,
        n_folds=3,
        purge_days=5,
        dataset_label="unit_test_step_g",
        holdout_days=40,
        min_active_roots_for_oos=2,
        trial_registry=reg,
        n_trials=10,
    )
    assert wf.n_folds == 3
    assert wf.holdout_days == 40 and "->" in wf.holdout_window
    assert wf.min_active_roots_for_oos == 2
    assert wf.n_trials == 10 and wf.trial_no == 1
    assert reg.count() == 1
    # Standard attribution payload present with gross/net/cost/fills per root & per fold
    assert "by_root" in wf.attribution and "by_fold" in wf.attribution
    assert len(wf.attribution["by_fold"]) == 3
    for fold_attr in wf.attribution["by_fold"]:
        assert "calendar_span" in fold_attr and "traded_days" in fold_attr
        assert "eligible_roots" in fold_attr and "active_roots" in fold_attr
        assert "CL" in fold_attr["eligible_roots"] and "GC" in fold_attr["eligible_roots"]

    # One-shot holdout evaluation: 1st run succeeds, 2nd run raises HoldoutAlreadyConsumed, allow_reuse logs reuse=True
    lock = HoldoutLock(tmp_path / "holdout_consumed.jsonl")
    first = run_holdout_evaluation(
        univ_staggered,
        cfg,
        holdout_days=40,
        purge_days=5,
        dataset_label="unit_test_step_g",
        holdout_lock=lock,
        trial_registry=reg,
    )
    assert first["record"]["reuse"] is False
    assert lock.is_consumed() is True

    with pytest.raises(HoldoutAlreadyConsumed):
        run_holdout_evaluation(
            univ_staggered,
            cfg,
            holdout_days=40,
            purge_days=5,
            dataset_label="unit_test_step_g",
            holdout_lock=lock,
        )

    second = run_holdout_evaluation(
        univ_staggered,
        cfg,
        holdout_days=40,
        purge_days=5,
        dataset_label="unit_test_step_g",
        holdout_lock=lock,
        allow_reuse=True,
    )
    assert second["record"]["reuse"] is True


def test_watchdog_monitors_trial_registry_and_flags_holdout_reuse(tmp_path: Path) -> None:
    wd = _load_watchdog()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "trial_registry.jsonl").write_text(
        json.dumps({"trial_no": 1, "observed": 0.42}) + "\n" + json.dumps({"trial_no": 2, "observed": 0.55}) + "\n",
        encoding="utf-8",
    )
    (data_dir / "holdout_consumed.jsonl").write_text(
        json.dumps({"spec_hash": "abc", "reuse": False})
        + "\n"
        + json.dumps({"spec_hash": "abc", "reuse": True})
        + "\n",
        encoding="utf-8",
    )

    snap = wd.WatchdogSnapshot()
    wd.audit_text_artifacts(snap, data_dir=data_dir, snapshots_dir=None)
    assert snap.audit.trial_registry_count == 2
    assert snap.audit.trial_registry_latest_dsr == pytest.approx(0.55)
    assert snap.audit.holdout_evaluations == 2
    assert snap.audit.holdout_reuses == 1

    alerts = wd.detect_alert_items(snap)
    assert any(a.severity == "CRITICAL" and a.code == "holdout_reused" for a in alerts)

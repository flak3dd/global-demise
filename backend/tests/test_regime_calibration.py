"""World-risk hardening item 1: guarded regime-threshold calibration (warm-up + restart, all roots)."""

from __future__ import annotations

import json
import math
import random
from dataclasses import asdict

import pytest

from macrosentiment.config import PROFILE_ENV, Settings
from macrosentiment.core.regime import REFERENCE_THRESHOLDS, CalibrationGuard, calibrate_regime_params
from macrosentiment.engine import UNIVERSE_ORDER, Engine, Hub
from macrosentiment.store import Store

ALL_ROOTS = ("CL", "NG", "GC", "SI", "HG", "ZC", "ZS", "ZW")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("MSA_STRATEGY_PROFILE", *PROFILE_ENV.values()):
        monkeypatch.delenv(var, raising=False)


def _normal(n: int, seed: int = 7) -> list[float]:
    rng = random.Random(seed)
    return [rng.gauss(0.0, 1.0) for _ in range(n)]


def test_universe_is_the_eight_roots():
    assert set(UNIVERSE_ORDER) == set(ALL_ROOTS)


def test_zero_inflated_warmup_sample_is_rejected():
    # 88% exact zeros: the live failure mode that produced anx_enter = 0 / panic_exit = 0.
    xs = [0.0] * 176 + _normal(24)
    params, diag = calibrate_regime_params(xs, xs, xs, xs)
    assert diag["status"] == "fallback_reference"
    assert params == REFERENCE_THRESHOLDS
    assert diag["n_valid"] == 200 and diag["zero_share"] == pytest.approx(0.88)
    assert any(r.startswith("zero_share") for r in diag["reasons"])
    assert diag["candidate"]["anx_enter"] == 0.0  # the rejected candidate is recorded for audit


def test_constant_conflict_offset_sample_is_rejected():
    xs = [0.121] * 150 + _normal(30)
    _, diag = calibrate_regime_params(xs, xs, xs, xs)
    assert diag["status"] == "fallback_reference"
    assert any(r.startswith("mode_share") for r in diag["reasons"])


def test_thin_sample_falls_back_and_reports_size():
    xs = _normal(40)
    params, diag = calibrate_regime_params(xs, xs, xs, xs, n_total=235)
    assert params == REFERENCE_THRESHOLDS
    assert diag["n_total"] == 235 and diag["n_valid"] == 40
    assert diag["reasons"][0].startswith("insufficient_valid_samples")


def test_healthy_sample_is_remapped_with_sane_band():
    xs = _normal(600)
    params, diag = calibrate_regime_params(xs, xs, xs, xs)
    assert diag["status"] == "remapped", diag["reasons"]
    assert params.anx_enter > 0.5
    assert params.anx_exit < params.anx_enter
    assert params.panic_exit > params.anx_enter
    assert params.panic_enter > params.anx_enter + 0.4


def test_guard_thresholds_are_configurable():
    xs = _normal(100)
    _, diag = calibrate_regime_params(xs, xs, xs, xs, guard=CalibrationGuard(min_valid=500))
    assert diag["status"] == "fallback_reference"


def _boot(tmp_path, guard: bool = True, name: str = "c.sqlite3"):
    s = Settings(
        db_path=tmp_path / name,
        feed="synthetic",
        active_roots=("CL", "GC", "ZC"),
        warmup_days=120,
        autostart=False,
        regime_calibration_guard=guard,
    )
    store = Store(s.db_path)
    eng = Engine(s, store, hub=Hub())
    eng.warmup()
    return eng, store


def _trial_rows(store: Store) -> list[tuple[str, dict]]:
    rows = store._db.execute(
        "SELECT commodity, params FROM trials_registry WHERE category='quantile_remap' ORDER BY id"
    ).fetchall()
    return [(r[0], json.loads(r[1])) for r in rows]


def _assert_sane(p) -> None:
    assert p.anx_enter > 0.0
    assert p.panic_exit > p.anx_enter
    assert p.anx_exit < p.anx_enter
    assert p.panic_enter > p.anx_enter


def test_warmup_all_roots_persists_diagnostics_and_never_degenerate(tmp_path):
    eng, store = _boot(tmp_path)
    rows = _trial_rows(store)
    assert sorted(r for r, _ in rows) == sorted(ALL_ROOTS)
    for root, params in rows:
        cal = params["calibration"]
        for key in ("n_total", "n_valid", "zero_share", "status", "reasons", "version"):
            assert key in cal, (root, key)
        assert cal["n_valid"] <= cal["n_total"]
        if cal["status"] == "fallback_reference":
            assert {k: params[k] for k in asdict(REFERENCE_THRESHOLDS)} == asdict(REFERENCE_THRESHOLDS)
        else:
            assert cal["zero_share"] <= CalibrationGuard().max_zero_share
        _assert_sane(eng.slots[root].regime.p)
        assert eng.regime_calibration[root]["status"] == cal["status"]
    store.close()


def test_warmup_excludes_unready_bars_from_remap_sample(tmp_path):
    eng, store = _boot(tmp_path)
    for root in ALL_ROOTS:
        fe = eng.slots[root].features
        ft, _, _, _, n_tot = fe.remap_samples()
        assert len(fe.remap_valid) == len(fe.f_tilde_history) == n_tot
        assert len(ft) == sum(fe.remap_valid)
        flags = list(fe.remap_valid)
        if False in flags and True in flags:  # readiness is monotone: no valid bar before an unready one
            assert flags.index(True) > max(i for i, v in enumerate(flags[: flags.index(True)]) if not v) - 1
            assert all(flags[flags.index(True):])
        assert all(math.isfinite(x) for x in ft)
    store.close()


def test_restart_reproduces_calibration_and_restore_keeps_guarded_params(tmp_path):
    a, store_a = _boot(tmp_path)
    cal_a = {r: dict(a.regime_calibration[r]) for r in ALL_ROOTS}
    params_a = {r: a.slots[r].regime.p for r in ALL_ROOTS}
    a._persist_state(force=True)
    store_a.commit()
    store_a.close()

    b, store_b = _boot(tmp_path)  # same DB: warm-up replays, then the saved state is restored
    for r in ALL_ROOTS:
        assert b.regime_calibration[r]["status"] == cal_a[r]["status"]
        assert b.regime_calibration[r]["n_valid"] == cal_a[r]["n_valid"]
        assert b.slots[r].regime.p == params_a[r]  # restoring state never swaps in other thresholds
        _assert_sane(b.slots[r].regime.p)
    # Every restart appends its own audited calibration rows (2 boots x 8 roots).
    assert len(_trial_rows(store_b)) == 2 * len(ALL_ROOTS)
    store_b.close()


def test_legacy_flag_restores_unguarded_remap(tmp_path):
    eng, store = _boot(tmp_path, guard=False)
    for _, params in _trial_rows(store):
        assert params["calibration"]["status"] == "legacy_unguarded"
    store.close()

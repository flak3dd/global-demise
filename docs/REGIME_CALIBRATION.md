# Regime-threshold calibration (guarded) — world-risk hardening 2026-12-12

## Problem
`CommodityFeatureEngine._z_f` / `_z_g` / `_z_fast_raw` use `intraday_min = max(24, intraday_min_days * bars_per_day // 4) = 195`
observations. During the live warm-up only daily settlement bars are replayed (`cal_daily`), so the first ~195 daily
bars emit F = 0 (plus the static CFR conflict offset when the channel is on). The legacy live remap
(`engine.warmup`, `quantile_remap_params(..., min_obs=80)`) ran on that zero/constant-inflated sample, producing
anx_enter = 0.0, anx_exit = -0.15 and panic_exit = 0.0 (every quantile_remap row in trials_registry of
data/macrosentiment_v32.sqlite3 at 2026-12-12). The backtest runner already trimmed the leading zeros; the live
engine did not.

## Fix (flag `MSA_REGIME_CALIBRATION_GUARD`, default on)
1. `CommodityFeatureEngine.remap_valid` records, per history row, whether `_z_f`, `_z_g` and `_z_slow_raw` were ready.
   `remap_samples()` returns only valid rows. Existing history deques are unchanged (backtest path untouched).
2. `core/regime.calibrate_regime_params()` computes the remap and diagnostics and rejects it when any rule fails:
   * n_valid < 80 (CalibrationGuard.min_valid)
   * zero_share (exact zeros in valid F~) > 0.10
   * mode_share (most common F~ value, 1e-6 rounding) > 0.20 — catches a constant conflict offset
   * F~ std < 0.20
   * anx_enter <= 0; panic_exit pinned to anx_enter; panic_enter at its anx_enter + 0.4 floor; non-finite values
3. On rejection the engine uses REFERENCE_THRESHOLDS and emits a `regime_calibration` warn event.
4. Every remap (accepted or not) is persisted in trials_registry.params under "calibration": version, status,
   reasons, n_total, n_valid, n_excluded_unready, zero_share, mode_share, f_tilde_std, guard, rejected candidate.

## Documented reference thresholds (RegimeParams defaults, spec v3.1.1 / v3.2 §4 standard-normal values)
| param | value | | param | value |
|---|---|---|---|---|
| anx_enter | 1.0 | | panic_exit | 1.4 |
| anx_exit | 0.7 | | panic_exit_dwell_min | 60 |
| panic_enter | 2.2 | | euph_enter_g / euph_enter_f | 1.5 / 0.0 |
| panic_enter_fast | 1.8 | | euph_exit_g / euph_exit_f | 0.8 / 0.3 |
| panic_vel_fast | 1.5 z/h | | confirm_min / min_state_min / max_gap_min | 30 / 60 / 15 |

## When does a real remap happen?
Thresholds are calibrated once per process at warm-up (each restart recalibrates; restored state never overrides
them). With warmup_days = 240 the cal_daily sample is shorter than 195 + 80 bars, so the guard falls back to the
reference thresholds until the warm-up window is long enough (see the hardening report for per-root numbers).
There is deliberately no mid-session automatic switch: a threshold change during a live session is a runtime
change that needs operator approval.

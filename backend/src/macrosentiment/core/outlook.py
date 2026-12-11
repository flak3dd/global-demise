"""GROK outlook: deterministic, probabilistic price ranges and calibrated directional probabilities.

Honest by construction:
* The credible part is the *range*: a volatility forecast from IV30, realised vol, current fear (F̃)
  and conflict pressure, turned into 68% / 95% bands for 1 and 5 trading days — volatility-recalibrated
  against realised standardised errors so empirical coverage tracks nominal 68% / 95%.
* The *direction lean* (carry, trend, conflicts, positioning) is recalibrated out-of-sample via
  Platt scaling or isotonic regression (PAVA) selected by chronological K-fold Brier score.
* When sample size is insufficient or out-of-sample Brier Skill Score (BSS) fails to beat both a
  50/50 coin and sample climatology, directional probabilities are **stripped** from display rather
  than surfacing misleading uncalibrated numbers.
* Every forecast is logged with its timestamp and later scored (band coverage, direction hit rate,
  Brier score, BSS, Murphy decomposition, reliability diagram bins) so the track record is visible
  (persisted per feed across restarts). The outlook itself never feeds F, regimes, sizing or trading;
  conflict data reaches trading only through ``core/conflict_channel.py``.
"""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from macrosentiment.sqlite_util import connect, retry_locked

OUTLOOK_MODEL_VERSION = "grok-outlook.v1"

# ---- Illustrative weights (v1) ---------------------------------------------------------------
VOL_W_IV = 0.55  # implied vol share of the base vol forecast
VOL_W_RV = 0.45  # realised (EWMA) vol share
FEAR_VOL_K = 0.12  # +12% vol per unit of positive F̃ (capped at F̃ = 3)
CONFLICT_VOL_K = 0.25  # +25% vol at conflict pressure 1.0
DIR_W = {"carry": 0.35, "trend": 0.35, "conflicts": 0.15, "positioning": 0.15}
LEAN_GAIN = 1.5
P_UP_EDGE = 0.06  # max |P(up) − 50%| = 6 pts — keeps the lean honest
DRIFT_FRAC = 0.10  # drift = lean × 10% of the horizon σ
Z68 = 0.9945
Z95 = 1.96
HORIZONS: tuple[tuple[str, int, timedelta], ...] = (("1d", 1, timedelta(days=1)), ("5d", 5, timedelta(days=7)))
LOG_EVERY = timedelta(hours=6)
MIN_LEAN_FOR_HIT = 0.05

# ---- Calibration thresholds ------------------------------------------------------------------
MIN_CAL_SAMPLES = 15  # minimum scored non-zero-return forecasts to fit Platt / vol-scaling
MIN_ISOTONIC_SAMPLES = 30  # minimum scored forecasts before isotonic regression (PAVA) competes
VOL_SCALE_MIN = 0.65
VOL_SCALE_MAX = 1.85
CAL_PROB_EPS = 1e-4
CAL_PROB_LO = 0.02
CAL_PROB_HI = 0.98
RELIABILITY_BINS = 5


@dataclass(frozen=True)
class OutlookInputs:
    root: str
    price: float  # held-contract close (display)
    panama: float  # back-adjusted close (scoring; immune to roll gaps)
    iv30_pct: float
    rv_ann: float  # fraction
    f_tilde: float
    carry: float  # H5 component, ~[-1, 1]
    trend: float  # H6 component, ~[-1, 1]
    cot_rank: float | None  # managed-money percentile, 0–1 (or 0–100)
    conflict_pressure: float  # 0–1
    conflict_dir: float  # signed exposure-weighted severity, ~[-1, 1]
    iv_standin: bool = False


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


def _logit(p: float) -> float:
    pc = _clamp(p, CAL_PROB_EPS, 1.0 - CAL_PROB_EPS)
    return math.log(pc / (1.0 - pc))


# ---- Pure-Python Platt Scaling, Isotonic Regression (PAVA) & Volatility Calibration ----------


@dataclass(frozen=True)
class PlattCalibrator:
    """L2-regularised monotonic Platt scaling: q(p) = sigmoid(a * logit(p) + b), a >= 0."""

    a: float
    b: float

    def predict(self, p: float) -> float:
        return _clamp(_sigmoid(self.a * _logit(p) + self.b), CAL_PROB_LO, CAL_PROB_HI)


def fit_platt(probs: Sequence[float], outcomes: Sequence[int], l2: float = 1.0, max_iter: int = 30) -> PlattCalibrator:
    """Fit L2-regularised Platt scaling via damped Newton-Raphson (monotone: slope ``a >= 0``)."""
    n = len(probs)
    if n == 0 or len(outcomes) != n:
        return PlattCalibrator(0.0, 0.0)
    xs = [_logit(p) for p in probs]
    ys = [1.0 if y else 0.0 for y in outcomes]
    y_bar = _clamp(sum(ys) / n, 0.05, 0.95)
    a = 0.0
    b = _logit(y_bar)
    for _ in range(max_iter):
        g_a = l2 * a
        g_b = l2 * (b - _logit(y_bar)) * 0.25
        h_aa = l2
        h_bb = l2 * 0.25
        h_ab = 0.0
        for x, y in zip(xs, ys, strict=True):
            q = _sigmoid(a * x + b)
            diff = q - y
            w = max(q * (1.0 - q), 1e-6)
            g_a += diff * x
            g_b += diff
            h_aa += w * x * x
            h_bb += w
            h_ab += w * x
        det = h_aa * h_bb - h_ab * h_ab
        if det <= 1e-12:
            break
        da = (h_bb * g_a - h_ab * g_b) / det
        db = (-h_ab * g_a + h_aa * g_b) / det
        a -= da
        b -= db
        if abs(da) + abs(db) < 1e-7:
            break
    if a < 0.0:
        # Negative slope implies anti-correlated / noisy directional signal: collapse to base rate.
        return PlattCalibrator(0.0, _logit(y_bar))
    return PlattCalibrator(round(a, 6), round(b, 6))


@dataclass(frozen=True)
class IsotonicCalibrator:
    """Monotonic non-decreasing piecewise-linear calibrator fitted via Pool Adjacent Violators (PAVA)."""

    xs: tuple[float, ...]
    ys: tuple[float, ...]

    def predict(self, p: float) -> float:
        if not self.xs:
            return 0.5
        if len(self.xs) == 1 or p <= self.xs[0]:
            return _clamp(self.ys[0], CAL_PROB_LO, CAL_PROB_HI)
        if p >= self.xs[-1]:
            return _clamp(self.ys[-1], CAL_PROB_LO, CAL_PROB_HI)
        lo, hi = 0, len(self.xs) - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if self.xs[mid] <= p:
                lo = mid
            else:
                hi = mid
        x0, x1 = self.xs[lo], self.xs[hi]
        y0, y1 = self.ys[lo], self.ys[hi]
        if x1 <= x0:
            return _clamp(0.5 * (y0 + y1), CAL_PROB_LO, CAL_PROB_HI)
        t = (p - x0) / (x1 - x0)
        return _clamp(y0 + t * (y1 - y0), CAL_PROB_LO, CAL_PROB_HI)


def fit_isotonic(probs: Sequence[float], outcomes: Sequence[int]) -> IsotonicCalibrator:
    """Pool Adjacent Violators Algorithm (PAVA) with tie aggregation and linear interpolation."""
    n = len(probs)
    if n == 0 or len(outcomes) != n:
        return IsotonicCalibrator((), ())
    pairs = sorted(zip(probs, outcomes, strict=True), key=lambda kv: kv[0])
    # Aggregate identical x values first so ties share a single initial block.
    blocks: list[list[float]] = []  # [sum_y, count, sum_x]
    for x, y in pairs:
        if blocks and abs(blocks[-1][2] / blocks[-1][1] - x) < 1e-12:
            blocks[-1][0] += float(y)
            blocks[-1][1] += 1.0
            blocks[-1][2] += x
        else:
            blocks.append([float(y), 1.0, x])
        while len(blocks) >= 2 and (blocks[-2][0] / blocks[-2][1]) > (blocks[-1][0] / blocks[-1][1]):
            b = blocks.pop()
            blocks[-1][0] += b[0]
            blocks[-1][1] += b[1]
            blocks[-1][2] += b[2]
    xs = tuple(b[2] / b[1] for b in blocks)
    ys = tuple(_clamp(b[0] / b[1], CAL_PROB_LO, CAL_PROB_HI) for b in blocks)
    return IsotonicCalibrator(xs=xs, ys=ys)


def brier_score(probs: Sequence[float], outcomes: Sequence[int]) -> float | None:
    if not probs or len(probs) != len(outcomes):
        return None
    return sum((p - o) ** 2 for p, o in zip(probs, outcomes, strict=True)) / len(probs)


def brier_skill_score(probs: Sequence[float], outcomes: Sequence[int], ref: float | None = None) -> float | None:
    """BSS = 1 - BS / BS_ref. ``ref=None`` uses sample climatology (base rate); ``ref=0.5`` uses a fair coin."""
    bs = brier_score(probs, outcomes)
    if bs is None:
        return None
    base = (sum(outcomes) / len(outcomes)) if ref is None else ref
    bs_ref = sum((base - o) ** 2 for o in outcomes) / len(outcomes)
    if bs_ref <= 1e-12:
        return None
    return 1.0 - bs / bs_ref


def reliability_diagram(
    probs: Sequence[float], outcomes: Sequence[int], n_bins: int = RELIABILITY_BINS
) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """Equal-mass (quantile) reliability bins plus Murphy decomposition and ECE.

    Using equal-mass bins keeps the reliability diagram informative even when model probabilities sit in a
    narrow band around 50% (e.g. [0.44, 0.56]) instead of collapsing everything into 1-2 decile bins.
    """
    n = len(probs)
    if n == 0 or len(outcomes) != n:
        return [], {"reliability": 0.0, "resolution": 0.0, "uncertainty": 0.0, "ece": 0.0}
    k = max(1, min(n_bins, n // 3 if n >= 6 else 1))
    order = sorted(range(n), key=lambda i: probs[i])
    obar = sum(outcomes) / n
    bins_out: list[dict[str, Any]] = []
    rel = 0.0
    res = 0.0
    ece = 0.0
    for b in range(k):
        lo_idx = (b * n) // k
        hi_idx = ((b + 1) * n) // k
        idxs = order[lo_idx:hi_idx]
        if not idxs:
            continue
        ps = [probs[i] for i in idxs]
        os_ = [outcomes[i] for i in idxs]
        cnt = len(idxs)
        mp = sum(ps) / cnt
        of = sum(os_) / cnt
        rel += cnt * (mp - of) ** 2 / n
        res += cnt * (of - obar) ** 2 / n
        ece += cnt * abs(mp - of) / n
        bins_out.append(
            {
                "bin_lo": round(min(ps), 4),
                "bin_hi": round(max(ps), 4),
                "mean_pred": round(mp, 4),
                "obs_freq": round(of, 4),
                "count": cnt,
            }
        )
    return bins_out, {
        "reliability": round(rel, 6),
        "resolution": round(res, 6),
        "uncertainty": round(obar * (1.0 - obar), 6),
        "ece": round(ece, 6),
    }


def _chronological_cv_predict(
    probs: Sequence[float],
    outcomes: Sequence[int],
    fit_fn: Any,
    n_folds: int = 5,
) -> list[float]:
    """Blocked K-fold cross-validation predictions so method selection & BSS never overfit in-sample."""
    n = len(probs)
    k = max(2, min(n_folds, n // 3))
    preds = [0.5] * n
    for f in range(k):
        lo = (f * n) // k
        hi = ((f + 1) * n) // k
        tr_p = [probs[i] for i in range(n) if i < lo or i >= hi]
        tr_y = [outcomes[i] for i in range(n) if i < lo or i >= hi]
        cal = fit_fn(tr_p, tr_y)
        for i in range(lo, hi):
            preds[i] = cal.predict(probs[i])
    return preds


def compute_vol_scale(z_errors: Sequence[float]) -> float:
    """Empirical RMS volatility recalibration multiplier with sample-size shrinkage toward 1.0."""
    n = len(z_errors)
    if n < MIN_CAL_SAMPLES:
        return 1.0
    rms = math.sqrt(sum(z * z for z in z_errors) / n)
    if not math.isfinite(rms) or rms <= 0.0:
        return 1.0
    shrink = min(1.0, n / 60.0)
    raw = 1.0 + shrink * (rms - 1.0)
    return round(_clamp(raw, VOL_SCALE_MIN, VOL_SCALE_MAX), 4)


@dataclass
class OutlookCalibrator:
    """Fitted probability + volatility recalibrator with live Brier skill & reliability diagnostics."""

    status: str = "insufficient_data"  # "calibrated" | "insufficient_data" | "stripped_no_skill"
    method: str = "none"  # "isotonic" | "platt" | "vol_scaled" | "none"
    probability_trusted: bool = False
    stripped: bool = True
    strip_reason: str = f"Need >= {MIN_CAL_SAMPLES} scored forecasts before publishing probabilities."
    n_scored: int = 0
    raw_brier: float | None = None
    calibrated_brier: float | None = None
    brier_coin: float = 0.25
    brier_climatology: float | None = None
    raw_bss_vs_coin: float | None = None
    raw_bss_vs_climatology: float | None = None
    bss_vs_coin: float | None = None
    bss_vs_climatology: float | None = None
    base_rate_up: float | None = None
    reliability: float | None = None
    resolution: float | None = None
    uncertainty: float | None = None
    ece: float | None = None
    vol_scale: float = 1.0
    cover68_raw: float | None = None
    cover95_raw: float | None = None
    cover68_calibrated: float | None = None
    cover95_calibrated: float | None = None
    reliability_bins: list[dict[str, Any]] = field(default_factory=list)
    raw_reliability_bins: list[dict[str, Any]] = field(default_factory=list)
    _platt: PlattCalibrator | None = field(default=None, repr=False)
    _iso: IsotonicCalibrator | None = field(default=None, repr=False)

    def calibrate_prob(self, p_raw: float) -> float | None:
        """Return recalibrated P(up) when trustworthy; ``None`` when uncalibrated / stripped."""
        if not self.probability_trusted:
            return None
        if self.method == "isotonic" and self._iso is not None:
            return round(self._iso.predict(p_raw), 4)
        if self.method == "platt" and self._platt is not None:
            return round(self._platt.predict(p_raw), 4)
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "method": self.method,
            "probability_trusted": self.probability_trusted,
            "stripped": self.stripped,
            "strip_reason": self.strip_reason,
            "n_scored": self.n_scored,
            "raw_brier": self.raw_brier,
            "calibrated_brier": self.calibrated_brier,
            "brier_coin": self.brier_coin,
            "brier_climatology": self.brier_climatology,
            "raw_bss_vs_coin": self.raw_bss_vs_coin,
            "raw_bss_vs_climatology": self.raw_bss_vs_climatology,
            "bss_vs_coin": self.bss_vs_coin,
            "bss_vs_climatology": self.bss_vs_climatology,
            "base_rate_up": self.base_rate_up,
            "reliability": self.reliability,
            "resolution": self.resolution,
            "uncertainty": self.uncertainty,
            "ece": self.ece,
            "vol_scale": self.vol_scale,
            "cover68_raw": self.cover68_raw,
            "cover95_raw": self.cover95_raw,
            "cover68_calibrated": self.cover68_calibrated,
            "cover95_calibrated": self.cover95_calibrated,
            "reliability_bins": list(self.reliability_bins),
            "raw_reliability_bins": list(self.raw_reliability_bins),
        }


def fit_calibrator(rows: Sequence[tuple[float, float, float, float]]) -> OutlookCalibrator:
    """Fit probability (Platt / isotonic) and volatility recalibration from scored ``(p_raw, mu, sd, ret)`` rows.

    Out-of-sample blocked K-fold CV Brier score picks the probability calibrator and gates whether
    directional probabilities are trusted or stripped.
    """
    all_z = [(ret - mu) / sd for _, mu, sd, ret in rows if sd > 0 and math.isfinite(ret)]
    vol_scale = compute_vol_scale(all_z)
    c68_raw = round(sum(1 for z in all_z if abs(z) <= Z68) / len(all_z), 3) if all_z else None
    c95_raw = round(sum(1 for z in all_z if abs(z) <= Z95) / len(all_z), 3) if all_z else None
    c68_cal = round(sum(1 for z in all_z if abs(z) <= Z68 * vol_scale) / len(all_z), 3) if all_z else None
    c95_cal = round(sum(1 for z in all_z if abs(z) <= Z95 * vol_scale) / len(all_z), 3) if all_z else None

    usable = [(p, int(ret > 0.0)) for p, _, _, ret in rows if ret != 0.0 and math.isfinite(p) and math.isfinite(ret)]
    n = len(usable)
    if n == 0:
        return OutlookCalibrator(
            status="insufficient_data",
            method="vol_scaled" if abs(vol_scale - 1.0) >= 0.01 else "none",
            probability_trusted=False,
            stripped=True,
            strip_reason=f"Need >= {MIN_CAL_SAMPLES} scored forecasts before publishing probabilities (0 scored).",
            n_scored=0,
            vol_scale=vol_scale,
            cover68_raw=c68_raw,
            cover95_raw=c95_raw,
            cover68_calibrated=c68_cal,
            cover95_calibrated=c95_cal,
        )

    p_raw = [_clamp(p, CAL_PROB_EPS, 1.0 - CAL_PROB_EPS) for p, _ in usable]
    y_obs = [y for _, y in usable]
    base_rate = sum(y_obs) / n
    bs_clim = base_rate * (1.0 - base_rate)
    raw_bs = brier_score(p_raw, y_obs)
    raw_bss_coin = brier_skill_score(p_raw, y_obs, ref=0.5)
    raw_bss_clim = brier_skill_score(p_raw, y_obs, ref=None)
    raw_bins, raw_decomp = reliability_diagram(p_raw, y_obs)

    if n < MIN_CAL_SAMPLES:
        return OutlookCalibrator(
            status="insufficient_data",
            method="vol_scaled" if abs(vol_scale - 1.0) >= 0.01 else "none",
            probability_trusted=False,
            stripped=True,
            strip_reason=(
                f"Need >= {MIN_CAL_SAMPLES} scored forecasts before publishing directional probabilities ({n} scored)."
            ),
            n_scored=n,
            raw_brier=round(raw_bs, 5) if raw_bs is not None else None,
            calibrated_brier=None,
            brier_climatology=round(bs_clim, 5),
            raw_bss_vs_coin=round(raw_bss_coin, 4) if raw_bss_coin is not None else None,
            raw_bss_vs_climatology=round(raw_bss_clim, 4) if raw_bss_clim is not None else None,
            bss_vs_coin=round(raw_bss_coin, 4) if raw_bss_coin is not None else None,
            bss_vs_climatology=round(raw_bss_clim, 4) if raw_bss_clim is not None else None,
            base_rate_up=round(base_rate, 4),
            reliability=raw_decomp["reliability"],
            resolution=raw_decomp["resolution"],
            uncertainty=raw_decomp["uncertainty"],
            ece=raw_decomp["ece"],
            vol_scale=vol_scale,
            cover68_raw=c68_raw,
            cover95_raw=c95_raw,
            cover68_calibrated=c68_cal,
            cover95_calibrated=c95_cal,
            reliability_bins=raw_bins,
            raw_reliability_bins=raw_bins,
        )

    # Chronological K-fold CV: Platt always competes; Isotonic (PAVA) competes once n >= MIN_ISOTONIC_SAMPLES.
    platt_cv = _chronological_cv_predict(p_raw, y_obs, fit_platt)
    platt_bs = brier_score(platt_cv, y_obs) or 1.0
    best_method = "platt"
    best_cv = platt_cv
    best_bs = platt_bs

    if n >= MIN_ISOTONIC_SAMPLES:
        iso_cv = _chronological_cv_predict(p_raw, y_obs, fit_isotonic)
        iso_bs = brier_score(iso_cv, y_obs) or 1.0
        if iso_bs < best_bs:
            best_method = "isotonic"
            best_cv = iso_cv
            best_bs = iso_bs

    bss_coin = brier_skill_score(best_cv, y_obs, ref=0.5)
    bss_clim = brier_skill_score(best_cv, y_obs, ref=None)
    cal_bins, cal_decomp = reliability_diagram(best_cv, y_obs)

    # Trust gate: recalibrated OOS probabilities must strictly beat BOTH a 50/50 coin and sample climatology.
    trusted = bool(
        bss_coin is not None and bss_coin > 0.0 and bss_clim is not None and bss_clim > 0.0
    )
    platt_full = fit_platt(p_raw, y_obs) if best_method == "platt" else None
    iso_full = fit_isotonic(p_raw, y_obs) if best_method == "isotonic" else None

    if trusted:
        status = "calibrated"
        strip_reason = ""
    else:
        status = "stripped_no_skill"
        c_s = f"{bss_coin:+.3f}" if bss_coin is not None else "n/a"
        cl_s = f"{bss_clim:+.3f}" if bss_clim is not None else "n/a"
        strip_reason = f"Directional probability stripped: OOS Brier skill <= 0 (BSS coin {c_s}, clim {cl_s})."

    return OutlookCalibrator(
        status=status,
        method=best_method,
        probability_trusted=trusted,
        stripped=not trusted,
        strip_reason=strip_reason,
        n_scored=n,
        raw_brier=round(raw_bs, 5) if raw_bs is not None else None,
        calibrated_brier=round(best_bs, 5),
        brier_climatology=round(bs_clim, 5),
        raw_bss_vs_coin=round(raw_bss_coin, 4) if raw_bss_coin is not None else None,
        raw_bss_vs_climatology=round(raw_bss_clim, 4) if raw_bss_clim is not None else None,
        bss_vs_coin=round(bss_coin, 4) if bss_coin is not None else None,
        bss_vs_climatology=round(bss_clim, 4) if bss_clim is not None else None,
        base_rate_up=round(base_rate, 4),
        reliability=cal_decomp["reliability"],
        resolution=cal_decomp["resolution"],
        uncertainty=cal_decomp["uncertainty"],
        ece=cal_decomp["ece"],
        vol_scale=vol_scale,
        cover68_raw=c68_raw,
        cover95_raw=c95_raw,
        cover68_calibrated=c68_cal,
        cover95_calibrated=c95_cal,
        reliability_bins=cal_bins,
        raw_reliability_bins=raw_bins,
        _platt=platt_full,
        _iso=iso_full,
    )


def compute_outlook(x: OutlookInputs, calibrator: OutlookCalibrator | None = None) -> dict[str, Any]:
    iv = max(0.0, x.iv30_pct) / 100.0
    rv = max(0.0, x.rv_ann)
    if iv <= 0 and rv <= 0:
        rv = 0.25
    if iv <= 0:
        iv = rv
    if rv <= 0:
        rv = iv
    base = VOL_W_IV * iv + VOL_W_RV * rv
    fear_mult = 1.0 + FEAR_VOL_K * _clamp(x.f_tilde, 0.0, 3.0)
    conf_mult = 1.0 + CONFLICT_VOL_K * _clamp(x.conflict_pressure, 0.0, 1.0)
    vol_scale = calibrator.vol_scale if calibrator is not None else 1.0
    sigma_raw = base * fear_mult * conf_mult
    sigma = sigma_raw * vol_scale
    vol_drivers = [
        {"key": "iv", "label": "Implied vol (IV30)", "value": round(VOL_W_IV * iv * 100, 2)},
        {"key": "rv", "label": "Realised vol", "value": round(VOL_W_RV * rv * 100, 2)},
        {"key": "fear", "label": "Fear (F̃)", "value": round(base * (fear_mult - 1) * 100, 2)},
        {"key": "conflicts", "label": "Conflict pressure", "value": round(base * fear_mult * (conf_mult - 1) * 100, 2)},
    ]
    if abs(vol_scale - 1.0) >= 0.01:
        vol_drivers.append(
            {
                "key": "vol_cal",
                "label": f"Vol recalibration (×{vol_scale:.2f})",
                "value": round((sigma - sigma_raw) * 100, 2),
            }
        )

    rank = x.cot_rank
    if rank is not None and rank > 1.5:
        rank = rank / 100.0
    positioning = -_clamp((rank - 0.5) * 2.0, -1.0, 1.0) if rank is not None else 0.0  # contrarian
    comps = {
        "carry": _clamp(x.carry, -1.0, 1.0),
        "trend": _clamp(x.trend, -1.0, 1.0),
        "conflicts": _clamp(x.conflict_dir, -1.0, 1.0),
        "positioning": positioning,
    }
    contrib = {k: DIR_W[k] * v for k, v in comps.items()}
    lean = math.tanh(LEAN_GAIN * sum(contrib.values()))
    p_up_raw = 0.5 + P_UP_EDGE * lean
    p_up_cal = calibrator.calibrate_prob(p_up_raw) if calibrator is not None else None
    p_up_display = p_up_cal if p_up_cal is not None else p_up_raw
    dir_labels = {
        "carry": "Carry / roll yield (H5)",
        "trend": "Trend (H6)",
        "conflicts": "Conflicts (exposure side)",
        "positioning": "Positioning (COT, contrarian)",
    }
    dir_drivers = [{"key": k, "label": dir_labels[k], "value": round(v, 3)} for k, v in contrib.items()]

    # When directional probability is stripped (uncalibrated / no skill), centre the cone at zero drift (mu=0).
    fallback_lean = 0.0 if calibrator is not None else lean
    effective_lean = ((p_up_cal - 0.5) / P_UP_EDGE) if p_up_cal is not None else fallback_lean
    effective_lean = _clamp(effective_lean, -1.0, 1.0)

    horizons = []
    for name, days, _ in HORIZONS:
        sd = sigma * math.sqrt(days / 252.0)
        sd_raw = sigma_raw * math.sqrt(days / 252.0)
        mu = effective_lean * DRIFT_FRAC * sd
        p = x.price
        horizons.append(
            {
                "horizon": name,
                "days": days,
                "sd_pct": round(sd * 100, 3),
                "mid": round(p * math.exp(mu), 6),
                "lo68": round(p * math.exp(mu - Z68 * sd), 6),
                "hi68": round(p * math.exp(mu + Z68 * sd), 6),
                "lo95": round(p * math.exp(mu - Z95 * sd), 6),
                "hi95": round(p * math.exp(mu + Z95 * sd), 6),
                "_sd": sd,
                "_sd_raw": sd_raw,
                "_mu": mu,
            }
        )
    return {
        "root": x.root,
        "model_version": OUTLOOK_MODEL_VERSION,
        "price": x.price,
        "vol_ann_pct": round(sigma * 100, 2),
        "base_vol_ann_pct": round(base * 100, 2),
        "vol_scale": vol_scale,
        "iv_standin": x.iv_standin,
        "vol_drivers": vol_drivers,
        "lean": round(lean, 3),
        "p_up": round(p_up_display, 4),
        "p_up_raw": round(p_up_raw, 4),
        "p_up_calibrated": p_up_cal,
        "direction_drivers": dir_drivers,
        "horizons": horizons,
        "calibration": calibrator.as_dict() if calibrator is not None else None,
    }


_SCHEMA = """
CREATE TABLE IF NOT EXISTS outlook_forecasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_ts TEXT NOT NULL,      -- market time the forecast was made (point-in-time)
    wall_ts TEXT NOT NULL,
    feed TEXT NOT NULL,
    session TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT 'forward',  -- 'warmup' (replayed history, still point-in-time) or 'forward'
    model_version TEXT NOT NULL,
    root TEXT NOT NULL,
    horizon TEXT NOT NULL,
    target_ts TEXT NOT NULL,
    panama0 REAL NOT NULL,
    price0 REAL NOT NULL,
    sd REAL NOT NULL,
    mu REAL NOT NULL,
    lean REAL NOT NULL,
    p_up REAL NOT NULL,
    lo68 REAL NOT NULL, hi68 REAL NOT NULL, lo95 REAL NOT NULL, hi95 REAL NOT NULL,
    scored INTEGER NOT NULL DEFAULT 0,
    panama_t REAL, ret REAL, in68 INTEGER, in95 INTEGER, dir_hit INTEGER
);
CREATE INDEX IF NOT EXISTS ix_outlook_open ON outlook_forecasts (session, scored, target_ts);
"""

# Columns added after v1 shipped (idempotent migration).
_MIGRATIONS = (
    ("slot", "INTEGER"),  # 6h market-time bucket; with feed/model/root/horizon it identifies one forecast
    ("inputs", "TEXT NOT NULL DEFAULT '{}'"),  # JSON of the OutlookInputs + versions used
    ("scored_ts", "TEXT"),  # market time of the bar that scored it
    ("scored_wall_ts", "TEXT"),
    ("p_up_raw", "REAL"),  # uncalibrated raw P(up) logged alongside p_up so recalibration never drifts on itself
    ("sd_raw", "REAL"),  # unscaled horizon sd so vol_scale never compounds across restarts
)

_SLOT_S = int(LOG_EVERY.total_seconds())


def _slot(ts: datetime) -> int:
    return int(ts.timestamp() // _SLOT_S)


def _parse(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class ForecastLog:
    """Persistent SQLite log of every outlook, scored once its horizon has elapsed (in market time).

    * Survives restarts: forecasts are committed after every step, and on start-up every still-unscored
      forecast for this feed is reloaded so it matures and is scored by the first bar at/after its target.
    * One forecast per (feed, model version, root, horizon, 6h market-time slot): replaying the same history
      (live warm-up, deterministic synthetic replay) never double-counts.
    * The track record is per feed (``live`` and ``synthetic`` are never mixed) across all sessions.
    """

    def __init__(self, db_path: Path, feed: str, session: str) -> None:
        self._db = connect(db_path)
        self.feed = feed
        self.session = session
        self._lock = threading.RLock()
        retry_locked(lambda: self._db.executescript(_SCHEMA))
        self._migrate()
        self._last_slot: dict[str, int] = {}
        self._record_cache: dict[str, dict[str, Any]] = {}
        self._cal_cache: dict[str, OutlookCalibrator] = {}
        self._dirty = True
        self._pending: dict[str, list[tuple[datetime, int, float, float, float, float]]] = {}
        self._pending_ids: set[int] = set()
        self._pending_commit = False
        self.reloaded_pending = self._load_pending()

    # ---- persistence -----------------------------------------------------------------------
    def _migrate(self) -> None:
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(outlook_forecasts)").fetchall()}
        with self._lock:
            for name, decl in _MIGRATIONS:
                if name not in cols:
                    sql = f"ALTER TABLE outlook_forecasts ADD COLUMN {name} {decl}"
                    retry_locked(lambda q=sql: self._db.execute(q))
            rows = self._db.execute("SELECT id, created_ts FROM outlook_forecasts WHERE slot IS NULL").fetchall()
            if rows:
                retry_locked(
                    lambda: self._db.executemany(
                        "UPDATE outlook_forecasts SET slot=? WHERE id=?", [(_slot(_parse(ts)), i) for i, ts in rows]
                    )
                )
            # Drop duplicates (keep the first) before the uniqueness constraint goes on.
            retry_locked(
                lambda: self._db.execute(
                    "DELETE FROM outlook_forecasts WHERE id NOT IN (SELECT MIN(id) FROM outlook_forecasts "
                    "GROUP BY feed, model_version, root, horizon, slot)"
                )
            )
            retry_locked(
                lambda: self._db.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ux_outlook_slot ON outlook_forecasts "
                    "(feed, model_version, root, horizon, slot)"
                )
            )
            retry_locked(
                lambda: self._db.execute(
                    "CREATE INDEX IF NOT EXISTS ix_outlook_feed ON outlook_forecasts (feed, scored, root)"
                )
            )
            retry_locked(self._db.commit)

    def _load_pending(self) -> int:
        rows = self._db.execute(
            "SELECT id, root, target_ts, panama0, sd, mu, lean FROM outlook_forecasts "
            "WHERE feed=? AND model_version=? AND scored=0",
            (self.feed, OUTLOOK_MODEL_VERSION),
        ).fetchall()
        for fid, root, target, p0, sd, mu, lean in rows:
            self._add_pending(root, (_parse(target), int(fid), p0, sd, mu, lean))
        return len(rows)

    def _add_pending(self, root: str, item: tuple[datetime, int, float, float, float, float]) -> None:
        if item[1] in self._pending_ids:
            return
        self._pending_ids.add(item[1])
        self._pending.setdefault(root, []).append(item)

    # ---- logging & scoring -----------------------------------------------------------------
    def maybe_log(
        self,
        now: datetime,
        wall: datetime,
        out: dict[str, Any],
        panama: float,
        phase: str = "forward",
        inputs: dict[str, Any] | None = None,
    ) -> bool:
        """Log one forecast per root per 6h market-time slot. Returns True when a new row was written."""
        root = out["root"]
        slot = _slot(now)
        if self._last_slot.get(root) == slot:
            return False
        if panama <= 0 or out["price"] <= 0:
            return False
        self._last_slot[root] = slot
        payload = json.dumps({**(inputs or {}), "model_version": out["model_version"]}, default=str, sort_keys=True)
        p_up_raw = float(out.get("p_up_raw", out["p_up"]))
        wrote = False
        with self._lock:
            for (name, _, dt), h in zip(HORIZONS, out["horizons"], strict=True):
                target = now + dt
                sd_raw = float(h.get("_sd_raw", h["_sd"]))
                cur = self._db.execute(
                    "INSERT OR IGNORE INTO outlook_forecasts (created_ts, wall_ts, feed, session, phase, "
                    "model_version, root, horizon, target_ts, panama0, price0, sd, mu, lean, p_up, "
                    "lo68, hi68, lo95, hi95, slot, inputs, p_up_raw, sd_raw) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        now.isoformat(),
                        wall.isoformat(),
                        self.feed,
                        self.session,
                        phase,
                        out["model_version"],
                        root,
                        name,
                        target.isoformat(),
                        panama,
                        out["price"],
                        h["_sd"],
                        h["_mu"],
                        out["lean"],
                        out["p_up"],
                        h["lo68"],
                        h["hi68"],
                        h["lo95"],
                        h["hi95"],
                        slot,
                        payload,
                        p_up_raw,
                        sd_raw,
                    ),
                )
                if cur.rowcount:
                    wrote = True
                    self._add_pending(root, (target, int(cur.lastrowid or 0), panama, h["_sd"], h["_mu"], out["lean"]))
                else:
                    # Already logged by an earlier session (history replay): keep the original; re-arm it if unscored.
                    row = self._db.execute(
                        "SELECT id, target_ts, panama0, sd, mu, lean, scored FROM outlook_forecasts WHERE feed=? AND "
                        "model_version=? AND root=? AND horizon=? AND slot=?",
                        (self.feed, out["model_version"], root, name, slot),
                    ).fetchone()
                    if row and not row[6]:
                        self._add_pending(root, (_parse(row[1]), int(row[0]), row[2], row[3], row[4], row[5]))
            if wrote:
                self._pending_commit = True
                self._dirty = True
        return wrote

    def score(self, root: str, now: datetime, panama: float, wall: datetime | None = None) -> int:
        """Score every matured, unscored forecast for ``root`` (any session of this feed) against ``panama``."""
        pend = self._pending.get(root)
        if panama <= 0 or not pend:
            return 0
        due = [p for p in pend if p[0] <= now]
        if not due:
            return 0
        self._pending[root] = [p for p in pend if p[0] > now]
        updates = []
        wall_s = (wall or datetime.now(UTC)).isoformat()
        for _, fid, p0, sd, mu, lean in due:
            self._pending_ids.discard(fid)
            r = math.log(panama / p0) if p0 > 0 else 0.0
            z = abs(r - mu) / sd if sd > 0 else 0.0
            hit = None if abs(lean) < MIN_LEAN_FOR_HIT or r == 0 else int((r > 0) == (lean > 0))
            updates.append((panama, r, int(z <= Z68), int(z <= Z95), hit, now.isoformat(), wall_s, fid))
        with self._lock:
            self._db.executemany(
                "UPDATE outlook_forecasts SET scored=1, panama_t=?, ret=?, in68=?, in95=?, dir_hit=?, scored_ts=?, "
                "scored_wall_ts=? WHERE id=? AND scored=0",
                updates,
            )
            self._pending_commit = True
            self._dirty = True
        return len(updates)

    def flush(self) -> None:
        """Commit buffered inserts/scores. Called after every world step so no write transaction stays open
        (a never-committed transaction here is what made the conflict tracker hit ``database is locked``)."""
        with self._lock:
            if self._pending_commit:
                retry_locked(self._db.commit)
                self._pending_commit = False

    def n_pending(self) -> int:
        return sum(len(v) for v in self._pending.values())

    def calibrator(self, root: str | None = None, horizon: str | None = None) -> OutlookCalibrator:
        """Fit (and cache until new rows are scored) a probability + volatility calibrator for ``root`` (or all)."""
        key = f"{root or '*'}|{horizon or '*'}"
        with self._lock:
            if not self._dirty and key in self._cal_cache:
                return self._cal_cache[key]
            if self._dirty:
                self._record_cache.clear()
                self._cal_cache.clear()
                self._dirty = False
            where = "feed=? AND model_version=? AND scored=1 AND ret IS NOT NULL AND sd > 0"
            args: list[Any] = [self.feed, OUTLOOK_MODEL_VERSION]
            if root:
                where += " AND root=?"
                args.append(root)
            if horizon:
                where += " AND horizon=?"
                args.append(horizon)
            rows = self._db.execute(
                f"SELECT COALESCE(p_up_raw, p_up), mu, COALESCE(sd_raw, sd), ret "
                f"FROM outlook_forecasts WHERE {where} ORDER BY created_ts, id",
                args,
            ).fetchall()
        # Pool cross-root forecasts when the individual root has too few scored samples yet.
        if root is not None and len(rows) < MIN_CAL_SAMPLES:
            pooled = self.calibrator(root=None, horizon=horizon)
            if pooled.n_scored >= MIN_CAL_SAMPLES:
                with self._lock:
                    self._cal_cache[key] = pooled
                return pooled
        cal = fit_calibrator([(float(r[0]), float(r[1]), float(r[2]), float(r[3])) for r in rows])
        with self._lock:
            self._cal_cache[key] = cal
        return cal

    def track_record(self, root: str | None = None) -> dict[str, Any]:
        key = root or "*"
        with self._lock:
            if not self._dirty and key in self._record_cache:
                return self._record_cache[key]
            if self._dirty:
                self._record_cache.clear()
                self._cal_cache.clear()
                self._dirty = False
            where = "feed=? AND model_version=?" + (" AND root=?" if root else "")
            args: list[Any] = [self.feed, OUTLOOK_MODEL_VERSION] + ([root] if root else [])
            rows = self._db.execute(
                "SELECT horizon, COUNT(*), SUM(in68), SUM(in95), SUM(CASE WHEN dir_hit IS NOT NULL THEN 1 ELSE 0 END), "
                "SUM(COALESCE(dir_hit, 0)), SUM(CASE WHEN phase='forward' THEN 1 ELSE 0 END) "
                f"FROM outlook_forecasts WHERE {where} AND scored=1 GROUP BY horizon",
                args,
            ).fetchall()
            scored_probs = self._db.execute(
                f"SELECT horizon, p_up, ret FROM outlook_forecasts "
                f"WHERE {where} AND scored=1 AND ret IS NOT NULL AND ret != 0",
                args,
            ).fetchall()
            pending, n_sessions, first_ts = self._db.execute(
                "SELECT SUM(CASE WHEN scored=0 THEN 1 ELSE 0 END), COUNT(DISTINCT session), MIN(created_ts) "
                f"FROM outlook_forecasts WHERE {where}",
                args,
            ).fetchone()
        by_h_po: dict[str, tuple[list[float], list[int]]] = {}
        for hz, pu, rt in scored_probs:
            ps, ys = by_h_po.setdefault(str(hz), ([], []))
            ps.append(float(pu))
            ys.append(int(float(rt) > 0.0))

        by = {}
        for h, n, i68, i95, dn, dh, nf in rows:
            ps, ys = by_h_po.get(str(h), ([], []))
            bs = brier_score(ps, ys) if ps else None
            bss_c = brier_skill_score(ps, ys, ref=0.5) if ps else None
            bss_cl = brier_skill_score(ps, ys, ref=None) if ps else None
            by[h] = {
                "horizon": h,
                "n": int(n),
                "n_forward": int(nf or 0),
                "cover68": round((i68 or 0) / n, 3) if n else None,
                "cover95": round((i95 or 0) / n, 3) if n else None,
                "dir_n": int(dn or 0),
                "dir_hit": round((dh or 0) / dn, 3) if dn else None,
                "brier": round(bs, 5) if bs is not None else None,
                "bss_vs_coin": round(bss_c, 4) if bss_c is not None else None,
                "bss_vs_climatology": round(bss_cl, 4) if bss_cl is not None else None,
            }
        rec = {
            "scope": root or "all",
            "feed": self.feed,
            "pending": int(pending or 0),
            "persistent": True,
            "n_sessions": int(n_sessions or 0),
            "since": first_ts,
            "horizons": [
                by.get(
                    name,
                    {
                        "horizon": name,
                        "n": 0,
                        "n_forward": 0,
                        "cover68": None,
                        "cover95": None,
                        "dir_n": 0,
                        "dir_hit": None,
                        "brier": None,
                        "bss_vs_coin": None,
                        "bss_vs_climatology": None,
                    },
                )
                for name, _, _ in HORIZONS
            ],
        }
        with self._lock:
            self._record_cache[key] = rec
        return rec

    def close(self) -> None:
        with self._lock:
            with contextlib.suppress(sqlite3.Error):
                retry_locked(self._db.commit)
            self._db.close()

"""Hardened regime state machine + per-commodity quantile threshold re-mapping (spec v3.1.1 / v3.2 §4)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import Enum
from typing import Any


class Regime(Enum):
    CALM = "calm"
    ANXIETY = "anxiety"
    PANIC = "panic"
    EUPHORIA = "euphoria"


@dataclass(frozen=True)
class Transition:
    at: datetime
    prev: Regime
    curr: Regime
    rule: str
    f: float
    f_vel: float
    g: float


@dataclass(frozen=True)
class RegimeParams:
    anx_enter: float = 1.0
    anx_exit: float = 0.7
    panic_enter: float = 2.2
    panic_enter_fast: float = 1.8
    panic_vel_fast: float = 1.5  # z-units per hour
    panic_exit: float = 1.4
    panic_exit_dwell_min: int = 60
    euph_enter_g: float = 1.5
    euph_enter_f: float = 0.0
    euph_exit_g: float = 0.8
    euph_exit_f: float = 0.3
    confirm_min: int = 30
    min_state_min: int = 60
    max_gap_min: int = 15
    max_missed_bars: int = 1  # cumulative per attempt (prevents sawtooth drift)


def _std_normal_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _empirical_quantile(sorted_vals: Sequence[float], q: float) -> float:
    q = max(0.0, min(1.0, q))
    pos = q * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def quantile_remap_params(
    f_smooth_sample: Sequence[float],
    f_raw_sample: Sequence[float],
    f_vel_sample: Sequence[float],
    g_smooth_sample: Sequence[float],
    base: RegimeParams = RegimeParams(),
    min_obs: int = 250,
) -> RegimeParams:
    """Mechanical per-commodity quantile re-mapping of v3.1.1 reference exceedance rates (§3.2).

    Maps each frozen standard-normal reference threshold θ to the matching empirical quantile
    Q_c(Φ(θ)) of commodity c's own historical distribution while preserving strict monotonicity
    (exit < enter) so hysteresis bands never invert on thin samples.
    """
    fs = sorted(x for x in f_smooth_sample if math.isfinite(x))
    fr = sorted(x for x in f_raw_sample if math.isfinite(x))
    fv = sorted(x for x in f_vel_sample if math.isfinite(x))
    gs = sorted(x for x in g_smooth_sample if math.isfinite(x))
    if min(len(fs), len(fr), len(fv), len(gs)) < min_obs:
        return base

    anx_enter = _empirical_quantile(fs, _std_normal_cdf(base.anx_enter))
    anx_exit = min(anx_enter - 0.15, _empirical_quantile(fs, _std_normal_cdf(base.anx_exit)))
    panic_enter = max(anx_enter + 0.4, _empirical_quantile(fr, _std_normal_cdf(base.panic_enter)))
    panic_enter_fast = max(
        anx_enter + 0.2,
        min(panic_enter, _empirical_quantile(fr, _std_normal_cdf(base.panic_enter_fast))),
    )
    panic_vel_fast = max(0.5, _empirical_quantile(fv, _std_normal_cdf(base.panic_vel_fast)))
    panic_exit = min(panic_enter - 0.25, max(anx_enter, _empirical_quantile(fs, _std_normal_cdf(base.panic_exit))))
    euph_enter_g = max(0.8, _empirical_quantile(gs, _std_normal_cdf(base.euph_enter_g)))
    euph_exit_g = min(euph_enter_g - 0.3, _empirical_quantile(gs, _std_normal_cdf(base.euph_exit_g)))
    euph_enter_f = _empirical_quantile(fs, _std_normal_cdf(base.euph_enter_f))
    euph_exit_f = max(euph_enter_f + 0.15, _empirical_quantile(fs, _std_normal_cdf(base.euph_exit_f)))

    return RegimeParams(
        anx_enter=round(anx_enter, 4),
        anx_exit=round(anx_exit, 4),
        panic_enter=round(panic_enter, 4),
        panic_enter_fast=round(panic_enter_fast, 4),
        panic_vel_fast=round(panic_vel_fast, 4),
        panic_exit=round(panic_exit, 4),
        panic_exit_dwell_min=base.panic_exit_dwell_min,
        euph_enter_g=round(euph_enter_g, 4),
        euph_enter_f=round(euph_enter_f, 4),
        euph_exit_g=round(euph_exit_g, 4),
        euph_exit_f=round(euph_exit_f, 4),
        confirm_min=base.confirm_min,
        min_state_min=base.min_state_min,
        max_gap_min=base.max_gap_min,
        max_missed_bars=base.max_missed_bars,
    )


# Documented reference thresholds (spec v3.1.1 / v3.2 section 4 frozen standard-normal values; see
# docs/REGIME_CALIBRATION.md). Used whenever the per-commodity remap is rejected as degenerate.
REFERENCE_THRESHOLDS = RegimeParams()
CALIBRATION_VERSION = "regime-calib.v1"


@dataclass(frozen=True)
class CalibrationGuard:
    """Acceptance rules for a per-commodity quantile remap (world-risk hardening 2026-12-12)."""

    min_valid: int = 80  # minimum valid (ready) observations in every sample
    max_zero_share: float = 0.10  # share of exact zeros in the valid F~ sample
    max_mode_share: float = 0.20  # share of the most common F~ value (catches constant conflict offsets)
    min_std: float = 0.20  # F~ sample standard deviation (z-units)


def calibrate_regime_params(
    f_smooth_sample: Sequence[float],
    f_raw_sample: Sequence[float],
    f_vel_sample: Sequence[float],
    g_smooth_sample: Sequence[float],
    *,
    n_total: int | None = None,
    base: RegimeParams = REFERENCE_THRESHOLDS,
    guard: CalibrationGuard = CalibrationGuard(),
) -> tuple[RegimeParams, dict[str, Any]]:
    """Guarded remap: returns (params, diagnostics).

    Diagnostics always carry sample size and zero-share. A remap that is too thin, zero-inflated, near-constant
    or produces a collapsed band (anx_enter <= 0, panic_exit pinned to anx_enter, panic_enter at its floor) is
    rejected and the documented reference thresholds are returned instead (status "fallback_reference").
    """
    fs = [x for x in f_smooth_sample if math.isfinite(x)]
    n_valid = min(
        len(fs),
        sum(1 for x in f_raw_sample if math.isfinite(x)),
        sum(1 for x in f_vel_sample if math.isfinite(x)),
        sum(1 for x in g_smooth_sample if math.isfinite(x)),
    )
    zero_share = (sum(1 for x in fs if abs(x) < 1e-9) / len(fs)) if fs else 1.0
    mode_share = 0.0
    std = 0.0
    if fs:
        counts: dict[float, int] = {}
        for x in fs:
            k = round(x, 6)
            counts[k] = counts.get(k, 0) + 1
        mode_share = max(counts.values()) / len(fs)
        if len(fs) > 1:
            mu = sum(fs) / len(fs)
            std = math.sqrt(sum((x - mu) ** 2 for x in fs) / (len(fs) - 1))
    reasons: list[str] = []
    if n_valid < guard.min_valid:
        reasons.append(f"insufficient_valid_samples({n_valid}<{guard.min_valid})")
    if fs and zero_share > guard.max_zero_share:
        reasons.append(f"zero_share({zero_share:.3f}>{guard.max_zero_share})")
    if fs and mode_share > guard.max_mode_share:
        reasons.append(f"mode_share({mode_share:.3f}>{guard.max_mode_share})")
    if fs and std < guard.min_std:
        reasons.append(f"low_std({std:.3f}<{guard.min_std})")
    candidate: RegimeParams | None = None
    if n_valid >= guard.min_valid:
        candidate = quantile_remap_params(
            f_smooth_sample, f_raw_sample, f_vel_sample, g_smooth_sample, base=base, min_obs=guard.min_valid
        )
        c = candidate
        if not all(math.isfinite(v) for v in (c.anx_enter, c.anx_exit, c.panic_enter, c.panic_exit)):
            reasons.append("non_finite_threshold")
        if c.anx_enter <= 0.0:
            reasons.append(f"anx_enter_nonpositive({c.anx_enter})")
        if c.panic_exit <= c.anx_enter + 1e-9:
            reasons.append("panic_exit_collapsed_to_anx_enter")
        if c.panic_enter <= c.anx_enter + 0.4 + 1e-9:
            reasons.append("panic_enter_at_floor")
    accepted = candidate is not None and not reasons
    params = candidate if (accepted and candidate is not None) else base
    total = int(n_total if n_total is not None else len(f_smooth_sample))
    diag: dict[str, Any] = {
        "version": CALIBRATION_VERSION,
        "status": "remapped" if accepted else "fallback_reference",
        "reasons": reasons,
        "n_total": total,
        "n_valid": int(n_valid),
        "n_excluded_unready": int(max(0, total - len(fs))),
        "zero_share": round(zero_share, 4),
        "mode_share": round(mode_share, 4),
        "f_tilde_std": round(std, 4),
        "guard": asdict(guard),
        "candidate": asdict(candidate) if candidate is not None else None,
    }
    return params, diag


class RegimeMachine:
    def __init__(
        self,
        params: RegimeParams,
        start: datetime,
        initial_state: Regime = Regime.CALM,
        initial_active_min: float = 60.0,
    ) -> None:
        self.p = params
        self.state = initial_state
        self._active_in_state_min = max(0.0, initial_active_min)
        self._last_ts: datetime | None = start
        self._pending_target: Regime | None = None
        self._pending_rule = ""
        self._pending_dwell = 0
        self._pending_elapsed_min = 0.0
        self._missed_bars = 0

    # ---- introspection / persistence -------------------------------------------------
    @property
    def active_in_state_min(self) -> float:
        return self._active_in_state_min

    @property
    def pending_target(self) -> Regime | None:
        return self._pending_target

    @property
    def pending_elapsed_min(self) -> float:
        return self._pending_elapsed_min

    @property
    def pending_required_min(self) -> float | None:
        return None if self._pending_target is None else float(self._pending_dwell)

    def snapshot(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "active_in_state_min": self._active_in_state_min,
            "last_ts": self._last_ts.isoformat() if self._last_ts else None,
            "params": asdict(self.p),
            "pending": {
                "target": self._pending_target.value if self._pending_target is not None else None,
                "rule": self._pending_rule,
                "dwell": self._pending_dwell,
                "elapsed_min": self._pending_elapsed_min,
                "missed_bars": self._missed_bars,
            },
        }

    @classmethod
    def from_snapshot(cls, params: RegimeParams | None, snap: dict[str, Any]) -> RegimeMachine:
        saved_params = RegimeParams(**snap["params"]) if "params" in snap else (params or RegimeParams())
        m = cls(
            params or saved_params,
            start=datetime.fromisoformat(snap["last_ts"]),
            initial_state=Regime(snap["state"]),
            initial_active_min=float(snap["active_in_state_min"]),
        )
        pend = snap.get("pending") or {}
        if pend.get("target"):
            m._pending_target = Regime(pend["target"])
            m._pending_rule = str(pend.get("rule", ""))
            m._pending_dwell = int(pend.get("dwell", 0))
            m._pending_elapsed_min = float(pend.get("elapsed_min", 0.0))
            m._missed_bars = int(pend.get("missed_bars", 0))
        return m

    # ---- core logic --------------------------------------------------------------------
    def _clear_pending(self) -> None:
        self._pending_target = None
        self._pending_rule = ""
        self._pending_dwell = 0
        self._pending_elapsed_min = 0.0
        self._missed_bars = 0

    def _shock(self, f_raw: float, f_vel: float) -> bool:
        """PANIC entry: unsmoothed F beyond ``panic_enter`` regardless of velocity sign (a slow IV blowout or an
        overnight gap crisis has f_vel <= 0 yet is still a panic), or a fast-shock velocity breach."""
        p = self.p
        return f_raw >= p.panic_enter or (f_raw >= p.panic_enter_fast and f_vel >= p.panic_vel_fast)

    def _propose(
        self,
        f: float,
        f_vel: float,
        g: float,
        structural_stress: bool,
        f_raw: float,
    ) -> tuple[Regime | None, int, str, bool]:
        p, s = self.p, self.state
        if s is not Regime.PANIC and self._shock(f_raw, f_vel):
            return Regime.PANIC, 0, "panic_shock_override", False
        if s is Regime.PANIC:
            return (
                (Regime.ANXIETY, p.panic_exit_dwell_min, "panic_exit", True)
                if f < p.panic_exit
                else (None, 0, "", False)
            )
        if s in (Regime.CALM, Regime.EUPHORIA) and (f >= p.anx_enter or (s is Regime.EUPHORIA and structural_stress)):
            return Regime.ANXIETY, p.confirm_min, "anxiety_enter", False
        if s is Regime.ANXIETY and f < p.anx_exit and not structural_stress:
            return Regime.CALM, p.confirm_min, "anxiety_exit", True
        if s is Regime.CALM and not structural_stress and g >= p.euph_enter_g and f <= p.euph_enter_f:
            return Regime.EUPHORIA, p.confirm_min, "euphoria_enter", True
        if s is Regime.EUPHORIA and (g < p.euph_exit_g or f > p.euph_exit_f):
            return Regime.CALM, p.confirm_min, "euphoria_exit", False
        return None, 0, "", False

    def on_item(
        self,
        now: datetime,
        f_unsmoothed: float,
        f_vel: float,
        structural_stress: bool = False,
    ) -> tuple[Regime, Transition | None]:
        """Event-driven fast path (§8.1): triggers immediate PANIC shock override between bars."""
        if not (math.isfinite(f_unsmoothed) and math.isfinite(f_vel)):
            raise ValueError("Non-finite event shock inputs; freeze new entries.")
        if self.state is not Regime.PANIC and self._shock(f_unsmoothed, f_vel):
            prev = self.state
            self.state = Regime.PANIC
            self._active_in_state_min = 0.0
            # ``_last_ts`` is owned by update(): an event stamped ahead of the next completed bar must not push the
            # clock past it (that raised "Timestamps must be monotonic." under legacy event-shock mode).
            self._clear_pending()
            return self.state, Transition(now, prev, Regime.PANIC, "panic_event_override", f_unsmoothed, f_vel, 0.0)
        return self.state, None

    def update(
        self,
        now: datetime,
        f: float,
        f_vel: float,
        g: float,
        structural_stress: bool = False,
        *,
        f_unsmoothed: float | None = None,
        active: bool = True,
    ) -> tuple[Regime, Transition | None]:
        f_raw = f if f_unsmoothed is None else f_unsmoothed
        if not all(math.isfinite(x) for x in (f, f_vel, g, f_raw)):
            raise ValueError("Non-finite regime inputs; freeze new entries.")
        raw_dt = (now - self._last_ts).total_seconds() / 60.0 if self._last_ts else 0.0
        if raw_dt < 0.0:
            raise ValueError("Timestamps must be monotonic.")
        self._last_ts = now

        # Immediate shock override works even across a session gap (0m confirmation)
        if self.state is not Regime.PANIC and self._shock(f_raw, f_vel):
            prev = self.state
            self.state = Regime.PANIC
            self._active_in_state_min = 0.0
            self._clear_pending()
            return self.state, Transition(now, prev, Regime.PANIC, "panic_shock_override", f_raw, f_vel, g)

        if not active:
            return self.state, None

        gap = raw_dt > self.p.max_gap_min
        dt_active = 0.0 if gap else raw_dt
        self._active_in_state_min += dt_active
        if gap:
            self._clear_pending()

        target, dwell, rule, need_min_state = self._propose(f, f_vel, g, structural_stress, f_raw)
        if target is None:
            if self._pending_target is not None:
                self._missed_bars += 1
                if self._missed_bars > self.p.max_missed_bars:
                    self._clear_pending()
            return self.state, None

        if target is not self._pending_target:
            self._pending_target = target
            self._pending_rule = rule
            self._pending_dwell = dwell
            self._pending_elapsed_min = 0.0
            self._missed_bars = 0
        else:
            self._pending_elapsed_min += dt_active

        min_ok = (not need_min_state) or (self._active_in_state_min >= self.p.min_state_min)
        if min_ok and self._pending_elapsed_min >= dwell:
            prev = self.state
            self.state = target
            self._active_in_state_min = 0.0
            self._clear_pending()
            return self.state, Transition(now, prev, target, rule, f, f_vel, g)
        return self.state, None

"""Conflict channel: CFR conflict pressure → a small, capped, point-in-time addition to fear F (v3.2 §3, §7.1).

The user asked for conflict data to affect trading. It does so ONLY through fear, the way every other
sentiment input does, so the existing machinery decides what happens next:

    F_c(t) = F(t) + ΔF_conflict(root, t)
    ΔF_conflict = min(CAP, weight · P_fear(root, t) + Σ worsening bumps)     (≥ 0, never negative)

* ``P_fear`` is the exposure-weighted conflict pressure (0–1) of the latest conflict observation whose
  ``available_ts`` ≤ the bar time. Supply/haven exposure counts in full; demand-side exposure
  (escalation → weaker demand) counts at ``DEMAND_SIDE_FRAC`` because it raises uncertainty, not shortage.
* A CFR status change to *Worsening* adds ``WORSENING_BUMP × exposure`` for the exposed roots, decaying
  linearly to zero over ``WORSENING_DAYS`` from the moment the change became available.
* Observations older than ``MAX_AGE`` at bar time are ignored (stale data stops counting).
* ΔF raises F, hence F̃, the regime machine's Anxiety/Panic likelihood and, through ``m_fear`` and the regime
  multiplier, smaller positions. It never changes direction: the direction book stays H5 carry + H6 trend,
  and no language model sets direction or size.

Point-in-time: :meth:`ConflictChannel.fear_add` only reads observations/status changes with
``available_ts <= ts``. Replaying old bars (warm-up, synthetic) therefore sees no conflict data that did not
exist yet. Disabled (``conflict_trading_enabled=False``) → ΔF ≡ 0.0 exactly and trading is bit-identical to
the pre-channel engine.

Weights are illustrative and have NOT been validated out of sample; they are versioned with
``CONFLICT_CHANNEL_VERSION`` and deliberately small.
"""

from __future__ import annotations

import bisect
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

CONFLICT_CHANNEL_VERSION = "conflict-channel.v1"
CAP = 0.15  # hard ceiling on ΔF in z-units, whatever the weight
DEFAULT_WEIGHT = 0.15
DEMAND_SIDE_FRAC = 0.5
WORSENING_BUMP = 0.05
WORSENING_DAYS = 7.0
MAX_AGE = timedelta(days=7)


@dataclass(frozen=True)
class ConflictObservation:
    available_ts: datetime
    fear_pressure: Mapping[str, float]  # root → 0..1


@dataclass(frozen=True)
class WorseningChange:
    available_ts: datetime
    slug: str
    exposure: Mapping[str, float]  # root → 0..1


@dataclass(frozen=True)
class ConflictContribution:
    root: str
    pressure: float  # P_fear at ts (0 when none available)
    worsening: float  # summed worsening bump at ts
    delta_f: float  # capped ΔF actually added
    capped: bool
    as_of: datetime | None  # available_ts of the observation used


class ConflictChannel:
    """Thread-safe PIT store of conflict observations; answers ``ΔF(root, ts)``."""

    def __init__(self, enabled: bool = True, weight: float = DEFAULT_WEIGHT, cap: float = CAP) -> None:
        self.enabled = enabled
        self.weight = max(0.0, float(weight))
        self.cap = max(0.0, min(CAP, float(cap)))
        self._lock = threading.Lock()
        self._obs: tuple[ConflictObservation, ...] = ()
        self._obs_ts: tuple[datetime, ...] = ()
        self._worse: tuple[WorseningChange, ...] = ()
        self.version = 0

    # ---- data ------------------------------------------------------------------------------
    def load(self, observations: Iterable[ConflictObservation], worsening: Iterable[WorseningChange] = ()) -> None:
        obs = tuple(sorted(observations, key=lambda o: o.available_ts))
        worse = tuple(sorted(worsening, key=lambda w: w.available_ts))
        with self._lock:
            self._obs = obs
            self._obs_ts = tuple(o.available_ts for o in obs)
            self._worse = worse
            self.version += 1

    def add(self, obs: ConflictObservation) -> None:
        with self._lock:
            merged = sorted([*self._obs, obs], key=lambda o: o.available_ts)
            self._obs = tuple(merged)
            self._obs_ts = tuple(o.available_ts for o in merged)
            self.version += 1

    @property
    def n_observations(self) -> int:
        return len(self._obs)

    # ---- PIT reads -------------------------------------------------------------------------
    def _latest(self, ts: datetime) -> ConflictObservation | None:
        with self._lock:
            obs, obs_ts = self._obs, self._obs_ts
        i = bisect.bisect_right(obs_ts, ts) - 1
        if i < 0:
            return None
        o = obs[i]
        return o if ts - o.available_ts <= MAX_AGE else None

    def contribution(self, root: str, ts: datetime) -> ConflictContribution:
        if not self.enabled:
            return ConflictContribution(root, 0.0, 0.0, 0.0, False, None)
        o = self._latest(ts)
        p = float(o.fear_pressure.get(root, 0.0)) if o else 0.0
        bump = 0.0
        with self._lock:
            worse = self._worse
        for w in worse:
            if w.available_ts > ts:
                break
            age_d = (ts - w.available_ts).total_seconds() / 86400.0
            if age_d < WORSENING_DAYS:
                bump += WORSENING_BUMP * float(w.exposure.get(root, 0.0)) * (1.0 - age_d / WORSENING_DAYS)
        raw = self.weight * max(0.0, min(1.0, p)) + bump
        d = max(0.0, min(self.cap, raw))
        return ConflictContribution(root, round(p, 4), round(bump, 4), d, raw > self.cap, o.available_ts if o else None)

    def last_known_delta(self, root: str, ts: datetime) -> float:
        # dF the latest observation at or before ts WOULD add, ignoring MAX_AGE (degraded-mode scoping only).
        with self._lock:
            obs, obs_ts = self._obs, self._obs_ts
        i = bisect.bisect_right(obs_ts, ts) - 1
        if i < 0:
            return 0.0
        p = float(obs[i].fear_pressure.get(root, 0.0))
        return max(0.0, min(self.cap, self.weight * max(0.0, min(1.0, p))))

    def fear_add(self, root: str, ts: datetime) -> float:
        """ΔF for ``root`` at bar time ``ts`` — 0.0 exactly when disabled or no data was available yet."""
        with self._lock:
            empty = not self._obs and not self._worse
        if not self.enabled or empty:
            return 0.0
        return self.contribution(root, ts).delta_f


def fear_pressure(conflicts: Iterable[tuple[float, Mapping[str, float], Mapping[str, int]]]) -> dict[str, float]:
    """Per-root fear pressure 1 − Π(1 − gain·strength(sev)·exposure·side_frac); demand side counts at half."""
    from macrosentiment.data.conflict_tracker import PRESSURE_GAIN, pressure_strength

    acc: dict[str, float] = {}
    for sev, exp, side in conflicts:
        k = PRESSURE_GAIN * pressure_strength(sev)
        for root, w in exp.items():
            frac = 1.0 if side.get(root, 1) > 0 else DEMAND_SIDE_FRAC
            acc[root] = 1.0 - (1.0 - acc.get(root, 0.0)) * (1.0 - k * w * frac)
    return {r: round(v, 4) for r, v in acc.items()}

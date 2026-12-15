"""Strictly causal GDELT escalation-change & de-escalation shock detector (pre-study / research).

Consumes PIT ``GdeltBucket`` streams (ordered by ``available_ts``) and computes rolling
24-hour conflict-change features against a strictly lagging 60-day baseline (excluding the
current 24h shock window so a shock never contaminates its own denominator).

Key anti-noise & PIT safeguards:
1. Only buckets with ``available_ts <= ts`` are visible (``available_ts = DATEADDED + 15m``).
2. Deduplicates multi-actor GDELT rows by measuring distinct domains (``*_doms``) and distinct
   article URLs (``*_urls``) alongside GoldsteinScale & AvgTone shifts.
3. Supports weekend/holiday continuity via ``lookback_hours`` (e.g. max 24h rolling peak since
   previous trading settlement, so Saturday/Sunday shocks are still captured at Monday's bar).
4. Flags GDELT global crawl outages (``coverage_ok``) so post-outage resumptions never register
   as false conflict spikes.
"""

from __future__ import annotations

import math
import statistics
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta

from macrosentiment.data.gdelt_archive import THEATER_ROOTS, GdeltBucket


@dataclass(frozen=True)
class EscalationSnapshot:
    theater: str
    ts: datetime
    coverage_ok: bool
    all_urls_24h: int
    sup_urls_24h: int
    sup_doms_24h: int
    sup_mat_conf_doms_24h: int
    sup_kinetic_doms_24h: int
    sup_yield_coop_doms_24h: int
    core_urls_24h: int
    core_mat_conf_doms_24h: int
    core_kinetic_doms_24h: int
    core_yield_coop_doms_24h: int
    sup_goldstein_24h: float
    sup_tone_24h: float
    core_goldstein_24h: float
    core_tone_24h: float
    # Surprises vs strictly prior [t - 60d, t - 24h] baseline (sampled once per 24h)
    d_sup_goldstein: float
    d_sup_tone: float
    d_core_goldstein: float
    d_core_tone: float
    z_sup_goldstein: float
    z_sup_tone: float
    z_sup_mat_conf: float
    z_sup_kinetic: float
    z_core_mat_conf: float
    z_core_kinetic: float
    z_sup_yield_coop: float
    # Net escalation composite (higher = sharper conflict escalation shock)
    escalation_score: float
    # Net de-escalation composite (higher = sharper diplomatic/yield relief + falling conflict)
    deescalation_score: float
    baseline_obs: int


def _median_mad(vals: list[float], min_scale: float) -> tuple[float, float]:
    if not vals:
        return 0.0, min_scale
    med = statistics.median(vals)
    devs = [abs(v - med) for v in vals]
    mad = statistics.median(devs) if devs else 0.0
    scale = max(min_scale, 1.4826 * mad)
    return med, scale


def _mean_std(vals: list[float], min_scale: float) -> tuple[float, float]:
    if not vals:
        return 0.0, min_scale
    mean = sum(vals) / len(vals)
    if len(vals) < 2:
        return mean, min_scale
    var = sum((v - mean) ** 2 for v in vals) / (len(vals) - 1)
    return mean, max(min_scale, math.sqrt(max(0.0, var)))


@dataclass
class _WindowAgg:
    all_urls: int = 0
    sup_ev: int = 0
    sup_urls: int = 0
    sup_doms: int = 0
    sup_mat_conf_doms: int = 0
    sup_kinetic_doms: int = 0
    sup_yield_coop_doms: int = 0
    sup_goldstein_sum: float = 0.0
    sup_tone_sum: float = 0.0
    core_urls: int = 0
    core_mat_conf_doms: int = 0
    core_kinetic_doms: int = 0
    core_yield_coop_doms: int = 0
    core_goldstein_sum: float = 0.0
    core_tone_sum: float = 0.0

    @property
    def sup_goldstein(self) -> float:
        return self.sup_goldstein_sum / self.sup_ev if self.sup_ev > 0 else 0.0

    @property
    def sup_tone(self) -> float:
        return self.sup_tone_sum / self.sup_ev if self.sup_ev > 0 else 0.0

    @property
    def core_goldstein(self) -> float:
        return self.core_goldstein_sum / self.core_urls if self.core_urls > 0 else 0.0

    @property
    def core_tone(self) -> float:
        return self.core_tone_sum / self.core_urls if self.core_urls > 0 else 0.0


def _sum_buckets(buckets: deque[GdeltBucket], lo_ts: datetime, hi_ts: datetime) -> _WindowAgg:
    agg = _WindowAgg()
    for b in buckets:
        if b.available_ts <= lo_ts or b.available_ts > hi_ts:
            continue
        agg.all_urls += b.url_cnt
        agg.sup_ev += b.sup_ev_cnt
        agg.sup_urls += b.sup_url_cnt
        agg.sup_doms += b.sup_dom_cnt
        agg.sup_mat_conf_doms += b.sup_mat_conf_doms
        agg.sup_kinetic_doms += b.sup_kinetic_doms
        agg.sup_yield_coop_doms += b.sup_yield_coop_doms
        agg.sup_goldstein_sum += b.sup_goldstein_sum
        agg.sup_tone_sum += b.sup_tone_sum
        agg.core_urls += b.core_url_cnt
        agg.core_mat_conf_doms += b.core_mat_conf_doms
        agg.core_kinetic_doms += b.core_kinetic_doms
        agg.core_yield_coop_doms += b.core_yield_coop_doms
        agg.core_goldstein_sum += b.core_goldstein_sum
        agg.core_tone_sum += b.core_tone_sum
    return agg


class TheaterEscalationTracker:
    """Tracks causal rolling 24h GDELT features & surprise deltas for one theater."""

    def __init__(self, theater: str, baseline_days: int = 60, min_baseline: int = 20) -> None:
        self.theater = theater
        self.baseline_days = max(14, int(baseline_days))
        self.min_baseline = max(5, int(min_baseline))
        # Store recent buckets needed for rolling 24h sums and baseline updates
        self._buckets: deque[GdeltBucket] = deque()
        # Daily (24h-spaced) historical snapshots for clean non-overlapping baseline distribution
        self._daily_hist: deque[tuple[datetime, _WindowAgg]] = deque(maxlen=self.baseline_days + 5)
        self._last_hist_ts: datetime | None = None
        self._last_bucket_ts: datetime | None = None

    def ingest(self, bucket: GdeltBucket) -> None:
        if bucket.theater != self.theater:
            return
        if self._last_bucket_ts is not None and bucket.available_ts < self._last_bucket_ts:
            raise ValueError(
                f"Out-of-order GDELT bucket for {self.theater}: "
                f"{bucket.available_ts.isoformat()} < {self._last_bucket_ts.isoformat()}"
            )
        self._last_bucket_ts = bucket.available_ts
        self._buckets.append(bucket)
        cutoff = bucket.available_ts - timedelta(days=3)
        while self._buckets and self._buckets[0].available_ts < cutoff:
            self._buckets.popleft()

    def evaluate(self, ts: datetime, *, record_baseline: bool = True) -> EscalationSnapshot:
        """Compute causal escalation & de-escalation surprises at ``ts``."""
        lo_24h = ts - timedelta(hours=24)
        cur = _sum_buckets(self._buckets, lo_24h, ts)

        # Strictly prior baseline samples: only those at or before ts - 24h so current window never overlaps
        prior = [agg for t_s, agg in self._daily_hist if t_s <= lo_24h]
        n_base = len(prior)

        all_url_med, _ = _median_mad([float(a.all_urls) for a in prior], 100.0)
        coverage_ok = cur.all_urls >= max(20.0, 0.20 * all_url_med) if n_base >= 5 else cur.all_urls >= 20

        sup_gs_mean, sup_gs_std = _mean_std([a.sup_goldstein for a in prior if a.sup_ev >= 5], 0.40)
        sup_tn_mean, sup_tn_std = _mean_std([a.sup_tone for a in prior if a.sup_ev >= 5], 0.40)
        core_gs_mean, _ = _mean_std([a.core_goldstein for a in prior if a.core_urls >= 3], 0.50)
        core_tn_mean, _ = _mean_std([a.core_tone for a in prior if a.core_urls >= 3], 0.50)

        med_mc, mad_mc = _median_mad([float(a.sup_mat_conf_doms) for a in prior], 5.0)
        med_kin, mad_kin = _median_mad([float(a.sup_kinetic_doms) for a in prior], 4.0)
        med_cmc, mad_cmc = _median_mad([float(a.core_mat_conf_doms) for a in prior], 3.0)
        med_ckin, mad_ckin = _median_mad([float(a.core_kinetic_doms) for a in prior], 2.0)
        med_yc, mad_yc = _median_mad([float(a.sup_yield_coop_doms) for a in prior], 5.0)

        d_sup_gs = cur.sup_goldstein - sup_gs_mean if (n_base >= self.min_baseline and cur.sup_ev >= 5) else 0.0
        d_sup_tn = cur.sup_tone - sup_tn_mean if (n_base >= self.min_baseline and cur.sup_ev >= 5) else 0.0
        d_core_gs = cur.core_goldstein - core_gs_mean if (n_base >= self.min_baseline and cur.core_urls >= 3) else 0.0
        d_core_tn = cur.core_tone - core_tn_mean if (n_base >= self.min_baseline and cur.core_urls >= 3) else 0.0

        z_sup_gs = d_sup_gs / sup_gs_std if (n_base >= self.min_baseline and cur.sup_ev >= 5) else 0.0
        z_sup_tn = d_sup_tn / sup_tn_std if (n_base >= self.min_baseline and cur.sup_ev >= 5) else 0.0

        if n_base >= self.min_baseline and coverage_ok:
            z_sup_mc = (cur.sup_mat_conf_doms - med_mc) / mad_mc
            z_sup_kin = (cur.sup_kinetic_doms - med_kin) / mad_kin
            z_core_mc = (cur.core_mat_conf_doms - med_cmc) / mad_cmc
            z_core_kin = (cur.core_kinetic_doms - med_ckin) / mad_ckin
            z_sup_yc = (cur.sup_yield_coop_doms - med_yc) / mad_yc
        else:
            z_sup_mc = z_sup_kin = z_core_mc = z_core_kin = z_sup_yc = 0.0

        # Composite escalation intensity: material conflict / kinetic spike + negative Goldstein & tone shift.
        # Note: z_sup_gs < 0 and z_sup_tn < 0 mean worsening/alarm, so negate them for escalation_score.
        esc_score = (
            0.35 * max(0.0, z_sup_mc)
            + 0.25 * max(0.0, z_core_kin)
            + 0.20 * max(0.0, -z_sup_gs)
            + 0.20 * max(0.0, -z_sup_tn)
        )
        # De-escalation composite: positive Goldstein & tone shift + yield/coop burst,
        # strictly gated so negative Goldstein or conflict-dominated spikes never read as relief.
        if d_sup_gs > 0.0 and z_sup_yc > z_sup_mc and z_sup_mc < 2.0:
            deesc_score = (
                0.35 * max(0.0, z_sup_gs)
                + 0.25 * max(0.0, z_sup_tn)
                + 0.40 * max(0.0, z_sup_yc - max(0.0, z_sup_mc))
            )
        else:
            deesc_score = 0.0

        if record_baseline and coverage_ok and (
            self._last_hist_ts is None or (ts - self._last_hist_ts) >= timedelta(hours=20)
        ):
            self._daily_hist.append((ts, cur))
            self._last_hist_ts = ts

        return EscalationSnapshot(
            theater=self.theater,
            ts=ts,
            coverage_ok=coverage_ok,
            all_urls_24h=cur.all_urls,
            sup_urls_24h=cur.sup_urls,
            sup_doms_24h=cur.sup_doms,
            sup_mat_conf_doms_24h=cur.sup_mat_conf_doms,
            sup_kinetic_doms_24h=cur.sup_kinetic_doms,
            sup_yield_coop_doms_24h=cur.sup_yield_coop_doms,
            core_urls_24h=cur.core_urls,
            core_mat_conf_doms_24h=cur.core_mat_conf_doms,
            core_kinetic_doms_24h=cur.core_kinetic_doms,
            core_yield_coop_doms_24h=cur.core_yield_coop_doms,
            sup_goldstein_24h=round(cur.sup_goldstein, 3),
            sup_tone_24h=round(cur.sup_tone, 3),
            core_goldstein_24h=round(cur.core_goldstein, 3),
            core_tone_24h=round(cur.core_tone, 3),
            d_sup_goldstein=round(d_sup_gs, 3),
            d_sup_tone=round(d_sup_tn, 3),
            d_core_goldstein=round(d_core_gs, 3),
            d_core_tone=round(d_core_tn, 3),
            z_sup_goldstein=round(z_sup_gs, 3),
            z_sup_tone=round(z_sup_tn, 3),
            z_sup_mat_conf=round(z_sup_mc, 3),
            z_sup_kinetic=round(z_sup_kin, 3),
            z_core_mat_conf=round(z_core_mc, 3),
            z_core_kinetic=round(z_core_kin, 3),
            z_sup_yield_coop=round(z_sup_yc, 3),
            escalation_score=round(esc_score, 3),
            deescalation_score=round(deesc_score, 3),
            baseline_obs=n_base,
        )

    def evaluate_session(
        self,
        ts: datetime,
        prev_session_ts: datetime | None = None,
        *,
        step_hours: int = 6,
    ) -> EscalationSnapshot:
        """Evaluate at settlement ``ts`` while also capturing weekend/overnight 24h peaks since ``prev_session_ts``.

        Uses ONLY buckets ``<= ts`` and baseline snapshots strictly prior to ``ts - 24h`` (or probe timestamp).
        Records the daily baseline snapshot once at ``ts``.
        """
        cur_snap = self.evaluate(ts, record_baseline=False)
        best_esc = cur_snap
        if prev_session_ts is not None and (ts - prev_session_ts) > timedelta(hours=24):
            probe = max(prev_session_ts + timedelta(hours=step_hours), ts - timedelta(hours=72))
            while probe < ts:
                s = self.evaluate(probe, record_baseline=False)
                if s.coverage_ok and s.escalation_score > best_esc.escalation_score:
                    best_esc = s
                probe += timedelta(hours=step_hours)
        # Re-record baseline strictly at settlement ts
        fin = self.evaluate(ts, record_baseline=True)
        if best_esc is cur_snap:
            return fin
        # Preserve current de-escalation score at settlement ts while carrying forward the inter-session shock peak
        return EscalationSnapshot(
            theater=fin.theater,
            ts=fin.ts,
            coverage_ok=fin.coverage_ok,
            all_urls_24h=max(fin.all_urls_24h, best_esc.all_urls_24h),
            sup_urls_24h=max(fin.sup_urls_24h, best_esc.sup_urls_24h),
            sup_doms_24h=max(fin.sup_doms_24h, best_esc.sup_doms_24h),
            sup_mat_conf_doms_24h=max(fin.sup_mat_conf_doms_24h, best_esc.sup_mat_conf_doms_24h),
            sup_kinetic_doms_24h=max(fin.sup_kinetic_doms_24h, best_esc.sup_kinetic_doms_24h),
            sup_yield_coop_doms_24h=fin.sup_yield_coop_doms_24h,
            core_urls_24h=max(fin.core_urls_24h, best_esc.core_urls_24h),
            core_mat_conf_doms_24h=max(fin.core_mat_conf_doms_24h, best_esc.core_mat_conf_doms_24h),
            core_kinetic_doms_24h=max(fin.core_kinetic_doms_24h, best_esc.core_kinetic_doms_24h),
            core_yield_coop_doms_24h=fin.core_yield_coop_doms_24h,
            sup_goldstein_24h=best_esc.sup_goldstein_24h,
            sup_tone_24h=best_esc.sup_tone_24h,
            core_goldstein_24h=best_esc.core_goldstein_24h,
            core_tone_24h=best_esc.core_tone_24h,
            d_sup_goldstein=min(fin.d_sup_goldstein, best_esc.d_sup_goldstein),
            d_sup_tone=min(fin.d_sup_tone, best_esc.d_sup_tone),
            d_core_goldstein=min(fin.d_core_goldstein, best_esc.d_core_goldstein),
            d_core_tone=min(fin.d_core_tone, best_esc.d_core_tone),
            z_sup_goldstein=min(fin.z_sup_goldstein, best_esc.z_sup_goldstein),
            z_sup_tone=min(fin.z_sup_tone, best_esc.z_sup_tone),
            z_sup_mat_conf=max(fin.z_sup_mat_conf, best_esc.z_sup_mat_conf),
            z_sup_kinetic=max(fin.z_sup_kinetic, best_esc.z_sup_kinetic),
            z_core_mat_conf=max(fin.z_core_mat_conf, best_esc.z_core_mat_conf),
            z_core_kinetic=max(fin.z_core_kinetic, best_esc.z_core_kinetic),
            z_sup_yield_coop=fin.z_sup_yield_coop,
            escalation_score=best_esc.escalation_score,
            deescalation_score=fin.deescalation_score,
            baseline_obs=fin.baseline_obs,
        )


def root_theater(root: str) -> str | None:
    """Return primary supply-shock theater for ``root``, or None if unmapped."""
    for theater, roots in THEATER_ROOTS.items():
        if theater != "LEVANT" and root in roots:
            return theater
    return None

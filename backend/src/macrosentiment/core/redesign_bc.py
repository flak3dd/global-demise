"""Pre-registered signal redesign sleeves: B1 (cross-sectional 12m carry), C1 (medium-speed trend),
and B1+C1 (causal inverse-volatility risk-parity sleeve combination).

Frozen specification: ``docs/PREREGISTRATION_G_B1_C1.md`` (commit ``48dbaed``).
Zero mutation of the production ``base`` (H5/H6) path when ``direction_variant == "base"``.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from macrosentiment.core.commodity import ALL_35_ROOTS, SPECS, UNIVERSE_ORDER, roll_yield
from macrosentiment.core.features import CommodityBar, CommodityFeatures, Ewma
from macrosentiment.core.sizing_c import effective_n

DirectionVariant = Literal["base", "B1", "C1", "B1+C1"]
DIRECTION_VARIANTS: tuple[str, ...] = ("base", "B1", "C1", "B1+C1")

# Frozen pre-registration constants (docs/PREREGISTRATION_G_B1_C1.md) + Option A multi-asset sector clusters
B1_MIN_ELIGIBLE_ROOTS: int = 4
C1_LOOKBACKS: tuple[int, ...] = (42, 63, 126)
C1_TARGET_EWMA_HALFLIFE: float = 10.0
C1_NO_TRADE_BAND: float = 0.10
C1_CLUSTERS: dict[str, tuple[str, ...]] = {
    "energy": ("CL", "NG", "RB", "HO"),
    "metals": ("GC", "SI", "HG", "PL"),
    "grains": ("ZC", "ZS", "ZW", "ZM", "ZL", "KE"),
    "livestock": ("LE", "GF", "HE"),
    "softs": ("SB", "KC", "CC", "CT"),
    "equities": ("ES", "NQ", "RTY", "YM"),
    "fx": ("6E", "6J", "6B", "6A", "6C", "6S"),
    "rates": ("ZT", "ZF", "ZN", "ZB"),
}

# Causal inverse-vol risk-parity sleeve combination parameters (B1+C1)
RP_SLEEVE_VOL_HALFLIFE: float = 20.0
RP_VOL_FLOOR: float = 0.01
RP_MIN_OBS: int = 20
RP_WEIGHT_MIN: float = 0.20
RP_WEIGHT_MAX: float = 0.80
RP_DM_CAP: float = math.sqrt(2.0)


def is_last_cme_session_of_month(d: date, hol: frozenset[date]) -> bool:
    """Strictly causal calendar check: True iff ``d`` is the last non-weekend, non-holiday session of its month."""
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5 or nxt in hol:
        nxt += timedelta(days=1)
    return nxt.month != d.month


def b1_curve_slope_12m(bar: CommodityBar) -> float | None:
    """Annualised exact same-delivery-month +12m curve slope (positive = backwardation, negative = contango)."""
    if bar.f1 <= 0.0 or bar.f12m is None or bar.f12m <= 0.0:
        return None
    if bar.tau12m is None or bar.tau12m <= bar.tau1:
        return None
    ry = roll_yield(bar.f1, bar.f12m, bar.tau1, bar.tau12m)
    return ry if math.isfinite(ry) else None


def b1_demeaned_rank_weights(
    slopes: dict[str, float | None],
    *,
    min_roots: int = B1_MIN_ELIGIBLE_ROOTS,
) -> dict[str, float]:
    """Cross-sectional demeaned rank weights in [-1, 1] summing exactly to 0.0 across eligible roots.

    Missing/None slopes are omitted from the ranking (weight 0.0) so an old-crop/new-crop spread is never mixed
    into the cross-section. Returns all 0.0 when fewer than ``min_roots`` roots have valid 12m slopes.
    """
    out = {r: 0.0 for r in slopes}
    valid = [(r, float(s)) for r, s in slopes.items() if s is not None and math.isfinite(s)]
    k = len(valid)
    if k < min_roots:
        return out

    # Sort ascending by slope (tie-break deterministically by root); assign average ranks 1..k for exact ties.
    valid.sort(key=lambda kv: (kv[1], kv[0]))
    ranks: dict[str, float] = {}
    i = 0
    while i < k:
        j = i + 1
        while j < k and abs(valid[j][1] - valid[i][1]) <= 1e-12:
            j += 1
        avg_rank = 0.5 * ((i + 1) + j)
        for m in range(i, j):
            ranks[valid[m][0]] = avg_rank
        i = j

    mean_rank = 0.5 * (k + 1)
    demeaned = {r: ranks[r] - mean_rank for r in ranks}
    max_abs = max((abs(v) for v in demeaned.values()), default=0.0)
    if max_abs <= 1e-12:
        return out
    for r, v in demeaned.items():
        out[r] = v / max_abs
    return out


def _pearson_corr(xs: Sequence[float], ys: Sequence[float], min_obs: int = 20) -> float | None:
    n = min(len(xs), len(ys))
    if n < min_obs:
        return None
    xa = list(xs)[-n:]
    ya = list(ys)[-n:]
    mx = sum(xa) / n
    my = sum(ya) / n
    vx = sum((u - mx) ** 2 for u in xa)
    vy = sum((v - my) ** 2 for v in ya)
    if vx <= 1e-12 or vy <= 1e-12:
        return None
    cov = sum((u - mx) * (v - my) for u, v in zip(xa, ya, strict=False))
    return cov / math.sqrt(vx * vy)


def _avg_pairwise_corr_from_series(
    roots: Sequence[str],
    series_by_root: dict[str, Sequence[float]],
    *,
    default_corr: float,
    min_obs: int = 20,
) -> float:
    if len(roots) <= 1:
        return 0.0
    corrs: list[float] = []
    for i, r1 in enumerate(roots):
        s1 = series_by_root.get(r1, ())
        for r2 in roots[i + 1 :]:
            s2 = series_by_root.get(r2, ())
            c = _pearson_corr(s1, s2, min_obs=min_obs)
            if c is not None and math.isfinite(c):
                corrs.append(c)
    raw = (sum(corrs) / len(corrs)) if corrs else default_corr
    return max(0.0, min(0.95, raw))


def cluster_effective_n_map(
    active_roots: Sequence[str],
    daily_rets_by_root: dict[str, Sequence[float]],
    *,
    clusters: dict[str, tuple[str, ...]] = C1_CLUSTERS,
    within_default: float = 0.50,
    between_default: float = 0.15,
    min_obs: int = 20,
) -> dict[str, float]:
    """Hierarchical correlation-aware portfolio vol divisor per root across frozen commodity clusters.

    For active cluster ``c`` (size ``k_c``, within-cluster avg correlation ``rho_c``) among ``C`` active clusters
    (between-cluster avg correlation ``rho_b``):
        n_eff_cluster(i) = sqrt(C * (1 + (C - 1) * rho_b)) * sqrt(k_c * (1 + (k_c - 1) * rho_c))
    Unit-vol assets weighted by ``1 / n_eff_cluster(i)`` produce exact unit portfolio volatility when all signs align.
    """
    active_set = set(active_roots)
    active_clusters: dict[str, list[str]] = {}
    assigned: set[str] = set()
    for cname, members in clusters.items():
        present = [r for r in members if r in active_set]
        if present:
            active_clusters[cname] = present
            assigned.update(present)
    for r in active_roots:
        if r not in assigned:
            active_clusters[f"singleton:{r}"] = [r]

    c_count = len(active_clusters)
    if c_count == 0:
        return {}

    # Build equal-weighted cluster return series from tail-aligned member returns for between-cluster correlation.
    cluster_series: dict[str, list[float]] = {}
    within_rho: dict[str, float] = {}
    for cname, members in active_clusters.items():
        within_rho[cname] = _avg_pairwise_corr_from_series(
            members, daily_rets_by_root, default_corr=within_default, min_obs=min_obs
        )
        member_seqs = [list(daily_rets_by_root.get(r, ())) for r in members if len(daily_rets_by_root.get(r, ())) > 0]
        if not member_seqs:
            cluster_series[cname] = []
            continue
        common_n = min(len(s) for s in member_seqs)
        if common_n == 0:
            cluster_series[cname] = []
            continue
        tails = [s[-common_n:] for s in member_seqs]
        k = float(len(tails))
        cluster_series[cname] = [sum(t[idx] for t in tails) / k for idx in range(common_n)]

    cnames = list(active_clusters.keys())
    rho_between = _avg_pairwise_corr_from_series(
        cnames, cluster_series, default_corr=between_default, min_obs=min_obs
    )
    outer = math.sqrt(c_count * (1.0 + (c_count - 1) * rho_between))

    out: dict[str, float] = {}
    for cname, members in active_clusters.items():
        k_c = len(members)
        inner = math.sqrt(k_c * (1.0 + (k_c - 1) * within_rho[cname]))
        n_eff_c = max(1.0, outer * inner)
        for r in members:
            out[r] = n_eff_c
    return out


@dataclass(frozen=True)
class RedesignRootSignal:
    """Per-root output from ``RedesignSleeveController`` for ``Engine._compute_root_target``."""

    raw_vt_signed: float  # signed continuous vol-target contracts (after fear/regime/cb/corr/event scaling)
    d_eff: float  # equivalent dimensionless direction in [-1, 1] for entry_threshold, edge_cost & telemetry
    n_eff_used: float  # effective N used for this root
    use_continuous_band: bool  # True for C1 and B1+C1 (10% band on continuous capped target)
    band_width: float  # 0.10 for C1 / B1+C1; 0.25 fallback
    allow_increase_today: bool  # False intra-month for B1-only (monthly rebalance discipline)


class RedesignSleeveController:
    """Strictly causal state machine for pre-registered B1, C1, and B1+C1 sleeves."""

    def __init__(self, variant: DirectionVariant, roots: Sequence[str] = ALL_35_ROOTS) -> None:
        if variant not in DIRECTION_VARIANTS or variant == "base":
            raise ValueError(f"RedesignSleeveController requires B1, C1, or B1+C1; got {variant!r}")
        self.variant: DirectionVariant = variant
        self._roots: tuple[str, ...] = tuple(dict.fromkeys(roots)) or UNIVERSE_ORDER
        self._last_day: date | None = None
        self.is_b1_rebalance_day: bool = False

        # Strictly causal per-root daily return buffer (updated on each settlement day for t+1 / cluster corr)
        self._ret_hist: dict[str, deque[float]] = {r: deque(maxlen=252) for r in self._roots}

        # B1 monthly carry state (frozen at month-end)
        self.b1_weights: dict[str, float] = {r: 0.0 for r in self._roots}
        self._b1_u_base: dict[str, float] = {r: 0.0 for r in self._roots}  # w_b1 / (vol_fc * n_eff_b1)
        self._b1_neff_rebal: float = 4.0
        self.b1_rebalance_count: int = 0

        # C1 smoothed medium-speed trend state
        self._c1_u_ewma: dict[str, Ewma] = {r: Ewma(C1_TARGET_EWMA_HALFLIFE) for r in self._roots}
        self._c1_neff_map: dict[str, float] = {r: 4.0 for r in self._roots}
        self._c1_d_smooth: dict[str, float] = {r: 0.0 for r in self._roots}

        # Continuous no-trade band reference (last traded continuous capped target per root)
        self._last_traded_q: dict[str, float] = {r: 0.0 for r in self._roots}

        # B1+C1 causal inverse-vol risk-parity sleeve tracker
        self._prev_b1_q_base: dict[str, float] = {r: 0.0 for r in self._roots}
        self._prev_c1_q_base: dict[str, float] = {r: 0.0 for r in self._roots}
        self._prev_equity: float = 0.0
        self._rp_var_b1 = Ewma(RP_SLEEVE_VOL_HALFLIFE)
        self._rp_var_c1 = Ewma(RP_SLEEVE_VOL_HALFLIFE)
        self._rp_obs: int = 0
        self._rp_ret_b1_hist: deque[float] = deque(maxlen=126)
        self._rp_ret_c1_hist: deque[float] = deque(maxlen=126)
        self.rp_weight_b1: float = 0.5
        self.rp_weight_c1: float = 0.5
        self.rp_div_mult: float = 1.0

    def reset_trade_refs(self) -> None:
        """Clear trade-band refs when starting an OOS window after warmup."""
        for r in self._roots:
            self._last_traded_q[r] = 0.0

    def record_trade_ref(self, root: str, q_capped_signed: float) -> None:
        self._last_traded_q[root] = float(q_capped_signed) if math.isfinite(q_capped_signed) else 0.0

    def last_trade_ref(self, root: str) -> float:
        return self._last_traded_q.get(root, 0.0)

    def _update_rp_weights(self) -> None:
        if self._rp_obs < RP_MIN_OBS or self._rp_var_b1.value is None or self._rp_var_c1.value is None:
            self.rp_weight_b1 = 0.5
            self.rp_weight_c1 = 0.5
            self.rp_div_mult = 1.0
            return
        sig_b1 = max(RP_VOL_FLOOR, math.sqrt(252.0 * max(self._rp_var_b1.value, 0.0)))
        sig_c1 = max(RP_VOL_FLOOR, math.sqrt(252.0 * max(self._rp_var_c1.value, 0.0)))
        inv_b1 = 1.0 / sig_b1
        inv_c1 = 1.0 / sig_c1
        wb = max(RP_WEIGHT_MIN, min(RP_WEIGHT_MAX, inv_b1 / (inv_b1 + inv_c1)))
        wc = 1.0 - wb
        rho_raw = _pearson_corr(list(self._rp_ret_b1_hist), list(self._rp_ret_c1_hist), min_obs=RP_MIN_OBS)
        rho_pos = max(0.0, min(0.95, rho_raw if (rho_raw is not None and math.isfinite(rho_raw)) else 0.0))
        denom = math.sqrt(max(1e-9, wb * wb + wc * wc + 2.0 * wb * wc * rho_pos))
        dm = min(RP_DM_CAP, 1.0 / denom)
        self.rp_weight_b1 = wb
        self.rp_weight_c1 = wc
        self.rp_div_mult = dm

    def on_settlement_day(
        self,
        d: date,
        bars_by_root: dict[str, CommodityBar],
        feats_by_root: dict[str, CommodityFeatures],
        *,
        active_roots: Sequence[str],
        equity: float,
        sigma_target_ann: float,
        prefer_micro: bool,
        hol: frozenset[date],
    ) -> None:
        """Advance strictly causal daily state for date ``d`` (idempotent per ET settlement date)."""
        if self._last_day == d:
            return

        # 1. Realize previous-day shadow sleeve returns (t-1 -> t) BEFORE updating day-t weights/targets.
        if self._last_day is not None and self._prev_equity > 0.0:
            pnl_b1 = 0.0
            pnl_c1 = 0.0
            for r in active_roots:
                b = bars_by_root.get(r)
                if b is None or b.pnl_pts_1d is None or not math.isfinite(b.pnl_pts_1d):
                    continue
                pv = SPECS[r].exec_point_value(prefer_micro)
                pnl_b1 += self._prev_b1_q_base.get(r, 0.0) * b.pnl_pts_1d * pv
                pnl_c1 += self._prev_c1_q_base.get(r, 0.0) * b.pnl_pts_1d * pv
            r_b1 = pnl_b1 / self._prev_equity
            r_c1 = pnl_c1 / self._prev_equity
            if abs(pnl_b1) > 1e-12 or abs(pnl_c1) > 1e-12:
                self._rp_var_b1.update(r_b1 * r_b1)
                self._rp_var_c1.update(r_c1 * r_c1)
                self._rp_ret_b1_hist.append(r_b1)
                self._rp_ret_c1_hist.append(r_c1)
                self._rp_obs += 1
            self._update_rp_weights()

        self._last_day = d

        # 2. Update strictly causal daily return buffers (known at settlement t prior to rebalance).
        for r, b in bars_by_root.items():
            if b.held_ret_1d is not None and math.isfinite(b.held_ret_1d):
                self._ret_hist[r].append(b.held_ret_1d)

        # 3. Compute C1 cluster-aware effective N & update C1 10-session half-life EWMA risk units.
        eligible_today = [r for r in active_roots if r in bars_by_root and r in feats_by_root]
        self._c1_neff_map = cluster_effective_n_map(eligible_today or list(active_roots), self._ret_hist)
        for r in eligible_today:
            feats = feats_by_root[r]
            vfc = max(feats.vol_fc_ann, 0.05)
            u_raw = 0.0 if feats.non_positive_price else (feats.c1_trend_raw / vfc)
            u_sm = self._c1_u_ewma[r].update(u_raw)
            self._c1_d_smooth[r] = max(-1.0, min(1.0, u_sm * vfc))

        # 4. B1 monthly rebalance strictly on the last CME session of each calendar month.
        # Only rank roots with signal_mode == 'carry_trend' (physical commodities); trend_only financials stay 0 in B1.
        self.is_b1_rebalance_day = is_last_cme_session_of_month(d, hol)
        if self.is_b1_rebalance_day:
            carry_roots = [r for r in active_roots if SPECS[r].signal_mode == "carry_trend"]
            slopes = {
                r: b1_curve_slope_12m(bars_by_root[r]) if r in bars_by_root else None
                for r in carry_roots
            }
            weights = b1_demeaned_rank_weights(slopes, min_roots=B1_MIN_ELIGIBLE_ROOTS)
            # Base universe-wide effective_n across carry-eligible roots.
            carry_elig = [r for r in eligible_today if r in carry_roots]
            avg_corr = _avg_pairwise_corr_from_series(
                carry_elig or eligible_today, self._ret_hist, default_corr=0.25, min_obs=20
            )
            n_eff_b1 = effective_n(avg_corr, max(1, len(carry_elig or eligible_today)))
            self._b1_neff_rebal = n_eff_b1
            self.b1_rebalance_count += 1
            for r in self._roots:
                w = weights.get(r, 0.0)
                self.b1_weights[r] = w
                if r in feats_by_root and abs(w) > 1e-12 and not feats_by_root[r].non_positive_price:
                    vfc = max(feats_by_root[r].vol_fc_ann, 0.05)
                    self._b1_u_base[r] = w / (vfc * n_eff_b1)
                else:
                    self._b1_u_base[r] = 0.0

        # 5. Record day-t unscaled continuous base targets for tomorrow's causal sleeve-vol measurement.
        self._prev_equity = max(equity, 1.0)
        for r in self._roots:
            b = bars_by_root.get(r)
            if b is None or b.close <= 0.0 or not math.isfinite(b.close):
                self._prev_b1_q_base[r] = 0.0
                self._prev_c1_q_base[r] = 0.0
                continue
            pv = SPECS[r].exec_point_value(prefer_micro)
            denom = b.close * pv
            if denom <= 0.0:
                self._prev_b1_q_base[r] = 0.0
                self._prev_c1_q_base[r] = 0.0
                continue
            self._prev_b1_q_base[r] = equity * self._b1_u_base.get(r, 0.0) * sigma_target_ann / denom
            u_c1 = self._c1_u_ewma[r].value or 0.0
            ne_c1 = self._c1_neff_map.get(r, 4.0)
            self._prev_c1_q_base[r] = equity * (u_c1 / ne_c1) * sigma_target_ann / denom

    def effective_direction(self, root: str) -> float:
        """Equivalent dimensionless direction in [-1, 1] for edge-cost gating, telemetry, and twins."""
        if self.variant == "B1":
            return max(-1.0, min(1.0, self.b1_weights.get(root, 0.0)))
        if self.variant == "C1":
            return max(-1.0, min(1.0, self._c1_d_smooth.get(root, 0.0)))
        # B1+C1
        d_b1 = self.b1_weights.get(root, 0.0)
        d_c1 = self._c1_d_smooth.get(root, 0.0)
        return max(-1.0, min(1.0, self.rp_div_mult * (self.rp_weight_b1 * d_b1 + self.rp_weight_c1 * d_c1)))

    def root_signal(
        self,
        root: str,
        *,
        equity: float,
        price: float,
        point_value: float,
        sigma_target_ann: float,
        scale: float,
        non_positive_price: bool,
    ) -> RedesignRootSignal:
        """Compute scaled continuous vol-target contracts and gating metadata for ``root``."""
        if non_positive_price or price <= 0.0 or point_value <= 0.0 or equity <= 0.0 or scale <= 0.0:
            return RedesignRootSignal(
                raw_vt_signed=0.0,
                d_eff=0.0,
                n_eff_used=self._c1_neff_map.get(root, self._b1_neff_rebal),
                use_continuous_band=self.variant in ("C1", "B1+C1"),
                band_width=C1_NO_TRADE_BAND if self.variant in ("C1", "B1+C1") else 0.25,
                allow_increase_today=True if self.variant != "B1" else self.is_b1_rebalance_day,
            )

        denom = price * point_value
        q_b1 = equity * self._b1_u_base.get(root, 0.0) * sigma_target_ann * scale / denom
        u_c1 = self._c1_u_ewma[root].value or 0.0
        ne_c1 = self._c1_neff_map.get(root, 4.0)
        q_c1 = equity * (u_c1 / ne_c1) * sigma_target_ann * scale / denom

        if self.variant == "B1":
            return RedesignRootSignal(
                raw_vt_signed=q_b1,
                d_eff=self.effective_direction(root),
                n_eff_used=self._b1_neff_rebal,
                use_continuous_band=False,
                band_width=0.25,
                allow_increase_today=self.is_b1_rebalance_day,
            )
        if self.variant == "C1":
            return RedesignRootSignal(
                raw_vt_signed=q_c1,
                d_eff=self.effective_direction(root),
                n_eff_used=ne_c1,
                use_continuous_band=True,
                band_width=C1_NO_TRADE_BAND,
                allow_increase_today=True,
            )
        # B1+C1: causal inverse-vol risk-parity combination of the two continuous sleeve target books
        q_comb = self.rp_div_mult * (self.rp_weight_b1 * q_b1 + self.rp_weight_c1 * q_c1)
        return RedesignRootSignal(
            raw_vt_signed=q_comb,
            d_eff=self.effective_direction(root),
            n_eff_used=ne_c1,
            use_continuous_band=True,
            band_width=C1_NO_TRADE_BAND,
            allow_increase_today=True,
        )

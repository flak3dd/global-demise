"""Capital-tier optimizer for integer-lot live futures execution.

Replaces fake fractional sizing in live mode:
- Computes the exact minimum equity required to unlock 1 integer lot per root
  under vol-target, stop-loss, gap-risk, and initial-margin constraints.
- Reports which markets unlock at standard capital tiers ($25k, $50k, $100k, $250k).
- Prioritizes highest-conviction roots when integer lot and margin constraints bind.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from macrosentiment.core.sizing_c import target_contracts_detailed

STANDARD_CAPITAL_TIERS: tuple[float, ...] = (25_000.0, 50_000.0, 100_000.0, 250_000.0)


@dataclass(frozen=True)
class RootCandidate:
    root: str
    exec_symbol: str
    direction: float
    price: float
    point_value: float
    sigma_target_ann: float
    sigma_fc_ann: float
    n_eff: float
    stop_atr: float
    k_stop: float
    daily_atr: float
    risk_frac: float
    margin_per_contract: float
    conviction: float | None = None
    m_fear_c: float = 1.0
    m_regime: float = 1.0
    m_cb: float = 1.0
    m_corr: float = 1.0
    m_event: float = 1.0
    max_gap_loss_frac: float = 0.02
    gap_sigma: float = 3.0

    @property
    def rank_score(self) -> float:
        return abs(self.conviction) if self.conviction is not None else abs(self.direction)


@dataclass(frozen=True)
class RootTierInfo:
    root: str
    exec_symbol: str
    min_equity_one_lot: float | None
    margin_per_contract: float
    unlocked_at_tiers: dict[int, bool]
    conviction: float
    allocated_contracts: int
    binding_constraint: str


@dataclass(frozen=True)
class CapitalTierPlan:
    equity: float
    margin_available: float
    margin_used: float
    allocations: dict[str, int]
    roots: list[RootTierInfo]
    tier_unlocks: dict[int, list[str]]


def exact_min_equity_for_one_lot(c: RootCandidate) -> float | None:
    """Exact minimum account equity (USD) required to hold 1 integer contract of ``c``."""
    d_abs = abs(c.direction)
    if d_abs <= 0.0 or not math.isfinite(d_abs):
        return None
    scale = c.m_fear_c * c.m_regime * c.m_cb * c.m_corr * c.m_event
    risk_scale = c.m_regime * c.m_cb * c.m_corr * c.m_event
    if scale <= 0.0 or risk_scale <= 0.0:
        return None
    if c.price <= 0.0 or c.point_value <= 0.0 or c.sigma_target_ann <= 0.0 or c.sigma_fc_ann <= 0.0 or c.n_eff <= 0.0:
        return None

    eq_vt = (c.price * c.point_value * c.n_eff) / (d_abs * (c.sigma_target_ann / c.sigma_fc_ann) * scale)
    eq_stop = (
        (c.stop_atr * c.k_stop * c.point_value) / (c.risk_frac * risk_scale)
        if c.risk_frac > 0.0 and c.stop_atr > 0.0 and c.k_stop > 0.0
        else 0.0
    )
    eq_gap = (
        (c.gap_sigma * c.daily_atr * c.point_value) / (c.max_gap_loss_frac * risk_scale)
        if c.max_gap_loss_frac > 0.0 and c.daily_atr > 0.0 and c.gap_sigma > 0.0
        else 0.0
    )
    eq_margin = max(0.0, c.margin_per_contract)
    req = max(eq_vt, eq_stop, eq_gap, eq_margin)
    return round(req, 2) if math.isfinite(req) else None


def optimize_capital_tiers(
    *,
    equity: float,
    margin_available: float,
    candidates: list[RootCandidate],
    tiers: tuple[float, ...] = STANDARD_CAPITAL_TIERS,
) -> CapitalTierPlan:
    """Allocate integer contracts prioritizing highest-conviction roots when constraints bind."""
    ranked = sorted(candidates, key=lambda c: (-c.rank_score, -abs(c.direction), c.root))
    remaining_margin = max(0.0, float(margin_available))
    margin_used = 0.0
    allocations: dict[str, int] = {}
    root_infos: list[RootTierInfo] = []
    tier_unlocks: dict[int, list[str]] = {int(t): [] for t in tiers}

    for c in ranked:
        min_eq = exact_min_equity_for_one_lot(c)
        unlocked = {int(t): (min_eq is not None and min_eq <= t) for t in tiers}
        for t_int, is_ok in unlocked.items():
            if is_ok:
                tier_unlocks[t_int].append(c.root)

        whole_u, _, binding = target_contracts_detailed(
            equity=equity,
            direction=c.direction,
            sigma_target_ann=c.sigma_target_ann,
            sigma_fc_ann=c.sigma_fc_ann,
            price=c.price,
            point_value=c.point_value,
            n_eff=c.n_eff,
            stop_atr=c.stop_atr,
            k_stop=c.k_stop,
            daily_atr=c.daily_atr,
            risk_frac=c.risk_frac,
            margin_per_contract=c.margin_per_contract,
            margin_available=remaining_margin,
            m_fear_c=c.m_fear_c,
            m_regime=c.m_regime,
            m_cb=c.m_cb,
            m_corr=c.m_corr,
            m_event=c.m_event,
            max_gap_loss_frac=c.max_gap_loss_frac,
            gap_sigma=c.gap_sigma,
            lot_step=None,
        )
        qty_int = int(whole_u)
        allocations[c.root] = qty_int
        if qty_int != 0:
            used = abs(qty_int) * c.margin_per_contract
            remaining_margin = max(0.0, remaining_margin - used)
            margin_used += used

        root_infos.append(
            RootTierInfo(
                root=c.root,
                exec_symbol=c.exec_symbol,
                min_equity_one_lot=min_eq,
                margin_per_contract=c.margin_per_contract,
                unlocked_at_tiers=unlocked,
                conviction=round(c.rank_score, 4),
                allocated_contracts=qty_int,
                binding_constraint=binding,
            )
        )

    return CapitalTierPlan(
        equity=round(equity, 2),
        margin_available=round(remaining_margin, 2),
        margin_used=round(margin_used, 2),
        allocations=allocations,
        roots=root_infos,
        tier_unlocks=tier_unlocks,
    )

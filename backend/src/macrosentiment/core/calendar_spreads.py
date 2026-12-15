"""Pre-registered Option D (D1a / D1b) atomic physical-commodity calendar-spread engine.

Frozen specification: ``docs/PREREGISTRATION_D1_SPREADS.md`` (commit ``96a6518``).

Key invariants:
* Universe restricted upfront to the 6 physical storage-constrained roots (CL, NG, HG, ZC, ZS, ZW);
  GC and SI are excluded on economic grounds (financial carry, 52-54x lower spread vol).
* Full-size CME contracts (CL $1,000/pt, NG $10,000/pt, HG $25,000/pt, ZC/ZS/ZW $50/pt) with
  conservative CME ICS spread costs ($4.50/side = $9.00/RT + 1-2 tick slippage) and 25% spread margin.
* Strictly causal t-1 spread volatility/median estimators; signals evaluated at settlement close t
  and executed at exact same-pair (near, far) OPEN on session t+1 (mandatory --next-open).
* Roll hygiene: uses (c2, c3) inside c1's roll window and forces pre-roll exit before FND/LTD.
"""

from __future__ import annotations

import math
import statistics
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal

from macrosentiment.core.commodity import (
    SPECS,
    ContractSpec,
    cycle_contracts,
    in_roll_window,
)
from macrosentiment.core.features import Ewma

SpreadArm = Literal["D1a", "D1b", "D1a+D1b"]
SPREAD_ARMS: tuple[str, ...] = ("D1a", "D1b", "D1a+D1b")

# Frozen Option D constants (docs/PREREGISTRATION_D1_SPREADS.md)
PHYSICAL_SPREAD_ROOTS: tuple[str, ...] = ("CL", "NG", "HG", "ZC", "ZS", "ZW")
D1A_CHANNELS: frozenset[str] = frozenset({"GEOPOLITICAL", "SUPPLY_DISRUPTION", "POLICY_OPEC"})
D1B_Z_THRESHOLD: float = 1.75
D1B_LOOKBACK_DAYS: int = 5
D1B_MEDIAN_WINDOW: int = 60
SPREAD_ATR_HALFLIFE: float = 14.0
SPREAD_VOL_WINDOW: int = 20
SPREAD_MIN_OBS: int = 10
SPREAD_RISK_FRAC: float = 0.005  # 0.50% of equity per trade
SPREAD_STOP_ATR: float = 2.5
SPREAD_TARGET_ATR: float = 3.5
SPREAD_HORIZON_DAYS: int = 15
SPREAD_COMM_PER_SIDE_USD: float = 4.50  # 2 full CME legs x $2.25/leg = $9.00 round-turn
SPREAD_MARGIN_FRAC_OF_OUTRIGHT: float = 0.25  # 75% SPAN intra-commodity offset
SPREAD_PORTFOLIO_MARGIN_CAP: float = 0.40
SPREAD_MAX_LOTS_PER_ROOT: int = 10
SPREAD_ROLL_BUFFER_BDAYS: int = 5
# Mandatory tail-gap safety invariant (prevents calm-ATR short-spread convexity blowups like Abqaiq HO / Aug-2020 SI)
SPREAD_MAX_GAP_LOSS_FRAC: float = 0.02  # max 2.0% equity loss on an extreme single-session spread shock
SPREAD_TAIL_ATR_MULT: float = 12.0  # floor shock = 12x calm spread ATR
SPREAD_OUTRIGHT_GAP_FRAC: float = 0.015  # outright-anchored shock = 1.5% of front outright price


ContractYM = tuple[int, int]
SpreadPair = tuple[ContractYM, ContractYM]


def active_prompt_spread_pair(
    spec: ContractSpec,
    d: date,
    hol: frozenset[date],
    *,
    buffer_bdays: int = SPREAD_ROLL_BUFFER_BDAYS,
) -> tuple[SpreadPair, ContractYM]:
    """Return ``((near, far), c1)`` for ``spec`` on date ``d``.

    Outside ``c1``'s roll window trades ``(c1, c2)``; inside the roll window rolls cleanly to ``(c2, c3)``.
    """
    c1, c2, c3 = cycle_contracts(spec, d, count=3, buffer_bdays=buffer_bdays, hol=hol)
    if in_roll_window(spec, d, hol=hol):
        return (c2, c3), c1
    return (c1, c2), c1


def is_same_crop_year(root: str, near: ContractYM, far: ContractYM) -> bool:
    """Return True if ``near`` and ``far`` belong to the same US crop marketing year (non-grains always True)."""
    if root == "ZC":
        # Corn crop year runs Sep (U=9) / Dec (Z=12) -> Jul (N=7); old-to-new bridge is N -> U/Z.
        def _cy_zc(ym: ContractYM) -> int:
            return ym[0] + (1 if ym[1] >= 9 else 0)

        return _cy_zc(near) == _cy_zc(far)
    if root == "ZS":
        # Soybeans crop year runs Nov (X=11) -> Sep (U=9) / Aug (Q=8); old-to-new bridge is N -> X.
        def _cy_zs(ym: ContractYM) -> int:
            return ym[0] + (1 if ym[1] >= 11 else 0)

        return _cy_zs(near) == _cy_zs(far)
    if root == "ZW":
        # Wheat crop year runs Jul (N=7) -> May (K=5); old-to-new bridge is K -> N.
        def _cy_zw(ym: ContractYM) -> int:
            return ym[0] + (1 if ym[1] >= 7 else 0)

        return _cy_zw(near) == _cy_zw(far)
    return True


def spread_margin_per_contract(spec: ContractSpec, *, stressed: bool = False) -> float:
    """Conservative CME intra-commodity spread initial margin (25% of full outright; 1.5x when stressed)."""
    base = float(spec.initial_margin) * SPREAD_MARGIN_FRAC_OF_OUTRIGHT
    return base * (1.5 if stressed else 1.0)


def spread_tail_gap_cap_lots(
    *,
    equity: float,
    spread_atr: float,
    spec: ContractSpec,
    m_cb: float = 1.0,
    outright_price: float | None = None,
    max_hist_shock_pts: float | None = None,
    max_gap_loss_frac: float = SPREAD_MAX_GAP_LOSS_FRAC,
    tail_atr_mult: float = SPREAD_TAIL_ATR_MULT,
    outright_gap_frac: float = SPREAD_OUTRIGHT_GAP_FRAC,
) -> int:
    """Hard tail-gap contract ceiling anchored to extreme spread shocks and outright price, not calm ATR alone.

    Prevents short-front-spread convexity blowups (e.g., Abqaiq energy spikes or precious-metal EFP squeezes)
    where calm 14d spread ATR understates single-session gap risk by 10-25x.
    """
    if equity <= 0.0 or not math.isfinite(equity) or m_cb <= 0.0 or spread_atr <= 0.0 or not math.isfinite(spread_atr):
        return 0
    outright_shock = (
        abs(float(outright_price)) * outright_gap_frac
        if (outright_price is not None and math.isfinite(outright_price) and outright_price > 0.0)
        else 0.0
    )
    hist_shock = (
        abs(float(max_hist_shock_pts))
        if (max_hist_shock_pts is not None and math.isfinite(max_hist_shock_pts) and max_hist_shock_pts > 0.0)
        else 0.0
    )
    tail_gap_pts = max(tail_atr_mult * spread_atr, outright_shock, hist_shock, 4.0 * spec.tick)
    gap_risk_per_spread = tail_gap_pts * float(spec.point_value)
    if gap_risk_per_spread <= 0.0 or not math.isfinite(gap_risk_per_spread):
        return 0
    return max(0, math.floor((equity * max_gap_loss_frac * m_cb) / gap_risk_per_spread))


def size_spread_contracts(
    *,
    equity: float,
    spread_atr: float,
    spec: ContractSpec,
    margin_available: float,
    m_cb: float = 1.0,
    stressed: bool = False,
    risk_frac: float = SPREAD_RISK_FRAC,
    k_stop: float = SPREAD_STOP_ATR,
    max_lots: int = SPREAD_MAX_LOTS_PER_ROOT,
    outright_price: float | None = None,
    max_hist_shock_pts: float | None = None,
    max_gap_loss_frac: float = SPREAD_MAX_GAP_LOSS_FRAC,
) -> tuple[int, str]:
    """Return ``(whole_spread_lots, binding_reason)`` for a full-size CME calendar spread (stop, tail-gap & margin)."""
    if equity <= 0.0 or not math.isfinite(equity) or m_cb <= 0.0:
        return 0, "breaker_halted"
    if spread_atr <= 0.0 or not math.isfinite(spread_atr):
        return 0, "invalid_inputs"
    if margin_available <= 0.0 or not math.isfinite(margin_available):
        return 0, "margin_exhausted"

    stop_dist = max(k_stop * spread_atr, 4.0 * spec.tick)
    risk_per_spread = stop_dist * spec.point_value
    if risk_per_spread <= 0.0:
        return 0, "invalid_inputs"

    risk_budget = equity * risk_frac * m_cb
    stop_lots = math.floor(risk_budget / risk_per_spread)
    gap_lots = spread_tail_gap_cap_lots(
        equity=equity,
        spread_atr=spread_atr,
        spec=spec,
        m_cb=m_cb,
        outright_price=outright_price,
        max_hist_shock_pts=max_hist_shock_pts,
        max_gap_loss_frac=max_gap_loss_frac,
    )
    mpc = spread_margin_per_contract(spec, stressed=stressed)
    margin_lots = math.floor(margin_available / max(mpc, 1.0))

    raw_min = min(stop_lots, gap_lots, margin_lots, max_lots)
    if raw_min <= 0:
        if margin_lots <= 0:
            return 0, "margin_cap"
        if gap_lots <= 0 and stop_lots > 0:
            return 0, "tail_gap_cap"
        return 0, "lot_rounding"
    if raw_min == max_lots and max_lots < min(stop_lots, gap_lots, margin_lots):
        return raw_min, "max_lots_cap"
    if raw_min == margin_lots and margin_lots < min(stop_lots, gap_lots):
        return raw_min, "margin_cap"
    if raw_min == gap_lots and gap_lots < stop_lots:
        return raw_min, "tail_gap_cap"
    return raw_min, "stop_risk_budget"


class CausalSpreadStats:
    """Strictly causal (t-1) per-root same-pair spread volatility, ATR, and 60d median tracker."""

    def __init__(self) -> None:
        self._abs_ewma = Ewma(SPREAD_ATR_HALFLIFE)
        self._deltas: deque[float] = deque(maxlen=SPREAD_VOL_WINDOW)
        self._levels: deque[float] = deque(maxlen=D1B_MEDIAN_WINDOW)
        self._obs: int = 0

    @property
    def ready(self) -> bool:
        return self._obs >= SPREAD_MIN_OBS and self._abs_ewma.value is not None

    @property
    def atr(self) -> float | None:
        if not self.ready or self._abs_ewma.value is None:
            return None
        return float(self._abs_ewma.value)

    @property
    def std_20(self) -> float | None:
        if len(self._deltas) < SPREAD_MIN_OBS:
            return None
        vals = list(self._deltas)
        mean = sum(vals) / len(vals)
        var = sum((x - mean) ** 2 for x in vals) / max(1, len(vals) - 1)
        return math.sqrt(max(var, 0.0))

    @property
    def median_60(self) -> float | None:
        if len(self._levels) < SPREAD_MIN_OBS:
            return None
        return float(statistics.median(self._levels))

    def push(self, *, spread_level: float, same_pair_delta: float | None) -> None:
        """Record settlement observation strictly AFTER evaluating day-t signals (for t+1)."""
        if math.isfinite(spread_level):
            self._levels.append(spread_level)
        if same_pair_delta is not None and math.isfinite(same_pair_delta):
            self._deltas.append(same_pair_delta)
            self._abs_ewma.update(abs(same_pair_delta))
            self._obs += 1


@dataclass(frozen=True)
class SpreadNewsEvent:
    root: str
    tier1_count: int
    non_tier1_count: int
    channels: tuple[str, ...]
    sample_headline: str = ""

    @property
    def triggered(self) -> bool:
        return self.tier1_count >= 1 or self.non_tier1_count >= 2


@dataclass
class PendingSpreadEntry:
    root: str
    near: ContractYM
    far: ContractYM
    trigger: str  # "D1a" | "D1b" | "D1a+D1b"
    signal_date: date
    spread_atr: float
    stressed: bool
    z_dsp5: float
    headline: str = ""


@dataclass
class OpenSpreadPosition:
    root: str
    near: ContractYM
    far: ContractYM
    trigger: str
    entry_date: date
    qty: int
    raw_entry_open: float
    entry_slip_pts: float
    entry_spread: float  # raw_entry_open + entry_slip_pts
    entry_comm_usd: float
    entry_spread_atr: float
    mark_spread: float
    margin_usd: float
    days_held: int = 0
    pending_exit_reason: str | None = None
    pending_exit_stressed: bool = False

    def unrealized_pnl(self) -> float:
        pv = SPECS[self.root].point_value
        return (self.mark_spread - self.entry_spread) * pv * self.qty


@dataclass(frozen=True)
class ClosedSpreadTrade:
    root: str
    near: str
    far: str
    same_crop_year: bool
    trigger: str
    entry_date: str
    exit_date: str
    exit_reason: str
    qty: int
    days_held: int
    raw_entry_open: float
    raw_exit_open: float
    gross_pnl_usd: float
    slippage_usd: float
    commission_usd: float
    net_pnl_usd: float
    headline: str = ""


def evaluate_d1a_trigger(
    news_event: SpreadNewsEvent | None,
    *,
    same_pair_delta_1d: float | None,
) -> bool:
    """Frozen D1a rule: corroborated/tier-1 conflict or supply-shock news + positive 1d front-spread widening."""
    if news_event is None or not news_event.triggered:
        return False
    if same_pair_delta_1d is None or not math.isfinite(same_pair_delta_1d):
        return False
    return same_pair_delta_1d > 0.0


def evaluate_d1b_trigger(
    *,
    spread_level: float,
    same_pair_delta_5d: float | None,
    spread_std_20_prev: float | None,
    median_60_prev: float | None,
    tick: float,
    z_threshold: float = D1B_Z_THRESHOLD,
) -> tuple[bool, float]:
    """Frozen D1b rule: same-pair 5d spread widening z >= 1.75 AND (backwardated OR above 60d median)."""
    if same_pair_delta_5d is None or spread_std_20_prev is None or not math.isfinite(spread_level):
        return False, 0.0
    denom = max(spread_std_20_prev * math.sqrt(float(D1B_LOOKBACK_DAYS)), 2.0 * tick)
    z = same_pair_delta_5d / denom
    if not math.isfinite(z) or z < z_threshold:
        return False, round(z, 3) if math.isfinite(z) else 0.0
    not_deep_glut = (spread_level > 0.0) or (median_60_prev is not None and spread_level > median_60_prev)
    return bool(not_deep_glut), round(z, 3)


def format_pair_leg(spec: ContractSpec, ym: ContractYM) -> str:
    from macrosentiment.core.commodity import contract_code

    return contract_code(spec, ym[0], ym[1])


def sum_net_pnl(trades: Sequence[ClosedSpreadTrade]) -> float:
    return sum(t.net_pnl_usd for t in trades)

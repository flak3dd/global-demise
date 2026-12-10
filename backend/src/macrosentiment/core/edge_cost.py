"""Pre-trade edge-vs-cost meter and automatic friction suppression gate.

Computes expected gross edge minus round-trip execution friction before every direction-book rebalance
and tactical entry:
* ``margin_model == "cme"``: broker/clearing commission + regime-dependent slippage ticks.
* ``margin_model == "cfd"``: OTC variable bid-ask spread (widened by regime) + regime slippage ticks +
  expected overnight dealer swap/financing drag over the holding horizon (0 on dated futures CFDs).

Safety invariant:
* Only **risk-increasing** actions (``OPEN``, ``ADD``, the risk-increasing leg of a ``FLIP``, and tactical
  entries ``H1``/``H3``) can be suppressed when expected edge fails to clear execution friction.
* **Risk-reducing** actions (exits to flat, partial reductions, overlay trims, disaster stops, margin calls,
  contract rolls, operator flatten/kill) are NEVER suppressed by this gate.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

from macrosentiment.broker.futures_paper import SLIPPAGE_TICKS, fee_per_contract
from macrosentiment.core.commodity import ContractSpec
from macrosentiment.core.regime import Regime

# Prior assumptions (deterministic, transparent, conservative):
# * Direction book (H5 carry + H6 trend): documented commodity CTA carry/trend annualised gross IR ≈ 0.45,
#   evaluated over a 21-trading-day (~1-month) average holding horizon scaled by signal conviction |D_c|.
# * Tactical entries (H1/H3): expected R-multiple = tactical_edge_prob * (1 + target_r) above break-even
#   win rate 1 / (1 + target_r), evaluated on the candidate's stop distance (k_stop * stop_atr).
DEFAULT_DIRECTION_IR_ANN = 0.45
DEFAULT_DIRECTION_HORIZON_DAYS = 21.0
DEFAULT_TACTICAL_HORIZON_DAYS = 5.0
DEFAULT_TACTICAL_EDGE_PROB = 0.08
DEFAULT_MIN_EDGE_TO_COST_RATIO = 1.0

# OTC CFD bid-ask spread widening multipliers across volatility regimes (full spread = calm_bps × mult).
CFD_SPREAD_REGIME_MULT: dict[Regime, float] = {
    Regime.CALM: 1.0,
    Regime.EUPHORIA: 1.25,
    Regime.ANXIETY: 2.25,
    Regime.PANIC: 4.5,
}


def cfd_spread_bps(spec: ContractSpec, regime: Regime) -> float:
    """Full OTC CFD bid-ask spread in basis points for ``spec`` in ``regime``."""
    return spec.cfd_spread_bps_calm * CFD_SPREAD_REGIME_MULT.get(regime, 1.5)


@dataclass(frozen=True)
class EdgeCostEstimate:
    sleeve: str  # "direction" | "tactical"
    action: str  # "OPEN" | "ADD" | "FLIP" | "REDUCE" | "HOLD"
    root: str
    regime: str
    delta_qty: float
    notional_usd: float
    expected_edge_usd: float
    expected_edge_ticks: float
    expected_edge_bps: float
    commission_usd: float
    commission_ticks: float
    slippage_usd: float
    slippage_ticks: float
    total_cost_usd: float
    total_cost_ticks: float
    total_cost_bps: float
    net_edge_usd: float
    net_edge_ticks: float
    net_edge_bps: float
    edge_to_cost_ratio: float | None
    clears_friction: bool
    suppressed: bool
    reason: str
    margin_model: str = "cme"
    spread_usd: float = 0.0
    spread_ticks: float = 0.0
    financing_usd: float = 0.0
    financing_ticks: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _round_trip_friction(
    spec: ContractSpec,
    qty: float,
    price: float,
    regime: Regime,
    *,
    prefer_micro: bool = True,
    lot_step: float | None = None,
    min_commission: float = 0.0,
    sides: float = 2.0,
    margin_model: str = "cme",
    cfd_dated: bool = False,
    horizon_days: float = DEFAULT_DIRECTION_HORIZON_DAYS,
    financing_markup_ann: float | None = None,
) -> tuple[float, float, float, float, float, float, float, float]:
    """Return ``(comm_usd, comm_ticks, slip_usd, slip_ticks, spread_usd, spread_ticks, fin_usd, fin_ticks)``."""
    abs_q = abs(qty)
    pv = spec.exec_point_value(prefer_micro)
    tick_val = spec.tick * pv
    if abs_q <= 0.0 or tick_val <= 0.0:
        return 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0

    slip_ticks_per_side = SLIPPAGE_TICKS.get(regime, 1.0)
    slip_ticks = sides * slip_ticks_per_side
    slip_usd = slip_ticks * tick_val * abs_q

    if margin_model == "cfd":
        # Spread-based OTC CFD: broker commission is wrapped into the variable bid/ask spread;
        # undated CFDs also pay annualised dealer overnight financing markup over the expected hold.
        notional = abs_q * max(price, 0.0) * pv
        sp_bps = cfd_spread_bps(spec, regime)
        spread_usd = (sp_bps / 10_000.0) * notional * (sides / 2.0)
        spread_ticks = spread_usd / (tick_val * abs_q)
        comm_usd = 0.0
        comm_ticks = 0.0
        if not cfd_dated and sides >= 2.0 and horizon_days > 0.0:
            markup = spec.cfd_financing_markup_ann if financing_markup_ann is None else max(0.0, financing_markup_ann)
            fin_usd = notional * markup * (horizon_days / 252.0)
            fin_ticks = fin_usd / (tick_val * abs_q)
        else:
            fin_usd = 0.0
            fin_ticks = 0.0
        return comm_usd, comm_ticks, slip_usd, slip_ticks, spread_usd, spread_ticks, fin_usd, fin_ticks

    base_comm = abs_q * fee_per_contract(spec, prefer_micro)
    per_side_comm = max(base_comm, min_commission) if lot_step else base_comm
    comm_usd = sides * per_side_comm
    comm_ticks = comm_usd / (tick_val * abs_q)
    return comm_usd, comm_ticks, slip_usd, slip_ticks, 0.0, 0.0, 0.0, 0.0


def estimate_direction_edge_cost(
    *,
    spec: ContractSpec,
    regime: Regime,
    price: float,
    vol_fc_ann: float,
    direction: float,
    cur_qty: float,
    target_qty: float,
    prefer_micro: bool = True,
    lot_step: float | None = None,
    min_commission: float = 0.0,
    expected_ir_ann: float = DEFAULT_DIRECTION_IR_ANN,
    horizon_days: float = DEFAULT_DIRECTION_HORIZON_DAYS,
    min_edge_ratio: float = DEFAULT_MIN_EDGE_TO_COST_RATIO,
    gate_enabled: bool = True,
    margin_model: str = "cme",
    cfd_dated: bool = False,
    financing_markup_ann: float | None = None,
) -> EdgeCostEstimate:
    """Estimate pre-trade expected edge vs execution friction for a direction-book rebalance."""
    pv = spec.exec_point_value(prefer_micro)
    delta = target_qty - cur_qty
    risk_increasing = False

    if abs(delta) <= 1e-12:
        action = "HOLD"
        # Evaluate a reference unit (current size or 1 exec lot / min lot) so the meter is always informative.
        eval_qty = abs(cur_qty) if abs(cur_qty) > 0 else (max(abs(target_qty), 0.1 if lot_step else 1.0))
        sides = 2.0
    elif cur_qty == 0 and target_qty != 0:
        action = "OPEN"
        risk_increasing = True
        eval_qty = abs(target_qty)
        sides = 2.0
    elif target_qty == 0 and cur_qty != 0:
        action = "REDUCE"
        eval_qty = abs(cur_qty)
        sides = 1.0
    elif (cur_qty > 0) != (target_qty > 0):
        action = "FLIP"
        risk_increasing = True
        # Closing the old leg is de-risking; gate evaluates opening the new leg against round-trip friction.
        eval_qty = abs(target_qty)
        sides = 2.0
    elif abs(target_qty) > abs(cur_qty):
        action = "ADD"
        risk_increasing = True
        eval_qty = abs(delta)
        sides = 2.0
    else:
        action = "REDUCE"
        eval_qty = abs(delta)
        sides = 1.0

    px = max(price, 0.0) if math.isfinite(price) else 0.0
    notional = eval_qty * px * pv
    comm_usd, comm_ticks, slip_usd, slip_ticks, spread_usd, spread_ticks, fin_usd, fin_ticks = _round_trip_friction(
        spec,
        eval_qty,
        px,
        regime,
        prefer_micro=prefer_micro,
        lot_step=lot_step,
        min_commission=min_commission,
        sides=sides,
        margin_model=margin_model,
        cfd_dated=cfd_dated,
        horizon_days=horizon_days,
        financing_markup_ann=financing_markup_ann,
    )
    total_cost_usd = comm_usd + slip_usd + spread_usd + fin_usd
    total_cost_ticks = comm_ticks + slip_ticks + spread_ticks + fin_ticks
    total_cost_bps = (total_cost_usd / notional * 10_000.0) if notional > 0.0 else 0.0

    d_abs = abs(direction) if math.isfinite(direction) else 0.0
    sigma = max(vol_fc_ann, 0.05) if math.isfinite(vol_fc_ann) else 0.20
    edge_frac = d_abs * expected_ir_ann * sigma * (horizon_days / 252.0)
    edge_pts = px * edge_frac
    edge_ticks = (edge_pts / spec.tick) if spec.tick > 0 else 0.0
    edge_usd = edge_pts * pv * eval_qty
    edge_bps = edge_frac * 10_000.0

    net_usd = edge_usd - total_cost_usd
    net_ticks = edge_ticks - total_cost_ticks
    net_bps = edge_bps - total_cost_bps
    ratio = (edge_usd / total_cost_usd) if total_cost_usd > 1e-12 else None
    clears = bool(net_usd > 0.0 and (ratio is None or ratio >= min_edge_ratio))
    suppressed = bool(gate_enabled and risk_increasing and not clears)

    if action == "REDUCE":
        reason = "de_risk_exempt"
    elif action == "HOLD":
        reason = "at_target" if clears else "at_target_below_friction"
    elif suppressed:
        reason = (
            f"suppressed ({margin_model}): net edge {net_ticks:+.2f} ticks (${net_usd:+.2f}) "
            f"< friction {total_cost_ticks:.2f} ticks (${total_cost_usd:.2f})"
        )
    else:
        reason = "clears_friction"

    return EdgeCostEstimate(
        sleeve="direction",
        action=action,
        root=spec.root,
        regime=regime.value,
        delta_qty=round(delta, 6),
        notional_usd=round(notional, 2),
        expected_edge_usd=round(edge_usd, 4),
        expected_edge_ticks=round(edge_ticks, 3),
        expected_edge_bps=round(edge_bps, 2),
        commission_usd=round(comm_usd, 4),
        commission_ticks=round(comm_ticks, 3),
        slippage_usd=round(slip_usd, 4),
        slippage_ticks=round(slip_ticks, 3),
        total_cost_usd=round(total_cost_usd, 4),
        total_cost_ticks=round(total_cost_ticks, 3),
        total_cost_bps=round(total_cost_bps, 2),
        net_edge_usd=round(net_usd, 4),
        net_edge_ticks=round(net_ticks, 3),
        net_edge_bps=round(net_bps, 2),
        edge_to_cost_ratio=round(ratio, 3) if ratio is not None else None,
        clears_friction=clears,
        suppressed=suppressed,
        reason=reason,
        margin_model=margin_model,
        spread_usd=round(spread_usd, 4),
        spread_ticks=round(spread_ticks, 3),
        financing_usd=round(fin_usd, 4),
        financing_ticks=round(fin_ticks, 3),
    )


def estimate_tactical_edge_cost(
    *,
    spec: ContractSpec,
    regime: Regime,
    price: float,
    qty: float,
    stop_atr: float,
    k_stop: float,
    target_r: float,
    prefer_micro: bool = True,
    lot_step: float | None = None,
    min_commission: float = 0.0,
    tactical_edge_prob: float = DEFAULT_TACTICAL_EDGE_PROB,
    min_edge_ratio: float = DEFAULT_MIN_EDGE_TO_COST_RATIO,
    gate_enabled: bool = True,
    margin_model: str = "cme",
    cfd_dated: bool = False,
    horizon_days: float = DEFAULT_TACTICAL_HORIZON_DAYS,
    financing_markup_ann: float | None = None,
) -> EdgeCostEstimate:
    """Estimate pre-trade expected edge vs execution friction for a tactical (H1/H3) entry."""
    pv = spec.exec_point_value(prefer_micro)
    abs_q = abs(qty)
    px = max(price, 0.0) if math.isfinite(price) else 0.0
    notional = abs_q * px * pv
    comm_usd, comm_ticks, slip_usd, slip_ticks, spread_usd, spread_ticks, fin_usd, fin_ticks = _round_trip_friction(
        spec,
        abs_q,
        px,
        regime,
        prefer_micro=prefer_micro,
        lot_step=lot_step,
        min_commission=min_commission,
        sides=2.0,
        margin_model=margin_model,
        cfd_dated=cfd_dated,
        horizon_days=horizon_days,
        financing_markup_ann=financing_markup_ann,
    )
    total_cost_usd = comm_usd + slip_usd + spread_usd + fin_usd
    total_cost_ticks = comm_ticks + slip_ticks + spread_ticks + fin_ticks
    total_cost_bps = (total_cost_usd / notional * 10_000.0) if notional > 0.0 else 0.0

    r_pts = max(0.0, k_stop * stop_atr) if (math.isfinite(k_stop) and math.isfinite(stop_atr)) else 0.0
    ev_r = max(0.0, tactical_edge_prob * (1.0 + max(target_r, 0.0)))
    edge_pts = ev_r * r_pts
    edge_ticks = (edge_pts / spec.tick) if spec.tick > 0 else 0.0
    edge_usd = edge_pts * pv * abs_q
    edge_bps = (edge_usd / notional * 10_000.0) if notional > 0.0 else 0.0

    net_usd = edge_usd - total_cost_usd
    net_ticks = edge_ticks - total_cost_ticks
    net_bps = edge_bps - total_cost_bps
    ratio = (edge_usd / total_cost_usd) if total_cost_usd > 1e-12 else None
    clears = bool(net_usd > 0.0 and (ratio is None or ratio >= min_edge_ratio))
    suppressed = bool(gate_enabled and not clears)

    reason = (
        f"suppressed ({margin_model}): tactical net edge {net_ticks:+.2f} ticks (${net_usd:+.2f}) "
        f"< friction {total_cost_ticks:.2f} ticks (${total_cost_usd:.2f})"
        if suppressed
        else "clears_friction"
    )

    return EdgeCostEstimate(
        sleeve="tactical",
        action="OPEN",
        root=spec.root,
        regime=regime.value,
        delta_qty=round(qty, 6),
        notional_usd=round(notional, 2),
        expected_edge_usd=round(edge_usd, 4),
        expected_edge_ticks=round(edge_ticks, 3),
        expected_edge_bps=round(edge_bps, 2),
        commission_usd=round(comm_usd, 4),
        commission_ticks=round(comm_ticks, 3),
        slippage_usd=round(slip_usd, 4),
        slippage_ticks=round(slip_ticks, 3),
        total_cost_usd=round(total_cost_usd, 4),
        total_cost_ticks=round(total_cost_ticks, 3),
        total_cost_bps=round(total_cost_bps, 2),
        net_edge_usd=round(net_usd, 4),
        net_edge_ticks=round(net_ticks, 3),
        net_edge_bps=round(net_bps, 2),
        edge_to_cost_ratio=round(ratio, 3) if ratio is not None else None,
        clears_friction=clears,
        suppressed=suppressed,
        reason=reason,
        margin_model=margin_model,
        spread_usd=round(spread_usd, 4),
        spread_ticks=round(spread_ticks, 3),
        financing_usd=round(fin_usd, 4),
        financing_ticks=round(fin_ticks, 3),
    )

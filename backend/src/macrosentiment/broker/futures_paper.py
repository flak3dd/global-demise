"""CME/CBOT futures paper broker, margin ledger, calendar-spread roll engine, and §11.1 parallel twins."""

from __future__ import annotations

import math
from collections.abc import Callable, Collection
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from macrosentiment.config import (
    DEFAULT_CFD_MIN_MCO_BUFFER,
    DEFAULT_CFD_PORTFOLIO_LEVERAGE_CAP,
    DEFAULT_FEAR_FLOOR,
    DEFAULT_FEAR_KAPPA,
    DEFAULT_MIN_TRADE_NOTIONAL,
    PILOT_STARTING_EQUITY,
    STRATEGY_PROFILES,
    StrategyProfile,
    max_gross_leverage,
)
from macrosentiment.core.commodity import SPECS, ContractSpec, round_to_tick
from macrosentiment.core.regime import Regime
from macrosentiment.core.risk import REGIME_MULTIPLIER, floor_to_step
from macrosentiment.core.sizing_c import (
    apply_timing,
    grain_gap_sigma,
    m_fear,
    target_contracts,
    target_contracts_detailed,
)

SLIPPAGE_TICKS: dict[Regime, float] = {
    Regime.CALM: 0.5,
    Regime.EUPHORIA: 0.5,
    Regime.ANXIETY: 1.5,
    Regime.PANIC: 3.0,
}

# OTC CFD bid-ask spread widening multipliers across volatility regimes (full spread = calm_bps * mult).
CFD_SPREAD_REGIME_MULT: dict[Regime, float] = {
    Regime.CALM: 1.0,
    Regime.EUPHORIA: 1.25,
    Regime.ANXIETY: 2.25,
    Regime.PANIC: 4.5,
}


def cfd_spread_bps(spec: ContractSpec, regime: Regime) -> float:
    """Full OTC CFD bid-ask spread in basis points for ``spec`` in ``regime``."""
    return spec.cfd_spread_bps_calm * CFD_SPREAD_REGIME_MULT.get(regime, 1.5)


def fee_per_contract(spec: ContractSpec, prefer_micro: bool = True) -> float:
    """Per-side commission + CME clearing fee in USD."""
    is_micro = bool(prefer_micro and spec.micro is not None)
    return 0.85 if is_micro else 2.25


def _qty(x: Any) -> float:
    """Snapshot quantity: an int when whole (whole-lot mode stays int-typed), else the float."""
    f = float(x)
    return int(f) if f.is_integer() else f


def stressed_margin(
    spec: ContractSpec,
    regime: Regime,
    prefer_micro: bool = True,
    price: float | None = None,
    margin_model: str = "cme",
) -> float:
    """Initial margin per contract.

    In ``"cfd"`` mode (with a positive ``price``), applies the CFD margin schedule directly:
    5% (20:1) for Gold and 10% (10:1) for all other commodities.
    In ``"cme"`` mode (or without a price), uses the exchange schedule stressed x1.5 in Anxiety/Panic (§7.1).
    """
    if margin_model == "cfd" and price is not None and math.isfinite(price) and price > 0.0:
        return spec.margin_for_price(price, prefer_micro, margin_model="cfd")
    base = spec.exec_margin(prefer_micro)
    mult = 1.5 if regime in (Regime.ANXIETY, Regime.PANIC) else 1.0
    return base * mult


@dataclass
class FuturesPosition:
    id: str
    root: str
    exec_symbol: str
    contract: str
    sleeve: str  # "direction" | "tactical"
    hypothesis: str  # "H5+H6" | "H1" | "H3"
    lock_key: str
    qty: float  # signed contracts (whole lots, or multiples of the lot step in fractional mode; never 0 while open)
    point_value: float
    entry_price: float
    mark_price: float
    entry_ts: datetime
    stop_price: float  # broker-resident disaster stop (direction) or OCO stop (tactical)
    stop_atr: float
    k_stop: float
    target_price: float | None = None
    trail_atr: float | None = None
    trail_active: bool = False
    horizon_ts: datetime | None = None
    cluster_id: str | None = None
    limit_locked: bool = False
    pre_trim_qty: float = 0  # direction-book baseline before active (profile-driven) overlay cuts
    trimmed_qty: float = 0  # cumulative contracts trimmed by H2a / H2a-S / H4a

    @property
    def side(self) -> str:
        return "LONG" if self.qty > 0 else "SHORT"

    @property
    def notional_usd(self) -> float:
        return abs(self.qty) * max(self.mark_price, 0.0) * self.point_value

    @property
    def unrealized_pnl(self) -> float:
        return (self.mark_price - self.entry_price) * self.qty * self.point_value

    @property
    def open_stop_risk_usd(self) -> float:
        dist = (
            max(0.0, self.mark_price - self.stop_price) if self.qty > 0 else max(0.0, self.stop_price - self.mark_price)
        )
        return abs(self.qty) * dist * self.point_value


@dataclass(frozen=True)
class FuturesFill:
    ts: datetime
    root: str
    exec_symbol: str
    contract: str
    sleeve: str
    hypothesis: str
    qty: float  # signed delta contracts filled
    price: float
    commission: float
    slippage_pts: float
    realized_pnl: float
    reason: str


@dataclass(frozen=True)
class ClosedFuturesTrade:
    id: str
    root: str
    exec_symbol: str
    contract: str
    sleeve: str
    hypothesis: str
    side: str
    qty: float
    entry_ts: datetime
    exit_ts: datetime
    entry_price: float
    exit_price: float
    gross_pnl: float
    fees: float
    net_pnl: float
    exit_reason: str


@dataclass(frozen=True)
class RollRecord:
    ts: datetime
    root: str
    exec_symbol: str
    from_contract: str
    to_contract: str
    qty: float
    state: str  # ROLL_PENDING -> NEAR_CLOSED -> FAR_OPENED -> BRACKET_REPEGGED
    near_exit_price: float
    far_entry_price: float
    realized_pnl: float
    roll_cost_usd: float


class FuturesPaperBroker:
    """Roll-aware, margin-enforced CME/CBOT futures paper broker (spec v3.2 §7–§9)."""

    def __init__(
        self,
        starting_equity: float = PILOT_STARTING_EQUITY,
        prefer_micro: bool = True,
        tbill_rate: float = 0.0425,
        tactical_reserve_frac: float = 0.10,
        max_margin_frac: float = 0.40,
        dir_k_stop: float = 3.0,
        trail_atr_mult: float = 1.5,
        lot_step: float | None = None,
        min_trade_notional: float = DEFAULT_MIN_TRADE_NOTIONAL,
        min_commission: float = 0.0,
        margin_model: str = "cme",
        roll_cost_mult: float = 1.0,
        cfd_dated: bool = False,
    ) -> None:
        # Fractional-contract mode (``lot_step`` set): quantities are multiples of ``lot_step``; fills below
        # ``min_trade_notional`` USD are skipped (exits to flat always go through); commission is the per-contract
        # fee × |qty| with a ``min_commission`` floor per fill. ``lot_step=None`` ⇒ whole lots, exactly as before.
        self.lot_step = lot_step
        self.margin_model = margin_model
        self.cfd_dated = bool(cfd_dated)
        self.roll_cost_mult = max(0.0, float(roll_cost_mult))
        self.min_trade_notional = min_trade_notional if lot_step else 0.0
        self.min_commission = min_commission if lot_step else 0.0
        self.dir_k_stop = dir_k_stop  # strategy profile: direction-book disaster stop in daily ATRs
        self.trail_atr_mult = trail_atr_mult  # strategy profile: tactical trailing-stop distance
        self.starting_equity = starting_equity
        self.cash = starting_equity
        self.prefer_micro = prefer_micro
        self.tbill_rate = tbill_rate
        self.tactical_reserve_frac = tactical_reserve_frac
        self.max_margin_frac = max_margin_frac

        self.positions: dict[str, FuturesPosition] = {}  # key: f"{sleeve}:{root}"
        self.fills: list[FuturesFill] = []
        self.closed_trades: list[ClosedFuturesTrade] = []
        self.rolls: list[RollRecord] = []
        self._seq = 0
        self.cumulative_fees = 0.0
        self.cumulative_roll_costs = 0.0
        self.cumulative_tbill_interest = 0.0
        self.cumulative_cfd_financing = 0.0

    # ---- Equity & Margin Accounting --------------------------------------------------------

    def equity(self) -> float:
        return self.cash + sum(p.unrealized_pnl for p in self.positions.values())

    def gross_notional(self) -> float:
        return sum(p.notional_usd for p in self.positions.values())

    @property
    def fractional(self) -> bool:
        return bool(self.lot_step)

    def quantize(self, qty: float) -> float:
        """Whole lots (truncated toward 0) or, in fractional mode, multiples of the lot step."""
        if self.lot_step:
            return floor_to_step(qty, self.lot_step)
        return int(qty)

    def commission(self, spec: ContractSpec, qty: float) -> float:
        """Per-contract fee × |qty|; fractional fills pay at least ``min_commission``."""
        if qty == 0:
            return 0.0
        if self.margin_model == "cfd":
            # OTC CFD: commission is wrapped into the variable bid/ask spread charged in ``_exec_price``.
            return 0.0
        base = abs(qty) * fee_per_contract(spec, self.prefer_micro)
        return max(base, self.min_commission) if self.lot_step else base

    def below_min_trade(self, spec: ContractSpec, delta: float, ref_price: float, reducing: bool = False) -> bool:
        """True when a fractional-mode fill of ``delta`` contracts is under the minimum notional.

        ``reducing=True`` (a cut toward zero produced by a risk-reducing path — an overlay trim, a stop-driven
        exit) bypasses the USD filter: refusing a *de-risking* fill to save commission inverts the intent of the
        threshold. Quantity rounding is still enforced by the caller, so a trim that rounds to 0 lots is still
        skipped per spec §7.1.
        """
        if not self.lot_step or self.min_trade_notional <= 0.0 or reducing:
            return False
        pv = spec.exec_point_value(self.prefer_micro)
        return abs(delta) * max(ref_price, 0.0) * pv < self.min_trade_notional

    def direction_position(self, root: str) -> float:
        pos = self.positions.get(f"direction:{root}")
        return pos.qty if pos is not None else 0

    def initial_margin_used(self, regimes: dict[str, Regime]) -> float:
        total = 0.0
        for pos in self.positions.values():
            spec = SPECS[pos.root]
            reg = regimes.get(pos.root, Regime.CALM)
            total += abs(pos.qty) * stressed_margin(
                spec, reg, self.prefer_micro, price=pos.mark_price, margin_model=self.margin_model
            )
        return total

    def direction_margin_used(self, regimes: dict[str, Regime], exclude_root: str | None = None) -> float:
        total = 0.0
        for pos in self.positions.values():
            if pos.sleeve != "direction" or pos.root == exclude_root:
                continue
            spec = SPECS[pos.root]
            reg = regimes.get(pos.root, Regime.CALM)
            total += abs(pos.qty) * stressed_margin(
                spec, reg, self.prefer_micro, price=pos.mark_price, margin_model=self.margin_model
            )
        return total

    def tactical_margin_used(self, regimes: dict[str, Regime]) -> float:
        total = 0.0
        for pos in self.positions.values():
            if pos.sleeve != "tactical":
                continue
            spec = SPECS[pos.root]
            reg = regimes.get(pos.root, Regime.CALM)
            total += abs(pos.qty) * stressed_margin(
                spec, reg, self.prefer_micro, price=pos.mark_price, margin_model=self.margin_model
            )
        return total

    def tactical_reserve_usd(self) -> float:
        return max(0.0, self.tactical_reserve_frac * self.equity())

    def margin_free_for_book(self, regimes: dict[str, Regime], exclude_root: str | None = None) -> float:
        eq = self.equity()
        cap = self.max_margin_frac * eq - self.tactical_reserve_frac * eq
        return max(0.0, cap - self.direction_margin_used(regimes, exclude_root=exclude_root))

    def margin_free_for_tactical(self, regimes: dict[str, Regime]) -> float:
        return max(0.0, self.tactical_reserve_usd() - self.tactical_margin_used(regimes))

    def excess_margin(self, regimes: dict[str, Regime]) -> float:
        return self.equity() - self.initial_margin_used(regimes)

    def tactical_open_risk(self) -> float:
        return sum(p.open_stop_risk_usd for p in self.positions.values() if p.sleeve == "tactical")

    def accrue_daily_tbill(self, regimes: dict[str, Regime] | None = None) -> float:
        """Credit 1 trading day of T-bill yield on *unencumbered* cash collateral (§8 item 8).

        CFD collateral earns nothing (``margin_model="cfd"``). When ``regimes`` is given, cash that backs initial
        margin is excluded; ``regimes=None`` keeps the legacy "whole cash balance" behaviour.
        """
        if self.margin_model == "cfd" or self.cash <= 0.0:
            return 0.0
        base = self.cash
        if regimes is not None:
            base = max(0.0, self.cash - self.initial_margin_used(regimes))
        if base <= 0.0:
            return 0.0
        interest = base * (self.tbill_rate / 252.0)
        self.cash += interest
        self.cumulative_tbill_interest += interest
        return interest

    def accrue_daily_cfd_financing(self) -> float:
        """Debit one day of dealer overnight financing markup on open undated-CFD notional."""
        if self.margin_model != "cfd" or self.cfd_dated:
            return 0.0
        total = 0.0
        for pos in self.positions.values():
            spec = SPECS[pos.root]
            notional = abs(pos.qty) * max(pos.mark_price, 0.0) * pos.point_value
            total += notional * spec.cfd_financing_markup_ann / 252.0
        if total > 0.0:
            self.cash -= total
            self.cumulative_cfd_financing += total
        return total

    # ---- Execution Helpers -----------------------------------------------------------------

    def _exec_price(self, spec: ContractSpec, ref_price: float, side_qty: float, regime: Regime) -> tuple[float, float]:
        slip_ticks = SLIPPAGE_TICKS.get(regime, 1.0)
        slip_pts = slip_ticks * spec.tick * (1.0 if side_qty > 0 else -1.0)
        if self.margin_model == "cfd" and math.isfinite(ref_price) and ref_price > 0.0:
            # Pay half the regime-scaled OTC bid/ask spread on every fill (CFD has no exchange commission).
            half_spread = 0.5 * (cfd_spread_bps(spec, regime) / 10_000.0) * abs(ref_price)
            slip_pts += half_spread * (1.0 if side_qty > 0 else -1.0)
        px = round_to_tick(ref_price + slip_pts, spec.tick)
        return px, abs(slip_pts)

    def _disaster_stop(
        self, spec: ContractSpec, ref_price: float, qty: float, atr_1d: float, k_stop: float = 3.0
    ) -> float:
        dist = k_stop * max(atr_1d, spec.tick * 4.0)
        raw = ref_price - dist if qty > 0 else ref_price + dist
        return round_to_tick(raw, spec.tick)

    # ---- Marking, Protective Stops, Limit-Lock Shadow Price & Margin Call ------------------

    def on_bar_mark_and_stops(
        self,
        *,
        ts: datetime,
        root: str,
        contract: str,
        open_px: float,
        high_px: float,
        low_px: float,
        close_px: float,
        regime: Regime,
        limit_locked: bool = False,
        retracted_clusters: set[str] | None = None,
        conflicted_episodes: set[str] | None = None,
        live_exit: Callable[[str, float, float], float] | None = None,
    ) -> tuple[list[FuturesFill], int]:
        """Mark open positions for ``root`` and trigger stops/targets/horizons/invalidations.

        ``live_exit(key, signed_delta, ref_price) -> filled_lots`` routes SOFTWARE-triggered tactical exits (time
        horizon, cluster retraction, panic-kind conflict) to the live broker first; the local position is only
        closed when the broker fully filled the exit. Broker-resident stops / targets are never re-routed.

        Returns ``(fills, closed_trades_count_for_probation)``.
        """
        spec = SPECS[root]
        out_fills: list[FuturesFill] = []
        closed_for_probation = 0

        for key in (f"direction:{root}", f"tactical:{root}"):
            pos = self.positions.get(key)
            if pos is None or pos.contract != contract:
                continue

            pos.limit_locked = limit_locked
            if limit_locked and spec.daily_limit is not None:
                # §7.3 Shadow price: 1 extra limit move against position; NO stop fills while locked
                adverse = -spec.daily_limit if pos.qty > 0 else spec.daily_limit
                pos.mark_price = close_px + adverse
                continue

            pos.mark_price = close_px
            exit_reason: str | None = None
            raw_exit_px: float | None = None

            # 1. Gap-through or intrabar protective stop (§8 item 7)
            if pos.qty > 0 and low_px <= pos.stop_price:
                raw_exit_px = open_px if open_px < pos.stop_price else pos.stop_price
                exit_reason = "disaster_stop" if pos.sleeve == "direction" else "stop_loss"
            elif pos.qty < 0 and high_px >= pos.stop_price:
                raw_exit_px = open_px if open_px > pos.stop_price else pos.stop_price
                exit_reason = "disaster_stop" if pos.sleeve == "direction" else "stop_loss"

            # 2. Tactical target / trailing stop / horizon / cluster retraction / panic conflict
            if exit_reason is None and pos.sleeve == "tactical":
                hit_tp = pos.target_price is not None and (
                    (pos.qty > 0 and high_px >= pos.target_price) or (pos.qty < 0 and low_px <= pos.target_price)
                )
                if hit_tp and pos.target_price is not None:
                    raw_exit_px = pos.target_price
                    exit_reason = "profit_target_2R"

                if exit_reason is None and pos.horizon_ts is not None and ts >= pos.horizon_ts:
                    raw_exit_px = close_px
                    exit_reason = "time_horizon_exit"

                if (
                    exit_reason is None
                    and pos.cluster_id is not None
                    and retracted_clusters
                    and pos.cluster_id in retracted_clusters
                ):
                    raw_exit_px = close_px
                    exit_reason = "cluster_retracted"

                if (
                    exit_reason is None
                    and pos.hypothesis == "H1"
                    and conflicted_episodes
                    and pos.lock_key in conflicted_episodes
                ):
                    raw_exit_px = close_px
                    exit_reason = "panic_kind_conflict"

                # Ratchet +1R trailing stop if still open
                if exit_reason is None and pos.trail_atr:
                    one_r = pos.k_stop * pos.stop_atr
                    if pos.qty > 0 and high_px - pos.entry_price >= one_r:
                        pos.trail_active = True
                        new_stop = round_to_tick(high_px - pos.trail_atr, spec.tick)
                        pos.stop_price = max(pos.stop_price, new_stop)
                    elif pos.qty < 0 and pos.entry_price - low_px >= one_r:
                        pos.trail_active = True
                        new_stop = round_to_tick(low_px + pos.trail_atr, spec.tick)
                        pos.stop_price = min(pos.stop_price, new_stop)

            if exit_reason is not None and raw_exit_px is not None:
                if live_exit is not None and exit_reason in (
                    "time_horizon_exit",
                    "cluster_retracted",
                    "panic_kind_conflict",
                ):
                    filled = live_exit(key, -pos.qty, raw_exit_px)
                    if filled + 1e-9 < abs(pos.qty):
                        continue  # broker did not confirm the exit: keep local == broker, retry next bar
                fill = self._close_position(key, ts, raw_exit_px, regime, exit_reason)
                if fill is not None:
                    out_fills.append(fill)
                    closed_for_probation += 1

        return out_fills, closed_for_probation

    def _close_position(
        self, key: str, ts: datetime, ref_price: float, regime: Regime, reason: str
    ) -> FuturesFill | None:
        pos = self.positions.pop(key, None)
        if pos is None:
            return None
        spec = SPECS[pos.root]
        delta_qty = -pos.qty
        fill_px, slip_pts = self._exec_price(spec, ref_price, delta_qty, regime)
        comm = self.commission(spec, delta_qty)
        gross = (fill_px - pos.entry_price) * pos.qty * pos.point_value
        net = gross - comm
        self.cash += net
        self.cumulative_fees += comm

        fill = FuturesFill(
            ts=ts,
            root=pos.root,
            exec_symbol=pos.exec_symbol,
            contract=pos.contract,
            sleeve=pos.sleeve,
            hypothesis=pos.hypothesis,
            qty=delta_qty,
            price=fill_px,
            commission=comm,
            slippage_pts=slip_pts,
            realized_pnl=net,
            reason=reason,
        )
        self.fills.append(fill)
        self.closed_trades.append(
            ClosedFuturesTrade(
                id=pos.id,
                root=pos.root,
                exec_symbol=pos.exec_symbol,
                contract=pos.contract,
                sleeve=pos.sleeve,
                hypothesis=pos.hypothesis,
                side=pos.side,
                qty=abs(pos.qty),
                entry_ts=pos.entry_ts,
                exit_ts=ts,
                entry_price=pos.entry_price,
                exit_price=fill_px,
                gross_pnl=gross,
                fees=comm,
                net_pnl=net,
                exit_reason=reason,
            )
        )
        return fill

    # ---- Calendar-Spread Contract Roll (§8 item 3, §9.2) -----------------------------------

    def execute_calendar_roll(
        self,
        *,
        ts: datetime,
        root: str,
        to_contract: str,
        near_price: float,
        far_price: float,
        atr_1d: float,
    ) -> RollRecord | None:
        """Roll direction-book position via exchange calendar spread (0 probation trade count)."""
        key = f"direction:{root}"
        pos = self.positions.get(key)
        if pos is None or pos.contract == to_contract:
            return None
        spec = SPECS[root]
        from_contract = pos.contract
        qty = pos.qty

        # Half-spread roll cost of 0.5 tick per leg + fees on both legs (scaled by roll_cost_mult for stress tests)
        rc_mult = self.roll_cost_mult
        leg_slip = 0.5 * spec.tick * rc_mult * (1.0 if qty < 0 else -1.0)
        near_exit = round_to_tick(near_price + leg_slip, spec.tick)
        far_entry = round_to_tick(far_price - leg_slip, spec.tick)
        comm = 2.0 * self.commission(spec, qty) * rc_mult
        spread_slip_usd = abs(qty) * spec.tick * rc_mult * pos.point_value
        gross_near = (near_exit - pos.entry_price) * qty * pos.point_value
        net_near = gross_near - comm
        self.cash += net_near
        self.cumulative_fees += comm
        self.cumulative_roll_costs += comm + spread_slip_usd

        pos.contract = to_contract
        pos.entry_price = far_entry
        pos.mark_price = far_entry
        pos.stop_price = self._disaster_stop(spec, far_entry, qty, atr_1d, k_stop=self.dir_k_stop)

        rec = RollRecord(
            ts=ts,
            root=root,
            exec_symbol=pos.exec_symbol,
            from_contract=from_contract,
            to_contract=to_contract,
            qty=qty,
            state="BRACKET_REPEGGED",
            near_exit_price=near_exit,
            far_entry_price=far_entry,
            realized_pnl=net_near,
            roll_cost_usd=comm + spread_slip_usd,
        )
        self.rolls.append(rec)
        self.fills.append(
            FuturesFill(
                ts=ts,
                root=root,
                exec_symbol=pos.exec_symbol,
                contract=to_contract,
                sleeve="direction",
                hypothesis="ROLL",
                qty=qty,
                price=far_entry,
                commission=comm,
                slippage_pts=spec.tick,
                realized_pnl=net_near,
                reason=f"calendar_roll {from_contract}->{to_contract}",
            )
        )
        return rec

    # ---- Daily Direction-Book Rebalance (H5 + H6) & Profile-Driven Overlay Trims ----------

    def rebalance_direction_book(
        self,
        *,
        ts: datetime,
        root: str,
        contract: str,
        target_qty: float,
        ref_price: float,
        atr_1d: float,
        regime: Regime,
        limit_locked: bool = False,
        reason: str = "daily_rebalance",
        bypass_min_trade: bool = False,
    ) -> tuple[FuturesFill | None, int]:
        """Rebalance direction sleeve to ``target_qty``; returns ``(fill, closed_trades_count)``."""
        if limit_locked:
            return None, 0
        spec = SPECS[root]
        key = f"direction:{root}"
        pos = self.positions.get(key)
        cur_qty = pos.qty if pos is not None else 0
        if self.lot_step:
            target_qty = self.quantize(target_qty)
            same_side = pos is not None and target_qty != 0 and (pos.qty > 0) == (target_qty > 0)
            # Only explicit de-risking paths (overlay/pre-event trims, stops, breaker cuts) bypass the USD
            # dust filter; routine daily same-side partial resizes (both adds and tiny shrinks) respect
            # `min_trade_notional` so fractional tiers do not bleed commission on daily micro-wiggles.
            # Full exits (`target_qty == 0`) and flips always execute regardless of notional.
            if same_side and self.below_min_trade(spec, target_qty - cur_qty, ref_price, reducing=bypass_min_trade):
                target_qty = cur_qty  # resize too small to be worth a fill; exits/flips always go through
            elif target_qty != 0 and not same_side and self.below_min_trade(spec, target_qty, ref_price):
                if pos is None:
                    return None, 0  # opening fill below the minimum notional
                target_qty = 0  # flip into a below-minimum position ⇒ just close
        if target_qty == cur_qty:
            if pos is not None:
                pos.stop_price = self._disaster_stop(spec, ref_price, pos.qty, atr_1d, k_stop=self.dir_k_stop)
            return None, 0

        if target_qty == 0:
            fill = self._close_position(key, ts, ref_price, regime, reason)
            return fill, (1 if fill is not None else 0)

        # Sign flip: close existing side first, then open new side cleanly
        closed_cnt = 0
        if pos is not None and (pos.qty > 0) != (target_qty > 0):
            self._close_position(key, ts, ref_price, regime, f"{reason}_flip_close")
            pos = None
            cur_qty = 0
            closed_cnt = 1

        delta = target_qty - cur_qty
        if self.lot_step:
            delta = round(delta, 9)
        fill_px, slip_pts = self._exec_price(spec, ref_price, delta, regime)
        comm = self.commission(spec, delta)
        realized = -comm

        if pos is None:
            self._seq += 1
            exec_sym = spec.exec_symbol(self.prefer_micro)
            pv = spec.exec_point_value(self.prefer_micro)
            self.cash -= comm
            self.cumulative_fees += comm
            self.positions[key] = FuturesPosition(
                id=f"dir-{root}-{self._seq}",
                root=root,
                exec_symbol=exec_sym,
                contract=contract,
                sleeve="direction",
                hypothesis="H5+H6",
                lock_key=f"{root}:direction",
                qty=target_qty,
                point_value=pv,
                entry_price=fill_px,
                mark_price=ref_price,
                entry_ts=ts,
                stop_price=self._disaster_stop(spec, fill_px, target_qty, atr_1d, k_stop=self.dir_k_stop),
                stop_atr=atr_1d,
                k_stop=self.dir_k_stop,
                pre_trim_qty=target_qty,
                trimmed_qty=0,
            )
        elif abs(target_qty) > abs(pos.qty):
            # Adding to same-direction position -> weighted average entry price
            old_abs, add_abs = abs(pos.qty), abs(delta)
            pos.entry_price = (pos.entry_price * old_abs + fill_px * add_abs) / (old_abs + add_abs)
            pos.qty = target_qty
            pos.mark_price = ref_price
            pos.pre_trim_qty = target_qty
            pos.stop_price = self._disaster_stop(spec, ref_price, target_qty, atr_1d, k_stop=self.dir_k_stop)
            self.cash -= comm
            self.cumulative_fees += comm
        else:
            # Partial reduction (`reduce_only`) -> realizes proportional P&L and counts for PROBATION
            closed_units = abs(delta)
            side_sgn = 1.0 if pos.qty > 0 else -1.0
            gross = (fill_px - pos.entry_price) * side_sgn * closed_units * pos.point_value
            realized = gross - comm
            self.cash += realized
            self.cumulative_fees += comm
            pos.qty = target_qty
            pos.mark_price = ref_price
            pos.stop_price = self._disaster_stop(spec, ref_price, target_qty, atr_1d, k_stop=self.dir_k_stop)
            closed_cnt += 1

        fill = FuturesFill(
            ts=ts,
            root=root,
            exec_symbol=spec.exec_symbol(self.prefer_micro),
            contract=contract,
            sleeve="direction",
            hypothesis="H5+H6",
            qty=delta,
            price=fill_px,
            commission=comm,
            slippage_pts=slip_pts,
            realized_pnl=realized,
            reason=reason,
        )
        self.fills.append(fill)
        return fill, closed_cnt

    def apply_overlay_trim(
        self,
        *,
        ts: datetime,
        root: str,
        hypothesis: str,
        ref_price: float,
        atr_1d: float,
        regime: Regime,
        frac: float = STRATEGY_PROFILES["balanced"].trim_frac,
        max_cum: float = STRATEGY_PROFILES["balanced"].trim_max_cum,
        max_cut: float | None = None,
    ) -> tuple[FuturesFill | None, str]:
        """§5.1: Cut ``frac`` of pre-trim direction-book position (truncated, ``max_cum`` cumulative cap).

        ``max_cut`` (live routing) caps the local cut at what the broker actually filled."""
        key = f"direction:{root}"
        pos = self.positions.get(key)
        cut, status = self.compute_overlay_trim_cut(root=root, ref_price=ref_price, frac=frac, max_cum=max_cum)
        if pos is None or cut <= 0:
            return None, status
        if max_cut is not None:
            cut = min(cut, float(max_cut))
            if cut <= 0:
                return None, "below_min_trim"
        base_abs = max(abs(pos.pre_trim_qty), abs(pos.qty))
        pos.pre_trim_qty = base_abs if pos.qty > 0 else -base_abs

        sgn = 1 if pos.qty > 0 else -1
        new_qty = round(pos.qty - sgn * cut, 9) if self.lot_step else pos.qty - sgn * cut
        pct_tag = int(round(frac * 100))
        fill, _ = self.rebalance_direction_book(
            ts=ts,
            root=root,
            contract=pos.contract,
            target_qty=new_qty,
            ref_price=ref_price,
            atr_1d=atr_1d,
            regime=regime,
            reason=f"{hypothesis}_trim_{pct_tag}pct",
            bypass_min_trade=True,
        )
        if pos.root and f"direction:{root}" in self.positions:
            tp = self.positions[f"direction:{root}"]
            tp.trimmed_qty = round(tp.trimmed_qty + sgn * cut, 9) if self.lot_step else tp.trimmed_qty + sgn * cut
        return fill, "filled"

    def compute_overlay_trim_cut(
        self,
        *,
        root: str,
        ref_price: float,
        frac: float = STRATEGY_PROFILES["balanced"].trim_frac,
        max_cum: float = STRATEGY_PROFILES["balanced"].trim_max_cum,
    ) -> tuple[float, str]:
        """Pure preview of an overlay trim: ``(cut_units, status)`` (``cut_units == 0`` when no trim is possible)."""
        pos = self.positions.get(f"direction:{root}")
        if pos is None or pos.qty == 0:
            return 0.0, "no_direction_position"
        if pos.limit_locked:
            return 0.0, "limit_locked"
        base_abs = max(abs(pos.pre_trim_qty), abs(pos.qty))
        if self.lot_step:
            step_units = floor_to_step(base_abs * frac, self.lot_step)
            max_trim_units = floor_to_step(base_abs * max_cum, self.lot_step)
            remaining_cap = max(0.0, round(max_trim_units - abs(pos.trimmed_qty), 9))
            cut = floor_to_step(min(step_units, remaining_cap, abs(pos.qty)), self.lot_step)
            spec = SPECS[root]
            if cut > 0 and self.below_min_trade(spec, cut, ref_price, reducing=True):
                return 0.0, "below_min_trim"
        else:
            step_units = math.floor(base_abs * frac)
            max_trim_units = math.floor(base_abs * max_cum)
            remaining_cap = max(0, max_trim_units - abs(pos.trimmed_qty))
            cut = min(step_units, remaining_cap, abs(pos.qty))
        if cut <= 0:
            return 0.0, "below_min_trim" if step_units == 0 else "cum_trim_cap"
        return float(cut), "ok"

    def apply_pre_event_trim(
        self,
        *,
        ts: datetime,
        root: str,
        event_label: str,
        ref_price: float,
        atr_1d: float,
        regime: Regime,
        keep_mult: float = 0.50,
        max_gap_loss_frac: float = 0.02,
        max_reduce: float | None = None,
    ) -> tuple[FuturesFill | None, str]:
        """§8.3 Pre-event existing-position trim ahead of Tier-A releases (EIA/WASDE/OPEC/FOMC/NFP).

        NFP is Tier A only for GC/SI (Tier B, sizing-only, for every other root).

        Halving *new* size via ``m_event=0.5`` does not shrink *existing* overnight gap exposure.
        This reduce-only control trims any open direction-book position down to the tighter of:
          1. ``keep_mult * |qty|`` (default 50% of current position), and
          2. the gap-safe contract ceiling ``equity * max_gap_loss_frac / (gap_sigma * atr_1d * pv)``
             (using at least 2x daily limit for CBOT grains so positions cannot get trapped in limit locks).
        Always exempt from ``min_trade_notional`` and ``edge_cost`` gates.
        """
        key = f"direction:{root}"
        pos = self.positions.get(key)
        target_qty, status = self.compute_pre_event_trim_target(
            root=root,
            ref_price=ref_price,
            atr_1d=atr_1d,
            keep_mult=keep_mult,
            max_gap_loss_frac=max_gap_loss_frac,
        )
        if pos is None or target_qty is None:
            return None, status
        if max_reduce is not None and abs(pos.qty) - abs(target_qty) > float(max_reduce) + 1e-9:
            # Live routing: the broker only filled ``max_reduce`` lots; never reduce the local book further.
            sgn_p = 1.0 if pos.qty > 0 else -1.0
            target_qty = self.quantize(sgn_p * (abs(pos.qty) - float(max_reduce)))
        spec = SPECS[root]
        eff_atr = max(atr_1d, max(abs(ref_price) * 0.015, spec.tick * 10))
        safe_tag = event_label.lower().replace(" ", "_").replace("+", "plus")
        fill, _ = self.rebalance_direction_book(
            ts=ts,
            root=root,
            contract=pos.contract,
            target_qty=target_qty,
            ref_price=ref_price,
            atr_1d=eff_atr,
            regime=regime,
            reason=f"pre_event_trim:{safe_tag}",
            bypass_min_trade=True,
        )
        return fill, "filled" if fill is not None else "no_fill"

    def compute_pre_event_trim_target(
        self,
        *,
        root: str,
        ref_price: float,
        atr_1d: float,
        keep_mult: float = 0.50,
        max_gap_loss_frac: float = 0.02,
    ) -> tuple[float | None, str]:
        """Pure preview of the pre-event trim: ``(target_qty, "ok")`` or ``(None, reason)`` (no state mutation)."""
        key = f"direction:{root}"
        pos = self.positions.get(key)
        if pos is None or pos.qty == 0:
            return None, "no_direction_position"
        if pos.limit_locked:
            return None, "limit_locked"

        spec = SPECS[root]
        pv = spec.exec_point_value(self.prefer_micro)
        eq = max(self.equity(), 1.0)
        eff_atr = max(atr_1d, max(abs(ref_price) * 0.015, spec.tick * 10))
        gap_sig = grain_gap_sigma(spec, eff_atr)
        cur_abs = abs(pos.qty)
        keep_clamped = max(0.0, min(1.0, float(keep_mult)))

        # Gap-safe ceiling under stressed Tier-A jump (using >= 4.0 sigma or grain 2x daily limit)
        pre_event_gap_sig = max(gap_sig, 4.0)
        gap_loss_per_lot = pre_event_gap_sig * eff_atr * pv
        cur_gap_loss = cur_abs * gap_loss_per_lot
        cur_notional = cur_abs * max(abs(ref_price), 0.0) * pv
        # Do not churn tiny fractional dust positions whose stressed pre-event gap loss is already well
        # below half the 2% gap budget (and not a grain with limit-lock risk, and < 20% of equity notional).
        if (
            self.lot_step
            and spec.daily_limit is None
            and cur_gap_loss <= 0.50 * max_gap_loss_frac * eq
            and cur_notional < 0.20 * eq
        ):
            return None, "already_within_pre_event_cap"
        # Whole-lot analogue: a single non-grain contract whose stressed gap loss is well inside the gap budget is not
        # flattened every week (floor(1 * keep_mult) == 0 used to round-trip every 1-lot ahead of each EIA release).
        if (
            not self.lot_step
            and cur_abs <= 1.0
            and spec.daily_limit is None
            and cur_gap_loss <= 0.50 * max_gap_loss_frac * eq
        ):
            return None, "already_within_pre_event_cap"

        raw_gap_safe = (eq * max_gap_loss_frac) / gap_loss_per_lot if gap_loss_per_lot > 0 else cur_abs
        raw_keep = min(cur_abs * keep_clamped, raw_gap_safe)

        if self.lot_step:
            target_abs = floor_to_step(raw_keep, self.lot_step)
        else:
            target_abs = float(math.floor(raw_keep))
            # Whole-lot 1-contract position: if gap risk exceeds the 2% cap or grain has a daily limit,
            # flatten ahead of the Tier-A release rather than carrying un-trimmable asymmetric gap risk.
            if cur_abs >= 1.0 and target_abs >= cur_abs and (
                cur_abs * gap_loss_per_lot > eq * max_gap_loss_frac or spec.daily_limit is not None
            ):
                target_abs = 0.0

        if target_abs >= cur_abs - 1e-9:
            return None, "already_within_pre_event_cap"

        sgn = 1.0 if pos.qty > 0 else -1.0
        target_qty = self.quantize(sgn * target_abs) if target_abs > 0 else (0.0 if self.lot_step else 0)
        return float(target_qty), "ok"

    # ---- Tactical Sleeve Execution (H1 2nd Contract / H3 Playbooks) ------------------------

    def open_tactical(
        self,
        *,
        ts: datetime,
        root: str,
        contract: str,
        hypothesis: str,
        lock_key: str,
        qty: float,
        ref_price: float,
        stop_atr: float,
        k_stop: float,
        target_r: float,
        horizon_ts: datetime,
        regime: Regime,
        cluster_id: str | None = None,
    ) -> FuturesFill | None:
        if self.lot_step:
            qty = self.quantize(qty)
        if qty == 0 or f"tactical:{root}" in self.positions:
            return None
        spec = SPECS[root]
        if self.below_min_trade(spec, qty, ref_price):
            return None
        fill_px, slip_pts = self._exec_price(spec, ref_price, qty, regime)
        comm = self.commission(spec, qty)
        self.cash -= comm
        self.cumulative_fees += comm

        sgn = 1.0 if qty > 0 else -1.0
        stop_dist = k_stop * stop_atr
        stop_px = round_to_tick(fill_px - sgn * stop_dist, spec.tick)
        target_px = round_to_tick(fill_px + sgn * target_r * stop_dist, spec.tick)

        self._seq += 1
        exec_sym = spec.exec_symbol(self.prefer_micro)
        pv = spec.exec_point_value(self.prefer_micro)
        self.positions[f"tactical:{root}"] = FuturesPosition(
            id=f"tac-{root}-{self._seq}",
            root=root,
            exec_symbol=exec_sym,
            contract=contract,
            sleeve="tactical",
            hypothesis=hypothesis,
            lock_key=lock_key,
            qty=qty,
            point_value=pv,
            entry_price=fill_px,
            mark_price=ref_price,
            entry_ts=ts,
            stop_price=stop_px,
            stop_atr=stop_atr,
            k_stop=k_stop,
            target_price=target_px,
            trail_atr=self.trail_atr_mult * stop_atr,
            horizon_ts=horizon_ts,
            cluster_id=cluster_id,
        )
        fill = FuturesFill(
            ts=ts,
            root=root,
            exec_symbol=exec_sym,
            contract=contract,
            sleeve="tactical",
            hypothesis=hypothesis,
            qty=qty,
            price=fill_px,
            commission=comm,
            slippage_pts=slip_pts,
            realized_pnl=-comm,
            reason=f"{hypothesis}_entry",
        )
        self.fills.append(fill)
        return fill

    def enforce_margin_call(
        self,
        ts: datetime,
        prices: dict[str, float],
        regimes: dict[str, Regime],
        live_exit: Callable[[str, float, float], float] | None = None,
    ) -> list[FuturesFill]:
        """§8 item 5: If excess margin < 0, force reduce_only cuts until margin is restored."""
        forced: list[FuturesFill] = []
        while self.positions and self.excess_margin(regimes) < 0.0:
            # Limit-locked positions cannot trade: never "liquidate" them at a phantom price.
            candidates = [k for k, p_ in self.positions.items() if not p_.limit_locked]
            if not candidates:
                break
            # Cut 1 contract from the position consuming the most margin
            worst_key = max(
                candidates,
                key=lambda k: (
                    abs(self.positions[k].qty)
                    * stressed_margin(
                        SPECS[self.positions[k].root],
                        regimes.get(self.positions[k].root, Regime.CALM),
                        self.prefer_micro,
                        price=prices.get(self.positions[k].root, self.positions[k].mark_price),
                        margin_model=self.margin_model,
                    )
                ),
            )
            pos = self.positions[worst_key]
            px = prices.get(pos.root, pos.mark_price)
            reg = regimes.get(pos.root, Regime.PANIC)
            if abs(pos.qty) <= 1 or pos.sleeve == "tactical":
                if live_exit is not None and live_exit(worst_key, -pos.qty, px) + 1e-9 < abs(pos.qty):
                    break  # broker did not confirm the forced exit: never desync the local book
                fill = self._close_position(worst_key, ts, px, reg, "margin_call_liquidation")
                if fill:
                    forced.append(fill)
            else:
                sgn = 1 if pos.qty > 0 else -1
                if live_exit is not None and live_exit(worst_key, -float(sgn), px) < 1.0 - 1e-9:
                    break
                fill, _ = self.rebalance_direction_book(
                    ts=ts,
                    root=pos.root,
                    contract=pos.contract,
                    target_qty=self.quantize(pos.qty - sgn) if self.lot_step else pos.qty - sgn,
                    ref_price=px,
                    atr_1d=pos.stop_atr,
                    regime=reg,
                    reason="margin_call_reduction",
                    bypass_min_trade=True,
                )
                if fill is None:
                    # Forced de-risking must always make progress (e.g. limit-locked or sub-lot cut): liquidate.
                    fill = self._close_position(worst_key, ts, px, reg, "margin_call_liquidation")
                if fill:
                    forced.append(fill)
                else:
                    break
        return forced

    def intervention_stats(self) -> dict[str, Any]:
        """Manual-intervention telemetry (review §4.4).

        ``operator_flatten`` closes are *not* evidence about the strategy: they are the operator overriding it. On
        the pilot 8 of 12 closed trades (67%) were operator flattens, so any attribution that counts them measures
        the operator, not the system. This splits the closed-trade book into operator-driven and system-driven
        exits so the rate can be tracked as a health metric and excluded from strategy attribution.
        """
        operator = [t for t in self.closed_trades if t.exit_reason == "operator_flatten"]
        system = [t for t in self.closed_trades if t.exit_reason != "operator_flatten"]
        total = len(self.closed_trades)
        return {
            "closed_trades": total,
            "operator_flatten": len(operator),
            "system_exits": len(system),
            "intervention_rate": round(len(operator) / total, 4) if total else 0.0,
            "operator_net_pnl": round(math.fsum(t.net_pnl for t in operator), 2),
            "system_net_pnl": round(math.fsum(t.net_pnl for t in system), 2),
        }

    def flatten_all(
        self,
        ts: datetime,
        prices: dict[str, float],
        regimes: dict[str, Regime],
        reason: str,
        exclude_keys: Collection[str] = (),
    ) -> list[FuturesFill]:
        out: list[FuturesFill] = []
        for key in list(self.positions.keys()):
            if key in exclude_keys:
                continue
            pos = self.positions[key]
            px = prices.get(pos.root, pos.mark_price)
            reg = regimes.get(pos.root, Regime.PANIC)
            fill = self._close_position(key, ts, px, reg, reason)
            if fill is not None:
                out.append(fill)
        return out

    def snapshot(self) -> dict[str, Any]:
        return {
            "starting_equity": self.starting_equity,
            "cash": self.cash,
            "prefer_micro": self.prefer_micro,
            "margin_model": self.margin_model,
            "lot_step": self.lot_step,
            "min_trade_notional": self.min_trade_notional,
            "min_commission": self.min_commission,
            "seq": self._seq,
            "cumulative_fees": self.cumulative_fees,
            "cumulative_roll_costs": self.cumulative_roll_costs,
            "cumulative_tbill_interest": self.cumulative_tbill_interest,
            "cumulative_cfd_financing": self.cumulative_cfd_financing,
            "cfd_dated": self.cfd_dated,
            "positions": {
                k: {
                    **asdict(v),
                    "entry_ts": v.entry_ts.isoformat(),
                    "horizon_ts": v.horizon_ts.isoformat() if v.horizon_ts else None,
                }
                for k, v in self.positions.items()
            },
        }

    def restore_state(self, snap: dict[str, Any]) -> int:
        """Overwrite cash, counters and open positions from :meth:`snapshot` data, keeping this broker's runtime
        knobs (margin caps, stop multipliers, lot step). Returns the number of positions restored."""
        restored = type(self).from_snapshot(snap)
        self.cash = restored.cash
        self._seq = max(self._seq, restored._seq)
        self.cumulative_fees = restored.cumulative_fees
        self.cumulative_roll_costs = restored.cumulative_roll_costs
        self.cumulative_tbill_interest = restored.cumulative_tbill_interest
        self.cumulative_cfd_financing = restored.cumulative_cfd_financing
        self.positions = restored.positions
        return len(self.positions)

    @classmethod
    def from_snapshot(cls, snap: dict[str, Any]) -> FuturesPaperBroker:
        b = cls(
            starting_equity=float(snap["starting_equity"]),
            prefer_micro=bool(snap.get("prefer_micro", True)),
            margin_model=str(snap.get("margin_model", "cfd")),
            lot_step=snap.get("lot_step"),
            min_trade_notional=float(snap.get("min_trade_notional", DEFAULT_MIN_TRADE_NOTIONAL)),
            min_commission=float(snap.get("min_commission", 0.0)),
            cfd_dated=bool(snap.get("cfd_dated", False)),
        )
        b.cash = float(snap["cash"])
        b._seq = int(snap.get("seq", 0))
        b.cumulative_fees = float(snap.get("cumulative_fees", 0.0))
        b.cumulative_roll_costs = float(snap.get("cumulative_roll_costs", 0.0))
        b.cumulative_tbill_interest = float(snap.get("cumulative_tbill_interest", 0.0))
        b.cumulative_cfd_financing = float(snap.get("cumulative_cfd_financing", 0.0))
        for k, p in snap.get("positions", {}).items():
            b.positions[k] = FuturesPosition(
                id=p["id"],
                root=p["root"],
                exec_symbol=p["exec_symbol"],
                contract=p["contract"],
                sleeve=p["sleeve"],
                hypothesis=p["hypothesis"],
                lock_key=p["lock_key"],
                qty=_qty(p["qty"]),
                point_value=float(p["point_value"]),
                entry_price=float(p["entry_price"]),
                mark_price=float(p["mark_price"]),
                entry_ts=datetime.fromisoformat(p["entry_ts"]),
                stop_price=float(p["stop_price"]),
                stop_atr=float(p["stop_atr"]),
                k_stop=float(p["k_stop"]),
                target_price=p.get("target_price"),
                trail_atr=p.get("trail_atr"),
                trail_active=bool(p.get("trail_active", False)),
                horizon_ts=datetime.fromisoformat(p["horizon_ts"]) if p.get("horizon_ts") else None,
                cluster_id=p.get("cluster_id"),
                limit_locked=bool(p.get("limit_locked", False)),
                pre_trim_qty=_qty(p.get("pre_trim_qty", p["qty"])),
                trimmed_qty=_qty(p.get("trimmed_qty", 0)),
            )
        return b


# ---- §11.1 Parallel Validation & Ablation Ledgers ------------------------------------------


@dataclass
class ShadowSleeveBook:
    """Lightweight continuous or whole-unit twin ledger marked on identical fills & costs."""

    name: str
    label: str
    cash: float
    fractional: bool = False
    positions: dict[str, float] = field(default_factory=dict)  # root -> signed contracts
    last_prices: dict[str, float] = field(default_factory=dict)
    contracts: dict[str, str] = field(default_factory=dict)
    peak_equity: float = 0.0
    max_drawdown: float = 0.0
    trades: int = 0
    min_delta: float | None = None  # no-trade threshold override (contracts); default 0.02 fractional / 1 whole
    lot_step: float | None = None  # fractional quantity granularity; quantises targets toward zero when set
    # Minimum slippage per fill in ticks (default 0 = regime table only). The realistic-cost shadow sets this so a
    # calm-market fill never assumes better than a full tick of slippage.
    slip_floor_ticks: float = 0.0
    # Realistic OTC CFD simulation flags & telemetry (off for all CME/futures shadow books).
    cfd_mode: bool = False
    cfd_dated: bool = False
    cumulative_swap_cost: float = 0.0
    cumulative_spread_cost: float = 0.0
    mco_liquidations: int = 0
    recent_fills: list[tuple[str, float]] = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        self.peak_equity = self.cash

    def quantize(self, qty: float) -> float:
        """Round a target toward zero to the lot step, when a lot step is configured.

        With ``lot_step`` unset the value is returned unchanged: callers in whole-lot mode already pass whole
        contracts, while fractional-mode books that keep their own granularity (the strategy-profile shadows) must
        not be truncated to integers here.
        """
        if self.lot_step:
            return floor_to_step(qty, self.lot_step)
        return qty

    def mark(self, root: str, contract: str, price: float, prefer_micro: bool = True) -> None:
        spec = SPECS[root]
        pv = spec.exec_point_value(prefer_micro)
        qty = self.positions.get(root, 0.0)
        prev_px = self.last_prices.get(root)
        prev_c = self.contracts.get(root)
        if qty != 0.0 and prev_px is not None and prev_c == contract:
            self.cash += (price - prev_px) * qty * pv
        elif qty != 0.0 and prev_c is not None and prev_c != contract:
            # Calendar roll cost in twin ledger (undated CFDs roll cash-neutrally via daily swap instead)
            if self.cfd_mode:
                if self.cfd_dated:
                    sp_cost = abs(qty) * max(price, 0.0) * pv * (cfd_spread_bps(spec, Regime.CALM) / 10_000.0)
                    self.cash -= sp_cost + abs(qty) * spec.tick * pv
                    self.cumulative_spread_cost += sp_cost
            else:
                self.cash -= abs(qty) * (2.0 * fee_per_contract(spec, prefer_micro) + spec.tick * pv)
        self.last_prices[root] = price
        self.contracts[root] = contract
        self._update_dd()

    def set_target(
        self,
        root: str,
        contract: str,
        target_qty: float,
        price: float,
        regime: Regime,
        prefer_micro: bool = True,
    ) -> None:
        spec = SPECS[root]
        pv = spec.exec_point_value(prefer_micro)
        cur = self.positions.get(root, 0.0)
        target_qty = self.quantize(target_qty)
        delta = target_qty - cur
        thr = self.min_delta if self.min_delta is not None else (0.02 if self.fractional else 1.0)
        closing = self.min_delta is not None and target_qty == 0.0 and cur != 0.0  # explicit threshold: exits go
        if abs(delta) < thr and not closing:
            return
        slip_pts = max(SLIPPAGE_TICKS.get(regime, 1.0), self.slip_floor_ticks) * spec.tick
        if self.cfd_mode:
            # OTC CFD execution: half of regime-widened bid-ask spread + slippage (no separate exchange commission).
            notional = abs(delta) * max(price, 0.0) * pv
            half_spread_cost = 0.5 * (cfd_spread_bps(spec, regime) / 10_000.0) * notional
            cost = half_spread_cost + abs(delta) * slip_pts * pv
            self.cumulative_spread_cost += half_spread_cost
        else:
            cost = abs(delta) * (fee_per_contract(spec, prefer_micro) + slip_pts * pv)
        self.cash -= cost
        self.positions[root] = target_qty
        self.last_prices[root] = price
        self.contracts[root] = contract
        self.trades += 1
        self.recent_fills.append((root, delta))
        self._update_dd()

    def accrue_tbill(self, rate: float) -> None:
        if self.cash > 0.0:
            self.cash += self.cash * (rate / 252.0)
            self._update_dd()

    def accrue_cfd_swap(
        self,
        prices: dict[str, float],
        prefer_micro: bool = True,
        days: float = 1.0,
    ) -> float:
        """Debit daily dealer overnight swap markup on open undated CFD notional (0 for dated CFDs)."""
        if not self.cfd_mode or self.cfd_dated or days <= 0.0:
            return 0.0
        total_debit = 0.0
        for root, qty in self.positions.items():
            if abs(qty) <= 1e-12:
                continue
            px = prices.get(root, self.last_prices.get(root, 0.0))
            if not (math.isfinite(px) and px > 0.0):
                continue
            spec = SPECS[root]
            pv = spec.exec_point_value(prefer_micro)
            total_debit += abs(qty) * px * pv * (spec.cfd_financing_markup_ann * (days / 252.0))
        if total_debit > 0.0:
            self.cash -= total_debit
            self.cumulative_swap_cost += total_debit
            self._update_dd()
        return total_debit

    def cfd_margin_used(self, prices: dict[str, float] | None = None, prefer_micro: bool = True) -> float:
        """Total broker initial margin across open positions under CFD percentage margin."""
        total = 0.0
        px_map = prices or self.last_prices
        for root, qty in self.positions.items():
            if abs(qty) <= 1e-12:
                continue
            px = px_map.get(root, self.last_prices.get(root, 0.0))
            if not (math.isfinite(px) and px > 0.0):
                continue
            total += abs(qty) * SPECS[root].margin_for_price(px, prefer_micro, margin_model="cfd")
        return total

    def enforce_cfd_mco(
        self,
        prices: dict[str, float] | None = None,
        prefer_micro: bool = True,
        closeout_ratio: float = 0.50,
    ) -> bool:
        """Enforce statutory retail CFD Margin Close-Out (50% of initial margin) with Panic liquidation friction."""
        if not self.cfd_mode:
            return False
        px_map = prices or self.last_prices
        margin_used = self.cfd_margin_used(px_map, prefer_micro)
        if margin_used <= 0.0 or self.cash >= closeout_ratio * margin_used:
            return False
        for root, qty in list(self.positions.items()):
            if abs(qty) <= 1e-12:
                continue
            spec = SPECS[root]
            pv = spec.exec_point_value(prefer_micro)
            px = px_map.get(root, self.last_prices.get(root, 0.0))
            notional = abs(qty) * max(px, 0.0) * pv
            half_spread = 0.5 * (cfd_spread_bps(spec, Regime.PANIC) / 10_000.0) * notional
            slip_pts = max(SLIPPAGE_TICKS[Regime.PANIC], self.slip_floor_ticks) * spec.tick
            self.cash -= half_spread + abs(qty) * slip_pts * pv
            self.cumulative_spread_cost += half_spread
            self.positions[root] = 0.0
            self.trades += 1
        if self.cash < 0.0:
            self.cash = 0.0  # Regulated retail CFD negative-balance protection floor
        self.mco_liquidations += 1
        self._update_dd()
        return True

    def _update_dd(self) -> None:
        self.peak_equity = max(self.peak_equity, self.cash)
        if self.peak_equity > 0:
            self.max_drawdown = max(self.max_drawdown, (self.peak_equity - self.cash) / self.peak_equity)


PROFILE_LEDGERS: tuple[str, ...] = ("active", "patient")

# "whole_contract_realistic": shadow ledger that answers "could this account actually trade the strategy?":
# integer contracts only (no fractional fills, no lot-step), full fee schedule, and at least one full tick of
# slippage per fill even in calm regimes (regime table: calm 0.5 / anxiety 1.5 / panic 3.0 ticks).
REALISTIC_SLIP_FLOOR_TICKS = 1.0
REALISTIC_LEDGER_ID = "whole_contract_realistic"

# "cfd_realistic": realistic retail CFD shadow twin — 0% cash T-bill interest, OTC variable bid-ask spreads +
# slippage, 3% p.a. dealer overnight swap markup (undated CFDs), hardened 5x leverage cap & 2x MCO buffer,
# pre-trade CFD edge-vs-cost suppression, and statutory 50% Margin Close-Out forced liquidation.
CFD_REALISTIC_LEDGER_ID = "cfd_realistic"
CFD_MCO_CLOSEOUT_RATIO = 0.50

# Defining book names for the 8 parallel ledgers (Portfolio Book panel). The technical
# parameters each book isolates live in the frontend description line; the label is the name.
PROFILE_LEDGER_TITLES: dict[str, str] = {"active": "The Sprinter", "patient": "The Marathoner"}


def gate_increase(cur: float, target: float, allowed: bool) -> float:
    """When new risk is not ``allowed``, keep reductions/exits but never open, add or flip into new risk."""
    if allowed or target == 0.0:
        return target
    if cur == 0.0:
        return 0.0
    if (target > 0) != (cur > 0):
        return 0.0  # a flip becomes a close
    return target if abs(target) <= abs(cur) else cur


MAX_MANUAL_SHADOW_SLEEVES = 4


@dataclass
class ManagedShadowSleeve:
    """Isolated dynamic paper sleeve for either a routed manual parameter edit or a gated Sentinel canary."""

    sleeve_id: str
    label: str
    kind: Literal["manual", "canary"]
    book: ShadowSleeveBook
    profile: StrategyProfile
    created_ts: str
    config_hash: str
    starting_equity: float
    fear_kappa: float = DEFAULT_FEAR_KAPPA
    regime_mult: dict[str, float] = field(default_factory=dict)
    deadband: float = 0.0
    risk_scale: float = 1.0
    target_roots: tuple[str, ...] | None = None
    hypotheses_override: dict[str, bool] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    status: Literal["active", "promoted", "rolled_back", "retired"] = "active"
    runtime: Any | None = None  # optional DeclarativeShadowRuntime for StrategyManifest sleeves

    def view(self) -> dict[str, Any]:
        tac_unrl = self.runtime.unrealized_tactical_pnl() if self.runtime is not None else 0.0
        total_eq = self.book.cash + tac_unrl
        eq = round(total_eq, 2)
        base_eq = self.starting_equity if self.starting_equity > 0 else 1.0
        tac_trades = int(self.runtime.tactical_trades) if self.runtime is not None else 0
        out: dict[str, Any] = {
            "sleeve_id": self.sleeve_id,
            "label": self.label,
            "kind": self.kind,
            "status": self.status,
            "created_ts": self.created_ts,
            "config_hash": self.config_hash,
            "starting_equity": round(self.starting_equity, 2),
            "equity": eq,
            "return_pct": round((total_eq / base_eq - 1.0) * 100.0, 3),
            "max_dd_pct": round(self.book.max_drawdown * 100.0, 3),
            "trades": self.book.trades + tac_trades,
            "positions": {k: round(v, 4) for k, v in self.book.positions.items() if abs(v) > 1e-9},
            "profile_name": self.profile.name,
            "profile": self.profile.as_dict(),
            "fear_kappa": self.fear_kappa,
            "regime_mult": dict(self.regime_mult),
            "deadband": self.deadband,
            "risk_scale": self.risk_scale,
            "target_roots": list(self.target_roots) if self.target_roots is not None else None,
            "hypotheses_override": dict(self.hypotheses_override),
            "metadata": dict(self.metadata),
        }
        if self.runtime is not None:
            out["strategy_runtime"] = self.runtime.view()
        return out


class ParallelLedgerSuite:
    """Maintains all 5 §11.1 pilot comparison ledgers + fractional_shadow + strategy-profile shadows."""

    def __init__(
        self,
        starting_equity: float = PILOT_STARTING_EQUITY,
        prefer_micro: bool = True,
        tbill_rate: float = 0.0425,
        lot_step: float | None = None,
        margin_model: str = "cfd",
        cfd_max_portfolio_leverage: float = DEFAULT_CFD_PORTFOLIO_LEVERAGE_CAP,
        cfd_min_mco_buffer: float = DEFAULT_CFD_MIN_MCO_BUFFER,
        cfd_dated: bool = False,
    ) -> None:
        self.starting_equity = starting_equity
        self.prefer_micro = prefer_micro
        self.margin_model = margin_model
        self.cfd_max_portfolio_leverage = cfd_max_portfolio_leverage
        self.cfd_min_mco_buffer = cfd_min_mco_buffer
        self.cfd_dated = cfd_dated
        # Fractional-contract mode: the strategy-profile shadows size in ``lot_step`` units like the live book
        # (whole lots otherwise). ``fractional_shadow`` is unchanged — in fractional mode it largely duplicates
        # the live book (it keeps its own 0.02-contract no-trade threshold and fixed 30% margin budget).
        self.lot_step = lot_step
        self.tbill_rate = tbill_rate
        self.full_peak = starting_equity
        self.full_max_dd = 0.0

        # The §11.1 comparison twins MUST size in the same units as the live book. In fractional mode they take the
        # lot step plus a lot-step no-trade band. Without this they floor every vol-targeted target into whole lots,
        # which is 0 on a small account, so the entire ablation degenerates into "strategy vs cash" (all four
        # ledgers pinned to the settlement count — review §3).
        twin_fractional = bool(lot_step)
        twin_min_delta = lot_step * 5 if lot_step else None
        self.no_fear = ShadowSleeveBook(
            "no_fear_twin",
            "The Fearless Twin",
            starting_equity,
            fractional=twin_fractional,
            min_delta=twin_min_delta,
            lot_step=lot_step,
        )
        self.no_trim = ShadowSleeveBook(
            "no_trim_twin",
            "The Untrimmed Twin",
            starting_equity,
            fractional=twin_fractional,
            min_delta=twin_min_delta,
            lot_step=lot_step,
        )
        self.passive_roll = ShadowSleeveBook(
            "passive_roll",
            "The Passive Roll",
            starting_equity,
            fractional=twin_fractional,
            min_delta=twin_min_delta,
            lot_step=lot_step,
        )
        # The cash hurdle is flat *by construction* (collateral + T-bill accrual, no futures). It is deliberately
        # left whole-lot so it stays a clean benchmark even when the strategy runs fractional.
        self.tbill_cash = ShadowSleeveBook("tbill_cash", "The Cash Hurdle", starting_equity)
        self.fractional_shadow = ShadowSleeveBook(
            "fractional_shadow", "The Pure Signal", starting_equity, fractional=True
        )
        # Realistic CFD twin: fractional retail CFD account with 0% T-bill yield on idle cash, OTC variable spreads,
        # overnight swap markup (when undated), hardened 5x portfolio leverage cap, 2x MCO buffer, and 50% MCO stop-out.
        cfd_step = lot_step or 0.001
        self.cfd_realistic = ShadowSleeveBook(
            CFD_REALISTIC_LEDGER_ID,
            "The CFD Reality Check",
            starting_equity,
            fractional=True,
            min_delta=cfd_step * 5,
            lot_step=cfd_step,
            slip_floor_ticks=REALISTIC_SLIP_FLOOR_TICKS,
            cfd_mode=True,
            cfd_dated=cfd_dated,
        )
        # NEW ledger (does not touch any existing one): whole contracts + realistic costs, always, even when the live
        # book trades fractionally. On a small account this is expected to sit in cash when one lot is too big.
        self.whole_realistic = ShadowSleeveBook(
            REALISTIC_LEDGER_ID,
            "The Whole-Lot Reality Check",
            starting_equity,
            slip_floor_ticks=REALISTIC_SLIP_FLOOR_TICKS,
        )
        # Strategy-profile shadows: whole-lot direction books run with the profile table's own parameters.
        self.profile_specs: dict[str, StrategyProfile] = {k: STRATEGY_PROFILES[k] for k in PROFILE_LEDGERS}
        self.profile_books: dict[str, ShadowSleeveBook] = {
            k: ShadowSleeveBook(
                f"profile_{k}",
                f"{PROFILE_LEDGER_TITLES.get(k, f'Profile: {k.title()}')} ({k.title()} Profile)",
                starting_equity,
                fractional=bool(lot_step),
                min_delta=lot_step * 5 if lot_step else None,
            )
            for k, p in self.profile_specs.items()
        }
        # Dynamic isolated paper sleeves: manual parameter changes routed off a locked live run,
        # plus Sentinel's risk-budget-capped canary sleeve (at most one active canary at a time).
        self.managed_sleeves: dict[str, ManagedShadowSleeve] = {}
        self.archived_sleeves: list[dict[str, Any]] = []

    def register_managed_sleeve(
        self,
        *,
        sleeve_id: str,
        label: str,
        kind: Literal["manual", "canary"],
        profile: StrategyProfile,
        config_hash: str,
        starting_equity: float | None = None,
        fear_kappa: float = DEFAULT_FEAR_KAPPA,
        regime_mult: dict[str, float] | None = None,
        deadband: float = 0.0,
        risk_scale: float = 1.0,
        target_roots: tuple[str, ...] | None = None,
        hypotheses_override: dict[str, bool] | None = None,
        metadata: dict[str, Any] | None = None,
        created_ts: str | None = None,
        runtime: Any | None = None,
    ) -> ManagedShadowSleeve:
        """Create (or reuse if identical ``sleeve_id``) an isolated shadow/canary paper sleeve."""
        if sleeve_id in self.managed_sleeves:
            return self.managed_sleeves[sleeve_id]
        if kind == "manual":
            manual_ids = [sid for sid, sl in self.managed_sleeves.items() if sl.kind == "manual"]
            while len(manual_ids) >= MAX_MANUAL_SHADOW_SLEEVES:
                oldest = manual_ids.pop(0)
                self.retire_managed_sleeve(oldest, status="retired", reason="manual_sleeve_cap_eviction")
        eq0 = self.starting_equity if starting_equity is None else max(1.0, float(starting_equity))
        book = ShadowSleeveBook(
            sleeve_id,
            label,
            eq0,
            fractional=bool(self.lot_step),
            min_delta=self.lot_step * 5 if self.lot_step else None,
            lot_step=self.lot_step,
        )
        sleeve = ManagedShadowSleeve(
            sleeve_id=sleeve_id,
            label=label,
            kind=kind,
            book=book,
            profile=profile,
            created_ts=created_ts or datetime.now(UTC).isoformat(),
            config_hash=config_hash,
            starting_equity=eq0,
            fear_kappa=float(fear_kappa),
            regime_mult=dict(regime_mult or {}),
            deadband=float(deadband),
            risk_scale=max(0.05, min(1.0, float(risk_scale))),
            target_roots=tuple(target_roots) if target_roots else None,
            hypotheses_override=dict(hypotheses_override or {}),
            metadata=dict(metadata or {}),
            status="active",
            runtime=runtime,
        )
        self.managed_sleeves[sleeve_id] = sleeve
        return sleeve

    def retire_managed_sleeve(
        self,
        sleeve_id: str,
        *,
        status: Literal["promoted", "rolled_back", "retired"] = "retired",
        reason: str = "",
    ) -> dict[str, Any] | None:
        sleeve = self.managed_sleeves.pop(sleeve_id, None)
        if sleeve is None:
            return None
        sleeve.status = status
        snap = sleeve.view()
        snap["retired_ts"] = datetime.now(UTC).isoformat()
        snap["retire_reason"] = reason
        self.archived_sleeves.append(snap)
        if len(self.archived_sleeves) > 50:
            self.archived_sleeves = self.archived_sleeves[-50:]
        return snap

    def active_canary_sleeve(self) -> ManagedShadowSleeve | None:
        for sl in self.managed_sleeves.values():
            if sl.kind == "canary" and sl.status == "active":
                return sl
        return None

    def sleeves_view(self) -> list[dict[str, Any]]:
        return [sl.view() for sl in self.managed_sleeves.values()]

    def mark_bar(self, root: str, contract: str, price: float, full_equity: float) -> None:
        self.full_peak = max(self.full_peak, full_equity)
        if self.full_peak > 0:
            self.full_max_dd = max(self.full_max_dd, (self.full_peak - full_equity) / self.full_peak)
        twins = (
            self.no_fear,
            self.no_trim,
            self.passive_roll,
            self.fractional_shadow,
            self.cfd_realistic,
            self.whole_realistic,
        )
        for book in (*twins, *self.profile_books.values(), *(sl.book for sl in self.managed_sleeves.values())):
            book.mark(root, contract, price, self.prefer_micro)
        self.cfd_realistic.enforce_cfd_mco(
            self.cfd_realistic.last_prices, self.prefer_micro, closeout_ratio=CFD_MCO_CLOSEOUT_RATIO
        )

    def _twin_target(self, **kw: Any) -> float:
        """Size a §11.1 twin in the same units as the live book (whole lots, or ``lot_step`` fractions).

        Whole-lot mode uses ``target_contracts_detailed`` so ``min_lot_frac`` and ``hold_frac`` match the
        live profile when supplied. Fractional mode rounds the raw capped target down to ``lot_step``.
        """
        whole_u, raw_f, _ = target_contracts_detailed(**kw, lot_step=self.lot_step)
        if not self.lot_step:
            return float(whole_u)
        return floor_to_step(raw_f, self.lot_step)

    def on_daily_settlement(
        self,
        *,
        active_roots: tuple[str, ...],
        prices: dict[str, float],
        contracts: dict[str, str],
        directions: dict[str, float],
        rv_anns: dict[str, float],
        vol_fc_anns: dict[str, float],
        f_tildes: dict[str, float],
        fear_risings: dict[str, bool],
        atr_1ds: dict[str, float],
        regimes: dict[str, Regime],
        m_cb: float,
        m_corrs: dict[str, float],
        m_events: dict[str, float],
        n_eff: float,
        sigma_target: float = 0.10,
        book_risk_frac: float = 0.006,
        base_sigma_target: float | None = None,
        base_book_risk_frac: float | None = None,
        entry_ok: dict[str, bool] | None = None,
        carry_comps: dict[str, float] | None = None,
        trend_comps: dict[str, float] | None = None,
        features_by_root: dict[str, Any] | None = None,
        world_risk_by_root: dict[str, Any] | None = None,
        live_profile: StrategyProfile | None = None,
        fear_kappa: float = DEFAULT_FEAR_KAPPA,
        fear_floor: float = DEFAULT_FEAR_FLOOR,
        min_trade_notional: float = DEFAULT_MIN_TRADE_NOTIONAL,
    ) -> None:
        """``sigma_target``/``book_risk_frac`` are the live profile's effective values (used by the original
        twins); profile shadows apply their own ``size_mult`` to ``base_*`` (defaults: the same values).
        ``entry_ok[root] is False`` (sentiment gate) blocks new risk in the profile & managed shadows."""
        for book in (
            self.no_fear,
            self.no_trim,
            self.passive_roll,
            self.tbill_cash,
            self.fractional_shadow,
            self.whole_realistic,
            *self.profile_books.values(),
            *(sl.book for sl in self.managed_sleeves.values()),
        ):
            book.accrue_tbill(self.tbill_rate)
        # Retail CFD accounts earn 0% T-bill cash yield and pay daily overnight swap on open undated notionals.
        self.cfd_realistic.accrue_cfd_swap(prices, self.prefer_micro)
        self.cfd_realistic.enforce_cfd_mco(prices, self.prefer_micro, closeout_ratio=CFD_MCO_CLOSEOUT_RATIO)
        b_sigma = sigma_target if base_sigma_target is None else base_sigma_target
        b_risk = book_risk_frac if base_book_risk_frac is None else base_book_risk_frac
        lp = live_profile or STRATEGY_PROFILES["balanced"]
        twin_margin_frac = max(0.05, lp.max_margin_frac - lp.tactical_reserve_frac)

        for root in active_roots:
            px = prices.get(root, 0.0)
            atr = atr_1ds.get(root, 0.0)
            if px <= 0.0 or atr <= 0.0:
                continue
            spec = SPECS[root]
            pv = spec.exec_point_value(self.prefer_micro)
            reg = regimes.get(root, Regime.CALM)
            m_reg = REGIME_MULTIPLIER[reg]
            mpc = stressed_margin(spec, reg, self.prefer_micro, price=px, margin_model=self.margin_model)
            gap_sig = grain_gap_sigma(spec, atr)
            d_c = directions.get(root, 0.0)
            contract = contracts[root]
            can_add = entry_ok is None or entry_ok.get(root, True)
            frac_min_chg = (
                max(self.lot_step, min_trade_notional / (px * pv))
                if (self.lot_step and min_trade_notional > 0.0 and px > 0.0 and pv > 0.0)
                else (self.lot_step or 1.0)
            )

            # 1. No-Fear Twin: M_fear = 1.0, M_regime = 1.0, w_iv = 0 (rv_ewma_ann only), no fear_rising timing
            #    Uses exact active-profile execution mechanics (k_stop, entry_threshold, band, min_lot_frac, hold_frac)
            #    so `full - no_fear` isolates the fear layer cleanly.
            nf_eq = max(self.no_fear.cash, 1.0)
            nf_cur = self.no_fear.positions.get(root, 0.0)
            nf_raw = self._twin_target(
                equity=nf_eq,
                direction=d_c,
                sigma_target_ann=sigma_target,
                sigma_fc_ann=max(rv_anns.get(root, 0.20), 0.05),
                price=px,
                point_value=pv,
                n_eff=n_eff,
                stop_atr=atr,
                k_stop=lp.dir_k_stop,
                daily_atr=atr,
                risk_frac=book_risk_frac,
                margin_per_contract=mpc,
                margin_available=twin_margin_frac * nf_eq,
                m_fear_c=1.0,
                m_regime=1.0,
                m_cb=m_cb,
                m_corr=m_corrs.get(root, 1.0),
                m_event=m_events.get(root, 1.0),
                max_gap_loss_frac=lp.max_gap_loss_frac,
                gap_sigma=gap_sig,
                min_lot_frac=lp.min_lot_frac,
                hold_qty=nf_cur if (lp.hold_frac is not None and not self.lot_step) else 0,
                hold_frac=lp.hold_frac,
            )
            if lp.entry_threshold > 0.0 and abs(d_c) < lp.entry_threshold:
                nf_raw = gate_increase(nf_cur, nf_raw, False)
            if not can_add:
                nf_raw = gate_increase(nf_cur, nf_raw, False)
            nf_tgt = apply_timing(nf_cur, nf_raw, False, band=lp.rebalance_band, min_change=frac_min_chg)
            self.no_fear.set_target(root, contract, nf_tgt, px, reg, self.prefer_micro)

            # 2. No-Trim Twin: Full M_fear + w_iv + apply_timing + active-profile parity, but 0 overlay trims
            #    so `full - no_trim` cleanly tests whether H2a/H2a-S/H4a trims add value.
            nt_eq = max(self.no_trim.cash, 1.0)
            nt_cur = self.no_trim.positions.get(root, 0.0)
            mf = m_fear(f_tildes.get(root, 0.0), kappa=fear_kappa, floor=fear_floor)
            nt_raw = self._twin_target(
                equity=nt_eq,
                direction=d_c,
                sigma_target_ann=sigma_target,
                sigma_fc_ann=max(vol_fc_anns.get(root, 0.20), 0.05),
                price=px,
                point_value=pv,
                n_eff=n_eff,
                stop_atr=atr,
                k_stop=lp.dir_k_stop,
                daily_atr=atr,
                risk_frac=book_risk_frac,
                margin_per_contract=mpc,
                margin_available=twin_margin_frac * nt_eq,
                m_fear_c=mf,
                m_regime=m_reg,
                m_cb=m_cb,
                m_corr=m_corrs.get(root, 1.0),
                m_event=m_events.get(root, 1.0),
                max_gap_loss_frac=lp.max_gap_loss_frac,
                gap_sigma=gap_sig,
                min_lot_frac=lp.min_lot_frac,
                hold_qty=nt_cur if (lp.hold_frac is not None and not self.lot_step) else 0,
                hold_frac=lp.hold_frac,
            )
            if lp.entry_threshold > 0.0 and abs(d_c) < lp.entry_threshold:
                nt_raw = gate_increase(nt_cur, nt_raw, False)
            if not can_add:
                nt_raw = gate_increase(nt_cur, nt_raw, False)
            nt_timed = apply_timing(
                nt_cur,
                nt_raw,
                fear_risings.get(root, False),
                band=lp.rebalance_band,
                min_change=frac_min_chg,
            )
            self.no_trim.set_target(root, contract, nt_timed, px, reg, self.prefer_micro)

            # 3. Passive Equal-Risk Long Roll (+1.0 direction, RV vol target)
            pr_eq = max(self.passive_roll.cash, 1.0)
            pr_notional = pr_eq * (sigma_target / max(rv_anns.get(root, 0.20), 0.05)) / max(len(active_roots), 1)
            pr_cap = min(pr_notional / (px * pv), (0.35 * pr_eq) / mpc)
            if self.lot_step:
                pr_units = max(0.0, floor_to_step(pr_cap, self.lot_step))
            else:
                pr_units = float(max(0, math.floor(pr_cap)))
            self.passive_roll.set_target(root, contract, pr_units, px, Regime.CALM, self.prefer_micro)

            # 4. Fractional Shadow Ledger
            fs_eq = max(self.fractional_shadow.cash, 1.0)
            _, frac_u, _ = target_contracts_detailed(
                equity=fs_eq,
                direction=d_c,
                sigma_target_ann=sigma_target,
                sigma_fc_ann=max(vol_fc_anns.get(root, 0.20), 0.05),
                price=px,
                point_value=pv,
                n_eff=n_eff,
                stop_atr=atr,
                k_stop=3.0,
                daily_atr=atr,
                risk_frac=book_risk_frac,
                margin_per_contract=mpc,
                margin_available=0.30 * fs_eq,
                m_fear_c=mf,
                m_regime=m_reg,
                m_cb=m_cb,
                m_corr=m_corrs.get(root, 1.0),
                m_event=m_events.get(root, 1.0),
                gap_sigma=gap_sig,
            )
            if fear_risings.get(root, False):
                cur_f = self.fractional_shadow.positions.get(root, 0.0)
                if cur_f == 0.0 or (frac_u != 0.0 and (frac_u > 0) != (cur_f > 0)):
                    frac_u = 0.0
                elif abs(frac_u) > abs(cur_f):
                    frac_u = cur_f
            self.fractional_shadow.set_target(root, contract, frac_u, px, reg, self.prefer_micro)

            # 4b. Whole-contract, realistic-cost shadow: integer lots from the same live sizing inputs, new risk
            #     blocked by the sentiment gate like the live book, 1-tick slippage floor (see REALISTIC_*).
            wr_eq = max(self.whole_realistic.cash, 1.0)
            wr_raw = float(
                target_contracts(
                    equity=wr_eq,
                    direction=d_c,
                    sigma_target_ann=sigma_target,
                    sigma_fc_ann=max(vol_fc_anns.get(root, 0.20), 0.05),
                    price=px,
                    point_value=pv,
                    n_eff=n_eff,
                    stop_atr=atr,
                    k_stop=3.0,
                    daily_atr=atr,
                    risk_frac=book_risk_frac,
                    margin_per_contract=mpc,
                    margin_available=0.30 * wr_eq,
                    m_fear_c=mf,
                    m_regime=m_reg,
                    m_cb=m_cb,
                    m_corr=m_corrs.get(root, 1.0),
                    m_event=m_events.get(root, 1.0),
                    gap_sigma=gap_sig,
                )
            )
            wr_cur = int(self.whole_realistic.positions.get(root, 0.0))
            wr_ok = entry_ok is None or entry_ok.get(root, True)
            wr_tgt = float(gate_increase(float(wr_cur), wr_raw, wr_ok))
            wr_timed = apply_timing(wr_cur, int(wr_tgt), fear_risings.get(root, False))
            self.whole_realistic.set_target(root, contract, float(int(wr_timed)), px, reg, self.prefer_micro)

            # 4c. Realistic CFD twin: fractional retail CFD with 0% T-bill yield, OTC variable spread + slippage,
            #     daily swap debit (when undated), 5x portfolio cap, 2x internal MCO buffer, and CFD friction gate.
            cfd_eq = self.cfd_realistic.cash
            if cfd_eq <= 1.0:
                if abs(self.cfd_realistic.positions.get(root, 0.0)) > 1e-12:
                    self.cfd_realistic.set_target(root, contract, 0.0, px, reg, self.prefer_micro)
            else:
                cfd_mpc = spec.margin_for_price(px, self.prefer_micro, margin_model="cfd")
                cfd_port_cap_x = max_gross_leverage("cfd", self.cfd_max_portfolio_leverage)
                cfd_mco_buf = max(1.0, self.cfd_min_mco_buffer)
                cfd_other_notional = sum(
                    abs(q)
                    * prices.get(r, self.cfd_realistic.last_prices.get(r, 0.0))
                    * SPECS[r].exec_point_value(self.prefer_micro)
                    for r, q in self.cfd_realistic.positions.items()
                    if r != root and abs(q) > 1e-12
                )
                cfd_other_margin = sum(
                    abs(q)
                    * SPECS[r].margin_for_price(
                        prices.get(r, self.cfd_realistic.last_prices.get(r, 0.0)),
                        self.prefer_micro,
                        margin_model="cfd",
                    )
                    for r, q in self.cfd_realistic.positions.items()
                    if r != root and abs(q) > 1e-12
                )
                cfd_rem_mco_margin = max(0.0, (cfd_eq / cfd_mco_buf) - cfd_other_margin)
                cfd_margin_avail = min(0.30 * cfd_eq, cfd_rem_mco_margin)
                cfd_step = self.cfd_realistic.lot_step or 0.001
                _, cfd_raw_f, _ = target_contracts_detailed(
                    equity=cfd_eq,
                    direction=d_c,
                    sigma_target_ann=sigma_target,
                    sigma_fc_ann=max(vol_fc_anns.get(root, 0.20), 0.05),
                    price=px,
                    point_value=pv,
                    n_eff=n_eff,
                    stop_atr=atr,
                    k_stop=3.0,
                    daily_atr=atr,
                    risk_frac=book_risk_frac,
                    margin_per_contract=cfd_mpc,
                    margin_available=cfd_margin_avail,
                    m_fear_c=mf,
                    m_regime=m_reg,
                    m_cb=m_cb,
                    m_corr=m_corrs.get(root, 1.0),
                    m_event=m_events.get(root, 1.0),
                    gap_sigma=gap_sig,
                    lot_step=cfd_step,
                )
                cfd_q = floor_to_step(cfd_raw_f, cfd_step)
                cfd_root_cap_x = min(spec.cfd_max_leverage, cfd_port_cap_x)
                cfd_max_notional_rem = max(
                    0.0, min(cfd_port_cap_x * cfd_eq - cfd_other_notional, cfd_root_cap_x * cfd_eq)
                )
                if abs(cfd_q) * px * pv > cfd_max_notional_rem:
                    cap_q = floor_to_step(cfd_max_notional_rem / (px * pv), cfd_step)
                    cfd_q = cap_q if cfd_q > 0 else -cap_q
                cfd_cur = self.cfd_realistic.positions.get(root, 0.0)
                cfd_ok = entry_ok is None or entry_ok.get(root, True)
                cfd_tgt = gate_increase(cfd_cur, cfd_q, cfd_ok)
                cfd_timed = apply_timing(cfd_cur, cfd_tgt, fear_risings.get(root, False), min_change=cfd_step)
                from macrosentiment.core.edge_cost import estimate_direction_edge_cost

                cfd_ec = estimate_direction_edge_cost(
                    spec=spec,
                    regime=reg,
                    price=px,
                    vol_fc_ann=max(vol_fc_anns.get(root, 0.20), 0.05),
                    direction=d_c,
                    cur_qty=cfd_cur,
                    target_qty=cfd_timed,
                    prefer_micro=self.prefer_micro,
                    lot_step=cfd_step,
                    gate_enabled=True,
                    margin_model="cfd",
                    cfd_dated=self.cfd_dated,
                )
                if cfd_ec.suppressed:
                    cfd_timed = gate_increase(cfd_cur, cfd_timed, False)
                self.cfd_realistic.set_target(root, contract, float(cfd_timed), px, reg, self.prefer_micro)

            # 5. Strategy-profile shadows (whole lots, or lot-step fractions in fractional mode; direction book only —
            #    no tactical sleeve, no trims)
            for key, prof in self.profile_specs.items():
                book = self.profile_books[key]
                p_eq = max(book.cash, 1.0)
                whole, _, _ = target_contracts_detailed(
                    equity=p_eq,
                    direction=d_c,
                    sigma_target_ann=b_sigma * prof.size_mult,
                    sigma_fc_ann=max(vol_fc_anns.get(root, 0.20), 0.05),
                    price=px,
                    point_value=pv,
                    n_eff=n_eff,
                    stop_atr=atr,
                    k_stop=prof.dir_k_stop,
                    daily_atr=atr,
                    risk_frac=b_risk * prof.risk_mult,
                    margin_per_contract=mpc,
                    margin_available=max(0.0, prof.max_margin_frac - prof.tactical_reserve_frac) * p_eq,
                    m_fear_c=mf,
                    m_regime=m_reg,
                    m_cb=m_cb,
                    m_corr=m_corrs.get(root, 1.0),
                    m_event=m_events.get(root, 1.0),
                    max_gap_loss_frac=prof.max_gap_loss_frac,
                    gap_sigma=gap_sig,
                    min_lot_frac=prof.min_lot_frac,
                    hold_qty=book.positions.get(root, 0.0) if self.lot_step else int(book.positions.get(root, 0.0)),
                    hold_frac=prof.hold_frac,
                    lot_step=self.lot_step,
                )
                allowed = (entry_ok is None or entry_ok.get(root, True)) and abs(d_c) >= prof.entry_threshold
                if self.lot_step:
                    cur_f = book.positions.get(root, 0.0)
                    tgt_f = gate_increase(cur_f, whole, allowed)
                    timed = apply_timing(
                        cur_f, tgt_f, fear_risings.get(root, False), band=prof.rebalance_band, min_change=self.lot_step
                    )
                    book.set_target(root, contract, float(timed), px, reg, self.prefer_micro)
                    continue
                cur_p = int(book.positions.get(root, 0.0))
                tgt = int(gate_increase(float(cur_p), float(whole), allowed))
                timed = apply_timing(cur_p, tgt, fear_risings.get(root, False), band=prof.rebalance_band)
                book.set_target(root, contract, float(timed), px, reg, self.prefer_micro)

            # 6. Isolated dynamic shadow & canary sleeves (routed manual edits + Sentinel canary books + manifests)
            for sleeve in self.managed_sleeves.values():
                if sleeve.target_roots is not None and root not in sleeve.target_roots:
                    continue
                sbook = sleeve.book
                sprof = sleeve.profile
                s_eq = max(sbook.cash, 1.0)
                if sleeve.runtime is not None and features_by_root is not None and root in features_by_root:
                    s_cur = sbook.positions.get(root, 0.0)
                    s_timed = sleeve.runtime.compute_direction_target(
                        features=features_by_root[root],
                        regime=reg,
                        equity=s_eq,
                        price=px,
                        atr=atr,
                        point_value=pv,
                        n_eff=n_eff,
                        margin_per_contract=mpc,
                        m_cb=m_cb,
                        m_corr=m_corrs.get(root, 1.0),
                        m_event=m_events.get(root, 1.0),
                        fear_rising=fear_risings.get(root, False),
                        entry_ok=(entry_ok is None or entry_ok.get(root, True)),
                        cur_qty=s_cur,
                        base_sigma_target=b_sigma,
                        base_book_risk_frac=b_risk,
                        risk_scale=sleeve.risk_scale,
                        lot_step=self.lot_step,
                        world_risk=world_risk_by_root.get(root) if world_risk_by_root else None,
                    )
                    sbook.set_target(root, contract, float(s_timed), px, reg, self.prefer_micro)
                    continue
                s_dir = d_c
                if sleeve.hypotheses_override:
                    h5_on = sleeve.hypotheses_override.get("H5", True)
                    h6_on = sleeve.hypotheses_override.get("H6", True)
                    if h5_on and h6_on:
                        s_dir = d_c
                    elif h5_on and carry_comps is not None:
                        s_dir = max(-1.0, min(1.0, carry_comps.get(root, d_c)))
                    elif h6_on and trend_comps is not None:
                        s_dir = max(-1.0, min(1.0, trend_comps.get(root, d_c)))
                    else:
                        s_dir = 0.0
                if sleeve.deadband > 0.0 and abs(s_dir) < sleeve.deadband:
                    s_dir = 0.0
                s_mf = m_fear(f_tildes.get(root, 0.0), kappa=sleeve.fear_kappa)
                s_mreg = sleeve.regime_mult.get(reg.value, m_reg)
                s_whole, _, _ = target_contracts_detailed(
                    equity=s_eq,
                    direction=s_dir,
                    sigma_target_ann=b_sigma * sprof.size_mult * sleeve.risk_scale,
                    sigma_fc_ann=max(vol_fc_anns.get(root, 0.20), 0.05),
                    price=px,
                    point_value=pv,
                    n_eff=n_eff,
                    stop_atr=atr,
                    k_stop=sprof.dir_k_stop,
                    daily_atr=atr,
                    risk_frac=b_risk * sprof.risk_mult * sleeve.risk_scale,
                    margin_per_contract=mpc,
                    margin_available=max(0.0, sprof.max_margin_frac - sprof.tactical_reserve_frac) * s_eq,
                    m_fear_c=s_mf,
                    m_regime=s_mreg,
                    m_cb=m_cb,
                    m_corr=m_corrs.get(root, 1.0),
                    m_event=m_events.get(root, 1.0),
                    max_gap_loss_frac=sprof.max_gap_loss_frac,
                    gap_sigma=gap_sig,
                    min_lot_frac=sprof.min_lot_frac,
                    hold_qty=sbook.positions.get(root, 0.0) if self.lot_step else int(sbook.positions.get(root, 0.0)),
                    hold_frac=sprof.hold_frac,
                    lot_step=self.lot_step,
                )
                s_allowed = (entry_ok is None or entry_ok.get(root, True)) and abs(s_dir) >= sprof.entry_threshold
                if self.lot_step:
                    cur_sf = sbook.positions.get(root, 0.0)
                    tgt_sf = gate_increase(cur_sf, s_whole, s_allowed)
                    s_timed = apply_timing(
                        cur_sf,
                        tgt_sf,
                        fear_risings.get(root, False),
                        band=sprof.rebalance_band,
                        min_change=self.lot_step,
                    )
                    sbook.set_target(root, contract, float(s_timed), px, reg, self.prefer_micro)
                else:
                    cur_sp = int(sbook.positions.get(root, 0.0))
                    tgt_sp = int(gate_increase(float(cur_sp), float(s_whole), s_allowed))
                    s_timed = apply_timing(cur_sp, tgt_sp, fear_risings.get(root, False), band=sprof.rebalance_band)
                    sbook.set_target(root, contract, float(s_timed), px, reg, self.prefer_micro)

    def on_bar_managed_tactical(
        self,
        *,
        bar: Any,
        regime: Regime,
        retracted_clusters: set[str],
    ) -> None:
        """Mark and exit open declarative tactical positions inside manifest-backed shadow sleeves."""
        for sleeve in self.managed_sleeves.values():
            if sleeve.runtime is None:
                continue
            sbook = sleeve.book

            def _add_cash(delta: float, _b: ShadowSleeveBook = sbook) -> None:
                _b.cash += delta
                _b.peak_equity = max(_b.peak_equity, _b.cash)
                if _b.peak_equity > 0:
                    _b.max_drawdown = max(_b.max_drawdown, (_b.peak_equity - _b.cash) / _b.peak_equity)

            sleeve.runtime.mark_and_exit_tactical(
                bar=bar,
                regime=regime,
                retracted_clusters=retracted_clusters,
                prefer_micro=self.prefer_micro,
                margin_model=self.margin_model,
                book_cash_setter=_add_cash,
            )

    def evaluate_managed_tactical(
        self,
        *,
        ctx: Any,
        world_risk: Any | None,
        m_cb: float,
        m_event: float,
        edge_cost_gate_enabled: bool,
    ) -> None:
        """Evaluate declarative tactical/overlay rules inside isolated manifest-backed shadow sleeves."""
        for sleeve in self.managed_sleeves.values():
            if sleeve.runtime is None:
                continue
            if sleeve.target_roots is not None and ctx.root not in sleeve.target_roots:
                continue
            sbook = sleeve.book

            def _add_cash(delta: float, _b: ShadowSleeveBook = sbook) -> None:
                _b.cash += delta
                _b.peak_equity = max(_b.peak_equity, _b.cash)
                if _b.peak_equity > 0:
                    _b.max_drawdown = max(_b.max_drawdown, (_b.peak_equity - _b.cash) / _b.peak_equity)

            def _trim(
                r: str,
                con: str,
                px: float,
                reg: Regime,
                frac: float,
                _b: ShadowSleeveBook = sbook,
            ) -> None:
                cur = _b.positions.get(r, 0.0)
                if abs(cur) > 1e-6:
                    _b.set_target(r, con, cur * (1.0 - frac), px, reg, self.prefer_micro)

            sleeve.runtime.evaluate_tactical(
                ctx=ctx,
                equity=max(sbook.cash + sleeve.runtime.unrealized_tactical_pnl(), 1.0),
                world_risk=world_risk,
                prefer_micro=self.prefer_micro,
                margin_model=self.margin_model,
                lot_step=self.lot_step,
                m_cb=m_cb,
                m_event=m_event,
                risk_scale=sleeve.risk_scale,
                edge_cost_gate_enabled=edge_cost_gate_enabled,
                book_cash_setter=_add_cash,
                apply_overlay_trim_fn=_trim,
            )

    def apply_fractional_trim(
        self,
        root: str,
        contract: str,
        price: float,
        regime: Regime,
        frac: float = STRATEGY_PROFILES["balanced"].trim_frac,
    ) -> None:
        cur = self.fractional_shadow.positions.get(root, 0.0)
        if abs(cur) > 1e-4:
            self.fractional_shadow.set_target(root, contract, cur * (1.0 - frac), price, regime, self.prefer_micro)

    def summary(self, full_equity: float, full_trades: int) -> list[dict[str, Any]]:
        rows = [
            {
                "id": "full_v32",
                "label": "The Principal Book",
                "equity": round(full_equity, 2),
                "return_pct": round((full_equity / self.starting_equity - 1.0) * 100.0, 3),
                "max_dd_pct": round(self.full_max_dd * 100.0, 3),
                "trades": full_trades,
            }
        ]
        for b in (
            self.no_fear,
            self.no_trim,
            self.passive_roll,
            self.tbill_cash,
            self.fractional_shadow,
            *self.profile_books.values(),
            self.cfd_realistic,
            self.whole_realistic,
        ):
            row: dict[str, Any] = {
                "id": b.name,
                "label": b.label,
                "equity": round(b.cash, 2),
                "return_pct": round((b.cash / self.starting_equity - 1.0) * 100.0, 3),
                "max_dd_pct": round(b.max_drawdown * 100.0, 3),
                "trades": b.trades,
            }
            if b.cfd_mode:
                row["swap_cost"] = round(b.cumulative_swap_cost, 2)
                row["spread_cost"] = round(b.cumulative_spread_cost, 2)
                row["mco_liquidations"] = b.mco_liquidations
            rows.append(row)
        for sl in self.managed_sleeves.values():
            base_eq = sl.starting_equity if sl.starting_equity > 0 else self.starting_equity
            rows.append(
                {
                    "id": sl.book.name,
                    "label": sl.book.label,
                    "equity": round(sl.book.cash, 2),
                    "return_pct": round((sl.book.cash / base_eq - 1.0) * 100.0, 3),
                    "max_dd_pct": round(sl.book.max_drawdown * 100.0, 3),
                    "trades": sl.book.trades,
                }
            )
        return rows

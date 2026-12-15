"""Stop/gap position cap and dual-horizon portfolio circuit breaker (spec v3.1.1 / v3.2 §7)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from macrosentiment.core.regime import Regime

REGIME_MULTIPLIER: dict[Regime, float] = {
    Regime.PANIC: 0.35,
    Regime.ANXIETY: 0.90,
    Regime.CALM: 1.0,
    Regime.EUPHORIA: 0.50,
}


def position_size(
    equity: float,
    risk_frac: float,
    stop_atr: float,
    k_stop: float,
    point_value: float,
    daily_atr: float,
    m_regime: float,
    m_cb: float = 1.0,
    m_corr: float = 1.0,
    m_event: float = 1.0,
    max_gap_loss_frac: float = 0.02,
    gap_sigma: float = 3.0,
    max_units: float | None = None,
    lot_step: float | None = None,
) -> float:
    """min(stop-risk units, beyond-stop tail-gap units); never rounds 0 up to 1 (spec §7.1).

    ``lot_step`` (fractional mode) rounds down to that quantity step instead of whole contracts."""
    core = (equity, risk_frac, stop_atr, k_stop, point_value, daily_atr, max_gap_loss_frac, gap_sigma)
    mults = (m_regime, m_cb, m_corr, m_event)
    if any((not math.isfinite(x)) or x <= 0.0 for x in core):
        return 0
    if any((not math.isfinite(x)) or x <= 0.0 for x in mults):
        return 0

    raw_stop = (equity * risk_frac * m_cb * m_regime * m_corr * m_event) / (k_stop * stop_atr * point_value)
    raw_gap = (equity * max_gap_loss_frac * m_cb * m_corr * m_event) / (gap_sigma * daily_atr * point_value)
    if lot_step:
        units_f = min(raw_stop, raw_gap)
        if max_units is not None:
            units_f = min(units_f, max_units)
        return max(floor_to_step(units_f, lot_step), 0.0)
    units = min(math.floor(raw_stop), math.floor(raw_gap))
    if max_units is not None:
        units = min(units, math.floor(max_units))
    return max(units, 0)


def floor_to_step(qty: float, step: float) -> float:
    """Round ``qty`` toward zero to a multiple of ``step`` (tolerant of float noise)."""
    if not math.isfinite(qty) or step <= 0.0:
        return 0.0
    n = math.floor(abs(qty) / step + 1e-9)
    return math.copysign(round(n * step, 9), qty) if n > 0 else 0.0


# ---- §7.2 Sector & single-name concentration caps ----------------------------------------------

SECTOR_CAP_FRAC: float = 0.40  # any one sector <= 40% of total book risk (<=10 active markets)
NAME_CAP_FRAC: float = 0.20  # any single market <= 20% of total book risk (<=10 active markets)
BROAD_SECTOR_CAP_FRAC: float = 0.30  # tightened sector cap once breadth reaches >=20 markets
BROAD_NAME_CAP_FRAC: float = 0.12  # tightened single-name cap once breadth reaches >=20 markets


def concentration_cap_fracs(n_active_roots: int) -> tuple[float, float]:
    """Return ``(name_cap_frac, sector_cap_frac)`` scaled cleanly by active universe breadth.

    Preserves the canonical 8-market ``(0.20, 0.40)`` caps for ``n_active_roots <= 10`` (including
    ``core8`` and the 3-root pilot), tightens linearly across ``10..20``, and settles at
    ``(0.12, 0.30)`` for broad multi-asset portfolios (``>= 20`` markets, e.g. ``cme31`` / ``all35``).
    """
    n = max(1, int(n_active_roots))
    if n <= 10:
        return NAME_CAP_FRAC, SECTOR_CAP_FRAC
    if n >= 20:
        return BROAD_NAME_CAP_FRAC, BROAD_SECTOR_CAP_FRAC
    t = (n - 10) / 10.0
    name_cap = round(NAME_CAP_FRAC + (BROAD_NAME_CAP_FRAC - NAME_CAP_FRAC) * t, 4)
    sector_cap = round(SECTOR_CAP_FRAC + (BROAD_SECTOR_CAP_FRAC - SECTOR_CAP_FRAC) * t, 4)
    return name_cap, sector_cap


def book_risk_budget_roots(n_active_roots: int, name_cap_frac: float = NAME_CAP_FRAC) -> float:
    """Number of per-trade risk budgets that make up the book risk budget used by :func:`concentration_cap`.

    ``max(active roots, 1 / name_cap_frac)``: the full 8-root book uses 8; a concentrated subset such as the
    3-root CL/GC/HG pilot uses 5, so the 20% single-name cap equals exactly one full per-trade stop-risk budget
    instead of being clipped below it (the earlier ``max(n_eff, 1)`` anchor gave 0.4x on the pilot).
    """
    return max(float(n_active_roots), 1.0 / name_cap_frac)


def concentration_cap(
    proposed_risk: float,
    *,
    root: str,
    sector_of: dict[str, str],
    root_risk: dict[str, float],
    risk_budget: float,
    sector_cap_frac: float = SECTOR_CAP_FRAC,
    name_cap_frac: float = NAME_CAP_FRAC,
) -> float:
    """Cap a proposed per-commodity risk so §7.2's sector and single-name limits hold.

    ``proposed_risk`` is the candidate's open risk in USD (|qty| x stop distance x point value, i.e. the loss to
    its disaster stop). ``root_risk`` is the *already held* open risk of every other root, and ``risk_budget`` is
    the book risk the sizing layer is aiming to carry (``equity x book_risk_frac x n_active``).

    "Total book risk" is read as that **budget**, not as the realised sum of open risk. Reading it literally as
    realised risk makes the cap unsatisfiable on a small book — a lone position is by definition 100% of book
    risk, so a 20% name cap would force every position to zero and the book would never open. Anchoring on the
    budget keeps the constraint faithful (a single name may still only ever be a fifth of the risk the book is
    sized to run) while staying well defined at any equity.

    The candidate may take at most ``name_cap_frac x budget`` of risk, and at most whatever headroom is left in
    its sector after the other roots already in that sector. Returns the largest permitted ``proposed_risk``
    (>= 0). Callers convert back to contracts and re-quantise toward zero, so the caps are never breached by
    rounding. A non-positive ``risk_budget`` disables the cap (nothing to allocate).
    """
    risk = max(float(proposed_risk), 0.0)
    if not math.isfinite(risk) or risk <= 0.0:
        return 0.0
    if not math.isfinite(risk_budget) or risk_budget <= 0.0:
        return risk
    if not 0.0 < name_cap_frac < 1.0 or not 0.0 < sector_cap_frac < 1.0:
        return risk

    caps = [risk, name_cap_frac * risk_budget]

    own_sector = sector_of.get(root)
    if own_sector is not None:
        sector_used = math.fsum(
            v
            for k, v in root_risk.items()
            if k != root and sector_of.get(k) == own_sector and math.isfinite(v) and v > 0.0
        )
        caps.append(sector_cap_frac * risk_budget - sector_used)
    return max(0.0, min(caps))


def loss_streak_limit(win_rate: float, tail_prob: float = 0.01) -> int:
    """Smallest losing streak k with (1 - p)^k < tail_prob (spec §7.3)."""
    if not 0.0 < win_rate < 1.0 or not 0.0 < tail_prob < 1.0:
        raise ValueError("win_rate and tail_prob must be in (0, 1)")
    return math.ceil(math.log(tail_prob) / math.log(1.0 - win_rate))


class BreakerState(Enum):
    NORMAL = "normal"
    RISK_HALVED = "risk_halved"
    HALTED = "halted"
    PROBATION = "probation"
    LOCKED = "locked"


@dataclass
class CircuitBreaker:
    """Portfolio-level dual-horizon breaker + 2% CME daily loss stop + starvation audit (§7.3)."""

    halve_dd_20d: float = 0.03
    halt_dd_20d: float = 0.05
    halve_dd_hwm: float = 0.06
    lock_dd_hwm: float = 0.10
    daily_loss_stop: float = 0.02  # 2% intraday loss from CME 18:00 ET session start
    probation_halt_dd: float = 0.025
    probation_clean_trades: int = 10
    cooldown_hours: int = 24
    panic_cooldown_hours: int = 72
    state: BreakerState = BreakerState.NORMAL
    hwm: float = 0.0
    session_start_equity: float = 0.0
    daily_stopped: bool = False
    probation_start_equity: float = 0.0
    anchor_peak: float = 0.0
    cooldown_until: datetime | None = None
    probation_trades: int = 0
    last_dd_20d: float = 0.0
    last_dd_hwm: float = 0.0
    last_dd_daily: float = 0.0
    opportunities_total: int = 0
    opportunities_starved: int = 0

    def risk_scale(self) -> float:
        if self.daily_stopped:
            return 0.0
        return {
            BreakerState.NORMAL: 1.0,
            BreakerState.RISK_HALVED: 0.5,
            BreakerState.PROBATION: 0.5,
            BreakerState.HALTED: 0.0,
            BreakerState.LOCKED: 0.0,
        }[self.state]

    @property
    def starvation_share(self) -> float:
        return self.opportunities_starved / self.opportunities_total if self.opportunities_total > 0 else 0.0

    def record_opportunity(self) -> bool:
        """Track candidate/rebalance attempts and return True when allowed by breaker."""
        self.opportunities_total += 1
        allowed = self.risk_scale() > 0.0
        if not allowed:
            self.opportunities_starved += 1
        return allowed

    def new_session(self, equity: float) -> None:
        """Called at the CME trading-day boundary (17:00 -> 18:00 ET)."""
        if math.isfinite(equity) and equity > 0.0:
            self.session_start_equity = equity
            self.daily_stopped = False
            self.last_dd_daily = 0.0

    def lock(self) -> None:
        self.state = BreakerState.LOCKED

    def manual_reset(self, new_equity_anchor: float, reviewer: str = "operator", note: str = "") -> None:
        if not math.isfinite(new_equity_anchor) or new_equity_anchor <= 0.0:
            raise ValueError("Invalid equity anchor.")
        self.hwm = new_equity_anchor
        self.session_start_equity = new_equity_anchor
        self.daily_stopped = False
        self.probation_start_equity = new_equity_anchor
        self.anchor_peak = new_equity_anchor
        self.probation_trades = 0
        self.cooldown_until = None
        self.state = BreakerState.PROBATION

    def _trip_halt(self, now: datetime, in_panic: bool) -> BreakerState:
        hrs = self.panic_cooldown_hours if in_panic else self.cooldown_hours
        self.state = BreakerState.HALTED
        self.cooldown_until = now + timedelta(hours=hrs)
        return self.state

    def update(
        self,
        now: datetime,
        equity: float,
        rolling_20d_peak: float,
        in_panic: bool = False,
        trade_closed: bool = False,
        trades_closed: int = 0,
    ) -> BreakerState:
        closed_count = trades_closed + (1 if trade_closed and trades_closed == 0 else 0)
        if not math.isfinite(equity) or equity <= 0.0 or not math.isfinite(rolling_20d_peak) or rolling_20d_peak <= 0.0:
            self.state = BreakerState.LOCKED
            return self.state

        if self.session_start_equity <= 0.0:
            self.session_start_equity = equity
        self.last_dd_daily = max(0.0, (self.session_start_equity - equity) / self.session_start_equity)
        if self.last_dd_daily >= self.daily_loss_stop:
            self.daily_stopped = True

        if self.state is BreakerState.LOCKED:
            return self.state

        self.hwm = max(self.hwm, rolling_20d_peak, equity)
        dd_hwm = (self.hwm - equity) / self.hwm
        dd_20d = max(0.0, (rolling_20d_peak - equity) / rolling_20d_peak)
        self.last_dd_20d, self.last_dd_hwm = dd_20d, dd_hwm

        if dd_hwm > self.lock_dd_hwm:
            self.state = BreakerState.LOCKED
            return self.state

        if self.state is BreakerState.HALTED:
            if self.cooldown_until is not None and now >= self.cooldown_until:
                self.state = BreakerState.PROBATION
                self.probation_start_equity = equity
                self.anchor_peak = equity
                self.probation_trades = 0
            return self.state

        if self.state is BreakerState.PROBATION:
            self.anchor_peak = max(self.anchor_peak, equity)
            prob_dd = (self.anchor_peak - equity) / self.anchor_peak
            if prob_dd > self.probation_halt_dd:
                return self._trip_halt(now, in_panic)
            if closed_count > 0:
                self.probation_trades += closed_count
            if (
                self.probation_trades >= self.probation_clean_trades
                and equity > self.probation_start_equity
                and dd_20d <= self.halve_dd_20d
            ):
                if dd_20d <= 0.0 and dd_hwm <= self.halve_dd_hwm:
                    self.state = BreakerState.NORMAL
                else:
                    self.state = BreakerState.RISK_HALVED
            return self.state

        if dd_20d > self.halt_dd_20d:
            return self._trip_halt(now, in_panic)
        if dd_20d > self.halve_dd_20d or dd_hwm > self.halve_dd_hwm:
            self.state = BreakerState.RISK_HALVED
        elif dd_20d <= 0.0 and dd_hwm <= self.halve_dd_hwm:
            self.state = BreakerState.NORMAL
        return self.state

    def snapshot(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "hwm": self.hwm,
            "session_start_equity": self.session_start_equity,
            "daily_stopped": self.daily_stopped,
            "probation_start_equity": self.probation_start_equity,
            "anchor_peak": self.anchor_peak,
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
            "probation_trades": self.probation_trades,
            "opportunities_total": self.opportunities_total,
            "opportunities_starved": self.opportunities_starved,
        }

    @classmethod
    def from_snapshot(cls, snap: dict[str, Any]) -> CircuitBreaker:
        cb = cls()
        cb.state = BreakerState(snap["state"])
        cb.hwm = float(snap["hwm"])
        cb.session_start_equity = float(snap.get("session_start_equity", cb.hwm))
        cb.daily_stopped = bool(snap.get("daily_stopped", False))
        cb.probation_start_equity = float(snap["probation_start_equity"])
        cb.anchor_peak = float(snap["anchor_peak"])
        cu = snap.get("cooldown_until")
        cb.cooldown_until = datetime.fromisoformat(cu) if cu else None
        cb.probation_trades = int(snap["probation_trades"])
        cb.opportunities_total = int(snap.get("opportunities_total", 0))
        cb.opportunities_starved = int(snap.get("opportunities_starved", 0))
        return cb

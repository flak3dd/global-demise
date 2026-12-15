"""Frozen Program E1 core: Forced Passive Index Roll (E1a) & Monthly Cross-Sectional Basis-Momentum Spreads (E1b).

Frozen specification: ``docs/PREREGISTRATION_E1_ROLL_BASIS_MOM.md`` (commit ``2a63b43``).

Key frozen invariants:
* Hard pre-holdout firewall: ``E1_PRE_HOLDOUT_END = date(2023, 12, 12)`` (tail 756 sessions reserved untouched).
* Business-day calendar (``BD k``): strictly weekdays excluding ``us_market_holidays(year)`` (CME/NYSE full-close
  holidays; federal bank-only holidays and half-days count as CME trading days, matching S&P GSCI).
* Held-contract seam-day log returns: ``r_{c,s}^{(Fk)} = ln(P_s(c_k(s-1)) / P_{s-1}(c_k(s-1)))`` even on roll seam
  days where ``c_k(s) != c_k(s-1)``; never forms a cross-contract close ratio.
* Signed calendar spreads (long +1 / short -1) with conservative native CME ICS costs ($4.50/side = $9.00/RT + 1-2
  tick spread slippage per side) and 25% SPAN intra-commodity spread margin.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal

from macrosentiment.core.calendar_spreads import (
    SPREAD_COMM_PER_SIDE_USD,
    SPREAD_MARGIN_FRAC_OF_OUTRIGHT,
    SPREAD_MAX_GAP_LOSS_FRAC,
    SPREAD_PORTFOLIO_MARGIN_CAP,
    SPREAD_ROLL_BUFFER_BDAYS,
    ContractYM,
    SpreadPair,
    format_pair_leg,
    is_same_crop_year,
    spread_margin_per_contract,
    spread_tail_gap_cap_lots,
)
from macrosentiment.core.commodity import (
    COMMODITY_17_ROOTS,
    SPECS,
    ContractSpec,
    cycle_contracts,
    is_bday,
    roll_date,
)

E1Arm = Literal["E1a", "E1b", "E1a+E1b"]
E1_ARMS: tuple[E1Arm, ...] = ("E1a", "E1b", "E1a+E1b")

# Hard pre-holdout firewall (2023-12-13 -> 2026-12-15 reserved untouched)
E1_PRE_HOLDOUT_END: date = date(2023, 12, 12)
E1_HOLDOUT_DAYS: int = 756

# Canonical 12 S&P GSCI CME commodity roots (published index membership)
E1A_GSCI_ROOTS: tuple[str, ...] = (
    "CL",
    "RB",
    "HO",
    "NG",
    "GC",
    "SI",
    "HG",
    "ZC",
    "ZS",
    "ZW",
    "LE",
    "HE",
)
# All 17 CME physical commodities in data/licensed_cme31/
E1B_ROOTS: tuple[str, ...] = COMMODITY_17_ROOTS

# Published S&P GSCI active contract delivery months per root
E1A_GSCI_ACTIVE_MONTHS: dict[str, tuple[int, ...]] = {
    "CL": (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12),
    "RB": (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12),
    "HO": (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12),
    "NG": (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12),
    "GC": (2, 4, 6, 8, 10, 12),
    "SI": (3, 5, 7, 9, 12),
    "HG": (3, 5, 7, 9, 12),
    "ZC": (3, 5, 7, 9, 12),
    "ZS": (1, 3, 5, 7, 11),
    "ZW": (3, 5, 7, 9, 12),
    "LE": (2, 4, 6, 8, 10, 12),
    "HE": (2, 4, 6, 7, 8, 10, 12),
}

# Frozen Program E1 parameters (docs/PREREGISTRATION_E1_ROLL_BASIS_MOM.md)
E1A_PHASE1_ENTRY_BD: int = 1
E1A_PHASE1_EXIT_BD: int = 6
E1A_PHASE2_ENTRY_BD: int = 9
E1A_PHASE2_EXIT_BD: int = 14
E1A_MIN_WARMUP_DAYS: int = 20
E1A_STOP_ATR: float = 3.0

E1B_LOOKBACK_DAYS: int = 126
E1B_MIN_ELIGIBLE_ROOTS: int = 6
E1B_STOP_ATR: float = 3.5

E1_VOL_TARGET_ANN: float = 0.10
E1_RISK_FRAC: float = 0.005
E1_MAX_LOTS_250K: int = 10
E1_MAX_LOTS_1M: int = 40
E1_STRESSED_ATR_MULT: float = 1.5

ContractOHLC = tuple[float, float, float, float]  # (open, high, low, close)


def cme_month_business_days(year: int, month: int, hol: frozenset[date]) -> list[date]:
    """Return ordered CME/NYSE trading dates in ``(year, month)`` using frozen ``us_market_holidays``."""
    out: list[date] = []
    cur = date(year, month, 1)
    while cur.month == month:
        if is_bday(cur, hol):
            out.append(cur)
        cur += timedelta(days=1)
    return out


def next_month_ym(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def gsci_roll_pair_for_month(root: str, year: int, month: int) -> SpreadPair | None:
    """Return ``(c_out, c_in)`` if ``(year, month)`` is a published S&P GSCI roll month for ``root``.

    S&P GSCI rolls out of an active contract expiring in ``next_month`` into the subsequent active GSCI
    contract during business days 5-9 of ``(year, month)``.
    """
    active_months = E1A_GSCI_ACTIVE_MONTHS.get(root)
    if not active_months:
        return None
    out_y, out_m = next_month_ym(year, month)
    if out_m not in active_months:
        return None
    idx = active_months.index(out_m)
    if idx + 1 < len(active_months):
        in_y, in_m = out_y, active_months[idx + 1]
    else:
        in_y, in_m = out_y + 1, active_months[0]
    return (out_y, out_m), (in_y, in_m)


def is_same_crop_year_e1(root: str, near: ContractYM, far: ContractYM) -> bool:
    """Same-crop-year hygiene check extending ``is_same_crop_year`` to KC Wheat (``KE`` = Jul->May)."""
    if root == "KE":
        return is_same_crop_year("ZW", near, far)
    return is_same_crop_year(root, near, far)


def select_e1b_pair(
    spec: ContractSpec,
    rebalance_date: date,
    next_month_bd1: date,
    hol: frozenset[date],
    *,
    buffer_bdays: int = SPREAD_ROLL_BUFFER_BDAYS,
) -> SpreadPair | None:
    """Select the active same-crop spread pair for ``E1b`` on month-start ``rebalance_date``.

    Rolls proactively to ``(c2, c3)`` if ``c1`` reaches its 5-bday FND/LTD buffer before ``next_month_bd1``.
    If the chosen pair bridges grain crop marketing years, falls back to ``(c2, c3)`` if same-crop; else ``None``.
    """
    c1, c2, c3 = cycle_contracts(spec, rebalance_date, count=3, buffer_bdays=buffer_bdays, hol=hol)
    c1_roll = roll_date(spec, c1[0], c1[1], buffer_bdays=buffer_bdays, hol=hol)
    if c1_roll < next_month_bd1:
        cand = (c2, c3)
        return cand if is_same_crop_year_e1(spec.root, cand[0], cand[1]) else None
    if is_same_crop_year_e1(spec.root, c1, c2):
        return (c1, c2)
    if is_same_crop_year_e1(spec.root, c2, c3):
        return (c2, c3)
    return None


def compute_held_leg_log_return(
    contract_bars: Mapping[ContractYM, Mapping[date, ContractOHLC]],
    prev_contract: ContractYM,
    cur_contract: ContractYM,
    prev_date: date,
    cur_date: date,
) -> tuple[float, bool]:
    """Compute exact held-contract daily log return on session ``cur_date`` (frozen §3 seam-day rule).

    Always evaluates ``ln(P_cur(prev_contract) / P_prev(prev_contract))`` even when
    ``cur_contract != prev_contract``. Falls back to ``cur_contract`` only if ``prev_contract`` lacks
    strictly positive closes on both dates; never forms a cross-contract ratio.
    Returns ``(log_ret, missing_flag)``.
    """
    prev_bar_old = contract_bars.get(prev_contract, {}).get(prev_date)
    cur_bar_old = contract_bars.get(prev_contract, {}).get(cur_date)
    if prev_bar_old is not None and cur_bar_old is not None and prev_bar_old[3] > 0.0 and cur_bar_old[3] > 0.0:
        return math.log(cur_bar_old[3] / prev_bar_old[3]), False

    if cur_contract != prev_contract:
        prev_bar_new = contract_bars.get(cur_contract, {}).get(prev_date)
        cur_bar_new = contract_bars.get(cur_contract, {}).get(cur_date)
        if prev_bar_new is not None and cur_bar_new is not None and prev_bar_new[3] > 0.0 and cur_bar_new[3] > 0.0:
            return math.log(cur_bar_new[3] / prev_bar_new[3]), False

    return 0.0, True


def compute_basis_momentum_weights(
    scores: Mapping[str, float],
    *,
    min_roots: int = E1B_MIN_ELIGIBLE_ROOTS,
) -> dict[str, float]:
    """Compute cross-sectional demeaned linear rank weights summing to 0 with L1 norm 1."""
    clean = [(r, float(v)) for r, v in scores.items() if math.isfinite(v)]
    n = len(clean)
    if n < min_roots:
        return {}
    clean.sort(key=lambda kv: (kv[1], kv[0]))
    # Average ranks for exact ties (1-indexed)
    ranks: dict[str, float] = {}
    i = 0
    while i < n:
        j = i + 1
        while j < n and clean[j][1] == clean[i][1]:
            j += 1
        avg_rank = 0.5 * ((i + 1) + j)
        for k in range(i, j):
            ranks[clean[k][0]] = avg_rank
        i = j

    mid = 0.5 * (n + 1)
    raw = {r: ranks[r] - mid for r in ranks}
    denom = sum(abs(v) for v in raw.values())
    if denom <= 0.0:
        return {}
    return {r: v / denom for r, v in raw.items()}


def max_lots_for_equity(starting_equity: float) -> int:
    """Frozen per-root lot ceiling: 10 at $250k primary tier, 40 at $1M diagnostic tier."""
    return E1_MAX_LOTS_1M if starting_equity >= 750_000.0 else E1_MAX_LOTS_250K


def size_e1_spread_lots(
    *,
    equity: float,
    spread_atr: float,
    spread_std_20: float | None,
    spec: ContractSpec,
    margin_available: float,
    vol_share: float,
    stop_atr_mult: float,
    max_lots: int,
    m_cb: float = 1.0,
    stressed: bool = False,
    vol_target_ann: float = E1_VOL_TARGET_ANN,
    risk_frac: float = E1_RISK_FRAC,
    outright_price: float | None = None,
    max_hist_shock_pts: float | None = None,
    max_gap_loss_frac: float = SPREAD_MAX_GAP_LOSS_FRAC,
) -> tuple[int, str]:
    """Size whole full-size CME calendar spread contracts under vol-target, stop-risk, tail-gap, margin, and lot caps."""
    if equity <= 0.0 or not math.isfinite(equity) or m_cb <= 0.0:
        return 0, "breaker_halted"
    if spread_atr <= 0.0 or not math.isfinite(spread_atr) or vol_share <= 0.0:
        return 0, "invalid_inputs"
    if margin_available <= 0.0 or not math.isfinite(margin_available):
        return 0, "margin_exhausted"

    pv = float(spec.point_value)
    daily_sp_vol = max(spread_std_20 or 0.0, spread_atr, spec.tick)
    daily_dollar_vol = daily_sp_vol * pv
    target_daily_dollar_vol = (equity * vol_target_ann / math.sqrt(252.0)) * vol_share * m_cb
    vol_lots = math.floor(target_daily_dollar_vol / max(daily_dollar_vol, 1e-9))

    stop_dist = max(stop_atr_mult * spread_atr, 4.0 * spec.tick)
    risk_per_spread = stop_dist * pv
    stop_lots = math.floor((equity * risk_frac * m_cb) / max(risk_per_spread, 1e-9))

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

    raw_min = min(vol_lots, stop_lots, gap_lots, margin_lots, max_lots)
    if raw_min <= 0:
        if margin_lots <= 0:
            return 0, "margin_cap"
        if gap_lots <= 0 and min(vol_lots, stop_lots) > 0:
            return 0, "tail_gap_cap"
        if vol_lots <= 0:
            return 0, "vol_lot_rounding"
        return 0, "stop_lot_rounding"
    if raw_min == max_lots and max_lots < min(vol_lots, stop_lots, gap_lots, margin_lots):
        return raw_min, "max_lots_cap"
    if raw_min == margin_lots and margin_lots < min(vol_lots, stop_lots, gap_lots):
        return raw_min, "margin_cap"
    if raw_min == gap_lots and gap_lots < min(vol_lots, stop_lots):
        return raw_min, "tail_gap_cap"
    if raw_min == vol_lots and vol_lots <= stop_lots:
        return raw_min, "vol_target"
    return raw_min, "stop_risk_budget"


@dataclass
class OpenSignedSpreadPosition:
    sleeve: Literal["E1a", "E1b"]
    root: str
    near: ContractYM
    far: ContractYM
    side: int  # +1 = long (near - far), -1 = short (near - far)
    trigger: str
    entry_date: date
    planned_exit_date: date | None
    qty: int
    raw_entry_open: float
    entry_slip_pts: float
    entry_spread: float  # raw_entry_open + side * entry_slip_pts
    entry_comm_usd: float
    entry_spread_atr: float
    stop_atr_mult: float
    mark_spread: float
    margin_usd: float
    days_held: int = 0
    pending_exit_reason: str | None = None
    pending_exit_stressed: bool = False

    def unrealized_pnl(self) -> float:
        pv = SPECS[self.root].point_value
        return self.side * (self.mark_spread - self.entry_spread) * pv * self.qty


@dataclass(frozen=True)
class ClosedSignedSpreadTrade:
    sleeve: str
    root: str
    near: str
    far: str
    side: int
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


def close_signed_spread_position(
    pos: OpenSignedSpreadPosition,
    *,
    exit_date: date,
    raw_exit_open: float,
    exit_reason: str,
    stressed_exit: bool,
) -> tuple[ClosedSignedSpreadTrade, float]:
    """Compute exact double-entry settlement cash delta and ``ClosedSignedSpreadTrade`` for a signed spread."""
    spec = SPECS[pos.root]
    pv = float(spec.point_value)
    exit_slip_pts = (2 if stressed_exit else 1) * spec.tick
    exec_exit_sp = raw_exit_open - pos.side * exit_slip_pts
    exit_comm = SPREAD_COMM_PER_SIDE_USD * pos.qty

    gross_pnl = pos.side * (raw_exit_open - pos.raw_entry_open) * pv * pos.qty
    slip_usd = (pos.entry_slip_pts + exit_slip_pts) * pv * pos.qty
    comm_usd = pos.entry_comm_usd + exit_comm
    net_pnl = pos.side * (exec_exit_sp - pos.entry_spread) * pv * pos.qty - comm_usd
    # Cash already deducted pos.entry_comm_usd on entry day; settle price PnL - exit_comm now.
    cash_delta = pos.side * (exec_exit_sp - pos.entry_spread) * pv * pos.qty - exit_comm

    trade = ClosedSignedSpreadTrade(
        sleeve=pos.sleeve,
        root=pos.root,
        near=format_pair_leg(spec, pos.near),
        far=format_pair_leg(spec, pos.far),
        side=pos.side,
        same_crop_year=is_same_crop_year_e1(pos.root, pos.near, pos.far),
        trigger=pos.trigger,
        entry_date=pos.entry_date.isoformat(),
        exit_date=exit_date.isoformat(),
        exit_reason=exit_reason,
        qty=pos.qty,
        days_held=pos.days_held,
        raw_entry_open=round(pos.raw_entry_open, 6),
        raw_exit_open=round(raw_exit_open, 6),
        gross_pnl_usd=round(gross_pnl, 2),
        slippage_usd=round(slip_usd, 2),
        commission_usd=round(comm_usd, 2),
        net_pnl_usd=round(net_pnl, 2),
    )
    return trade, cash_delta


def evaluate_e1_verdicts(
    primary_250k: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Apply frozen §4 single-tier ($250k primary ONLY) pass/kill rules and unified holdout-opening gate."""

    def _positive_sectors(arm_res: Mapping[str, Any]) -> int:
        by_sec = arm_res.get("by_sector", {})
        return sum(1 for v in by_sec.values() if float(v.get("net_pnl_usd", 0.0)) > 0.0)

    def _positive_years_frac(arm_res: Mapping[str, Any]) -> float:
        by_yr = arm_res.get("pnl_by_year", {})
        if not by_yr:
            return 0.0
        pos = sum(1 for v in by_yr.values() if float(v) > 0.0)
        return pos / len(by_yr)

    def _clears_holdout_five(arm_res: Mapping[str, Any]) -> bool:
        lomo = arm_res.get("lomo_drop_top1") or {}
        lomo_exsh = float(lomo.get("pooled_excess_sharpe", -999.0))
        return (
            float(arm_res.get("pooled_excess_sharpe", -999.0)) >= 0.50
            and float(arm_res.get("pooled_psr_gt_zero", 0.0)) >= 0.95
            and int(arm_res.get("positive_folds", 0)) >= 3
            and lomo_exsh >= 0.25
            and float(arm_res.get("net_pnl_ex_2022_usd", -1.0)) > 0.0
            and _positive_sectors(arm_res) >= 2
        )

    out_arms: dict[str, dict[str, Any]] = {}

    e1a = primary_250k["E1a"]
    e1a_lomo_net = float((e1a.get("lomo_drop_top1") or {}).get("net_pnl_usd", -1.0))
    e1a_exsh = float(e1a.get("pooled_excess_sharpe", -999.0))
    e1a_stage1 = (
        e1a_exsh >= 0.40
        and float(e1a.get("pooled_psr_gt_zero", 0.0)) >= 0.90
        and _positive_years_frac(e1a) >= 0.60
        and _positive_sectors(e1a) >= 2
        and e1a_lomo_net > 0.0
        and float(e1a.get("net_pnl_ex_2022_usd", -1.0)) > 0.0
    )
    e1a_holdout = _clears_holdout_five(e1a)
    out_arms["E1a"] = {
        "deciding_tier": "primary_250k_whole",
        "stage1_viability_pass": bool(e1a_stage1),
        "killed": bool(e1a_exsh < 0.0),
        "clears_holdout_gate": bool(e1a_holdout),
        "positive_years_frac": round(_positive_years_frac(e1a), 3),
        "positive_sectors": _positive_sectors(e1a),
    }

    e1b = primary_250k["E1b"]
    e1b_lomo_net = float((e1b.get("lomo_drop_top1") or {}).get("net_pnl_usd", -1.0))
    e1b_exsh = float(e1b.get("pooled_excess_sharpe", -999.0))
    e1b_turn = float(e1b.get("max_root_rt_per_year", 999.0))
    e1b_stage1 = (
        e1b_exsh >= 0.40
        and float(e1b.get("pooled_psr_gt_zero", 0.0)) >= 0.90
        and int(e1b.get("positive_folds", 0)) >= 3
        and e1b_lomo_net > 0.0
        and float(e1b.get("net_pnl_ex_2022_usd", -1.0)) > 0.0
        and e1b_turn <= 30.0
    )
    e1b_holdout = _clears_holdout_five(e1b)
    out_arms["E1b"] = {
        "deciding_tier": "primary_250k_whole",
        "stage1_viability_pass": bool(e1b_stage1),
        "killed": bool(e1b_exsh < 0.0),
        "clears_holdout_gate": bool(e1b_holdout),
        "positive_sectors": _positive_sectors(e1b),
        "max_root_rt_per_year": round(e1b_turn, 2),
    }

    comb = primary_250k["E1a+E1b"]
    comb_exsh = float(comb.get("pooled_excess_sharpe", -999.0))
    best_single_exsh = max(e1a_exsh, e1b_exsh)
    comb_beats_single = comb_exsh > best_single_exsh
    comb_holdout = _clears_holdout_five(comb)
    out_arms["E1a+E1b"] = {
        "deciding_tier": "primary_250k_whole",
        "stage1_viability_pass": bool(comb_holdout),
        "beats_stronger_standalone": bool(comb_beats_single),
        "killed": bool(comb_exsh < 0.35 or not comb_beats_single),
        "clears_holdout_gate": bool(comb_holdout and comb_beats_single),
        "positive_sectors": _positive_sectors(comb),
    }

    # Single unified selection rule (§4): at most ONE arm may open the confirmation holdout
    authorized_arm: str | None = None
    if comb_holdout and comb_beats_single:
        authorized_arm = "E1a+E1b"
    else:
        passing_singles: list[tuple[float, str]] = []
        if e1a_holdout:
            passing_singles.append((e1a_exsh, "E1a"))
        if e1b_holdout:
            passing_singles.append((e1b_exsh, "E1b"))
        if passing_singles:
            passing_singles.sort(reverse=True)
            authorized_arm = passing_singles[0][1]

    return {
        "prereg_doc": "docs/PREREGISTRATION_E1_ROLL_BASIS_MOM.md",
        "deciding_tier": "primary_250k_whole",
        "diagnostic_tiers_cannot_open_holdout": True,
        "arms": out_arms,
        "holdout_authorized": authorized_arm is not None,
        "authorized_arm": authorized_arm,
    }


__all__ = [
    "E1A_GSCI_ACTIVE_MONTHS",
    "E1A_GSCI_ROOTS",
    "E1A_MIN_WARMUP_DAYS",
    "E1A_PHASE1_ENTRY_BD",
    "E1A_PHASE1_EXIT_BD",
    "E1A_PHASE2_ENTRY_BD",
    "E1A_PHASE2_EXIT_BD",
    "E1A_STOP_ATR",
    "E1B_LOOKBACK_DAYS",
    "E1B_MIN_ELIGIBLE_ROOTS",
    "E1B_ROOTS",
    "E1B_STOP_ATR",
    "E1_ARMS",
    "E1_HOLDOUT_DAYS",
    "E1_MAX_LOTS_1M",
    "E1_MAX_LOTS_250K",
    "E1_PRE_HOLDOUT_END",
    "E1_RISK_FRAC",
    "E1_STRESSED_ATR_MULT",
    "E1_VOL_TARGET_ANN",
    "SPREAD_COMM_PER_SIDE_USD",
    "SPREAD_MARGIN_FRAC_OF_OUTRIGHT",
    "SPREAD_PORTFOLIO_MARGIN_CAP",
    "ClosedSignedSpreadTrade",
    "ContractOHLC",
    "E1Arm",
    "OpenSignedSpreadPosition",
    "cme_month_business_days",
    "close_signed_spread_position",
    "compute_basis_momentum_weights",
    "compute_held_leg_log_return",
    "evaluate_e1_verdicts",
    "gsci_roll_pair_for_month",
    "is_same_crop_year_e1",
    "max_lots_for_equity",
    "next_month_ym",
    "select_e1b_pair",
    "size_e1_spread_lots",
]

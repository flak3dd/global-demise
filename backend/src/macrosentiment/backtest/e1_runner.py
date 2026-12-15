"""Purged walk-forward pre-holdout backtest runner for frozen Program E1 (`E1a`, `E1b`, `E1a+E1b`).

Frozen specification: ``docs/PREREGISTRATION_E1_ROLL_BASIS_MOM.md`` (commit ``2a63b43``).

Hard firewall: NEVER loads or inspects any contract bar after ``E1_PRE_HOLDOUT_END = date(2023, 12, 12)``.
Executes strictly at ``--next-open`` on exact same-pair Open prices with native CME ICS spread costs,
enforces monotonic ``M >= 20`` trial registration across both primary ($250k) and diagnostic ($1M) tiers,
and applies §4's single-tier ($250k primary only) decision table and unified holdout-opening gate.
"""

from __future__ import annotations

import csv
import math
import statistics
from collections import deque
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

from macrosentiment.backtest.runner import _daily_deflated_sharpe, _sharpe_and_psr
from macrosentiment.backtest.stitched_data import parse_contract_symbol
from macrosentiment.core.calendar_spreads import (
    SPREAD_COMM_PER_SIDE_USD,
    SPREAD_PORTFOLIO_MARGIN_CAP,
    SPREAD_ROLL_BUFFER_BDAYS,
    CausalSpreadStats,
    ContractYM,
    SpreadPair,
    active_prompt_spread_pair,
    spread_margin_per_contract,
)
from macrosentiment.core.commodity import (
    SPECS,
    cycle_contracts,
    holidays_for_range,
    roll_date,
    settlement_utc,
)
from macrosentiment.core.risk import CircuitBreaker
from macrosentiment.core.roll_basis_spreads import (
    E1_ARMS,
    E1_HOLDOUT_DAYS,
    E1_PRE_HOLDOUT_END,
    E1_STRESSED_ATR_MULT,
    E1A_GSCI_ROOTS,
    E1A_MIN_WARMUP_DAYS,
    E1A_PHASE1_ENTRY_BD,
    E1A_PHASE1_EXIT_BD,
    E1A_PHASE2_ENTRY_BD,
    E1A_PHASE2_EXIT_BD,
    E1A_STOP_ATR,
    E1B_LOOKBACK_DAYS,
    E1B_MIN_ELIGIBLE_ROOTS,
    E1B_ROOTS,
    E1B_STOP_ATR,
    ClosedSignedSpreadTrade,
    ContractOHLC,
    E1Arm,
    OpenSignedSpreadPosition,
    close_signed_spread_position,
    cme_month_business_days,
    compute_basis_momentum_weights,
    compute_held_leg_log_return,
    evaluate_e1_verdicts,
    gsci_roll_pair_for_month,
    max_lots_for_equity,
    next_month_ym,
    select_e1b_pair,
    size_e1_spread_lots,
)
from macrosentiment.core.trial_registry import TrialRegistry
from macrosentiment.data.commodities_feed import _sanitize_cnbc_ohlc

RawContractsByRoot = dict[str, dict[ContractYM, dict[date, ContractOHLC]]]
PosKey = tuple[Literal["E1a", "E1b"], str]


def load_preholdout_contracts_e1(
    csv_dir: Path,
    roots: Sequence[str] = E1B_ROOTS,
    *,
    max_date: date = E1_PRE_HOLDOUT_END,
) -> RawContractsByRoot:
    """Load exact per-contract OHLC strictly firewalled to ``date <= max_date`` (never reads holdout)."""
    if max_date > E1_PRE_HOLDOUT_END:
        raise ValueError(
            f"Program E1 holdout firewall violation: max_date={max_date} > {E1_PRE_HOLDOUT_END}"
        )
    want = set(roots)
    out: RawContractsByRoot = {r: {} for r in roots}
    for root in roots:
        csv_path = csv_dir / f"{root}_contracts.csv"
        if not csv_path.is_file():
            continue
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                norm = {k.strip().lower(): (v.strip() if isinstance(v, str) else v) for k, v in row.items() if k}
                sym = norm.get("contract") or norm.get("symbol") or ""
                parsed = parse_contract_symbol(sym) if sym else None
                if parsed is None or parsed[0] != root or parsed[0] not in want:
                    continue
                raw_dt = norm.get("date") or norm.get("ts_event") or norm.get("timestamp") or ""
                if len(raw_dt) < 10:
                    continue
                try:
                    d = date.fromisoformat(raw_dt[:10])
                    if d > max_date:
                        continue
                    o = float(norm["open"])
                    h = float(norm["high"])
                    lo = float(norm["low"])
                    c = float(norm["close"])
                except (KeyError, TypeError, ValueError):
                    continue
                cleaned = _sanitize_cnbc_ohlc(o, h, lo, c)
                if cleaned is None:
                    continue
                out[root].setdefault((parsed[1], parsed[2]), {})[d] = cleaned
    return out


@dataclass(frozen=True)
class E1Config:
    arm: E1Arm = "E1a"
    roots: tuple[str, ...] = E1B_ROOTS
    starting_equity: float = 250_000.0
    tbill_rate: float = 0.0425
    start_date: date = date(2014, 12, 1)
    oos_warmup_days: int = 126  # allows Cohort A E1b 126d warmup before Fold 1 starts
    exclude_roots: tuple[str, ...] = ()


@dataclass
class _PendingE1Entry:
    sleeve: Literal["E1a", "E1b"]
    root: str
    near: ContractYM
    far: ContractYM
    side: int
    trigger: str
    target_date: date
    max_entry_date: date
    planned_exit_date: date | None
    spread_atr: float
    spread_std_20: float | None
    vol_share: float
    stop_atr_mult: float
    stressed: bool


def _pair_ohlc(
    contracts_by_root: RawContractsByRoot, root: str, pair: SpreadPair, d: date
) -> tuple[ContractOHLC, ContractOHLC] | None:
    c_map = contracts_by_root.get(root, {})
    n_bar = c_map.get(pair[0], {}).get(d)
    f_bar = c_map.get(pair[1], {}).get(d)
    if n_bar is None or f_bar is None:
        return None
    return n_bar, f_bar


def _pair_close(contracts_by_root: RawContractsByRoot, root: str, pair: SpreadPair, d: date) -> float | None:
    p = _pair_ohlc(contracts_by_root, root, pair, d)
    return None if p is None else (p[0][3] - p[1][3])


def _e1a_month_schedule(
    year: int,
    month: int,
    roots: Sequence[str],
    hol: frozenset[date],
) -> dict[str, list[tuple[str, int, SpreadPair, date, date, date]]]:
    """Build deterministic E1a Phase 1/2 legs for ``(year, month)`` per root.

    Each tuple is ``(trigger, side, pair, entry_bd, max_entry_bd, exit_bd)``.
    Phase 2 is skipped cleanly whenever ``BD 14`` breaches the 5-bday FND/LTD ``roll_date`` on ``c_out``.
    """
    bds = cme_month_business_days(year, month, hol)
    if len(bds) < E1A_PHASE2_EXIT_BD:
        return {}
    bd1 = bds[E1A_PHASE1_ENTRY_BD - 1]
    bd2 = bds[E1A_PHASE1_ENTRY_BD]
    bd6 = bds[E1A_PHASE1_EXIT_BD - 1]
    bd9 = bds[E1A_PHASE2_ENTRY_BD - 1]
    bd10 = bds[E1A_PHASE2_ENTRY_BD]
    bd14 = bds[E1A_PHASE2_EXIT_BD - 1]

    out: dict[str, list[tuple[str, int, SpreadPair, date, date, date]]] = {}
    for r in roots:
        if r not in E1A_GSCI_ROOTS:
            continue
        pair = gsci_roll_pair_for_month(r, year, month)
        if pair is None:
            continue
        spec = SPECS[r]
        rd = roll_date(spec, pair[0][0], pair[0][1], buffer_bdays=SPREAD_ROLL_BUFFER_BDAYS, hol=hol)
        legs: list[tuple[str, int, SpreadPair, date, date, date]] = []
        if bd6 <= rd:
            legs.append(("E1a_P1_preroll_short", -1, pair, bd1, bd2, bd6))
        if bd14 <= rd:
            legs.append(("E1a_P2_postroll_long", +1, pair, bd9, bd10, bd14))
        if legs:
            out[r] = legs
    return out


def _run_e1_window(
    contracts_by_root: RawContractsByRoot,
    cfg: E1Config,
    *,
    all_dates: Sequence[date],
    oos_start: date,
    oos_end: date,
    hol: frozenset[date],
) -> dict[str, Any]:
    """Run one strictly causal Program E1 window: warmup on ``[start_date, oos_start)``, trade on ``[oos_start, oos_end]``."""
    excluded = set(cfg.exclude_roots)
    active_e1a_roots = tuple(r for r in E1A_GSCI_ROOTS if r in cfg.roots and r not in excluded)
    active_e1b_roots = tuple(r for r in E1B_ROOTS if r in cfg.roots and r not in excluded)
    all_roots = tuple(dict.fromkeys((*active_e1a_roots, *active_e1b_roots)))

    win_dates = [d for d in all_dates if cfg.start_date <= d <= oos_end]
    if not win_dates:
        raise ValueError(f"No sessions in window [{cfg.start_date}, {oos_end}]")

    stats: dict[str, CausalSpreadStats] = {r: CausalSpreadStats() for r in all_roots}
    abs_deltas_60: dict[str, deque[float]] = {r: deque(maxlen=60) for r in all_roots}
    obs_count: dict[str, int] = dict.fromkeys(all_roots, 0)
    # Strictly causal held-contract log return buffers (126d window) per root
    leg1_rets: dict[str, deque[float]] = {r: deque(maxlen=E1B_LOOKBACK_DAYS) for r in all_roots}
    leg2_rets: dict[str, deque[float]] = {r: deque(maxlen=E1B_LOOKBACK_DAYS) for r in all_roots}
    prev_cycle_by_root: dict[str, tuple[ContractYM, ContractYM]] = {}
    prev_date_by_root: dict[str, date] = {}

    missing_leg_return_days = 0
    skipped_rolls = 0

    cash = float(cfg.starting_equity)
    tbill_total = 0.0
    positions: dict[PosKey, OpenSignedSpreadPosition] = {}
    pending: dict[PosKey, _PendingE1Entry] = {}
    closed_trades: list[ClosedSignedSpreadTrade] = []
    gate_blocks: dict[str, int] = {}

    breaker = CircuitBreaker()
    breaker.new_session(cfg.starting_equity)
    eq_20d: deque[float] = deque([cfg.starting_equity], maxlen=20)
    max_lots = max_lots_for_equity(cfg.starting_equity)

    daily_eq: list[tuple[date, float]] = []
    daily_traded: list[bool] = []
    sleeve_daily_pnl: dict[str, list[float]] = {"E1a": [], "E1b": []}
    margin_utils: list[float] = []
    peak_eq = cfg.starting_equity
    max_dd = 0.0

    # Precompute E1a monthly roll schedules (deterministic calendar, zero price lookahead)
    month_keys = sorted({(d.year, d.month) for d in win_dates})
    month_bds_cache: dict[tuple[int, int], list[date]] = {
        ym: cme_month_business_days(ym[0], ym[1], hol) for ym in month_keys
    }
    e1a_sched_cache: dict[tuple[int, int], dict[str, list[tuple[str, int, SpreadPair, date, date, date]]]] = {
        ym: _e1a_month_schedule(ym[0], ym[1], active_e1a_roots, hol) for ym in month_keys
    }
    # Map each trading date -> whether it is the last CME session of its calendar month
    last_day_of_month: set[date] = set()
    for ym, bds in month_bds_cache.items():
        if bds:
            # Find last session in win_dates belonging to ym
            ym_dates = [d for d in win_dates if (d.year, d.month) == ym]
            if ym_dates:
                last_day_of_month.add(ym_dates[-1])

    e1a_vol_budget = 0.50 if cfg.arm == "E1a+E1b" else (1.0 if cfg.arm == "E1a" else 0.0)
    e1b_vol_budget = 0.50 if cfg.arm == "E1a+E1b" else (1.0 if cfg.arm == "E1b" else 0.0)

    for idx, d in enumerate(win_dates):
        in_oos = d >= oos_start
        filled_today = False
        closed_today = 0
        sleeve_pnl_today = {"E1a": 0.0, "E1b": 0.0}

        if in_oos:
            eq_open_session = cash + sum(p.unrealized_pnl() for p in positions.values())
            breaker.new_session(eq_open_session)

            # 1. Execute pending exits at day d OPEN on exact same (near, far) pair.
            for pk in list(positions.keys()):
                pos = positions[pk]
                if pos.pending_exit_reason is None:
                    # Also execute scheduled E1a exit date directly at day d OPEN
                    if pos.planned_exit_date is not None and d >= pos.planned_exit_date:
                        pos.pending_exit_reason = "scheduled_roll_exit"
                    else:
                        continue
                ohlc = _pair_ohlc(contracts_by_root, pos.root, (pos.near, pos.far), d)
                if ohlc is None:
                    # Deterministic fallback: shift exit up to +1 session within month if quote missing
                    if pos.planned_exit_date is not None and d == pos.planned_exit_date:
                        continue
                    raw_exit_open = pos.mark_spread
                else:
                    raw_exit_open = ohlc[0][0] - ohlc[1][0]

                prev_unrl = pos.unrealized_pnl()
                tr, cash_delta = close_signed_spread_position(
                    pos,
                    exit_date=d,
                    raw_exit_open=raw_exit_open,
                    exit_reason=pos.pending_exit_reason or "exit",
                    stressed_exit=pos.pending_exit_stressed,
                )
                cash += cash_delta
                # Daily sleeve PnL delta = cash_delta - prev_unrl (already captured through yesterday's mark)
                sleeve_pnl_today[pos.sleeve] += cash_delta - prev_unrl
                closed_trades.append(tr)
                del positions[pk]
                filled_today = True
                closed_today += 1

            # 2. Execute pending entries whose target_date <= d <= max_entry_date at day d OPEN.
            for pk in list(pending.keys()):
                pend = pending[pk]
                if d < pend.target_date:
                    continue
                if d > pend.max_entry_date:
                    del pending[pk]
                    if pend.sleeve == "E1a":
                        skipped_rolls += 1
                    gate_blocks["entry_window_missed"] = gate_blocks.get("entry_window_missed", 0) + 1
                    continue
                if pk in positions:
                    del pending[pk]
                    continue

                ohlc = _pair_ohlc(contracts_by_root, pend.root, (pend.near, pend.far), d)
                if ohlc is None:
                    if d < pend.max_entry_date:
                        continue  # deterministic [BD k, BD k+1] fallback
                    del pending[pk]
                    if pend.sleeve == "E1a":
                        skipped_rolls += 1
                    gate_blocks["missing_pair_open"] = gate_blocks.get("missing_pair_open", 0) + 1
                    continue

                del pending[pk]
                n_bar, f_bar = ohlc
                if n_bar[0] <= 0.0 or f_bar[0] <= 0.0 or n_bar[3] <= 0.0 or f_bar[3] <= 0.0:
                    if pend.sleeve == "E1a":
                        skipped_rolls += 1
                    gate_blocks["non_positive_price"] = gate_blocks.get("non_positive_price", 0) + 1
                    continue

                m_cb = breaker.risk_scale()
                if m_cb <= 0.0:
                    gate_blocks["breaker"] = gate_blocks.get("breaker", 0) + 1
                    continue

                spec = SPECS[pend.root]
                used_margin = sum(p.margin_usd for p in positions.values())
                eq_now = cash + sum(p.unrealized_pnl() for p in positions.values())
                margin_free = max(0.0, SPREAD_PORTFOLIO_MARGIN_CAP * eq_now - used_margin)

                qty, bind = size_e1_spread_lots(
                    equity=eq_now,
                    spread_atr=pend.spread_atr,
                    spread_std_20=pend.spread_std_20,
                    spec=spec,
                    margin_available=margin_free,
                    vol_share=pend.vol_share,
                    stop_atr_mult=pend.stop_atr_mult,
                    max_lots=max_lots,
                    m_cb=m_cb,
                    stressed=pend.stressed,
                )
                if qty <= 0:
                    gate_blocks[bind] = gate_blocks.get(bind, 0) + 1
                    continue

                raw_entry_open = n_bar[0] - f_bar[0]
                entry_slip_pts = (2 if pend.stressed else 1) * spec.tick
                exec_entry_sp = raw_entry_open + pend.side * entry_slip_pts
                entry_comm = SPREAD_COMM_PER_SIDE_USD * qty
                cash -= entry_comm
                mark_sp = n_bar[3] - f_bar[3]
                margin_req = spread_margin_per_contract(spec, stressed=pend.stressed) * qty
                new_pos = OpenSignedSpreadPosition(
                    sleeve=pend.sleeve,
                    root=pend.root,
                    near=pend.near,
                    far=pend.far,
                    side=pend.side,
                    trigger=pend.trigger,
                    entry_date=d,
                    planned_exit_date=pend.planned_exit_date,
                    qty=qty,
                    raw_entry_open=raw_entry_open,
                    entry_slip_pts=entry_slip_pts,
                    entry_spread=exec_entry_sp,
                    entry_comm_usd=entry_comm,
                    entry_spread_atr=pend.spread_atr,
                    stop_atr_mult=pend.stop_atr_mult,
                    mark_spread=mark_sp,
                    margin_usd=margin_req,
                    days_held=0,
                )
                positions[pk] = new_pos
                sleeve_pnl_today[pend.sleeve] += new_pos.unrealized_pnl() - entry_comm
                filled_today = True

            # 3. Mark open positions to day d CLOSE (for positions entered BEFORE today)
            for _pk, pos in positions.items():
                if pos.entry_date == d:
                    pos.days_held = 1
                    continue
                prev_unrl = pos.unrealized_pnl()
                ohlc = _pair_ohlc(contracts_by_root, pos.root, (pos.near, pos.far), d)
                if ohlc is not None:
                    pos.mark_spread = ohlc[0][3] - ohlc[1][3]
                pos.days_held += 1
                sleeve_pnl_today[pos.sleeve] += pos.unrealized_pnl() - prev_unrl

            # Accrue daily T-bill interest on idle cash
            used_margin = sum(p.margin_usd for p in positions.values())
            idle_cash = max(0.0, cash - used_margin)
            tbill_day = idle_cash * (cfg.tbill_rate / 252.0)
            cash += tbill_day
            tbill_total += tbill_day

            eq_close = cash + sum(p.unrealized_pnl() for p in positions.values())
            if eq_close > 0.0:
                margin_utils.append(used_margin / eq_close)
            peak_eq = max(peak_eq, eq_close)
            if peak_eq > 0.0:
                max_dd = min(max_dd, (eq_close / peak_eq - 1.0) * 100.0)
            eq_20d.append(eq_close)
            breaker.update(
                settlement_utc(SPECS["CL"], d),
                eq_close,
                max(eq_20d),
                trades_closed=closed_today,
            )
            daily_eq.append((d, eq_close))
            daily_traded.append(filled_today or len(positions) > 0)
            sleeve_daily_pnl["E1a"].append(sleeve_pnl_today["E1a"] / max(eq_open_session, 1.0))
            sleeve_daily_pnl["E1b"].append(sleeve_pnl_today["E1b"] / max(eq_open_session, 1.0))

        # 4. Update strictly causal per-root held-contract F1/F2 returns & spread vol stats AFTER day d close.
        #    Note: signals evaluated at day d close for day d+1 Open use stats known at day d close (causal).
        is_last_day = idx + 1 >= len(win_dates)
        stressed_by_root: dict[str, bool] = {}

        for r in all_roots:
            spec = SPECS[r]
            c1, c2 = cycle_contracts(spec, d, count=2, buffer_bdays=SPREAD_ROLL_BUFFER_BDAYS, hol=hol)
            pair_prompt, _ = active_prompt_spread_pair(spec, d, hol)
            ohlc_prompt = _pair_ohlc(contracts_by_root, r, pair_prompt, d)
            sp_close = (ohlc_prompt[0][3] - ohlc_prompt[1][3]) if ohlc_prompt is not None else None
            d1_delta: float | None = None
            if sp_close is not None and idx >= 1:
                prev_sp = _pair_close(contracts_by_root, r, pair_prompt, win_dates[idx - 1])
                if prev_sp is not None:
                    d1_delta = sp_close - prev_sp

            # Push held-contract F1/F2 daily log returns strictly on outgoing contracts (frozen §3 rule)
            if r in prev_cycle_by_root and r in prev_date_by_root:
                p_c1, p_c2 = prev_cycle_by_root[r]
                p_dt = prev_date_by_root[r]
                r1, miss1 = compute_held_leg_log_return(contracts_by_root[r], p_c1, c1, p_dt, d)
                r2, miss2 = compute_held_leg_log_return(contracts_by_root[r], p_c2, c2, p_dt, d)
                if miss1 or miss2:
                    if _pair_ohlc(contracts_by_root, r, (c1, c2), d) is not None:
                        missing_leg_return_days += 1
                else:
                    leg1_rets[r].append(r1)
                    leg2_rets[r].append(r2)
            if _pair_ohlc(contracts_by_root, r, (c1, c2), d) is not None:
                prev_cycle_by_root[r] = (c1, c2)
                prev_date_by_root[r] = d
                obs_count[r] += 1

            # Push spread vol stats at close of day d (used causally for d+1 signals/entries)
            if sp_close is not None:
                stats[r].push(spread_level=sp_close, same_pair_delta=d1_delta)
                if d1_delta is not None and math.isfinite(d1_delta):
                    abs_deltas_60[r].append(abs(d1_delta))

            atr_now = stats[r].atr
            med_abs_vol = statistics.median(abs_deltas_60[r]) if len(abs_deltas_60[r]) >= 10 else None
            stressed_by_root[r] = bool(
                atr_now is not None
                and med_abs_vol is not None
                and atr_now > E1_STRESSED_ATR_MULT * max(med_abs_vol, spec.tick)
            )

        # 5. Evaluate stop-losses, pre-roll safety exits, and next-day entries at day d close (strictly causal).
        if in_oos:
            for _pk, pos in positions.items():
                if pos.pending_exit_reason is not None:
                    continue
                spec = SPECS[pos.root]
                pos_ohlc = _pair_ohlc(contracts_by_root, pos.root, (pos.near, pos.far), d)
                rd_near = roll_date(
                    spec, pos.near[0], pos.near[1], buffer_bdays=SPREAD_ROLL_BUFFER_BDAYS, hol=hol
                )
                exit_reason: str | None = None
                if pos_ohlc is None or pos_ohlc[0][3] <= 0.0 or pos_ohlc[1][3] <= 0.0:
                    exit_reason = "non_positive_price"
                elif breaker.risk_scale() <= 0.0:
                    exit_reason = "breaker_halt"
                elif d >= rd_near - timedelta(days=1) and (
                    pos.planned_exit_date is None or pos.planned_exit_date > rd_near
                ):
                    exit_reason = "pre_roll_fnd_guard"
                elif pos.side * (pos.mark_spread - pos.entry_spread) <= -pos.stop_atr_mult * pos.entry_spread_atr:
                    exit_reason = "stop_loss"
                if exit_reason is not None:
                    pos.pending_exit_reason = exit_reason
                    pos.pending_exit_stressed = stressed_by_root.get(pos.root, False)

        if not is_last_day and win_dates[idx + 1] >= oos_start:
            next_d = win_dates[idx + 1]

            # 5a. E1a (GSCI Roll Calendar): queue Phase 1 on prior month-end close & Phase 2 on BD 8 close.
            if e1a_vol_budget > 0.0:
                nxt_ym = (next_d.year, next_d.month)
                sched_nxt = e1a_sched_cache.get(nxt_ym, {})
                # Determine active roll cohort size for nxt_ym (roots warmed up & scheduled this month)
                sched_ready_roots = [
                    r
                    for r in sched_nxt
                    if obs_count.get(r, 0) >= E1A_MIN_WARMUP_DAYS and stats[r].atr is not None
                ]
                n_e1a_active = max(1, len(sched_ready_roots))
                e1a_vol_share = e1a_vol_budget / math.sqrt(n_e1a_active)

                for r, legs in sched_nxt.items():
                    if obs_count.get(r, 0) < E1A_MIN_WARMUP_DAYS or stats[r].atr is None:
                        continue
                    for trig, side, pair, entry_bd, max_entry_bd, exit_bd in legs:
                        # Queue strictly on the trading session immediately before entry_bd
                        if d < entry_bd <= next_d:
                            pk: PosKey = ("E1a", r)
                            if pk not in positions and pk not in pending:
                                pending[pk] = _PendingE1Entry(
                                    sleeve="E1a",
                                    root=r,
                                    near=pair[0],
                                    far=pair[1],
                                    side=side,
                                    trigger=trig,
                                    target_date=entry_bd,
                                    max_entry_date=max_entry_bd,
                                    planned_exit_date=exit_bd,
                                    spread_atr=max(stats[r].atr or SPECS[r].tick, SPECS[r].tick),
                                    spread_std_20=stats[r].std_20,
                                    vol_share=e1a_vol_share,
                                    stop_atr_mult=E1A_STOP_ATR,
                                    stressed=stressed_by_root.get(r, False),
                                )

            # 5b. E1b (Monthly Cross-Sectional Basis-Momentum): rebalance ONLY on last session of month.
            if e1b_vol_budget > 0.0 and d in last_day_of_month:
                nxt_y, nxt_m = next_month_ym(d.year, d.month)
                nxt_bds = cme_month_business_days(nxt_y, nxt_m, hol)
                nxt2_y, nxt2_m = next_month_ym(nxt_y, nxt_m)
                nxt2_bds = cme_month_business_days(nxt2_y, nxt2_m, hol)
                if nxt_bds and nxt2_bds:
                    rebal_bd1 = nxt_bds[0]
                    rebal_max_bd = nxt_bds[1] if len(nxt_bds) > 1 else rebal_bd1
                    next_next_bd1 = nxt2_bds[0]

                    # Compute causal 126d Basis-Momentum score per warmed root
                    bm_scores: dict[str, float] = {}
                    pairs_for_month: dict[str, SpreadPair] = {}
                    for r in active_e1b_roots:
                        if len(leg1_rets[r]) < E1B_LOOKBACK_DAYS or len(leg2_rets[r]) < E1B_LOOKBACK_DAYS:
                            continue
                        if stats[r].atr is None:
                            continue
                        pair_m = select_e1b_pair(SPECS[r], rebal_bd1, next_next_bd1, hol)
                        if pair_m is None:
                            gate_blocks["crop_bridge_excluded"] = gate_blocks.get("crop_bridge_excluded", 0) + 1
                            continue
                        bm_scores[r] = sum(leg1_rets[r]) - sum(leg2_rets[r])
                        pairs_for_month[r] = pair_m

                    weights = compute_basis_momentum_weights(bm_scores, min_roots=E1B_MIN_ELIGIBLE_ROOTS)
                    l2_norm = math.sqrt(sum(w * w for w in weights.values())) if weights else 0.0

                    # Close or flip any existing E1b position whose target pair/side changed (or dropped out)
                    for r in active_e1b_roots:
                        pk = ("E1b", r)
                        w = weights.get(r, 0.0)
                        new_side = 1 if w > 1e-12 else (-1 if w < -1e-12 else 0)
                        new_pair = pairs_for_month.get(r)
                        cur_pos = positions.get(pk)
                        if cur_pos is not None:
                            if (
                                new_side == 0
                                or new_pair is None
                                or cur_pos.side != new_side
                                or (cur_pos.near, cur_pos.far) != new_pair
                            ):
                                if cur_pos.pending_exit_reason is None:
                                    cur_pos.pending_exit_reason = "monthly_rebalance"
                                    cur_pos.pending_exit_stressed = stressed_by_root.get(r, False)
                            else:
                                # Same pair & same direction: hold without churning commission/slippage
                                continue
                        if new_side != 0 and new_pair is not None and l2_norm > 0.0:
                            vol_share = e1b_vol_budget * (abs(w) / l2_norm)
                            pending[pk] = _PendingE1Entry(
                                sleeve="E1b",
                                root=r,
                                near=new_pair[0],
                                far=new_pair[1],
                                side=new_side,
                                trigger="E1b_basis_mom_long" if new_side > 0 else "E1b_basis_mom_short",
                                target_date=rebal_bd1,
                                max_entry_date=rebal_max_bd,
                                planned_exit_date=None,
                                spread_atr=max(stats[r].atr or SPECS[r].tick, SPECS[r].tick),
                                spread_std_20=stats[r].std_20,
                                vol_share=vol_share,
                                stop_atr_mult=E1B_STOP_ATR,
                                stressed=stressed_by_root.get(r, False),
                            )

    # Double-entry accounting reconciliation & metrics
    final_eq = daily_eq[-1][1] if daily_eq else cfg.starting_equity
    open_unrl = sum(p.unrealized_pnl() for p in positions.values())
    open_comm = sum(p.entry_comm_usd for p in positions.values())
    recon_eq = cfg.starting_equity + sum(tr.net_pnl_usd for tr in closed_trades) + open_unrl - open_comm + tbill_total
    accounting_residual = round(final_eq - recon_eq, 4)

    rf_daily = cfg.tbill_rate / 252.0
    eq_vals = [cfg.starting_equity, *[e for _, e in daily_eq]]
    daily_ex = [
        (eq_vals[i] / eq_vals[i - 1] - 1.0) - rf_daily
        for i in range(1, len(eq_vals))
        if eq_vals[i - 1] > 0.0
    ]
    traded_ex = [r for r, t in zip(daily_ex, daily_traded, strict=True) if t]
    cal_sr, cal_psr = _sharpe_and_psr(daily_ex)
    density = (252.0 * max(len(daily_ex), 1) / len(traded_ex)) if traded_ex else 252.0
    trd_sr, trd_psr = _sharpe_and_psr(traded_ex, periods_per_year=density)

    pnl_by_root: dict[str, float] = dict.fromkeys(all_roots, 0.0)
    gross_by_root: dict[str, float] = dict.fromkeys(all_roots, 0.0)
    comm_by_root: dict[str, float] = dict.fromkeys(all_roots, 0.0)
    slip_by_root: dict[str, float] = dict.fromkeys(all_roots, 0.0)
    trades_by_root: dict[str, int] = dict.fromkeys(all_roots, 0)

    for tr in closed_trades:
        pnl_by_root[tr.root] += tr.net_pnl_usd
        gross_by_root[tr.root] += tr.gross_pnl_usd
        comm_by_root[tr.root] += tr.commission_usd
        slip_by_root[tr.root] += tr.slippage_usd
        trades_by_root[tr.root] += 1
    for pos in positions.values():
        pnl_by_root[pos.root] += pos.unrealized_pnl() - pos.entry_comm_usd
        gross_by_root[pos.root] += (
            pos.side * (pos.mark_spread - pos.raw_entry_open) * SPECS[pos.root].point_value * pos.qty
        )
        comm_by_root[pos.root] += pos.entry_comm_usd
        slip_by_root[pos.root] += pos.entry_slip_pts * SPECS[pos.root].point_value * pos.qty

    tbill_ret_pct = (tbill_total / cfg.starting_equity) * 100.0
    total_ret_pct = (final_eq / cfg.starting_equity - 1.0) * 100.0
    wins = sum(1 for tr in closed_trades if tr.net_pnl_usd > 0.0)

    return {
        "arm": cfg.arm,
        "oos_window": f"{oos_start} -> {oos_end}",
        "oos_days": len(daily_ex),
        "traded_days": len(traded_ex),
        "final_equity": round(final_eq, 2),
        "total_ret_pct": round(total_ret_pct, 2),
        "tbill_ret_pct": round(tbill_ret_pct, 2),
        "vs_tbill_pct": round(total_ret_pct - tbill_ret_pct, 2),
        "net_trading_pnl_usd": round(sum(pnl_by_root.values()), 2),
        "gross_trading_pnl_usd": round(sum(gross_by_root.values()), 2),
        "commission_usd": round(sum(comm_by_root.values()), 2),
        "slippage_usd": round(sum(slip_by_root.values()), 2),
        "total_cost_usd": round(sum(comm_by_root.values()) + sum(slip_by_root.values()), 2),
        "excess_sharpe": round(cal_sr, 3),
        "psr_gt_zero": round(cal_psr, 3),
        "traded_excess_sharpe": round(trd_sr, 3),
        "traded_psr_gt_zero": round(trd_psr, 3),
        "max_dd_pct": round(max_dd, 2),
        "avg_margin_util_pct": round(100.0 * statistics.fmean(margin_utils), 2) if margin_utils else 0.0,
        "max_margin_util_pct": round(100.0 * max(margin_utils), 2) if margin_utils else 0.0,
        "closed_trades": len(closed_trades),
        "open_trades_end": len(positions),
        "win_rate": round(wins / len(closed_trades), 3) if closed_trades else 0.0,
        "skipped_rolls": skipped_rolls,
        "missing_leg_return_days": missing_leg_return_days,
        "pnl_by_root": {r: round(v, 2) for r, v in pnl_by_root.items()},
        "gross_by_root": {r: round(v, 2) for r, v in gross_by_root.items()},
        "comm_by_root": {r: round(v, 2) for r, v in comm_by_root.items()},
        "slip_by_root": {r: round(v, 2) for r, v in slip_by_root.items()},
        "trades_by_root": trades_by_root,
        "gate_blocks": gate_blocks,
        "accounting_residual_usd": accounting_residual,
        "daily_ex": daily_ex,
        "daily_traded": daily_traded,
        "daily_dates": [dt.isoformat() for dt, _ in daily_eq],
        "sleeve_daily_pnl": sleeve_daily_pnl,
        "trades": [asdict(tr) for tr in closed_trades],
    }


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 10:
        return None
    mx = statistics.fmean(xs)
    my = statistics.fmean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx <= 1e-12 or dy <= 1e-12:
        return None
    return round(num / (dx * dy), 4)


def _evaluate_e1_walk_forward(
    contracts_by_root: RawContractsByRoot,
    cfg: E1Config,
    *,
    all_dates: Sequence[date],
    n_folds: int = 5,
    purge_days: int = 5,
    hol: frozenset[date],
) -> dict[str, Any]:
    """Run purged 5-fold expanding walk-forward strictly on pre-holdout dates (``<= 2023-12-12``)."""
    pre_dates = [d for d in all_dates if cfg.start_date <= d <= E1_PRE_HOLDOUT_END]
    oos_pool = pre_dates[cfg.oos_warmup_days :]
    if len(oos_pool) < n_folds * 30:
        raise ValueError(f"Insufficient pre-holdout OOS sessions ({len(oos_pool)}) for {n_folds} folds")

    fold_len = len(oos_pool) // n_folds
    folds_out: list[dict[str, Any]] = []
    pooled_ex: list[float] = []
    pooled_ex_traded: list[float] = []
    pooled_dates: list[str] = []
    pooled_sleeve_a: list[float] = []
    pooled_sleeve_b: list[float] = []
    all_trades: list[dict[str, Any]] = []

    excluded = set(cfg.exclude_roots)
    arm_roots = (
        tuple(r for r in E1A_GSCI_ROOTS if r not in excluded)
        if cfg.arm == "E1a"
        else tuple(r for r in E1B_ROOTS if r not in excluded)
    )
    by_root: dict[str, dict[str, Any]] = {
        r: {"gross_pnl_usd": 0.0, "commission_usd": 0.0, "slippage_usd": 0.0, "cost_usd": 0.0, "net_pnl_usd": 0.0, "trades": 0}
        for r in arm_roots
    }
    gate_blocks_total: dict[str, int] = {}
    skipped_rolls_total = 0
    missing_leg_total = 0

    for fi in range(n_folds):
        s_i = fi * fold_len + (purge_days if fi > 0 else 0)
        e_i = len(oos_pool) - 1 if fi == n_folds - 1 else (fi + 1) * fold_len - 1
        oos_s, oos_e = oos_pool[s_i], oos_pool[e_i]
        res = _run_e1_window(
            contracts_by_root,
            cfg,
            all_dates=pre_dates,
            oos_start=oos_s,
            oos_end=oos_e,
            hol=hol,
        )
        d_ex = res.pop("daily_ex")
        d_tr = res.pop("daily_traded")
        d_dts = res.pop("daily_dates")
        sl_pnl = res.pop("sleeve_daily_pnl")
        f_trades = res.pop("trades")

        pooled_ex.extend(d_ex)
        pooled_dates.extend(d_dts)
        pooled_ex_traded.extend(r for r, t in zip(d_ex, d_tr, strict=True) if t)
        pooled_sleeve_a.extend(sl_pnl["E1a"])
        pooled_sleeve_b.extend(sl_pnl["E1b"])
        all_trades.extend(f_trades)
        skipped_rolls_total += int(res["skipped_rolls"])
        missing_leg_total += int(res["missing_leg_return_days"])

        for r in arm_roots:
            by_root[r]["gross_pnl_usd"] = round(by_root[r]["gross_pnl_usd"] + res["gross_by_root"].get(r, 0.0), 2)
            by_root[r]["commission_usd"] = round(by_root[r]["commission_usd"] + res["comm_by_root"].get(r, 0.0), 2)
            by_root[r]["slippage_usd"] = round(by_root[r]["slippage_usd"] + res["slip_by_root"].get(r, 0.0), 2)
            by_root[r]["cost_usd"] = round(by_root[r]["commission_usd"] + by_root[r]["slippage_usd"], 2)
            by_root[r]["net_pnl_usd"] = round(by_root[r]["net_pnl_usd"] + res["pnl_by_root"].get(r, 0.0), 2)
            by_root[r]["trades"] += int(res["trades_by_root"].get(r, 0))
        for gk, gv in res["gate_blocks"].items():
            gate_blocks_total[gk] = gate_blocks_total.get(gk, 0) + gv
        res["fold"] = fi + 1
        folds_out.append(res)

    cal_sr, cal_psr = _sharpe_and_psr(pooled_ex)
    density = (252.0 * max(len(pooled_ex), 1) / len(pooled_ex_traded)) if pooled_ex_traded else 252.0
    trd_sr, trd_psr = _sharpe_and_psr(pooled_ex_traded, periods_per_year=density)

    fold_srs = [f["traded_excess_sharpe"] for f in folds_out]
    pos_folds = sum(1 for s in fold_srs if s > 0.0)
    total_trades = sum(f["closed_trades"] for f in folds_out)
    active_roots = [r for r in arm_roots if by_root[r]["trades"] > 0]
    net_pnl = round(sum(v["net_pnl_usd"] for v in by_root.values()), 2)
    gross_pnl = round(sum(v["gross_pnl_usd"] for v in by_root.values()), 2)
    comm_total = round(sum(v["commission_usd"] for v in by_root.values()), 2)
    slip_total = round(sum(v["slippage_usd"] for v in by_root.values()), 2)
    total_cost = round(comm_total + slip_total, 2)
    wins = sum(1 for t in all_trades if t["net_pnl_usd"] > 0.0)
    same_crop_n = sum(1 for t in all_trades if t["same_crop_year"])

    # Sector rollup
    by_sector: dict[str, dict[str, Any]] = {}
    for r in arm_roots:
        sec = SPECS[r].sector
        row = by_sector.setdefault(sec, {"gross_pnl_usd": 0.0, "cost_usd": 0.0, "net_pnl_usd": 0.0, "trades": 0})
        row["gross_pnl_usd"] = round(row["gross_pnl_usd"] + by_root[r]["gross_pnl_usd"], 2)
        row["cost_usd"] = round(row["cost_usd"] + by_root[r]["cost_usd"], 2)
        row["net_pnl_usd"] = round(row["net_pnl_usd"] + by_root[r]["net_pnl_usd"], 2)
        row["trades"] += by_root[r]["trades"]

    # Yearly breakdown & Cohort A (2015-2018) vs Full-17 (2019-2023) sub-period reporting (§2)
    pnl_by_year: dict[str, float] = {}
    trades_by_year: dict[str, int] = {}
    for t in all_trades:
        yr = str(t["entry_date"])[:4]
        pnl_by_year[yr] = round(pnl_by_year.get(yr, 0.0) + float(t["net_pnl_usd"]), 2)
        trades_by_year[yr] = trades_by_year.get(yr, 0) + 1
    net_pnl_ex_2022 = round(sum(v for yr, v in pnl_by_year.items() if yr != "2022"), 2)

    sub_2015_2018_ex = [r for dt_s, r in zip(pooled_dates, pooled_ex, strict=True) if dt_s <= "2018-12-31"]
    sub_2019_2023_ex = [r for dt_s, r in zip(pooled_dates, pooled_ex, strict=True) if dt_s >= "2019-01-01"]
    sr_1518, psr_1518 = _sharpe_and_psr(sub_2015_2018_ex)
    sr_1923, psr_1923 = _sharpe_and_psr(sub_2019_2023_ex)
    pnl_1518 = round(sum(v for yr, v in pnl_by_year.items() if yr <= "2018"), 2)
    pnl_1923 = round(sum(v for yr, v in pnl_by_year.items() if yr >= "2019"), 2)

    oos_years = max(len(pooled_ex) / 252.0, 1e-6)
    rt_per_year_by_root = {r: round(by_root[r]["trades"] / oos_years, 2) for r in arm_roots}
    max_root_rt_per_year = max(rt_per_year_by_root.values(), default=0.0)

    return {
        "arm": cfg.arm,
        "starting_equity": cfg.starting_equity,
        "roots": list(arm_roots),
        "excluded_roots": list(cfg.exclude_roots),
        "n_folds": n_folds,
        "purge_days": purge_days,
        "holdout_days_reserved": E1_HOLDOUT_DAYS,
        "holdout_window_reserved": "2023-12-13 -> 2026-12-15",
        "pre_holdout_oos_window": f"{oos_pool[0]} -> {oos_pool[-1]}",
        "total_oos_days": len(pooled_ex),
        "traded_oos_days": len(pooled_ex_traded),
        "pooled_excess_sharpe": round(trd_sr, 3),
        "pooled_psr_gt_zero": round(trd_psr, 3),
        "calendar_pooled_excess_sharpe": round(cal_sr, 3),
        "calendar_pooled_psr_gt_zero": round(cal_psr, 3),
        "mean_fold_excess_sharpe": round(statistics.fmean(fold_srs), 3) if fold_srs else 0.0,
        "positive_folds": pos_folds,
        "worst_fold_max_dd_pct": round(min(f["max_dd_pct"] for f in folds_out), 2),
        "avg_margin_util_pct": round(statistics.fmean(f["avg_margin_util_pct"] for f in folds_out), 2),
        "peak_margin_util_pct": round(max(f["max_margin_util_pct"] for f in folds_out), 2),
        "total_closed_trades": total_trades,
        "max_root_rt_per_year": round(max_root_rt_per_year, 2),
        "rt_per_year_by_root": rt_per_year_by_root,
        "win_rate": round(wins / len(all_trades), 3) if all_trades else 0.0,
        "same_crop_trades_pct": round(100.0 * same_crop_n / len(all_trades), 1) if all_trades else 0.0,
        "active_roots": active_roots,
        "n_active_roots": len(active_roots),
        "gross_pnl_usd": gross_pnl,
        "commission_usd": comm_total,
        "slippage_usd": slip_total,
        "total_cost_usd": total_cost,
        "net_pnl_usd": net_pnl,
        "pnl_by_year": dict(sorted(pnl_by_year.items())),
        "trades_by_year": dict(sorted(trades_by_year.items())),
        "net_pnl_ex_2022_usd": net_pnl_ex_2022,
        "subperiods": {
            "cohort_a_2015_2018": {
                "oos_days": len(sub_2015_2018_ex),
                "calendar_excess_sharpe": round(sr_1518, 3),
                "calendar_psr_gt_zero": round(psr_1518, 3),
                "net_pnl_usd": pnl_1518,
            },
            "full_17_2019_2023": {
                "oos_days": len(sub_2019_2023_ex),
                "calendar_excess_sharpe": round(sr_1923, 3),
                "calendar_psr_gt_zero": round(psr_1923, 3),
                "net_pnl_usd": pnl_1923,
            },
        },
        "sleeve_return_corr_e1a_e1b": (
            _pearson(pooled_sleeve_a, pooled_sleeve_b) if cfg.arm == "E1a+E1b" else None
        ),
        "skipped_rolls_total": skipped_rolls_total,
        "missing_leg_return_days_total": missing_leg_total,
        "by_sector": by_sector,
        "by_root": by_root,
        "gate_blocks_total": dict(sorted(gate_blocks_total.items(), key=lambda kv: -kv[1])),
        "max_accounting_residual_usd": max((abs(f["accounting_residual_usd"]) for f in folds_out), default=0.0),
        "folds": folds_out,
        "pooled_ex_traded": pooled_ex_traded,
        "pooled_ex": pooled_ex,
    }


def run_prereg_e1_evaluation(
    csv_dir: Path,
    *,
    dataset_label: str = "csv_dir:data/licensed_cme31",
    n_folds: int = 5,
    purge_days: int = 5,
    trial_registry: TrialRegistry | None = None,
    n_trials_floor: int = 20,
    register_trials: bool = True,
) -> dict[str, Any]:
    """Run frozen Program E1 across primary ($250k) and diagnostic ($1M) tiers with true LOMO & DSR."""
    contracts_by_root = load_preholdout_contracts_e1(csv_dir, E1B_ROOTS, max_date=E1_PRE_HOLDOUT_END)
    all_dates = sorted(
        {
            d
            for r_map in contracts_by_root.values()
            for c_map in r_map.values()
            for d in c_map
            if d <= E1_PRE_HOLDOUT_END
        }
    )
    if not all_dates:
        raise ValueError(f"No pre-holdout contract OHLC rows found in {csv_dir}")
    hol = holidays_for_range(all_dates[0].year - 1, all_dates[-1].year + 3)

    tiers_spec: tuple[tuple[str, float], ...] = (
        ("primary_250k_whole", 250_000.0),
        ("diag_1m_whole", 1_000_000.0),
    )
    tiers_out: dict[str, dict[str, Any]] = {}

    for tier_name, eq in tiers_spec:
        tier_arms: dict[str, Any] = {}
        for arm in E1_ARMS:
            cfg = E1Config(arm=arm, starting_equity=eq)
            res = _evaluate_e1_walk_forward(
                contracts_by_root,
                cfg,
                all_dates=all_dates,
                n_folds=n_folds,
                purge_days=purge_days,
                hol=hol,
            )
            pooled_ex_traded = res.pop("pooled_ex_traded")
            pooled_ex = res.pop("pooled_ex")

            # Monotonic cumulative M >= 20 trial registration (every arm AND every tier pays trial cost)
            prior_m = trial_registry.count() if trial_registry is not None else 0
            m_trials = max(
                n_trials_floor,
                prior_m + (1 if (trial_registry is not None and register_trials) else 0),
            )
            dsr = _daily_deflated_sharpe(pooled_ex_traded or pooled_ex, m_trials)
            res["n_trials"] = m_trials
            res["pooled_dsr"] = round(float(dsr["dsr"]), 4)
            res["pooled_dsr_sr"] = round(float(dsr["sr"]), 4)
            res["pooled_dsr_sr0"] = round(float(dsr["sr0"]), 4)

            if trial_registry is not None and register_trials:
                trow = trial_registry.register(
                    kind="prereg_e1_roll_basis_spreads",
                    spec={
                        "program": "E1",
                        "prereg_doc": "docs/PREREGISTRATION_E1_ROLL_BASIS_MOM.md",
                        "tier": tier_name,
                        "arm": arm,
                        "starting_equity": eq,
                        "dataset": dataset_label,
                        "n_folds": n_folds,
                        "purge_days": purge_days,
                        "holdout_days_reserved": E1_HOLDOUT_DAYS,
                        "pre_holdout_end": E1_PRE_HOLDOUT_END.isoformat(),
                    },
                    metric="pooled_dsr",
                    threshold=0.95,
                    observed=float(dsr["dsr"]),
                    meta={
                        "tier": tier_name,
                        "arm": arm,
                        "n_trials": m_trials,
                        "pooled_excess_sharpe": res["pooled_excess_sharpe"],
                        "pooled_psr_gt_zero": res["pooled_psr_gt_zero"],
                        "net_pnl_usd": res["net_pnl_usd"],
                        "total_closed_trades": res["total_closed_trades"],
                    },
                )
                res["trial_no"] = int(trow.get("trial_no") or m_trials)

            # True Leave-One-Market-Out (drop top-1 net-PnL root and re-run causally)
            ranked_roots = sorted(
                res["by_root"].items(), key=lambda kv: float(kv[1]["net_pnl_usd"]), reverse=True
            )
            top1_root = ranked_roots[0][0] if ranked_roots else None
            if top1_root is not None:
                lomo_cfg = E1Config(arm=arm, starting_equity=eq, exclude_roots=(top1_root,))
                lomo_res = _evaluate_e1_walk_forward(
                    contracts_by_root,
                    lomo_cfg,
                    all_dates=all_dates,
                    n_folds=n_folds,
                    purge_days=purge_days,
                    hol=hol,
                )
                res["lomo_drop_top1"] = {
                    "dropped_root": top1_root,
                    "dropped_root_net_pnl_usd": res["by_root"][top1_root]["net_pnl_usd"],
                    "pooled_excess_sharpe": lomo_res["pooled_excess_sharpe"],
                    "pooled_psr_gt_zero": lomo_res["pooled_psr_gt_zero"],
                    "net_pnl_usd": lomo_res["net_pnl_usd"],
                    "positive_folds": lomo_res["positive_folds"],
                }
            else:
                res["lomo_drop_top1"] = None

            tier_arms[arm] = res
        tiers_out[tier_name] = tier_arms

    verdict = evaluate_e1_verdicts(tiers_out["primary_250k_whole"])
    return {
        "prereg_doc": "docs/PREREGISTRATION_E1_ROLL_BASIS_MOM.md",
        "dataset": dataset_label,
        "pre_holdout_end": E1_PRE_HOLDOUT_END.isoformat(),
        "holdout_days_reserved": E1_HOLDOUT_DAYS,
        "holdout_window_reserved": "2023-12-13 -> 2026-12-15",
        "holdout_untouched": True,
        "next_open_fills": True,
        "trial_registry_count": trial_registry.count() if trial_registry is not None else 0,
        "tiers": tiers_out,
        "verdict": verdict,
    }

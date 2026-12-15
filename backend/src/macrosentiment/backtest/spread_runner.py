"""Purged walk-forward backtest runner for pre-registered Option D (D1a / D1b) physical calendar spreads.

Reads exact individual-contract OHLC from ``data/licensed_curve`` and strictly PIT headlines from
``news_archive.sqlite3``, enforces mandatory ``--next-open`` same-pair execution, reserves the
2023-12-11 -> 2026-12-14 holdout untouched unless pre-holdout passes all 4 frozen gates, computes
LOMO (drop top-1 root) and drop-2022 robustness checks, and logs trials to ``TrialRegistry``.
"""

from __future__ import annotations

import csv
import statistics
from collections import deque
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from macrosentiment.backtest.runner import _daily_deflated_sharpe, _sharpe_and_psr
from macrosentiment.backtest.stitched_data import parse_contract_symbol
from macrosentiment.core.calendar_spreads import (
    D1A_CHANNELS,
    D1B_LOOKBACK_DAYS,
    PHYSICAL_SPREAD_ROOTS,
    SPREAD_ARMS,
    SPREAD_COMM_PER_SIDE_USD,
    SPREAD_HORIZON_DAYS,
    SPREAD_PORTFOLIO_MARGIN_CAP,
    SPREAD_STOP_ATR,
    SPREAD_TARGET_ATR,
    CausalSpreadStats,
    ClosedSpreadTrade,
    ContractYM,
    OpenSpreadPosition,
    PendingSpreadEntry,
    SpreadArm,
    SpreadNewsEvent,
    SpreadPair,
    active_prompt_spread_pair,
    evaluate_d1a_trigger,
    evaluate_d1b_trigger,
    format_pair_leg,
    is_same_crop_year,
    size_spread_contracts,
    spread_margin_per_contract,
)
from macrosentiment.core.commodity import SPECS, holidays_for_range, in_roll_window, settlement_utc
from macrosentiment.core.holdout import HoldoutAlreadyConsumed, HoldoutLock, holdout_spec_hash
from macrosentiment.core.risk import CircuitBreaker
from macrosentiment.core.trial_registry import TrialRegistry
from macrosentiment.data.commodities_feed import _sanitize_cnbc_ohlc
from macrosentiment.data.news_archive import ArchivedNewsItem, load_archived_news

ContractOHLC = tuple[float, float, float, float]  # (open, high, low, close)
RawContractsByRoot = dict[str, dict[ContractYM, dict[date, ContractOHLC]]]


def load_raw_contracts_for_spreads(
    csv_dir: Path,
    roots: Sequence[str] = PHYSICAL_SPREAD_ROOTS,
) -> RawContractsByRoot:
    """Load exact per-contract daily OHLC for each requested root from ``csv_dir``."""
    want = set(roots)
    out: RawContractsByRoot = {r: {} for r in roots}
    for csv_path in sorted(csv_dir.glob("*.csv")):
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                norm = {k.strip().lower(): (v.strip() if isinstance(v, str) else v) for k, v in row.items() if k}
                sym = norm.get("contract") or norm.get("symbol") or ""
                parsed = parse_contract_symbol(sym) if sym else None
                if parsed is None:
                    continue
                root, cy, cm = parsed
                if root not in want:
                    continue
                raw_dt = norm.get("date") or norm.get("ts_event") or norm.get("timestamp") or ""
                if len(raw_dt) < 10:
                    continue
                try:
                    d = date.fromisoformat(raw_dt[:10])
                    o = float(norm["open"])
                    h = float(norm["high"])
                    lo = float(norm["low"])
                    c = float(norm["close"])
                except (KeyError, TypeError, ValueError):
                    continue
                cleaned = _sanitize_cnbc_ohlc(o, h, lo, c)
                if cleaned is None:
                    continue
                out[root].setdefault((cy, cm), {})[d] = cleaned
    return out


@dataclass(frozen=True)
class SpreadBacktestConfig:
    arm: SpreadArm = "D1a"
    roots: tuple[str, ...] = PHYSICAL_SPREAD_ROOTS
    starting_equity: float = 250_000.0
    tbill_rate: float = 0.0425
    warmup_days: int = 60
    start_date: date = date(2019, 1, 1)


def _index_pit_news(
    items: Sequence[ArchivedNewsItem],
    roots: Sequence[str],
) -> list[tuple[datetime, str, bool, str, str]]:
    """Pre-filter and chronologically sort relevant supply-shock PIT headlines."""
    want = set(roots)
    out: list[tuple[datetime, str, bool, str, str]] = []
    for it in items:
        if it.channel not in D1A_CHANNELS:
            continue
        for r in it.commodities:
            if r in want:
                out.append((it.available_ts, r, bool(it.tier1), it.channel, it.headline))
    out.sort(key=lambda row: row[0])
    return out


def _run_spread_window(
    contracts_by_root: RawContractsByRoot,
    news_index: Sequence[tuple[datetime, str, bool, str, str]],
    cfg: SpreadBacktestConfig,
    *,
    all_dates: Sequence[date],
    oos_start: date,
    oos_end: date,
    hol: frozenset[date],
) -> dict[str, Any]:
    """Run one strictly causal window: warmup on ``[cfg.start_date, oos_start)``, trade on ``[oos_start, oos_end]``."""
    roots = cfg.roots
    stats: dict[str, CausalSpreadStats] = {r: CausalSpreadStats() for r in roots}
    # Pair-history per root for exact same-pair 1d and 5d lookbacks
    win_dates = [d for d in all_dates if cfg.start_date <= d <= oos_end]
    date_to_pos = {d: i for i, d in enumerate(win_dates)}

    cash = float(cfg.starting_equity)
    tbill_total = 0.0
    positions: dict[str, OpenSpreadPosition] = {}
    pending_entries: dict[str, PendingSpreadEntry] = {}
    closed_trades: list[ClosedSpreadTrade] = []
    gate_blocks: dict[str, int] = {}

    breaker = CircuitBreaker()
    breaker.new_session(cfg.starting_equity)
    eq_20d: deque[float] = deque([cfg.starting_equity], maxlen=20)

    daily_eq: list[tuple[date, float]] = []
    daily_traded: list[bool] = []
    max_margin_util = 0.0
    peak_eq = cfg.starting_equity
    max_dd = 0.0

    # Per-root monotonic PIT news cursors (handles staggered 13:30 / 14:15 / 14:30 ET settlements losslessly)
    news_per_root: dict[str, list[tuple[datetime, bool, str, str]]] = {r: [] for r in roots}
    for av_ts, nr, t1, ch, htxt in news_index:
        if nr in news_per_root:
            news_per_root[nr].append((av_ts, t1, ch, htxt))
    news_ptr_by_root: dict[str, int] = {r: 0 for r in roots}
    prev_settle_ts: dict[str, datetime] = {}

    def _pair_ohlc(root: str, pair: SpreadPair, d: date) -> tuple[ContractOHLC, ContractOHLC] | None:
        c_map = contracts_by_root.get(root, {})
        n_bar = c_map.get(pair[0], {}).get(d)
        f_bar = c_map.get(pair[1], {}).get(d)
        if n_bar is None or f_bar is None:
            return None
        return n_bar, f_bar

    def _pair_close(root: str, pair: SpreadPair, d: date) -> float | None:
        p = _pair_ohlc(root, pair, d)
        if p is None:
            return None
        return p[0][3] - p[1][3]

    for idx, d in enumerate(win_dates):
        in_oos = d >= oos_start
        filled_today = False
        closed_today = 0

        if in_oos:
            eq_open_session = cash + sum(p.unrealized_pnl() for p in positions.values())
            breaker.new_session(eq_open_session)
            # 1. Fill pending exits at day d OPEN on the exact same (near, far) pair.
            for r in list(positions.keys()):
                pos = positions[r]
                if pos.pending_exit_reason is None:
                    continue
                spec = SPECS[r]
                ohlc = _pair_ohlc(r, (pos.near, pos.far), d)
                raw_exit_open = pos.mark_spread if ohlc is None else (ohlc[0][0] - ohlc[1][0])
                slip_pts = (2 if pos.pending_exit_stressed else 1) * spec.tick
                exec_exit_sp = raw_exit_open - slip_pts
                exit_comm = SPREAD_COMM_PER_SIDE_USD * pos.qty
                pv = spec.point_value

                gross_pnl = (raw_exit_open - pos.raw_entry_open) * pv * pos.qty
                slip_usd = (pos.entry_slip_pts + slip_pts) * pv * pos.qty
                comm_usd = pos.entry_comm_usd + exit_comm
                net_pnl = (exec_exit_sp - pos.entry_spread) * pv * pos.qty - comm_usd

                # Entry comm was already deducted from cash on entry day; settle price PnL - exit_comm now.
                cash += (exec_exit_sp - pos.entry_spread) * pv * pos.qty - exit_comm
                closed_trades.append(
                    ClosedSpreadTrade(
                        root=r,
                        near=format_pair_leg(spec, pos.near),
                        far=format_pair_leg(spec, pos.far),
                        same_crop_year=is_same_crop_year(r, pos.near, pos.far),
                        trigger=pos.trigger,
                        entry_date=pos.entry_date.isoformat(),
                        exit_date=d.isoformat(),
                        exit_reason=pos.pending_exit_reason,
                        qty=pos.qty,
                        days_held=pos.days_held,
                        raw_entry_open=round(pos.raw_entry_open, 6),
                        raw_exit_open=round(raw_exit_open, 6),
                        gross_pnl_usd=round(gross_pnl, 2),
                        slippage_usd=round(slip_usd, 2),
                        commission_usd=round(comm_usd, 2),
                        net_pnl_usd=round(net_pnl, 2),
                    )
                )
                del positions[r]
                filled_today = True
                closed_today += 1

            # 2. Fill pending entries at day d OPEN on the exact same (near, far) pair.
            for r in roots:
                pend = pending_entries.pop(r, None)
                if pend is None:
                    continue
                if r in positions:
                    continue
                m_cb = breaker.risk_scale()
                if m_cb <= 0.0:
                    gate_blocks["breaker"] = gate_blocks.get("breaker", 0) + 1
                    continue
                spec = SPECS[r]
                ohlc = _pair_ohlc(r, (pend.near, pend.far), d)
                if ohlc is None:
                    gate_blocks["missing_pair_open"] = gate_blocks.get("missing_pair_open", 0) + 1
                    continue
                n_bar, f_bar = ohlc
                if n_bar[0] <= 0.0 or f_bar[0] <= 0.0 or n_bar[3] <= 0.0 or f_bar[3] <= 0.0:
                    gate_blocks["non_positive_price"] = gate_blocks.get("non_positive_price", 0) + 1
                    continue

                used_margin = sum(p.margin_usd for p in positions.values())
                eq_now = cash + sum(p.unrealized_pnl() for p in positions.values())
                margin_free = max(0.0, SPREAD_PORTFOLIO_MARGIN_CAP * eq_now - used_margin)
                qty, bind = size_spread_contracts(
                    equity=eq_now,
                    spread_atr=pend.spread_atr,
                    spec=spec,
                    margin_available=margin_free,
                    m_cb=m_cb,
                    stressed=pend.stressed,
                )
                if qty <= 0:
                    gate_blocks[bind] = gate_blocks.get(bind, 0) + 1
                    continue

                raw_entry_open = n_bar[0] - f_bar[0]
                slip_pts = (2 if pend.stressed else 1) * spec.tick
                exec_entry_sp = raw_entry_open + slip_pts
                entry_comm = SPREAD_COMM_PER_SIDE_USD * qty
                cash -= entry_comm
                mark_sp = n_bar[3] - f_bar[3]
                margin_req = spread_margin_per_contract(spec, stressed=pend.stressed) * qty
                positions[r] = OpenSpreadPosition(
                    root=r,
                    near=pend.near,
                    far=pend.far,
                    trigger=pend.trigger,
                    entry_date=d,
                    qty=qty,
                    raw_entry_open=raw_entry_open,
                    entry_slip_pts=slip_pts,
                    entry_spread=exec_entry_sp,
                    entry_comm_usd=entry_comm,
                    entry_spread_atr=pend.spread_atr,
                    mark_spread=mark_sp,
                    margin_usd=margin_req,
                    days_held=0,
                )
                filled_today = True

            # 3. Mark-to-market open positions at day d CLOSE & accrue daily T-bill interest.
            for r, pos in positions.items():
                ohlc = _pair_ohlc(r, (pos.near, pos.far), d)
                if ohlc is not None:
                    pos.mark_spread = ohlc[0][3] - ohlc[1][3]
                pos.days_held += 1

            used_margin = sum(p.margin_usd for p in positions.values())
            idle_cash = max(0.0, cash - used_margin)
            tbill_day = idle_cash * (cfg.tbill_rate / 252.0)
            cash += tbill_day
            tbill_total += tbill_day

            eq_close = cash + sum(p.unrealized_pnl() for p in positions.values())
            if eq_close > 0.0:
                max_margin_util = max(max_margin_util, used_margin / eq_close)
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

        # 4. Collect strictly PIT news items arriving in (prev_settle_ts[r], settle_ts(r, d)] per root.
        news_by_root: dict[str, SpreadNewsEvent] = {}
        for r in roots:
            st_r = settlement_utc(SPECS[r], d)
            prev_st = prev_settle_ts.get(r, st_r - timedelta(days=3))
            r_items = news_per_root[r]
            ptr = news_ptr_by_root[r]
            t1_cnt = 0
            n_cnt = 0
            chs: list[str] = []
            hl = ""
            while ptr < len(r_items) and r_items[ptr][0] <= st_r:
                av_ts, t1, ch, htxt = r_items[ptr]
                ptr += 1
                if av_ts > prev_st:
                    if t1:
                        t1_cnt += 1
                    else:
                        n_cnt += 1
                    if ch not in chs:
                        chs.append(ch)
                    if not hl or t1:
                        hl = htxt
            news_ptr_by_root[r] = ptr
            prev_settle_ts[r] = st_r
            if t1_cnt > 0 or n_cnt > 0:
                news_by_root[r] = SpreadNewsEvent(
                    root=r,
                    tier1_count=t1_cnt,
                    non_tier1_count=n_cnt,
                    channels=tuple(chs),
                    sample_headline=hl,
                )

        # 5. Evaluate exits and new entries at day d CLOSE (using strictly prior t-1 stats), then push day d stats.
        is_last_day = idx + 1 >= len(win_dates)
        for r in roots:
            spec = SPECS[r]
            pair, c1_today = active_prompt_spread_pair(spec, d, hol)
            ohlc = _pair_ohlc(r, pair, d)
            sp_close = (ohlc[0][3] - ohlc[1][3]) if ohlc is not None else None
            # Same-pair 1d and 5d deltas
            d1_delta: float | None = None
            d5_delta: float | None = None
            if sp_close is not None:
                if idx >= 1:
                    prev_sp = _pair_close(r, pair, win_dates[idx - 1])
                    if prev_sp is not None:
                        d1_delta = sp_close - prev_sp
                if idx >= D1B_LOOKBACK_DAYS:
                    sp5 = _pair_close(r, pair, win_dates[idx - D1B_LOOKBACK_DAYS])
                    if sp5 is not None:
                        d5_delta = sp_close - sp5

            atr_prev = stats[r].atr
            std_prev = stats[r].std_20
            med_prev = stats[r].median_60
            stressed_today = (
                atr_prev is not None and d1_delta is not None and abs(d1_delta) > 2.0 * max(atr_prev, spec.tick)
            )

            # 5a. Exits for open positions
            if in_oos and r in positions and positions[r].pending_exit_reason is None:
                pos = positions[r]
                pos_ohlc = _pair_ohlc(r, (pos.near, pos.far), d)
                exit_reason: str | None = None
                if pos_ohlc is None or pos_ohlc[0][3] <= 0.0 or pos_ohlc[1][3] <= 0.0:
                    exit_reason = "non_positive_price"
                elif breaker.risk_scale() <= 0.0:
                    exit_reason = "breaker_halt"
                elif (pos.near == c1_today and in_roll_window(spec, d, hol=hol)) or pos.near < c1_today:
                    exit_reason = "pre_roll_exit"
                elif pos.mark_spread <= pos.entry_spread - SPREAD_STOP_ATR * pos.entry_spread_atr:
                    exit_reason = "stop_loss"
                elif pos.mark_spread >= pos.entry_spread + SPREAD_TARGET_ATR * pos.entry_spread_atr:
                    exit_reason = "profit_target"
                elif pos.days_held >= SPREAD_HORIZON_DAYS:
                    exit_reason = "horizon_15d"
                if exit_reason is not None:
                    pos.pending_exit_reason = exit_reason
                    pos.pending_exit_stressed = stressed_today

            # 5b. Entry signals (strictly in OOS, when flat, and not on final session of window)
            if (
                in_oos
                and not is_last_day
                and r not in positions
                and r not in pending_entries
                and sp_close is not None
                and atr_prev is not None
                and ohlc is not None
                and ohlc[0][3] > 0.0
                and ohlc[1][3] > 0.0
            ):
                hit_a = cfg.arm in ("D1a", "D1a+D1b") and evaluate_d1a_trigger(
                    news_by_root.get(r), same_pair_delta_1d=d1_delta
                )
                hit_b, z5 = (
                    evaluate_d1b_trigger(
                        spread_level=sp_close,
                        same_pair_delta_5d=d5_delta,
                        spread_std_20_prev=std_prev,
                        median_60_prev=med_prev,
                        tick=spec.tick,
                    )
                    if cfg.arm in ("D1b", "D1a+D1b")
                    else (False, 0.0)
                )
                if hit_a or hit_b:
                    trig = "D1a+D1b" if (hit_a and hit_b) else ("D1a" if hit_a else "D1b")
                    pending_entries[r] = PendingSpreadEntry(
                        root=r,
                        near=pair[0],
                        far=pair[1],
                        trigger=trig,
                        signal_date=d,
                        spread_atr=max(atr_prev, spec.tick),
                        stressed=stressed_today,
                        z_dsp5=z5,
                        headline=news_by_root[r].sample_headline if r in news_by_root else "",
                    )

            # 5c. Push settlement observation strictly AFTER signal evaluation (for t+1)
            if sp_close is not None:
                stats[r].push(spread_level=sp_close, same_pair_delta=d1_delta)

    # Mark-to-market accounting check & final metrics
    final_eq = daily_eq[-1][1] if daily_eq else cfg.starting_equity
    open_unrl = sum(p.unrealized_pnl() for p in positions.values())
    open_comm = sum(p.entry_comm_usd for p in positions.values())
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

    pnl_by_root: dict[str, float] = {r: 0.0 for r in roots}
    gross_by_root: dict[str, float] = {r: 0.0 for r in roots}
    cost_by_root: dict[str, float] = {r: 0.0 for r in roots}
    trades_by_root: dict[str, int] = {r: 0 for r in roots}
    for tr in closed_trades:
        pnl_by_root[tr.root] += tr.net_pnl_usd
        gross_by_root[tr.root] += tr.gross_pnl_usd
        cost_by_root[tr.root] += tr.commission_usd + tr.slippage_usd
        trades_by_root[tr.root] += 1
    for r, pos in positions.items():
        pnl_by_root[r] += pos.unrealized_pnl() - pos.entry_comm_usd
        gross_by_root[r] += (pos.mark_spread - pos.raw_entry_open) * SPECS[r].point_value * pos.qty
        cost_by_root[r] += pos.entry_comm_usd + pos.entry_slip_pts * SPECS[r].point_value * pos.qty

    # Double-entry identity residual (must be ~0.00)
    recon_eq = cfg.starting_equity + sum(tr.net_pnl_usd for tr in closed_trades) + open_unrl - open_comm + tbill_total
    accounting_residual = round(final_eq - recon_eq, 4)

    tbill_ret_pct = (tbill_total / cfg.starting_equity) * 100.0
    total_ret_pct = (final_eq / cfg.starting_equity - 1.0) * 100.0
    net_trading_pnl = sum(pnl_by_root.values())
    wins = sum(1 for tr in closed_trades if tr.net_pnl_usd > 0.0)

    _ = date_to_pos
    return {
        "arm": cfg.arm,
        "oos_window": f"{oos_start} -> {oos_end}",
        "oos_days": len(daily_ex),
        "traded_days": len(traded_ex),
        "final_equity": round(final_eq, 2),
        "total_ret_pct": round(total_ret_pct, 2),
        "tbill_ret_pct": round(tbill_ret_pct, 2),
        "vs_tbill_pct": round(total_ret_pct - tbill_ret_pct, 2),
        "net_trading_pnl_usd": round(net_trading_pnl, 2),
        "gross_trading_pnl_usd": round(sum(gross_by_root.values()), 2),
        "total_cost_usd": round(sum(cost_by_root.values()), 2),
        "excess_sharpe": round(cal_sr, 3),
        "psr_gt_zero": round(cal_psr, 3),
        "traded_excess_sharpe": round(trd_sr, 3),
        "traded_psr_gt_zero": round(trd_psr, 3),
        "max_dd_pct": round(max_dd, 2),
        "max_margin_util_pct": round(max_margin_util * 100.0, 2),
        "closed_trades": len(closed_trades),
        "open_trades_end": len(positions),
        "win_rate": round(wins / len(closed_trades), 3) if closed_trades else 0.0,
        "pnl_by_root": {r: round(v, 2) for r, v in pnl_by_root.items()},
        "gross_by_root": {r: round(v, 2) for r, v in gross_by_root.items()},
        "cost_by_root": {r: round(v, 2) for r, v in cost_by_root.items()},
        "trades_by_root": trades_by_root,
        "gate_blocks": gate_blocks,
        "accounting_residual_usd": accounting_residual,
        "daily_ex": daily_ex,
        "daily_traded": daily_traded,
        "trades": [asdict(tr) for tr in closed_trades],
    }


def _evaluate_arm_walk_forward(
    contracts_by_root: RawContractsByRoot,
    news_index: Sequence[tuple[datetime, str, bool, str, str]],
    cfg: SpreadBacktestConfig,
    *,
    all_dates: Sequence[date],
    n_folds: int = 4,
    purge_days: int = 5,
    holdout_days: int = 756,
    hol: frozenset[date],
) -> dict[str, Any]:
    """Run purged walk-forward across pre-holdout dates (strictly excluding tail ``holdout_days``)."""
    pre_dates = [d for d in all_dates if d >= cfg.start_date]
    if holdout_days > 0:
        holdout_slice = pre_dates[-holdout_days:]
        pre_dates = pre_dates[:-holdout_days]
        holdout_window = f"{holdout_slice[0]} -> {holdout_slice[-1]}"
    else:
        holdout_window = ""

    oos_pool = pre_dates[cfg.warmup_days :]
    if len(oos_pool) < n_folds * 30:
        raise ValueError(f"insufficient pre-holdout OOS sessions ({len(oos_pool)}) for {n_folds} folds")

    fold_len = len(oos_pool) // n_folds
    folds_out: list[dict[str, Any]] = []
    pooled_ex: list[float] = []
    pooled_ex_traded: list[float] = []
    all_trades: list[dict[str, Any]] = []
    by_root: dict[str, dict[str, Any]] = {
        r: {"gross_pnl_usd": 0.0, "cost_usd": 0.0, "net_pnl_usd": 0.0, "trades": 0} for r in cfg.roots
    }
    gate_blocks_total: dict[str, int] = {}

    for fi in range(n_folds):
        s_i = fi * fold_len + (purge_days if fi > 0 else 0)
        e_i = len(oos_pool) - 1 if fi == n_folds - 1 else (fi + 1) * fold_len - 1
        oos_s, oos_e = oos_pool[s_i], oos_pool[e_i]
        res = _run_spread_window(
            contracts_by_root,
            news_index,
            cfg,
            all_dates=pre_dates,
            oos_start=oos_s,
            oos_end=oos_e,
            hol=hol,
        )
        d_ex = res.pop("daily_ex")
        d_tr = res.pop("daily_traded")
        f_trades = res.pop("trades")
        pooled_ex.extend(d_ex)
        pooled_ex_traded.extend(r for r, t in zip(d_ex, d_tr, strict=True) if t)
        all_trades.extend(f_trades)
        for r in cfg.roots:
            by_root[r]["gross_pnl_usd"] = round(by_root[r]["gross_pnl_usd"] + res["gross_by_root"][r], 2)
            by_root[r]["cost_usd"] = round(by_root[r]["cost_usd"] + res["cost_by_root"][r], 2)
            by_root[r]["net_pnl_usd"] = round(by_root[r]["net_pnl_usd"] + res["pnl_by_root"][r], 2)
            by_root[r]["trades"] += res["trades_by_root"][r]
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
    active_roots = [r for r in cfg.roots if by_root[r]["trades"] > 0]
    net_pnl = round(sum(v["net_pnl_usd"] for v in by_root.values()), 2)
    gross_pnl = round(sum(v["gross_pnl_usd"] for v in by_root.values()), 2)
    total_cost = round(sum(v["cost_usd"] for v in by_root.values()), 2)
    wins = sum(1 for t in all_trades if t["net_pnl_usd"] > 0.0)
    same_crop_n = sum(1 for t in all_trades if t["same_crop_year"])

    # Yearly breakdown & drop-2022 check
    pnl_by_year: dict[str, float] = {}
    trades_by_year: dict[str, int] = {}
    for t in all_trades:
        yr = str(t["entry_date"])[:4]
        pnl_by_year[yr] = round(pnl_by_year.get(yr, 0.0) + float(t["net_pnl_usd"]), 2)
        trades_by_year[yr] = trades_by_year.get(yr, 0) + 1
    net_pnl_ex_2022 = round(sum(v for yr, v in pnl_by_year.items() if yr != "2022"), 2)

    return {
        "arm": cfg.arm,
        "roots": list(cfg.roots),
        "n_folds": n_folds,
        "purge_days": purge_days,
        "holdout_days_reserved": holdout_days,
        "holdout_window_reserved": holdout_window,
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
        "peak_margin_util_pct": round(max(f["max_margin_util_pct"] for f in folds_out), 2),
        "total_closed_trades": total_trades,
        "win_rate": round(wins / len(all_trades), 3) if all_trades else 0.0,
        "same_crop_trades_pct": round(100.0 * same_crop_n / len(all_trades), 1) if all_trades else 0.0,
        "active_roots": active_roots,
        "n_active_roots": len(active_roots),
        "gross_pnl_usd": gross_pnl,
        "total_cost_usd": total_cost,
        "net_pnl_usd": net_pnl,
        "pnl_by_year": dict(sorted(pnl_by_year.items())),
        "trades_by_year": dict(sorted(trades_by_year.items())),
        "net_pnl_ex_2022_usd": net_pnl_ex_2022,
        "by_root": by_root,
        "gate_blocks_total": gate_blocks_total,
        "max_accounting_residual_usd": max((abs(f["accounting_residual_usd"]) for f in folds_out), default=0.0),
        "folds": folds_out,
        "pooled_ex_traded": pooled_ex_traded,
        "pooled_ex": pooled_ex,
    }


def run_prereg_option_d_evaluation(
    csv_dir: Path,
    news_archive_path: Path | None,
    *,
    starting_equity: float = 250_000.0,
    n_folds: int = 4,
    purge_days: int = 5,
    holdout_days: int = 756,
    trial_registry: TrialRegistry | None = None,
    n_trials_floor: int = 20,
    register_trials: bool = True,
) -> dict[str, Any]:
    """Run frozen Option D (`D1a`, `D1b`, `D1a+D1b`) pre-holdout evaluation + LOMO + drop-2022 checks."""
    contracts_by_root = load_raw_contracts_for_spreads(csv_dir, PHYSICAL_SPREAD_ROOTS)
    all_dates = sorted(
        {
            d
            for r_map in contracts_by_root.values()
            for c_map in r_map.values()
            for d in c_map
        }
    )
    if not all_dates:
        raise ValueError(f"No contract OHLC rows found in {csv_dir}")
    hol = holidays_for_range(all_dates[0].year - 1, all_dates[-1].year + 3)

    news_items = load_archived_news(news_archive_path) if (news_archive_path and news_archive_path.is_file()) else []
    news_index = _index_pit_news(news_items, PHYSICAL_SPREAD_ROOTS)

    arms_out: dict[str, dict[str, Any]] = {}
    verdicts: dict[str, dict[str, Any]] = {}

    for arm in SPREAD_ARMS:
        cfg = SpreadBacktestConfig(arm=arm, starting_equity=starting_equity)  # type: ignore[arg-type]
        res = _evaluate_arm_walk_forward(
            contracts_by_root,
            news_index,
            cfg,
            all_dates=all_dates,
            n_folds=n_folds,
            purge_days=purge_days,
            holdout_days=holdout_days,
            hol=hol,
        )
        p_ex_tr = res.pop("pooled_ex_traded")
        p_ex = res.pop("pooled_ex")

        # LOMO: drop the single top-PnL root and re-run on remaining 5 physical roots
        top1_root = max(cfg.roots, key=lambda r: res["by_root"][r]["net_pnl_usd"])
        lomo_roots = tuple(r for r in cfg.roots if r != top1_root)
        lomo_res = _evaluate_arm_walk_forward(
            contracts_by_root,
            news_index,
            SpreadBacktestConfig(arm=arm, roots=lomo_roots, starting_equity=starting_equity),  # type: ignore[arg-type]
            all_dates=all_dates,
            n_folds=n_folds,
            purge_days=purge_days,
            holdout_days=holdout_days,
            hol=hol,
        )
        lomo_res.pop("pooled_ex_traded")
        lomo_res.pop("pooled_ex")

        # Register trial and compute DSR against cumulative M
        prior_m = trial_registry.count() if trial_registry is not None else 0
        m_trials = max(int(n_trials_floor), prior_m + (1 if register_trials else 0))
        dsr = _daily_deflated_sharpe(p_ex_tr or p_ex, m_trials)
        trial_no = 0
        if trial_registry is not None and register_trials:
            trow = trial_registry.register(
                kind="option_d_spread_wf",
                spec={
                    "prereg": "docs/PREREGISTRATION_D1_SPREADS.md",
                    "arm": arm,
                    "roots": list(cfg.roots),
                    "starting_equity": starting_equity,
                    "n_folds": n_folds,
                    "purge_days": purge_days,
                    "holdout_days": holdout_days,
                    "next_open": True,
                },
                metric="pooled_dsr",
                threshold=0.95,
                observed=dsr["dsr"],
                meta={
                    "pooled_excess_sharpe": res["pooled_excess_sharpe"],
                    "pooled_psr_gt_zero": res["pooled_psr_gt_zero"],
                    "total_closed_trades": res["total_closed_trades"],
                    "net_pnl_usd": res["net_pnl_usd"],
                    "n_trials": m_trials,
                },
            )
            trial_no = int(trow.get("trial_no") or 0)

        res["n_trials"] = m_trials
        res["trial_no"] = trial_no
        res["pooled_dsr"] = round(dsr["dsr"], 4)
        res["lomo_drop_top1"] = {
            "dropped_root": top1_root,
            "dropped_root_net_pnl_usd": res["by_root"][top1_root]["net_pnl_usd"],
            "pooled_excess_sharpe": lomo_res["pooled_excess_sharpe"],
            "net_pnl_usd": lomo_res["net_pnl_usd"],
            "total_closed_trades": lomo_res["total_closed_trades"],
        }
        arms_out[arm] = res

        # Frozen 4-gate pre-holdout pass bar (docs/PREREGISTRATION_D1_SPREADS.md §4)
        power_ok = res["total_closed_trades"] >= 30 and res["n_active_roots"] >= 4
        sharpe_ok = res["pooled_excess_sharpe"] >= 0.35 and res["net_pnl_usd"] > 0.0
        folds_ok = res["positive_folds"] >= 2 and res["mean_fold_excess_sharpe"] > 0.0
        lomo_ok = lomo_res["pooled_excess_sharpe"] > 0.0
        ex2022_ok = res["net_pnl_ex_2022_usd"] > 0.0
        arm_pass = bool(power_ok and sharpe_ok and folds_ok and lomo_ok and ex2022_ok)
        verdicts[arm] = {
            "power_ok": power_ok,
            "sharpe_and_pnl_ok": sharpe_ok,
            "folds_ok": folds_ok,
            "lomo_drop_top1_ok": lomo_ok,
            "ex_2022_positive_ok": ex2022_ok,
            "passed": arm_pass,
            "status": "PASS" if arm_pass else ("UNDERPOWERED" if not power_ok else "FAIL"),
        }

    any_pass = any(v["passed"] for v in verdicts.values())
    passing_arms = [a for a, v in verdicts.items() if v["passed"]]
    return {
        "prereg_doc": "docs/PREREGISTRATION_D1_SPREADS.md",
        "dataset": f"csv_dir:{csv_dir}",
        "news_archive": str(news_archive_path) if news_archive_path else None,
        "news_items_loaded": len(news_items),
        "starting_equity": starting_equity,
        "next_open_fills": True,
        "holdout_days_reserved": holdout_days,
        "holdout_window_reserved": arms_out["D1a"]["holdout_window_reserved"],
        "arms": arms_out,
        "arm_verdicts": verdicts,
        "overall_verdict": {
            "any_arm_passed": any_pass,
            "passing_arms": passing_arms,
            "kill_D": not any_pass,
            "open_holdout_authorized": any_pass,
            "pivot_to_option_a_breadth": not any_pass,
        },
    }


def run_option_d_holdout_evaluation(
    csv_dir: Path,
    news_archive_path: Path | None,
    *,
    arm: SpreadArm,
    starting_equity: float = 250_000.0,
    holdout_days: int = 756,
    holdout_lock: HoldoutLock | None = None,
    allow_reuse: bool = False,
    trial_registry: TrialRegistry | None = None,
) -> dict[str, Any]:
    """One-shot holdout evaluation for a passing Option D arm (guarded by ``HoldoutLock``)."""
    contracts_by_root = load_raw_contracts_for_spreads(csv_dir, PHYSICAL_SPREAD_ROOTS)
    all_dates = sorted(
        {d for r_map in contracts_by_root.values() for c_map in r_map.values() for d in c_map}
    )
    hol = holidays_for_range(all_dates[0].year - 1, all_dates[-1].year + 3)
    oos_s, oos_e = all_dates[-holdout_days], all_dates[-1]
    window_str = f"{oos_s} -> {oos_e}"
    spec_h = holdout_spec_hash(
        dataset=f"csv_dir:{csv_dir}",
        preset=f"option_d_{arm}",
        margin_model="cme_spread",
        window=window_str,
        days=holdout_days,
        config={"arm": arm, "roots": list(PHYSICAL_SPREAD_ROOTS), "starting_equity": starting_equity},
    )
    lock = holdout_lock or HoldoutLock()
    if lock.is_consumed() and not allow_reuse:
        raise HoldoutAlreadyConsumed(
            f"Holdout window {window_str} was already evaluated; pass allow_reuse=True to override."
        )
    news_items = load_archived_news(news_archive_path) if (news_archive_path and news_archive_path.is_file()) else []
    news_index = _index_pit_news(news_items, PHYSICAL_SPREAD_ROOTS)
    cfg = SpreadBacktestConfig(arm=arm, starting_equity=starting_equity)
    res = _run_spread_window(
        contracts_by_root,
        news_index,
        cfg,
        all_dates=all_dates,
        oos_start=oos_s,
        oos_end=oos_e,
        hol=hol,
    )
    d_ex = res.pop("daily_ex")
    d_tr = res.pop("daily_traded")
    res.pop("trades")
    m_trials = max(20, (trial_registry.count() if trial_registry is not None else 0) + 1)
    tr_ex = [r for r, t in zip(d_ex, d_tr, strict=True) if t]
    dsr = _daily_deflated_sharpe(tr_ex or d_ex, m_trials)
    metrics = {
        "arm": arm,
        "traded_excess_sharpe": res["traded_excess_sharpe"],
        "calendar_excess_sharpe": res["excess_sharpe"],
        "net_trading_pnl_usd": res["net_trading_pnl_usd"],
        "closed_trades": res["closed_trades"],
        "dsr": round(dsr["dsr"], 4),
        "n_trials": m_trials,
    }
    rec = lock.consume(
        spec_hash=spec_h,
        label=f"option_d_{arm}",
        window=window_str,
        days=holdout_days,
        allow_reuse=allow_reuse,
        metrics=metrics,
    )
    if trial_registry is not None:
        trial_registry.register(
            kind="option_d_holdout",
            spec={"spec_hash": spec_h, "arm": arm, "window": window_str, "days": holdout_days},
            metric="holdout_dsr",
            threshold=0.95,
            observed=dsr["dsr"],
            meta=metrics,
        )
    return {"record": rec.as_dict(), "result": res, "metrics": metrics}

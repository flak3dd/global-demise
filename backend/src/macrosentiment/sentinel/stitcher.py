"""Roll-correct continuous bar stitching for Sentinel's archived real market bars.

Why this exists:
* Archived ``market_bars`` rows are collected continuously across live sessions and engine restarts.
* Across an exchange contract roll (e.g. ``NGZ26 -> NGF27``), raw ``close`` jumps by the calendar
  spread, and ``panama_close`` can reset to ``close`` across restarts or live-feed boundaries.
* Computing ``log(pb / pa)`` directly across a contract seam books the roll gap as a fake return
  (spec v3.2 §2.3 / Appendix B forbids unadjusted continuous splices).

This module constructs a genuinely continuous, roll-gap-free stitched panel from archived bars:
1. Deduplicates and chronologically orders bars per root.
2. Filters non-finite prices and guards non-positive prices (WTI negative-price guard: skips % ret).
3. Detects every contract roll boundary (``prev.contract != curr.contract``) and distinguishes
   already-back-adjusted Panama series from unadjusted seams.
4. Produces roll-gap-free held-contract returns ``held_ret`` and additive back-adjusted
   ``stitched_panama`` levels, plus ``rolled`` flags so the Challenger charges explicit roll costs.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class StitchedBar:
    root: str
    event_ts: str
    contract: str | None
    close: float
    panama_close: float
    stitched_panama: float
    held_ret: float | None  # roll-gap-free simple return from prior bar; None on first bar or invalid price
    rolled: bool  # True when contract switched from prior bar
    roll_gap: float  # close jump across roll seam (0.0 on non-roll bars)
    gap_hours: float  # elapsed hours since prior bar
    f_tilde: float | None = None
    g_tilde: float | None = None
    f_vel: float | None = None
    direction: float | None = None
    iv30_pct: float | None = None
    regime: str | None = None
    structural_stress: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class StitchStats:
    n_raw_bars: int
    n_stitched_bars: int
    n_hourly_bars: int
    n_roots: int
    trading_days: int
    n_rolls_stitched: int
    n_unadjusted_seams_repaired: int
    n_bad_bars_dropped: int
    n_negative_price_bars: int
    start_ts: str | None
    end_ts: str | None
    per_root: dict[str, dict[str, Any]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class StitchedDataset:
    bars_by_root: dict[str, list[StitchedBar]]
    hourly_panel: dict[str, list[StitchedBar]]
    stats: StitchStats


def _parse_dt(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None


def _finite(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _is_unadjusted_roll(
    prev_close: float,
    prev_panama: float,
    curr_close: float,
    curr_panama: float,
) -> bool:
    """True when ``panama_close`` mirrors raw ``close`` across a roll seam (not yet back-adjusted)."""
    prev_same = abs(prev_panama - prev_close) <= max(1e-6, 1e-5 * abs(prev_close))
    curr_same = abs(curr_panama - curr_close) <= max(1e-6, 1e-5 * abs(curr_close))
    return prev_same and curr_same


def stitch_bars(
    bars: Sequence[Mapping[str, Any]],
    *,
    price_floor: float = 1e-6,
    max_single_step_ret: float = 0.50,
) -> StitchedDataset:
    """Stitch raw archived bars into roll-gap-free continuous per-root and hourly panels.

    Parameters
    ----------
    bars:
        Raw rows from Sentinel's ``market_bars`` table (or compatible dicts).
    price_floor:
        WTI negative-price guard: percentage returns are suppressed when ``prev_close <= price_floor``.
    max_single_step_ret:
        Guard against corrupted/spliced single-bar jumps when ``contract`` metadata is absent.
    """
    grouped: dict[str, dict[str, Mapping[str, Any]]] = {}
    n_bad = 0
    n_neg = 0

    for b in bars:
        root = b.get("root")
        ts = b.get("event_ts")
        close = _finite(b.get("close"))
        if not root or not isinstance(ts, str) or not ts or close is None:
            n_bad += 1
            continue
        if close <= price_floor:
            n_neg += 1
        # Deduplicate by (root, event_ts); later row wins if duplicates exist in caller input.
        grouped.setdefault(str(root), {})[ts] = b

    bars_by_root: dict[str, list[StitchedBar]] = {}
    hourly_panel: dict[str, list[StitchedBar]] = {}
    total_rolls = 0
    total_repaired = 0
    all_days: set[str] = set()
    all_ts_min: str | None = None
    all_ts_max: str | None = None
    per_root_summary: dict[str, dict[str, Any]] = {}

    for root in sorted(grouped):
        raw_seq = [grouped[root][k] for k in sorted(grouped[root])]
        stitched_raw: list[dict[str, Any]] = []
        cum_adj = 0.0
        root_rolls = 0
        root_repaired = 0
        prev_row: Mapping[str, Any] | None = None
        prev_dt: datetime | None = None

        for row in raw_seq:
            ts = str(row["event_ts"])
            dt = _parse_dt(ts)
            close = float(row["close"])
            pan_raw = _finite(row.get("panama_close"))
            pan = close if pan_raw is None else pan_raw
            contract = str(row["contract"]) if row.get("contract") else None

            rolled = False
            roll_gap = 0.0
            gap_hours = 0.0
            held_ret: float | None = None

            if prev_row is not None:
                prev_close = float(prev_row["close"])
                prev_pan_raw = _finite(prev_row.get("panama_close"))
                prev_pan = prev_close if prev_pan_raw is None else prev_pan_raw
                prev_contract = str(prev_row["contract"]) if prev_row.get("contract") else None
                if dt is not None and prev_dt is not None:
                    gap_hours = max(0.0, (dt - prev_dt).total_seconds() / 3600.0)

                if contract and prev_contract and contract != prev_contract:
                    rolled = True
                    root_rolls += 1
                    unadj = _is_unadjusted_roll(prev_close, prev_pan, close, pan)
                    if unadj:
                        # Unadjusted seam: the jump (close - prev_close) is the calendar spread, NOT market P&L.
                        roll_gap = close - prev_close
                        cum_adj += roll_gap
                        root_repaired += 1
                        held_ret = 0.0
                    else:
                        # Panama series was genuinely back-adjusted across the seam; infer held return from delta.
                        pan_delta = pan - prev_pan
                        roll_gap = (close - prev_close) - pan_delta
                        if prev_close > price_floor:
                            cand_ret = pan_delta / prev_close
                            held_ret = cand_ret if abs(cand_ret) <= max_single_step_ret else 0.0
                        else:
                            held_ret = None
                else:
                    # Same contract (or contract metadata absent)
                    if prev_close > price_floor and close > price_floor:
                        # Use raw held-contract return when same contract; fall back to panama only if close unchanged
                        cand_ret = (close - prev_close) / prev_close
                        if abs(cand_ret) <= max_single_step_ret:
                            held_ret = cand_ret
                        else:
                            # Extreme unlabelled jump without contract metadata -> treat as roll/splice discontinuity
                            roll_gap = close - prev_close
                            cum_adj += roll_gap
                            root_repaired += 1
                            held_ret = 0.0
                    else:
                        held_ret = None

            stitched_raw.append(
                {
                    "root": root,
                    "event_ts": ts,
                    "contract": contract,
                    "close": close,
                    "panama_close": pan,
                    "cum_adj_at_bar": cum_adj,
                    "held_ret": held_ret,
                    "rolled": rolled,
                    "roll_gap": roll_gap,
                    "gap_hours": gap_hours,
                    "f_tilde": _finite(row.get("f_tilde")),
                    "g_tilde": _finite(row.get("g_tilde")),
                    "f_vel": _finite(row.get("f_vel")),
                    "direction": _finite(row.get("direction")),
                    "iv30_pct": _finite(row.get("iv30_pct")),
                    "regime": str(row["regime"]) if row.get("regime") else None,
                    "structural_stress": (
                        int(row["structural_stress"]) if row.get("structural_stress") is not None else None
                    ),
                }
            )
            prev_row = row
            prev_dt = dt
            all_days.add(ts[:10])
            if all_ts_min is None or ts < all_ts_min:
                all_ts_min = ts
            if all_ts_max is None or ts > all_ts_max:
                all_ts_max = ts

        # Back-adjust historical bars to the latest contract level (standard Panama additive convention).
        final_adj = cum_adj
        out_seq: list[StitchedBar] = []
        for item in stitched_raw:
            shift = final_adj - item["cum_adj_at_bar"]
            stitched_pan = item["panama_close"] + shift
            out_seq.append(
                StitchedBar(
                    root=item["root"],
                    event_ts=item["event_ts"],
                    contract=item["contract"],
                    close=item["close"],
                    panama_close=item["panama_close"],
                    stitched_panama=stitched_pan,
                    held_ret=item["held_ret"],
                    rolled=item["rolled"],
                    roll_gap=item["roll_gap"],
                    gap_hours=item["gap_hours"],
                    f_tilde=item["f_tilde"],
                    g_tilde=item["g_tilde"],
                    f_vel=item["f_vel"],
                    direction=item["direction"],
                    iv30_pct=item["iv30_pct"],
                    regime=item["regime"],
                    structural_stress=item["structural_stress"],
                )
            )

        bars_by_root[root] = out_seq
        hourly_panel[root] = _resample_hourly(out_seq, price_floor=price_floor)
        total_rolls += root_rolls
        total_repaired += root_repaired
        per_root_summary[root] = {
            "n_bars": len(out_seq),
            "n_hourly": len(hourly_panel[root]),
            "days": len({b.event_ts[:10] for b in out_seq}),
            "rolls_stitched": root_rolls,
            "unadjusted_seams_repaired": root_repaired,
            "start_ts": out_seq[0].event_ts if out_seq else None,
            "end_ts": out_seq[-1].event_ts if out_seq else None,
        }

    stats = StitchStats(
        n_raw_bars=len(bars),
        n_stitched_bars=sum(len(v) for v in bars_by_root.values()),
        n_hourly_bars=sum(len(v) for v in hourly_panel.values()),
        n_roots=len(bars_by_root),
        trading_days=len(all_days),
        n_rolls_stitched=total_rolls,
        n_unadjusted_seams_repaired=total_repaired,
        n_bad_bars_dropped=n_bad,
        n_negative_price_bars=n_neg,
        start_ts=all_ts_min,
        end_ts=all_ts_max,
        per_root=per_root_summary,
    )
    return StitchedDataset(bars_by_root=bars_by_root, hourly_panel=hourly_panel, stats=stats)


def _resample_hourly(bars: Sequence[StitchedBar], *, price_floor: float = 1e-6) -> list[StitchedBar]:
    """Collapse per-minute/5m stitched bars into UTC-hour rebalance bars, compounding roll-free returns.

    Compounding ``(1 + held_ret)`` across every constituent bar within an hour guarantees that an
    intra-hour contract roll (like ``NGZ26 -> NGF27`` at 04:55 UTC) never leaks its spread jump
    into the hourly return!
    """
    if not bars:
        return []
    buckets: dict[str, list[StitchedBar]] = {}
    for b in bars:
        buckets.setdefault(b.event_ts[:13], []).append(b)

    out: list[StitchedBar] = []
    prev_hour_last: StitchedBar | None = None
    for hkey in sorted(buckets):
        seg = buckets[hkey]
        last = seg[-1]
        rolled_any = any(x.rolled for x in seg)
        roll_gap_sum = sum(x.roll_gap for x in seg)
        if prev_hour_last is None:
            h_ret: float | None = None
            gap_h = 0.0
        else:
            # Compound constituent bar returns cleanly across every intra-hour bar (roll seams already 0.0)
            valid = True
            prod = 1.0
            for x in seg:
                if x.held_ret is None:
                    valid = False
                    break
                prod *= 1.0 + x.held_ret
            h_ret = (prod - 1.0) if valid and prev_hour_last.close > price_floor else None
            dt0 = _parse_dt(prev_hour_last.event_ts)
            dt1 = _parse_dt(last.event_ts)
            gap_h = max(0.0, (dt1 - dt0).total_seconds() / 3600.0) if dt0 and dt1 else 0.0

        out.append(
            StitchedBar(
                root=last.root,
                event_ts=last.event_ts,
                contract=last.contract,
                close=last.close,
                panama_close=last.panama_close,
                stitched_panama=last.stitched_panama,
                held_ret=h_ret,
                rolled=rolled_any,
                roll_gap=roll_gap_sum,
                gap_hours=gap_h,
                f_tilde=last.f_tilde,
                g_tilde=last.g_tilde,
                f_vel=last.f_vel,
                direction=last.direction,
                iv30_pct=last.iv30_pct,
                regime=last.regime,
                structural_stress=last.structural_stress,
            )
        )
        prev_hour_last = last
    return out

"""Pre-holdout GDELT shock, noise, and PIT lead/lag audit (strictly <= 2023-12-08).

Hard firewall: NEVER reads GDELT buckets or market bars after ``PRE_HOLDOUT_END = 2023-12-08``
so the reserved 756-day holdout (``2023-12-11 -> 2026-12-14``) remains untouched.
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
from datetime import UTC, date, datetime
from pathlib import Path

from macrosentiment.backtest.stitched_data import (
    parse_contract_symbol,
    stitch_multi_contract_series,
)
from macrosentiment.core.commodity import SPECS
from macrosentiment.core.escalation_shock import EscalationSnapshot, TheaterEscalationTracker
from macrosentiment.core.features import WilderAtr
from macrosentiment.data.gdelt_archive import load_gdelt_buckets

PRE_HOLDOUT_END = date(2023, 12, 8)
PRE_HOLDOUT_TS = datetime(2023, 12, 8, 23, 59, 59, tzinfo=UTC)

THEATER_TARGET_ROOTS: dict[str, tuple[str, ...]] = {
    "GULF_RED_SEA": ("CL", "NG"),
    "BLACK_SEA": ("ZW", "ZC"),
}


def _load_pre_holdout_bars(licensed_dir: Path, root: str) -> list:
    contracts: dict[tuple[int, int], dict[date, tuple[float, float, float, float, float]]] = {}
    csv_path = licensed_dir / f"{root}_contracts.csv"
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            d = date.fromisoformat(row["date"][:10])
            if d > PRE_HOLDOUT_END:
                continue
            parsed = parse_contract_symbol(row.get("contract") or row.get("symbol") or "")
            if parsed is None or parsed[0] != root:
                continue
            o, h, lo, c = float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])
            vol = max(0.0, float(row.get("volume") or 0.0))
            if not (lo <= min(o, c) <= max(o, c) <= h) or c <= 0.0:
                continue
            contracts.setdefault((parsed[1], parsed[2]), {})[d] = (o, h, lo, c, vol)
    return stitch_multi_contract_series(SPECS[root], contracts)


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = max(0.0, min(1.0, q)) * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _decluster(snaps: list[EscalationSnapshot], thresh: float, field: str, cooldown_days: int = 5) -> list[int]:
    """Return indices of declustered threshold crossings."""
    picked: list[int] = []
    last_d: date | None = None
    for idx, s in enumerate(snaps):
        if not s.coverage_ok or s.baseline_obs < 20:
            continue
        if getattr(s, field) < thresh:
            continue
        d = s.ts.date()
        if last_d is not None and (d - last_d).days < cooldown_days:
            continue
        picked.append(idx)
        last_d = d
    return picked


def main() -> None:
    ap = argparse.ArgumentParser(description="Pre-holdout GDELT shock and noise audit (<= 2023-12-08)")
    ap.add_argument(
        "--db",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "data" / "historical_cache" / "gdelt_events.sqlite3",
    )
    ap.add_argument(
        "--licensed-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "data" / "licensed_curve",
    )
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()

    report: dict[str, object] = {"pre_holdout_end": PRE_HOLDOUT_END.isoformat(), "theaters": {}}

    for theater, roots in THEATER_TARGET_ROOTS.items():
        buckets = load_gdelt_buckets(args.db, theater=theater, end_ts=PRE_HOLDOUT_TS)
        if not buckets:
            report["theaters"][theater] = {"error": "no buckets"}  # type: ignore[index]
            continue

        bars_by_root = {r: _load_pre_holdout_bars(args.licensed_dir, r) for r in roots}
        # Anchor theater evaluation calendar on primary root (CL for Gulf/Red Sea, ZW for Black Sea;
        # note ZW starts 2016-07-15, ZC starts 2015-12-15 -> use union or earliest active root calendar!)
        primary_root = "CL" if theater == "GULF_RED_SEA" else "ZC"
        cal_bars = [b for b in bars_by_root[primary_root] if b.ts.date() >= date(2015, 2, 18)]

        tr = TheaterEscalationTracker(theater, baseline_days=60, min_baseline=20)
        b_idx = 0
        snaps: list[EscalationSnapshot] = []
        prev_ts: datetime | None = None
        for bar in cal_bars:
            while b_idx < len(buckets) and buckets[b_idx].available_ts <= bar.ts:
                tr.ingest(buckets[b_idx])
                b_idx += 1
            snap = tr.evaluate_session(bar.ts, prev_ts)
            snaps.append(snap)
            prev_ts = bar.ts

        # 1. Coverage & Secular Drift by Year
        by_year: dict[int, list[EscalationSnapshot]] = {}
        for s in snaps:
            by_year.setdefault(s.ts.year, []).append(s)
        yearly_stats = {}
        for yr, arr in sorted(by_year.items()):
            sup_mc = sorted(float(x.sup_mat_conf_doms_24h) for x in arr)
            core_k = sorted(float(x.core_kinetic_doms_24h) for x in arr)
            gs = sorted(x.sup_goldstein_24h for x in arr)
            tn = sorted(x.sup_tone_24h for x in arr)
            esc = sorted(x.escalation_score for x in arr if x.baseline_obs >= 20)
            yearly_stats[str(yr)] = {
                "sessions": len(arr),
                "low_coverage_days": sum(1 for x in arr if not x.coverage_ok),
                "sup_mat_conf_doms_p50": round(_quantile(sup_mc, 0.5), 1),
                "sup_mat_conf_doms_p90": round(_quantile(sup_mc, 0.9), 1),
                "core_kinetic_doms_p50": round(_quantile(core_k, 0.5), 1),
                "core_kinetic_doms_p90": round(_quantile(core_k, 0.9), 1),
                "sup_goldstein_p50": round(_quantile(gs, 0.5), 2),
                "sup_tone_p50": round(_quantile(tn, 0.5), 2),
                "esc_score_p95": round(_quantile(esc, 0.95), 2) if esc else 0.0,
                "esc_score_p99": round(_quantile(esc, 0.99), 2) if esc else 0.0,
            }

        # 2. Top declustered escalation & de-escalation peaks
        ready = [s for s in snaps if s.coverage_ok and s.baseline_obs >= 20]
        esc_sorted = sorted(ready, key=lambda s: s.escalation_score, reverse=True)
        top_esc: list[dict[str, object]] = []
        seen_esc_dates: list[date] = []
        for s in esc_sorted:
            d = s.ts.date()
            if any(abs((d - sd).days) < 7 for sd in seen_esc_dates):
                continue
            seen_esc_dates.append(d)
            top_esc.append(
                {
                    "date": d.isoformat(),
                    "weekday": d.strftime("%a"),
                    "esc_score": s.escalation_score,
                    "z_sup_mc": s.z_sup_mat_conf,
                    "z_core_kin": s.z_core_kinetic,
                    "d_gs": s.d_sup_goldstein,
                    "d_tn": s.d_sup_tone,
                    "sup_mc_24h": s.sup_mat_conf_doms_24h,
                    "core_kin_24h": s.core_kinetic_doms_24h,
                    "core_urls_24h": s.core_urls_24h,
                }
            )
            if len(top_esc) >= 25:
                break

        deesc_sorted = sorted(ready, key=lambda s: s.deescalation_score, reverse=True)
        top_deesc: list[dict[str, object]] = []
        seen_de_dates: list[date] = []
        for s in deesc_sorted:
            d = s.ts.date()
            if any(abs((d - sd).days) < 7 for sd in seen_de_dates):
                continue
            seen_de_dates.append(d)
            top_deesc.append(
                {
                    "date": d.isoformat(),
                    "weekday": d.strftime("%a"),
                    "deesc_score": s.deescalation_score,
                    "z_sup_yc": s.z_sup_yield_coop,
                    "z_sup_mc": s.z_sup_mat_conf,
                    "d_gs": s.d_sup_goldstein,
                    "d_tn": s.d_sup_tone,
                    "sup_yc_24h": s.sup_yield_coop_doms_24h,
                }
            )
            if len(top_deesc) >= 15:
                break

        # 3. Pre-holdout ATR-normalized forward drift (diagnostic across fixed thresholds, no sweep)
        esc_all = sorted(s.escalation_score for s in ready)
        de_all = sorted(s.deescalation_score for s in ready)
        p95_esc = _quantile(esc_all, 0.95)
        p98_esc = _quantile(esc_all, 0.98)
        p95_de = _quantile(de_all, 0.95)

        snap_by_date = {s.ts.date(): s for s in snaps}
        root_diag: dict[str, object] = {}
        for r in roots:
            r_bars = bars_by_root[r]
            bar_idx_by_date = {b.ts.date(): i for i, b in enumerate(r_bars)}
            atr = WilderAtr(14)
            atr_by_idx: list[float | None] = []
            for b in r_bars:
                atr_by_idx.append(atr.update(b.panama_high, b.panama_low, b.panama_close))

            # Evaluate fixed causal thresholds: esc >= 2.5, 3.5, 4.5 (purely fixed prior rules)
            thresh_out: dict[str, object] = {}
            for th in (2.5, 3.5, 4.5):
                idxs = _decluster(snaps, th, "escalation_score", cooldown_days=5)
                day0_atr: list[float] = []
                fwd_open_atr: dict[int, list[float]] = {1: [], 3: [], 5: [], 10: []}
                fwd_fade_atr: list[float] = []
                matched_dates: list[str] = []
                for si in idxs:
                    sd = snaps[si].ts.date()
                    bi = bar_idx_by_date.get(sd)
                    if bi is None or bi + 10 >= len(r_bars) or atr_by_idx[bi] is None:
                        continue
                    a_val = float(atr_by_idx[bi])
                    if a_val <= 1e-9:
                        continue
                    b0 = r_bars[bi]
                    b_prev = r_bars[bi - 1] if bi > 0 else b0
                    day0_atr.append((b0.panama_close - b_prev.panama_close) / a_val)
                    entry_px = r_bars[bi + 1].panama_open
                    for h in (1, 3, 5, 10):
                        fwd_open_atr[h].append((r_bars[bi + h].panama_close - entry_px) / a_val)
                    # Early de-escalation fade check within 5d horizon (exit at open(k+1) when deesc >= 2.5)
                    exit_px = r_bars[bi + 5].panama_close
                    for k in range(1, 5):
                        s_k = snap_by_date.get(r_bars[bi + k].ts.date())
                        if s_k is not None and s_k.deescalation_score >= 2.5:
                            if bi + k + 1 < len(r_bars):
                                exit_px = r_bars[bi + k + 1].panama_open
                            break
                    fwd_fade_atr.append((exit_px - entry_px) / a_val)
                    matched_dates.append(sd.isoformat())

                def _stat(xs: list[float]) -> dict[str, float]:
                    if not xs:
                        return {"n": 0, "mean_atr": 0.0, "med_atr": 0.0, "win_rate": 0.0}
                    return {
                        "n": len(xs),
                        "mean_atr": round(sum(xs) / len(xs), 3),
                        "med_atr": round(statistics.median(xs), 3),
                        "win_rate": round(sum(1 for x in xs if x > 0) / len(xs), 3),
                    }

                thresh_out[f"esc_ge_{th:.1f}"] = {
                    "n_events": len(matched_dates),
                    "day0_settle": _stat(day0_atr),
                    "next_open_1d": _stat(fwd_open_atr[1]),
                    "next_open_3d": _stat(fwd_open_atr[3]),
                    "next_open_5d": _stat(fwd_open_atr[5]),
                    "next_open_10d": _stat(fwd_open_atr[10]),
                    "next_open_5d_deesc_fade": _stat(fwd_fade_atr),
                }
            root_diag[r] = thresh_out

        report["theaters"][theater] = {  # type: ignore[index]
            "buckets_loaded": len(buckets),
            "sessions_evaluated": len(snaps),
            "ready_sessions": len(ready),
            "quantiles": {
                "esc_p95": round(p95_esc, 3),
                "esc_p98": round(p98_esc, 3),
                "deesc_p95": round(p95_de, 3),
            },
            "yearly_stats": yearly_stats,
            "top_escalation_shocks": top_esc,
            "top_deescalation_shocks": top_deesc,
            "pre_holdout_root_drift_atr": root_diag,
        }

    out_txt = json.dumps(report, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(out_txt + "\n", encoding="utf-8")
    print(out_txt)


if __name__ == "__main__":
    main()

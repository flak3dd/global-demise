"""Pre-holdout GDELT shock, noise, and PIT lead/lag audit (strictly <= 2023-12-08).

Hard firewall: NEVER reads GDELT buckets or market bars after ``PRE_HOLDOUT_END = 2023-12-08``
so the reserved 756-day holdout (``2023-12-11 -> 2026-12-14``) remains untouched.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sqlite3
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

_H3_CHANNELS = frozenset(
    {
        "POLICY_OPEC",
        "WEATHER_CROP",
        "INFLATION_HAWKISH",
        "DEFLATION_DOVISH",
        "DEMAND_SHOCK",
        "SUPPLY_DISRUPTION",
        "INVENTORY_SURPRISE",
    }
)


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


def _decluster_pred(snaps: list[EscalationSnapshot], pred, cooldown_days: int = 5) -> list[int]:
    picked: list[int] = []
    last_d: date | None = None
    for idx, s in enumerate(snaps):
        if not s.coverage_ok or s.baseline_obs < 20 or not pred(s):
            continue
        d = s.ts.date()
        if last_d is not None and (d - last_d).days < cooldown_days:
            continue
        picked.append(idx)
        last_d = d
    return picked


def _stat(xs: list[float]) -> dict[str, float]:
    if not xs:
        return {"n": 0, "mean_atr": 0.0, "med_atr": 0.0, "t_stat": 0.0, "win_rate": 0.0}
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / max(1, len(xs) - 1)) if len(xs) > 1 else 0.0
    t_val = m / (sd / math.sqrt(len(xs))) if sd > 1e-9 else 0.0
    return {
        "n": len(xs),
        "mean_atr": round(m, 3),
        "med_atr": round(statistics.median(xs), 3),
        "t_stat": round(t_val, 2),
        "win_rate": round(sum(1 for x in xs if x > 0) / len(xs), 3),
    }


def _load_news_dates(news_db: Path) -> tuple[set[str], set[str]]:
    if not news_db.is_file():
        return set(), set()
    con = sqlite3.connect(f"file:{news_db}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT substr(available_ts, 1, 10), channel, tier1 "
            "FROM archived_news WHERE available_ts <= ?",
            (PRE_HOLDOUT_TS.isoformat(),),
        ).fetchall()
    finally:
        con.close()
    h3_dates = {str(r[0]) for r in rows if r[1] in _H3_CHANNELS and int(r[2]) == 1}
    geo_dates = {str(r[0]) for r in rows if r[1] == "GEOPOLITICAL"}
    return h3_dates, geo_dates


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
    ap.add_argument(
        "--news-db",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "data" / "historical_cache" / "news_archive.sqlite3",
    )
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()

    h3_dates, geo_dates = _load_news_dates(args.news_db)
    report: dict[str, object] = {"pre_holdout_end": PRE_HOLDOUT_END.isoformat(), "theaters": {}}

    for theater, roots in THEATER_TARGET_ROOTS.items():
        buckets = load_gdelt_buckets(args.db, theater=theater, end_ts=PRE_HOLDOUT_TS)
        if not buckets:
            report["theaters"][theater] = {"error": "no buckets"}  # type: ignore[index]
            continue

        bars_by_root = {r: _load_pre_holdout_bars(args.licensed_dir, r) for r in roots}
        primary_root = "CL" if theater == "GULF_RED_SEA" else "ZC"
        cal_bars = [b for b in bars_by_root[primary_root] if b.ts.date() >= date(2015, 2, 18)]

        tr_24h = TheaterEscalationTracker(theater, baseline_days=60, min_baseline=20)
        tr_sess = TheaterEscalationTracker(theater, baseline_days=60, min_baseline=20)
        b_idx = 0
        snaps_24h: list[EscalationSnapshot] = []
        snaps_sess: list[EscalationSnapshot] = []
        prev_ts: datetime | None = None
        for bar in cal_bars:
            while b_idx < len(buckets) and buckets[b_idx].available_ts <= bar.ts:
                tr_24h.ingest(buckets[b_idx])
                tr_sess.ingest(buckets[b_idx])
                b_idx += 1
            snaps_24h.append(tr_24h.evaluate(bar.ts, record_baseline=True))
            snaps_sess.append(tr_sess.evaluate_session(bar.ts, prev_ts))
            prev_ts = bar.ts

        # 1. Coverage & Secular Drift by Year (strict 24h settlement window)
        by_year: dict[int, list[EscalationSnapshot]] = {}
        for s in snaps_24h:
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

        # 2. Top declustered peaks (strict 24h vs session-max Monday comparison)
        ready_24 = [s for s in snaps_24h if s.coverage_ok and s.baseline_obs >= 20]
        esc_sorted = sorted(ready_24, key=lambda s: s.escalation_score, reverse=True)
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

        deesc_sorted = sorted(ready_24, key=lambda s: s.deescalation_score, reverse=True)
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

        top_dates = {x["date"] for x in top_esc}
        esc_all = sorted(s.escalation_score for s in ready_24)
        de_all = sorted(s.deescalation_score for s in ready_24)

        # 3. Diagnostic rules (pure 24h at settlement, plus Monday bias and 2018-2023 true-OHLC split)
        snap_24_by_d = {s.ts.date(): s for s in snaps_24h}
        preds = {
            "esc_ge_3.0_worsen": lambda s: (
                s.escalation_score >= 3.0 and s.d_sup_goldstein < -1.0 and s.d_sup_tone < -0.5
            ),
            "esc_ge_4.5_worsen": lambda s: (
                s.escalation_score >= 4.5 and s.d_sup_goldstein < -1.0 and s.d_sup_tone < -0.5
            ),
            "pure_gs_tone_z1.5": lambda s: (
                s.z_sup_goldstein <= -1.5 and s.z_sup_tone <= -1.5 and s.sup_mat_conf_doms_24h >= 15
            ),
        }

        sess_esc_30 = _decluster_pred(snaps_sess, preds["esc_ge_3.0_worsen"], cooldown_days=5)
        sess_mon_pct = round(
            sum(1 for i in sess_esc_30 if snaps_sess[i].ts.weekday() == 0) / max(1, len(sess_esc_30)) * 100.0,
            1,
        )

        root_diag: dict[str, object] = {}
        for r in roots:
            r_bars = bars_by_root[r]
            bar_idx_by_date = {b.ts.date(): i for i, b in enumerate(r_bars)}
            atr = WilderAtr(14)
            atr_by_idx: list[float | None] = [
                atr.update(b.panama_high, b.panama_low, b.panama_close) for b in r_bars
            ]
            ohlc_open_eq_close_pre18 = sum(
                1 for b in r_bars if b.ts.year < 2018 and abs(b.open - b.close) < 1e-12
            )
            ohlc_total_pre18 = sum(1 for b in r_bars if b.ts.year < 2018)
            ohlc_open_eq_close_18_23 = sum(
                1 for b in r_bars if b.ts.year >= 2018 and abs(b.open - b.close) < 1e-12
            )
            ohlc_total_18_23 = sum(1 for b in r_bars if b.ts.year >= 2018)

            rule_out: dict[str, object] = {
                "licensed_ohlc_quality": {
                    "pre_2018_open_eq_close": f"{ohlc_open_eq_close_pre18}/{ohlc_total_pre18}",
                    "2018_2023_open_eq_close": f"{ohlc_open_eq_close_18_23}/{ohlc_total_18_23}",
                }
            }
            for pname, pfn in preds.items():
                idxs = _decluster_pred(snaps_24h, pfn, cooldown_days=5)
                day0_all: list[float] = []
                o5_all: list[float] = []
                o5_fade_all: list[float] = []
                o5_18_23: list[float] = []
                o5_fade_18_23: list[float] = []
                c5_18_23: list[float] = []
                fade_early_exits = 0
                mon_cnt = 0
                for si in idxs:
                    sd = snaps_24h[si].ts.date()
                    if sd.weekday() == 0:
                        mon_cnt += 1
                    bi = bar_idx_by_date.get(sd)
                    if bi is None or bi < 1 or bi + 5 >= len(r_bars) or atr_by_idx[bi] is None:
                        continue
                    a_val = float(atr_by_idx[bi])
                    if a_val <= 1e-9:
                        continue
                    day0 = (r_bars[bi].panama_close - r_bars[bi - 1].panama_close) / a_val
                    entry_px = r_bars[bi + 1].panama_open
                    o5 = (r_bars[bi + 5].panama_close - entry_px) / a_val
                    c5 = (r_bars[bi + 5].panama_close - r_bars[bi].panama_close) / a_val
                    exit_px = r_bars[bi + 5].panama_close
                    faded = False
                    for k in range(1, 5):
                        s_k = snap_24_by_d.get(r_bars[bi + k].ts.date())
                        if s_k is not None and s_k.deescalation_score >= 1.2:
                            if bi + k + 1 < len(r_bars):
                                exit_px = r_bars[bi + k + 1].panama_open
                                faded = True
                            break
                    if faded:
                        fade_early_exits += 1
                    o5_fade = (exit_px - entry_px) / a_val
                    day0_all.append(day0)
                    o5_all.append(o5)
                    o5_fade_all.append(o5_fade)
                    if sd.year >= 2018:
                        o5_18_23.append(o5)
                        o5_fade_18_23.append(o5_fade)
                        c5_18_23.append(c5)
                rule_out[pname] = {
                    "theater_monday_pct": round(mon_cnt / max(1, len(idxs)) * 100.0, 1),
                    "deesc_early_exits": fade_early_exits,
                    "day0_settle_all": _stat(day0_all),
                    "next_open_5d_all": _stat(o5_all),
                    "next_open_5d_fade_p95_all": _stat(o5_fade_all),
                    "next_open_5d_2018_2023": _stat(o5_18_23),
                    "next_open_5d_fade_2018_2023": _stat(o5_fade_18_23),
                    "close_to_close_5d_2018_2023": _stat(c5_18_23),
                }
            root_diag[r] = rule_out

        report["theaters"][theater] = {  # type: ignore[index]
            "buckets_loaded": len(buckets),
            "sessions_evaluated": len(snaps_24h),
            "ready_sessions": len(ready_24),
            "session_max_monday_pct_at_esc3": sess_mon_pct,
            "quantiles_24h": {
                "esc_p95": round(_quantile(esc_all, 0.95), 3),
                "esc_p98": round(_quantile(esc_all, 0.98), 3),
                "deesc_p95": round(_quantile(de_all, 0.95), 3),
                "deesc_p98": round(_quantile(de_all, 0.98), 3),
            },
            "news_archive_overlap_top25": {
                "tier1_h3_dates": len(top_dates & h3_dates),
                "geopolitical_dates": len(top_dates & geo_dates),
            },
            "yearly_stats": yearly_stats,
            "top_escalation_shocks_24h": top_esc,
            "top_deescalation_shocks_24h": top_deesc,
            "pre_holdout_root_drift_atr": root_diag,
        }

    out_txt = json.dumps(report, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(out_txt + "\n", encoding="utf-8")
    print(out_txt)


if __name__ == "__main__":
    main()

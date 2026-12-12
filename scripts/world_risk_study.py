"""World-risk on/off study + threshold recomputation (pre-registered: docs/WORLD_RISK_STUDY_PREREG.md).

Read-only on data/: the 5y cache is opened read-only, SQLite DBs via mode=ro (world_intel copied to a temp file with
the sqlite backup API because WorldIntel opens its DB read-write). Writes only the JSON given by --out.
Usage: .venv/bin/python ../scripts/world_risk_study.py --data /path/to/data --out results.json
"""

from __future__ import annotations

import argparse
import gzip
import json
import pickle
import random
import sqlite3
import tempfile
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from macrosentiment.core.commodity import SPECS
from macrosentiment.core.features import CommodityFeatureEngine
from macrosentiment.core.regime import (
    Regime,
    RegimeMachine,
    calibrate_regime_params,
    quantile_remap_params,
)
from macrosentiment.data.sentiment_live import classify_commodity_item
from macrosentiment.world import WorldIntel

ET = ZoneInfo("America/New_York")
ROOTS = ("CL", "NG", "GC", "SI", "HG", "ZC", "ZS", "ZW")
DAILY = dict(max_gap_min=10_080, confirm_min=1_440, min_state_min=2_880, panic_exit_dwell_min=2_880)


def thr(p):
    return {k: getattr(p, k) for k in ("anx_enter", "anx_exit", "panic_enter", "panic_exit")}


def block_boot(diffs, block=5, n=5000, seed=20261212):
    if len(diffs) < 2:
        return None
    rng = random.Random(seed)
    m = len(diffs)
    means = []
    for _ in range(n):
        s = []
        while len(s) < m:
            i = rng.randrange(0, max(1, m - block + 1))
            s.extend(diffs[i : i + block])
        s = s[:m]
        means.append(sum(s) / m)
    means.sort()
    return [round(means[int(0.025 * n)], 5), round(means[int(0.975 * n) - 1], 5)]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    obj = pickle.load(gzip.open(a.data / "historical_cache" / "stitched_5y.pkl.gz", "rb"))
    bundle = obj[0] if isinstance(obj, tuple) else obj
    out: dict = {
        "source": {
            "bars": "data/historical_cache/stitched_5y.pkl.gz",
            "cfr": "data/world_intel.sqlite3",
            "news": "data/macrosentiment_v32.sqlite3:news_items",
        },
        "roots": {},
    }

    # ---- CFR channel (PIT) from a temp copy of world_intel
    src = sqlite3.connect(f"file:{a.data / 'world_intel.sqlite3'}?mode=ro", uri=True)
    tmp = Path(tempfile.mkdtemp()) / "world_intel_copy.sqlite3"
    dst = sqlite3.connect(tmp)
    src.backup(dst)
    dst.close()
    src.close()
    world = WorldIntel(tmp, feed="study", conflict_trading=True)
    ch = world.channel
    obs_ts = list(ch._obs_ts)
    out["cfr_observations"] = len(obs_ts)
    out["cfr_first"] = obs_ts[0].isoformat() if obs_ts else None
    out["cfr_last"] = obs_ts[-1].isoformat() if obs_ts else None

    # ---- news impulse per root per ET date (re-scored with the current classifier, novelty=1 approximation)
    con = sqlite3.connect(f"file:{a.data / 'macrosentiment_v32.sqlite3'}?mode=ro", uri=True)
    news = defaultdict(float)
    tier1_src = {"eia_press", "fed_press", "us_state_dept"}
    n_items = 0
    for avail, source, headline in con.execute(
        "SELECT available_ts, source, headline FROM news_items"
    ):
        r = classify_commodity_item(headline, source, source in tier1_src)
        d = datetime.fromisoformat(avail).astimezone(ET).date()
        for root, fp in r["fear_pressure"].items():
            if fp > 0:
                news[(root, d)] += fp * r["urgency"]
        n_items += 1
    out["news_items_rescored"] = n_items
    con.close()

    win_start = obs_ts[0] if obs_ts else None
    for root in ROOTS:
        bars = [b for b in bundle.bars_by_root.get(root, []) if b.session_close]
        res: dict = {
            "n_daily_bars": len(bars),
            "first": bars[0].ts.isoformat() if bars else None,
            "last": bars[-1].ts.isoformat() if bars else None,
        }
        if not bars:
            out["roots"][root] = res
            continue
        spec = SPECS[root]
        # (a) live-like warm-up: last 240 calendar days, final 15 sessions reserved as seed (engine.warmup)
        end = bars[-1].ts
        live_like = [b for b in bars if b.ts > end - timedelta(days=240)]
        cal = live_like[:-15] if len(live_like) > 100 else live_like
        fe = CommodityFeatureEngine(spec)
        for b in cal:
            fe.update(b, 0.0)
        legacy = quantile_remap_params(
            fe.f_tilde_history, fe.f_raw_history, fe.f_vel_history, fe.g_tilde_history, min_obs=80
        )
        ft, fr, fv, gt, n_tot = fe.remap_samples()
        guarded, diag = calibrate_regime_params(ft, fr, fv, gt, n_total=n_tot)
        res["live_like_240d"] = {
            "n_cal_bars": len(cal),
            "legacy": thr(legacy),
            "guarded": thr(guarded),
            "diag": {
                k: diag[k]
                for k in ("status", "reasons", "n_total", "n_valid", "zero_share", "mode_share")
            },
        }
        # (b) full history before the study window (or all but last 15) - "sufficient valid history" thresholds
        pre = [b for b in bars if win_start is None or b.ts < win_start] or bars[:-15]
        fe_on, fe_off = CommodityFeatureEngine(spec), CommodityFeatureEngine(spec)
        for b in pre:
            fe_on.update(b, 0.0)
            fe_off.update(b, 0.0)
        ft, fr, fv, gt, n_tot = fe_on.remap_samples()
        full, fdiag = calibrate_regime_params(ft, fr, fv, gt, n_total=n_tot)
        res["full_history"] = {
            "n_cal_bars": len(pre),
            "guarded": thr(full),
            "diag": {
                k: fdiag[k]
                for k in (
                    "status",
                    "reasons",
                    "n_total",
                    "n_valid",
                    "zero_share",
                    "mode_share",
                    "f_tilde_std",
                )
            },
        }
        # (c) paired study window: arms differ only in CFR dF and news impulse
        window = [b for b in bars if win_start is not None and b.ts >= win_start]
        res["study_sessions"] = len(window)
        if window:
            p = replace(full, **DAILY)
            m_on = RegimeMachine(
                p, start=window[0].ts - timedelta(minutes=1), initial_state=Regime.CALM
            )
            m_off = RegimeMachine(
                p, start=window[0].ts - timedelta(minutes=1), initial_state=Regime.CALM
            )
            rows = []
            for b in window:
                d = b.ts.astimezone(ET).date()
                df = ch.fear_add(root, b.ts)
                imp = news.get((root, d), 0.0)
                f_on = fe_on.update(b, df, news_impulse_override=imp)
                f_off = fe_off.update(b, 0.0, news_impulse_override=0.0)
                s_on, _ = m_on.update(
                    b.ts,
                    f_on.f_tilde,
                    f_on.f_vel,
                    f_on.g_tilde,
                    f_on.structural_stress,
                    f_unsmoothed=f_on.f,
                )
                s_off, _ = m_off.update(
                    b.ts,
                    f_off.f_tilde,
                    f_off.f_vel,
                    f_off.g_tilde,
                    f_off.structural_stress,
                    f_unsmoothed=f_off.f,
                )
                stress = lambda s: 1.0 if s in (Regime.ANXIETY, Regime.PANIC) else 0.0  # noqa: E731
                rows.append(
                    {
                        "date": d.isoformat(),
                        "week": d.isocalendar()[1],
                        "df": round(df, 4),
                        "news_impulse": round(imp, 4),
                        "dF_tilde": round(f_on.f_tilde - f_off.f_tilde, 5),
                        "on": s_on.value,
                        "off": s_off.value,
                        "d_stress": stress(s_on) - stress(s_off),
                    }
                )
            dft = [r["dF_tilde"] for r in rows]
            dst = [r["d_stress"] for r in rows]
            weeks = sorted({r["week"] for r in rows})
            res["paired"] = {
                "S1_mean_dF_tilde": round(sum(dft) / len(dft), 5),
                "S1_ci95": block_boot(dft),
                "S2_mean_d_stress_share": round(sum(dst) / len(dst), 4),
                "S2_ci95": block_boot(dst),
                "S3_sessions_label_differs": sum(1 for r in rows if r["on"] != r["off"]),
                "mean_cfr_df": round(sum(r["df"] for r in rows) / len(rows), 4),
                "folds": {
                    str(w): {
                        "n": sum(1 for r in rows if r["week"] == w),
                        "mean_dF_tilde": round(
                            sum(r["dF_tilde"] for r in rows if r["week"] == w)
                            / sum(1 for r in rows if r["week"] == w),
                            5,
                        ),
                    }
                    for w in weeks
                },
            }
        out["roots"][root] = res
    # pooled (day-aligned across roots)
    pooled = [r for r in out["roots"].values() if "paired" in r]
    out["pooled"] = {
        "roots_with_window": len(pooled),
        "root_sessions": sum(r.get("study_sessions", 0) for r in out["roots"].values()),
    }
    out["primary_endpoint"] = (
        "NOT RUN: no paired P&L replay possible (see report); study declared UNDERPOWERED"
    )
    a.out.write_text(json.dumps(out, indent=1, default=str))
    print(
        json.dumps(
            {
                k: out[k]
                for k in (
                    "cfr_observations",
                    "cfr_first",
                    "cfr_last",
                    "news_items_rescored",
                    "pooled",
                )
            },
            default=str,
        )
    )


if __name__ == "__main__":
    main()

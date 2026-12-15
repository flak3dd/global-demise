#!/usr/bin/env python3
"""Execute the frozen Option A-2 pre-registration (docs/PREREGISTRATION_A2_CME31_SLEEVES.md).

Evaluates 4 pre-registered arms strictly on pre-holdout folds (holdout_days=756 reserved untouched):
  - A2_fin14_C1    (financials14, C1 smoothed medium-speed trend)
  - A2_comm17_H6   (commodities17, H6-only base trend, H5 carry disabled)
  - A2_comm17_B1C1 (commodities17, B1 cross-sectional 12m carry + C1 trend)
  - A2_cme31_B1C1  (cme31, B1 17-commodity carry + C1 31-market trend)

Across 3 tiers:
  1. primary_250k_whole: $250,000 whole-lot CME (registered in data/trial_registry.jsonl as trials 11-14)
  2. inst_1m_whole:      $1,000,000 whole-lot CME (real exchange contracts, unlocks ZT/ZF/ZN/ZB + all commodities)
  3. diag_250k_frac:     $250,000 fractional CME (pure granularity-free signal check)
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "backend" / "src"))

from macrosentiment.backtest.runner import BacktestConfig, run_walk_forward_backtest  # noqa: E402
from macrosentiment.backtest.stitched_data import fetch_pit_cot_history, load_contracts_from_csv_dir  # noqa: E402
from macrosentiment.core.commodity import (  # noqa: E402
    CME_31_ROOTS,
    COMMODITY_17_ROOTS,
    FINANCIAL_14_ROOTS,
    SPECS,
)
from macrosentiment.core.trial_registry import TrialRegistry  # noqa: E402
from macrosentiment.data.news_archive import load_archived_news  # noqa: E402
from macrosentiment.data.sentiment_live import fetch_cboe_vol_history  # noqa: E402


def _sector_rollup(roots: tuple[str, ...], by_root: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for r in roots:
        sec = SPECS[r].sector
        row = out.setdefault(sec, {"gross_pnl_usd": 0.0, "net_pnl_usd": 0.0, "cost_usd": 0.0, "fills": 0})
        ri = by_root.get(r, {})
        row["gross_pnl_usd"] = round(row["gross_pnl_usd"] + float(ri.get("gross_pnl_usd", 0.0)), 2)
        row["net_pnl_usd"] = round(row["net_pnl_usd"] + float(ri.get("net_pnl_usd", 0.0)), 2)
        row["cost_usd"] = round(row["cost_usd"] + float(ri.get("cost_usd", 0.0)), 2)
        row["fills"] += int(ri.get("fills", 0))
    return out


def main() -> int:
    csv_dir = _REPO_ROOT / "data" / "licensed_cme31"
    news_path = _REPO_ROOT / "data" / "historical_cache" / "news_archive.sqlite3"
    registry_path = _REPO_ROOT / "data" / "trial_registry.jsonl"
    out_path = _REPO_ROOT / "data" / "option_a2_cme31_sleeves_preholdout.json"

    pits = fetch_pit_cot_history(years=22)
    iv_map: dict[str, dict[date, float]] = {
        "CL": fetch_cboe_vol_history("OVX", 12.0),
        "GC": fetch_cboe_vol_history("GVZ", 12.0),
    }
    try:
        iv_map["ES"] = fetch_cboe_vol_history("VIX", 12.0)
    except Exception:
        iv_map["ES"] = {}

    bundle, meta = load_contracts_from_csv_dir(csv_dir, pit_records=pits, iv_by_root=iv_map)
    try:
        rel_dataset_label = f"csv_dir:{csv_dir.relative_to(_REPO_ROOT).as_posix()}"
    except ValueError:
        rel_dataset_label = meta.source
    if news_path.is_file():
        bundle.archived_news = load_archived_news(news_path)

    tactical_off = ("H1", "H3", "H2b")
    arms = [
        ("A2_fin14_C1", FINANCIAL_14_ROOTS, "C1", (*tactical_off, "H5")),
        ("A2_comm17_H6", COMMODITY_17_ROOTS, "base", (*tactical_off, "H5")),
        ("A2_comm17_B1C1", COMMODITY_17_ROOTS, "B1+C1", tactical_off),
        ("A2_cme31_B1C1", CME_31_ROOTS, "B1+C1", tactical_off),
    ]
    tiers = [
        ("primary_250k_whole", 250_000.0, False, True, True),
        ("inst_1m_whole", 1_000_000.0, False, False, True),
        ("diag_250k_frac", 250_000.0, True, True, True),
    ]

    reg = TrialRegistry(registry_path)
    results: dict[str, dict[str, Any]] = {}
    holdout_window = ""

    print(
        f"Dataset: {meta.source} | {meta.start_date} -> {meta.end_date} "
        f"| COT PIT={len(pits)} | PIT News={len(getattr(bundle, 'archived_news', []))}"
    )

    for tier_name, eq, is_frac, use_micro, do_register in tiers:
        print(
            f"\n=== TIER: {tier_name} (equity=${eq:,.0f}, fractional={is_frac}, "
            f"prefer_micro={use_micro}, register={do_register}) ==="
        )
        tier_out: dict[str, Any] = {}
        for arm_name, roots_arm, variant, dis_hyps in arms:
            m_floor = max(20, reg.count() + 1)
            cfg = BacktestConfig(
                label=f"balanced [{arm_name}|{tier_name}]",
                preset="balanced",
                starting_equity=eq,
                fractional=is_frac,
                prefer_micro=use_micro,
                active_roots=roots_arm,
                margin_model="cme",
                next_open_fills=True,
                direction_variant=variant,  # type: ignore[arg-type]
                disable_hyps=dis_hyps,
            )
            wf = run_walk_forward_backtest(
                bundle,
                cfg,
                n_folds=5,
                purge_days=5,
                holdout_days=756,
                min_active_roots_for_oos=4,
                dataset_label=rel_dataset_label,
                trial_registry=reg if do_register else None,
                n_trials=m_floor,
                register_trial=do_register,
            )
            if wf.holdout_window:
                holdout_window = wf.holdout_window
            by_root = wf.attribution.get("by_root", {})
            by_sector = _sector_rollup(roots_arm, by_root)
            n_traded = sum(1 for r in roots_arm if int(by_root.get(r, {}).get("fills", 0)) > 0)
            net_total = round(sum(float(v.get("net_pnl_usd", 0.0)) for v in by_root.values()), 2)
            gross_total = round(sum(float(v.get("gross_pnl_usd", 0.0)) for v in by_root.values()), 2)
            tier_out[arm_name] = {
                "roots": list(roots_arm),
                "n_roots": len(roots_arm),
                "n_active_traded": n_traded,
                "direction_variant": variant,
                "disable_hyps": list(dis_hyps),
                "gross_pnl_usd": gross_total,
                "net_pnl_usd": net_total,
                "by_sector": by_sector,
                "walk_forward": wf.as_dict(),
            }
            print(
                f"  {arm_name:16s} | roots={n_traded:2d}/{len(roots_arm):2d} "
                f"| PooledExSh={wf.pooled_excess_sharpe:+6.3f} (PSR={wf.pooled_psr_gt_zero:.3f}, "
                f"DSR={wf.pooled_dsr:.3f}) | PosFolds={wf.positive_folds}/{wf.n_folds} "
                f"| Fills={wf.total_fills:5d} | Gross=${gross_total:+10,.2f} "
                f"| Cost=${wf.total_cost_usd:8,.2f} | Net=${net_total:+10,.2f} "
                f"| WorstDD={wf.worst_max_dd_pct:+.2f}%"
            )
        results[tier_name] = tier_out

    # Evaluate frozen Option A-2 pass/kill criteria
    p250 = results["primary_250k_whole"]
    p1m = results["inst_1m_whole"]
    pfr = results["diag_250k_frac"]

    fin_250 = p250["A2_fin14_C1"]
    fin_1m = p1m["A2_fin14_C1"]
    fin_fr = pfr["A2_fin14_C1"]
    fin_fills_cut_250 = 1.0 - (fin_250["walk_forward"]["total_fills"] / 4399.0)
    fin_fills_cut_fr = 1.0 - (fin_fr["walk_forward"]["total_fills"] / 14088.0)

    def _clears_holdout_gate(arm_obj: dict[str, Any]) -> bool:
        wf = arm_obj["walk_forward"]
        pos_secs = sum(1 for v in arm_obj["by_sector"].values() if v["net_pnl_usd"] > 0.0)
        return (
            wf["pooled_excess_sharpe"] >= 0.50
            and wf["pooled_psr_gt_zero"] >= 0.90
            and wf["positive_folds"] >= 3
            and pos_secs >= 2
        )

    verdict = {
        "prereg_doc": "docs/PREREGISTRATION_A2_CME31_SLEEVES.md",
        "holdout_window_reserved": holdout_window,
        "holdout_untouched": not (_REPO_ROOT / "data" / "holdout_consumed.jsonl").exists(),
        "A2_fin14_C1_fills_cut_vs_ArmB_250k": round(fin_fills_cut_250, 4),
        "A2_fin14_C1_fills_cut_vs_ArmB_frac": round(fin_fills_cut_fr, 4),
        "A2_fin14_C1_pass": bool(
            (fin_fills_cut_250 >= 0.40 or fin_fills_cut_fr >= 0.40)
            and (
                fin_250["walk_forward"]["pooled_excess_sharpe"] >= 0.35
                or fin_1m["walk_forward"]["pooled_excess_sharpe"] >= 0.50
            )
        ),
        "A2_comm17_H6_pass": bool(
            p1m["A2_comm17_H6"]["walk_forward"]["pooled_excess_sharpe"] >= 0.10
            and pfr["A2_comm17_H6"]["walk_forward"]["pooled_excess_sharpe"] >= 0.10
            and p1m["A2_comm17_H6"]["walk_forward"]["positive_folds"] >= 3
        ),
        "A2_comm17_B1C1_pass": bool(
            p1m["A2_comm17_B1C1"]["walk_forward"]["pooled_excess_sharpe"] >= 0.20
            and pfr["A2_comm17_B1C1"]["walk_forward"]["pooled_excess_sharpe"] >= 0.20
            and p1m["A2_comm17_B1C1"]["walk_forward"]["positive_folds"] >= 3
        ),
        "A2_cme31_B1C1_beats_fin14_C1_1m": bool(
            p1m["A2_cme31_B1C1"]["walk_forward"]["pooled_excess_sharpe"]
            > fin_1m["walk_forward"]["pooled_excess_sharpe"]
            and p1m["A2_cme31_B1C1"]["walk_forward"]["pooled_excess_sharpe"] >= 0.50
            and p1m["A2_cme31_B1C1"]["walk_forward"]["pooled_psr_gt_zero"] >= 0.90
        ),
        "holdout_gate_cleared_arms_250k": [k for k, v in p250.items() if _clears_holdout_gate(v)],
        "holdout_gate_cleared_arms_1m": [k for k, v in p1m.items() if _clears_holdout_gate(v)],
    }
    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "prereg_doc": "docs/PREREGISTRATION_A2_CME31_SLEEVES.md",
        "dataset": rel_dataset_label,
        "date_span": f"{meta.start_date} -> {meta.end_date}",
        "trial_registry_count": reg.count(),
        "tiers": results,
        "verdict": verdict,
    }
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print("\n=== OPTION A-2 VERDICT ===")
    print(json.dumps(verdict, indent=2))
    print(f"Saved -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

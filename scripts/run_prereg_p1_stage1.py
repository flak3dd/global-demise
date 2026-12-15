#!/usr/bin/env python3
"""Execute Program P1 Stage 1 Gate ONLY: True 14-Root LOMO & Ex-2022 Pre-Holdout Audit.

Frozen specification: ``docs/PREREGISTRATION_P1_FINANCIALS_PIVOT.md`` (commit ``5c894ca``).

Hard governance boundaries enforced by construction:
1. Stage 1 ONLY — this script does NOT import or invoke ``run_holdout_evaluation`` or
   ``HoldoutLock.consume``. It is physically incapable of opening the confirmation holdout.
2. Strictly pre-holdout (``<= 2023-12-12``): asserts ``holdout_days == 756``,
   ``holdout_window == "2023-12-13 -> 2026-12-15"``, and every fold end date ``<= 2023-12-12``
   on the baseline and all 14 LOMO runs.
3. Trial accounting (Freeze Amendment A1 §7.1): Stage 1 is ONE registered trial, ``M = 35``,
   appended to the registry BEFORE the first walk-forward run (``observed=null``) so an aborted run
   still counts. The 15 underlying walk-forward runs use ``register_trial=False`` (they are one trial).
4. If Criterion #4 (``LOMO(-ZB) CalExSh >= +0.25`` AND ``Ex-2022 Net > 0``) or any of Criteria
   #1–#5 fail, P1 STOPS here and the confirmation holdout remains permanently locked.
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
from macrosentiment.core.commodity import FINANCIAL_14_ROOTS, SPECS  # noqa: E402
from macrosentiment.core.oos_gate import current_code_commit  # noqa: E402
from macrosentiment.core.trial_registry import TrialRegistry  # noqa: E402
from macrosentiment.data.news_archive import load_archived_news  # noqa: E402
from macrosentiment.data.sentiment_live import fetch_cboe_vol_history  # noqa: E402

EXPECTED_HOLDOUT_DAYS = 756
EXPECTED_HOLDOUT_WINDOW = "2023-12-13 -> 2026-12-15"
PRE_HOLDOUT_MAX_DATE = "2023-12-12"
LOMO_DROP_TOP1_MIN_CAL_EXSH = 0.25
TOP1_MAX_SHARE_OF_POS_PNL = 0.55
STAGE1_EXPECTED_PRIOR_M = 34
STAGE1_TRIAL_KIND = "p1_stage1_lomo_ex2022"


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


def _assert_pre_holdout_firewall(wf: Any, *, label: str) -> None:
    if wf.holdout_days != EXPECTED_HOLDOUT_DAYS:
        raise RuntimeError(f"{label}: expected holdout_days={EXPECTED_HOLDOUT_DAYS}, got {wf.holdout_days}")
    if wf.holdout_window != EXPECTED_HOLDOUT_WINDOW:
        raise RuntimeError(f"{label}: expected holdout_window={EXPECTED_HOLDOUT_WINDOW}, got {wf.holdout_window}")
    for f in wf.folds:
        end_str = f.oos_window.split("->")[-1].strip()
        if end_str > PRE_HOLDOUT_MAX_DATE:
            raise RuntimeError(f"{label}: fold {f.fold} leaked into holdout ({f.oos_window})")


def evaluate_p1_stage1_gate(
    baseline_wf: dict[str, Any],
    by_sector: dict[str, dict[str, Any]],
    lomo_results: dict[str, dict[str, Any]],
    *,
    holdout_consumed_exists: bool,
) -> dict[str, Any]:
    """Evaluate all five frozen Program P1 §4 pre-holdout gate criteria strictly."""
    by_root = baseline_wf["attribution"]["by_root"]
    pos_roots = {r: float(v["net_pnl_usd"]) for r, v in by_root.items() if float(v["net_pnl_usd"]) > 0.0}
    total_pos_pnl = sum(pos_roots.values())
    if pos_roots:
        top1_root, top1_pnl = max(pos_roots.items(), key=lambda kv: kv[1])
        top1_share = top1_pnl / total_pos_pnl if total_pos_pnl > 0.0 else 1.0
    else:
        top1_root, top1_pnl, top1_share = "", 0.0, 1.0

    cal_exsh = float(baseline_wf["calendar_pooled_excess_sharpe"])
    cal_psr = float(baseline_wf["calendar_pooled_psr_gt_zero"])
    pos_folds = int(baseline_wf["positive_folds"])
    n_folds = int(baseline_wf["n_folds"])

    ex_2022 = baseline_wf["attribution"]["ex_2022"]
    ex_2022_net_usd = float(ex_2022["net_trading_pnl_usd"])
    ex_2022_cal_exsh = float(ex_2022["calendar_excess_sharpe"])
    yr_2022_net_usd = float(ex_2022["year_2022_net_trading_pnl_usd"])

    drop_top1 = lomo_results.get(top1_root)
    drop_zb = lomo_results.get("ZB")
    drop_top1_cal_exsh = float(drop_top1["calendar_pooled_excess_sharpe"]) if drop_top1 else float("-inf")
    drop_zb_cal_exsh = float(drop_zb["calendar_pooled_excess_sharpe"]) if drop_zb else float("-inf")

    worst_lomo_root = min(
        lomo_results,
        key=lambda r: float(lomo_results[r]["calendar_pooled_excess_sharpe"]),
    )
    worst_lomo_cal_exsh = float(lomo_results[worst_lomo_root]["calendar_pooled_excess_sharpe"])

    positive_sectors = sum(1 for v in by_sector.values() if float(v["net_pnl_usd"]) > 0.0)
    total_sectors = len(by_sector)

    c1_cal_exsh = cal_exsh >= 0.50
    c2_cal_psr = cal_psr >= 0.95
    c3_folds = pos_folds >= 3
    c4_lomo_drop_top1 = drop_top1_cal_exsh >= LOMO_DROP_TOP1_MIN_CAL_EXSH and drop_zb_cal_exsh >= LOMO_DROP_TOP1_MIN_CAL_EXSH
    c4_ex_2022 = ex_2022_net_usd > 0.0
    c4_combined = bool(c4_lomo_drop_top1 and c4_ex_2022)
    c5_breadth_conc = bool(positive_sectors >= 2 and top1_share <= TOP1_MAX_SHARE_OF_POS_PNL)

    all_passed = bool(c1_cal_exsh and c2_cal_psr and c3_folds and c4_combined and c5_breadth_conc)
    blockers: list[str] = []
    if not c1_cal_exsh:
        blockers.append(f"Criterion #1 FAIL: CalExSh {cal_exsh:+.3f} < +0.50")
    if not c2_cal_psr:
        blockers.append(f"Criterion #2 FAIL: CalPSR {cal_psr:.3f} < 0.95")
    if not c3_folds:
        blockers.append(f"Criterion #3 FAIL: positive_folds {pos_folds}/{n_folds} < 3/{n_folds}")
    if not c4_lomo_drop_top1:
        blockers.append(
            f"Criterion #4a FAIL: LOMO(-{top1_root}) CalExSh={drop_top1_cal_exsh:+.3f}, "
            f"LOMO(-ZB) CalExSh={drop_zb_cal_exsh:+.3f} (required >= +{LOMO_DROP_TOP1_MIN_CAL_EXSH:.2f})"
        )
    if not c4_ex_2022:
        blockers.append(f"Criterion #4b FAIL: Ex-2022 Net Trading PnL ${ex_2022_net_usd:+,.2f} <= $0.00")
    if not c5_breadth_conc:
        blockers.append(
            f"Criterion #5 FAIL: positive_sectors={positive_sectors}/{total_sectors} (req >=2), "
            f"top1={top1_root} share={top1_share * 100:.1f}% (req <=55.0%)"
        )

    verdict = (
        "STAGE1_PASS_ELIGIBLE_FOR_STAGE2_AUTHORIZATION"
        if all_passed
        else "STAGE1_FAIL_STOP_HOLDOUT_LOCKED"
    )
    return {
        "prereg_doc": "docs/PREREGISTRATION_P1_FINANCIALS_PIVOT.md",
        "stage": "STAGE_1_PRE_HOLDOUT_LOMO_AND_EX2022_GATE",
        "deciding_metric": "calendar_pooled_excess_sharpe",
        "holdout_opened": False,
        "holdout_untouched": not holdout_consumed_exists,
        "stage1_passed": all_passed,
        "eligible_for_stage2_holdout": all_passed,
        "verdict": verdict,
        "blockers": blockers,
        "top1_root": top1_root,
        "top1_net_pnl_usd": round(top1_pnl, 2),
        "top1_share_of_positive_pnl_pct": round(top1_share * 100.0, 2),
        "lomo_drop_top1_cal_exsh": round(drop_top1_cal_exsh, 3),
        "lomo_drop_zb_cal_exsh": round(drop_zb_cal_exsh, 3),
        "worst_lomo_root": worst_lomo_root,
        "worst_lomo_cal_exsh": round(worst_lomo_cal_exsh, 3),
        "ex_2022_net_trading_pnl_usd": round(ex_2022_net_usd, 2),
        "ex_2022_calendar_excess_sharpe": round(ex_2022_cal_exsh, 3),
        "year_2022_net_trading_pnl_usd": round(yr_2022_net_usd, 2),
        "positive_sectors": positive_sectors,
        "total_sectors": total_sectors,
        "checks": {
            "c1_cal_exsh_ge_0_50": c1_cal_exsh,
            "c2_cal_psr_ge_0_95": c2_cal_psr,
            "c3_positive_folds_ge_3": c3_folds,
            "c4a_lomo_drop_top1_and_zb_ge_0_25": c4_lomo_drop_top1,
            "c4b_ex_2022_net_gt_0": c4_ex_2022,
            "c4_combined": c4_combined,
            "c5_sector_breadth_and_concentration": c5_breadth_conc,
        },
    }


def _make_p1_config(roots: tuple[str, ...], *, label: str) -> BacktestConfig:
    return BacktestConfig(
        label=label,
        preset="balanced",
        starting_equity=1_000_000.0,
        fractional=False,
        prefer_micro=False,
        active_roots=roots,
        margin_model="cme",
        next_open_fills=True,
        direction_variant="C1",
        fear_mode="base",
        disable_hyps=("H1", "H3", "H2b", "H5"),
    )


def main() -> int:
    holdout_consumed_path = _REPO_ROOT / "data" / "holdout_consumed.jsonl"
    if holdout_consumed_path.exists():
        raise RuntimeError(f"Refusing Stage 1 audit: {holdout_consumed_path} already exists.")

    cme31_dir = _REPO_ROOT / "data" / "licensed_cme31"
    news_path = _REPO_ROOT / "data" / "historical_cache" / "news_archive.sqlite3"
    registry_path = _REPO_ROOT / "data" / "trial_registry.jsonl"
    out_path = _REPO_ROOT / "data" / "prereg_p1_stage1_lomo.json"

    reg = TrialRegistry(registry_path)
    m_before = reg.count()
    if m_before != STAGE1_EXPECTED_PRIOR_M:
        raise RuntimeError(
            f"Refusing Stage 1: registry M={m_before}, expected {STAGE1_EXPECTED_PRIOR_M} (A1 §7.1 numbers Stage 1 as M=35)"
        )
    # A1 §7.1: register Stage 1 as trial M=35 BEFORE any walk-forward run starts.
    stage1_row = reg.register(
        kind=STAGE1_TRIAL_KIND,
        spec={
            "prereg_doc": "docs/PREREGISTRATION_P1_FINANCIALS_PIVOT.md",
            "amendment": "A1",
            "stage": "stage1_lomo_ex2022",
            "roots": list(FINANCIAL_14_ROOTS),
            "starting_equity": 1_000_000.0,
            "fractional": False,
            "prefer_micro": False,
            "direction_variant": "C1",
            "fear_mode": "base",
            "n_folds": 5,
            "purge_days": 5,
            "holdout_days": EXPECTED_HOLDOUT_DAYS,
            "dataset": "csv_dir:data/licensed_cme31",
        },
        metric="lomo_drop_zb_cal_exsh",
        threshold=LOMO_DROP_TOP1_MIN_CAL_EXSH,
        observed=None,
        meta={"status": "registered_before_execution", "result_artifact": "data/prereg_p1_stage1_lomo.json"},
        dedupe=False,
    )
    stage1_trial_no = int(stage1_row["trial_no"])
    if stage1_trial_no != STAGE1_EXPECTED_PRIOR_M + 1:
        raise RuntimeError(f"Stage 1 registered as trial {stage1_trial_no}, expected {STAGE1_EXPECTED_PRIOR_M + 1}")
    m_stage1 = reg.count()

    pits = fetch_pit_cot_history(years=22)
    iv_map: dict[str, dict[date, float]] = {
        "CL": fetch_cboe_vol_history("OVX", 12.0),
        "GC": fetch_cboe_vol_history("GVZ", 12.0),
    }
    try:
        iv_map["ES"] = fetch_cboe_vol_history("VIX", 12.0)
    except Exception:
        iv_map["ES"] = {}

    bundle_31, meta_31 = load_contracts_from_csv_dir(cme31_dir, pit_records=pits, iv_by_root=iv_map)
    if news_path.is_file():
        bundle_31.archived_news = load_archived_news(news_path)

    print(
        f"Program P1 Stage 1 Gate | cme31 ({meta_31.start_date}->{meta_31.end_date}) | "
        f"COT PIT={len(pits)} | Registry M={m_before} -> {m_stage1} (Stage 1 registered as trial #{stage1_trial_no})"
    )

    # 1. Baseline 14-root verification (must reproduce F1_base from 831f046)
    base_cfg = _make_p1_config(FINANCIAL_14_ROOTS, label="balanced [P1_stage1_base|fin14_1m_whole]")
    base_wf = run_walk_forward_backtest(
        bundle_31,
        base_cfg,
        n_folds=5,
        purge_days=5,
        holdout_days=EXPECTED_HOLDOUT_DAYS,
        min_active_roots_for_oos=4,
        dataset_label="csv_dir:data/licensed_cme31",
        trial_registry=None,
        n_trials=max(20, m_stage1),
        register_trial=False,
    )
    _assert_pre_holdout_firewall(base_wf, label="P1_stage1_base")
    base_dict = base_wf.as_dict()
    base_by_sector = _sector_rollup(FINANCIAL_14_ROOTS, base_dict["attribution"]["by_root"])
    base_net_root_sum = round(
        sum(float(v["net_pnl_usd"]) for v in base_dict["attribution"]["by_root"].values()), 2
    )
    base_by_year = base_dict["attribution"]["by_year"]
    base_ex_2022 = base_dict["attribution"]["ex_2022"]
    yearly_sum = round(sum(float(v["net_trading_pnl_usd"]) for v in base_by_year.values()), 2)

    print(
        f"\nBASELINE (14 roots) | CalExSh={base_wf.calendar_pooled_excess_sharpe:+.3f} "
        f"(PSR={base_wf.calendar_pooled_psr_gt_zero:.3f}) | TrdExSh={base_wf.pooled_excess_sharpe:+.3f} "
        f"| Folds={base_wf.positive_folds}/5 | Fills={base_wf.total_fills} "
        f"| RootNet=${base_net_root_sum:+,.2f} | YearlyNet=${yearly_sum:+,.2f} "
        f"| Ex-2022=${base_ex_2022['net_trading_pnl_usd']:+,.2f} (CalExSh={base_ex_2022['calendar_excess_sharpe']:+.3f})"
    )
    print("\nCalendar-Year Breakdown (Pre-Holdout <= 2023-12-12):")
    for yr, row in sorted(base_by_year.items()):
        print(
            f"  {yr} | sessions={row['sessions']:3d} | NetTradingPnL=${row['net_trading_pnl_usd']:+10,.2f} "
            f"| CalExSh={row['calendar_excess_sharpe']:+.3f}"
        )

    # 2. True 14-Root Leave-One-Market-Out (LOMO)
    print("\n=== TRUE 14-ROOT LEAVE-ONE-MARKET-OUT (LOMO, pre-holdout <= 2023-12-12) ===")
    lomo_out: dict[str, dict[str, Any]] = {}
    for drop_r in FINANCIAL_14_ROOTS:
        rem_roots = tuple(r for r in FINANCIAL_14_ROOTS if r != drop_r)
        lomo_cfg = _make_p1_config(rem_roots, label=f"balanced [P1_stage1_LOMO_-{drop_r}|fin13_1m_whole]")
        lomo_wf = run_walk_forward_backtest(
            bundle_31,
            lomo_cfg,
            n_folds=5,
            purge_days=5,
            holdout_days=EXPECTED_HOLDOUT_DAYS,
            min_active_roots_for_oos=4,
            dataset_label="csv_dir:data/licensed_cme31",
            trial_registry=None,
            n_trials=max(20, m_stage1),
            register_trial=False,
        )
        _assert_pre_holdout_firewall(lomo_wf, label=f"LOMO_-{drop_r}")
        ld = lomo_wf.as_dict()
        l_net = round(sum(float(v["net_pnl_usd"]) for v in ld["attribution"]["by_root"].values()), 2)
        l_gross = round(sum(float(v["gross_pnl_usd"]) for v in ld["attribution"]["by_root"].values()), 2)
        l_ex22 = ld["attribution"]["ex_2022"]
        delta_cal = round(lomo_wf.calendar_pooled_excess_sharpe - base_wf.calendar_pooled_excess_sharpe, 3)
        delta_trd = round(lomo_wf.pooled_excess_sharpe - base_wf.pooled_excess_sharpe, 3)
        lomo_out[drop_r] = {
            "dropped_root": drop_r,
            "dropped_sector": SPECS[drop_r].sector,
            "remaining_roots": list(rem_roots),
            "calendar_pooled_excess_sharpe": lomo_wf.calendar_pooled_excess_sharpe,
            "calendar_pooled_psr_gt_zero": lomo_wf.calendar_pooled_psr_gt_zero,
            "pooled_excess_sharpe": lomo_wf.pooled_excess_sharpe,
            "pooled_psr_gt_zero": lomo_wf.pooled_psr_gt_zero,
            "delta_cal_exsh_vs_base": delta_cal,
            "delta_trd_exsh_vs_base": delta_trd,
            "positive_folds": lomo_wf.positive_folds,
            "n_folds": lomo_wf.n_folds,
            "fold_excess_sharpes": [f.excess_sharpe for f in lomo_wf.folds],
            "worst_max_dd_pct": lomo_wf.worst_max_dd_pct,
            "pooled_ann_vol_pct": lomo_wf.pooled_ann_vol_pct,
            "tail_ratio": lomo_wf.tail_ratio,
            "dd_per_vol": lomo_wf.dd_per_vol,
            "excess_calmar": lomo_wf.excess_calmar,
            "total_fills": lomo_wf.total_fills,
            "gross_pnl_usd": l_gross,
            "net_pnl_usd": l_net,
            "total_cost_usd": lomo_wf.total_cost_usd,
            "ex_2022_net_trading_pnl_usd": l_ex22["net_trading_pnl_usd"],
            "ex_2022_calendar_excess_sharpe": l_ex22["calendar_excess_sharpe"],
            "by_sector": _sector_rollup(rem_roots, ld["attribution"]["by_root"]),
        }
        print(
            f"  LOMO -{drop_r:3s} ({SPECS[drop_r].sector:8s}) | CalExSh={lomo_wf.calendar_pooled_excess_sharpe:+.3f} "
            f"(Δ={delta_cal:+.3f}, PSR={lomo_wf.calendar_pooled_psr_gt_zero:.3f}) "
            f"| TrdExSh={lomo_wf.pooled_excess_sharpe:+.3f} | Folds={lomo_wf.positive_folds}/5 "
            f"| DD={lomo_wf.worst_max_dd_pct:+.2f}% | TailR={lomo_wf.tail_ratio:.3f} "
            f"| Net=${l_net:+10,.2f} | Ex22=${l_ex22['net_trading_pnl_usd']:+10,.2f}"
        )

    m_after = reg.count()
    if m_after != m_stage1:
        raise RuntimeError(f"Stage 1 unexpectedly altered trial registry ({m_stage1} -> {m_after})")
    if holdout_consumed_path.exists():
        raise RuntimeError("Firewall breach: holdout_consumed.jsonl appeared during Stage 1")

    gate = evaluate_p1_stage1_gate(
        base_dict,
        base_by_sector,
        lomo_out,
        holdout_consumed_exists=holdout_consumed_path.exists(),
    )
    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "prereg_doc": "docs/PREREGISTRATION_P1_FINANCIALS_PIVOT.md",
        "freeze_commit": "5c894ca",
        "freeze_amendment": "A1 (§7)",
        "code_commit": current_code_commit(),
        "trial_registry_count": m_after,
        "stage1_trial": {
            "trial_no": stage1_trial_no,
            "kind": STAGE1_TRIAL_KIND,
            "spec_hash": stage1_row.get("spec_hash"),
            "registered_ts": stage1_row.get("ts"),
            "registered_before_execution": True,
        },
        "baseline_fin14_1m_whole": {
            "roots": list(FINANCIAL_14_ROOTS),
            "gross_pnl_usd": round(
                sum(float(v["gross_pnl_usd"]) for v in base_dict["attribution"]["by_root"].values()), 2
            ),
            "net_pnl_usd": base_net_root_sum,
            "yearly_trading_pnl_sum_usd": yearly_sum,
            "by_sector": base_by_sector,
            "walk_forward": base_dict,
        },
        "lomo_14_roots": lomo_out,
        "stage1_gate": gate,
    }
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print("\n=== PROGRAM P1 STAGE 1 GATE VERDICT ===")
    print(json.dumps(gate, indent=2))
    print(f"Saved -> {out_path.relative_to(_REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

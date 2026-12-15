#!/usr/bin/env python3
"""Run frozen Option D (D1a / D1b / D1a+D1b) pre-holdout physical calendar-spread evaluation."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "backend" / "src"))

from macrosentiment.backtest.spread_runner import (  # noqa: E402
    run_option_d_holdout_evaluation,
    run_prereg_option_d_evaluation,
)
from macrosentiment.core.calendar_spreads import SPREAD_ARMS  # noqa: E402
from macrosentiment.core.holdout import HoldoutLock  # noqa: E402
from macrosentiment.core.trial_registry import TrialRegistry  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Option D physical calendar-spread pre-registered validator")
    ap.add_argument("--csv-dir", type=Path, default=_REPO / "data" / "licensed_curve")
    ap.add_argument(
        "--news-archive",
        type=Path,
        default=_REPO / "data" / "historical_cache" / "news_archive.sqlite3",
    )
    ap.add_argument("--equity", type=float, default=250_000.0)
    ap.add_argument("--folds", type=int, default=4)
    ap.add_argument("--purge-days", type=int, default=5)
    ap.add_argument("--holdout-days", type=int, default=756)
    ap.add_argument("--trial-registry", type=Path, default=_REPO / "data" / "trial_registry.jsonl")
    ap.add_argument("--n-trials-floor", type=int, default=20)
    ap.add_argument("--no-register", action="store_true")
    ap.add_argument("--json-out", type=Path, default=_REPO / "data" / "prereg_d1_spreads_250k_cme.json")
    ap.add_argument("--run-holdout-arm", choices=SPREAD_ARMS, default=None)
    ap.add_argument("--allow-holdout-reuse", action="store_true")
    args = ap.parse_args(argv)

    reg = TrialRegistry(args.trial_registry) if not args.no_register else None
    out = run_prereg_option_d_evaluation(
        args.csv_dir,
        args.news_archive,
        starting_equity=args.equity,
        n_folds=args.folds,
        purge_days=args.purge_days,
        holdout_days=args.holdout_days,
        trial_registry=reg,
        n_trials_floor=args.n_trials_floor,
        register_trials=not args.no_register,
    )
    print(
        f"Option D Pre-Holdout Evaluation ({args.folds} folds, "
        f"holdout={out['holdout_window_reserved']} reserved, news={out['news_items_loaded']} items):"
    )
    for arm in SPREAD_ARMS:
        a = out["arms"][arm]
        v = out["arm_verdicts"][arm]
        lo = a["lomo_drop_top1"]
        print(
            f"  {arm:8s} | [{v['status']:12s}] TrdExSh={a['pooled_excess_sharpe']:+6.3f} "
            f"(Cal={a['calendar_pooled_excess_sharpe']:+6.3f}, PSR={a['pooled_psr_gt_zero']:.3f}, "
            f"DSR={a['pooled_dsr']:.4f}@M={a['n_trials']}) "
            f"| Pos={a['positive_folds']}/{a['n_folds']} Mean={a['mean_fold_excess_sharpe']:+6.3f} "
            f"| Trades={a['total_closed_trades']:3d} ({a['n_active_roots']}/6 roots, win={a['win_rate']*100:4.1f}%) "
            f"| Net=${a['net_pnl_usd']:+9.1f} (Gross=${a['gross_pnl_usd']:+9.1f}, Cost=${a['total_cost_usd']:7.1f}) "
            f"| LOMO(-{lo['dropped_root']})={lo['pooled_excess_sharpe']:+6.3f} "
            f"| Ex2022=${a['net_pnl_ex_2022_usd']:+9.1f} | Recon=${a['max_accounting_residual_usd']:.4f}"
        )
    ov = out["overall_verdict"]
    print(
        f"  Overall  | AnyPass={ov['any_arm_passed']} Passing={ov['passing_arms']} "
        f"| KillD={ov['kill_D']} | OpenHoldout={ov['open_holdout_authorized']} "
        f"| PivotOptionA={ov['pivot_to_option_a_breadth']}"
    )

    if args.run_holdout_arm is not None:
        if not out["arm_verdicts"][args.run_holdout_arm]["passed"] and not args.allow_holdout_reuse:
            raise SystemExit(
                f"BLOCKED: {args.run_holdout_arm} failed pre-holdout gates; holdout will not be opened."
            )
        ho = run_option_d_holdout_evaluation(
            args.csv_dir,
            args.news_archive,
            arm=args.run_holdout_arm,
            starting_equity=args.equity,
            holdout_days=args.holdout_days,
            holdout_lock=HoldoutLock(),
            allow_reuse=args.allow_holdout_reuse,
            trial_registry=reg,
        )
        out["holdout_evaluation"] = ho
        print(f"  HOLDOUT ({args.run_holdout_arm}): {ho['metrics']}")

    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

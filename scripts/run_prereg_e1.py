#!/usr/bin/env python3
"""Execute frozen Program E1 pre-holdout evaluation (docs/PREREGISTRATION_E1_ROLL_BASIS_MOM.md).

Evaluates E1a (S&P GSCI forced roll calendar), E1b (monthly cross-sectional 6m Basis-Momentum
same-crop calendar spreads), and E1a+E1b across primary ($250k whole-lot, sole deciding tier)
and diagnostic ($1M whole-lot) tiers, strictly firewalled to date <= 2023-12-12.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "backend" / "src"))

from macrosentiment.backtest.e1_runner import run_prereg_e1_evaluation  # noqa: E402
from macrosentiment.core.trial_registry import TrialRegistry  # noqa: E402


def main() -> int:
    csv_dir = _REPO_ROOT / "data" / "licensed_cme31"
    registry_path = _REPO_ROOT / "data" / "trial_registry.jsonl"
    out_path = _REPO_ROOT / "data" / "prereg_e1_roll_basis_mom.json"

    reg = TrialRegistry(registry_path)
    res = run_prereg_e1_evaluation(
        csv_dir,
        dataset_label="csv_dir:data/licensed_cme31",
        n_folds=5,
        purge_days=5,
        trial_registry=reg,
        n_trials_floor=20,
        register_trials=True,
    )
    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        **res,
    }
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    for tier_name, arms in res["tiers"].items():
        print(f"\n=== TIER: {tier_name} ===")
        for arm_name, v in arms.items():
            lomo = v.get("lomo_drop_top1") or {}
            print(
                f"  {arm_name:8s} | TrdExSh={v['pooled_excess_sharpe']:+.3f} "
                f"(Cal={v['calendar_pooled_excess_sharpe']:+.3f}, PSR={v['pooled_psr_gt_zero']:.3f}, "
                f"DSR={v['pooled_dsr']:.4f}@M={v['n_trials']}) | Folds={v['positive_folds']}/{v['n_folds']} "
                f"| Trades={v['total_closed_trades']:4d} | Gross=${v['gross_pnl_usd']:+10,.2f} "
                f"| Cost=${v['total_cost_usd']:8,.2f} | Net=${v['net_pnl_usd']:+10,.2f} "
                f"| DD={v['worst_fold_max_dd_pct']:+.2f}% "
                f"| LOMO(-{lomo.get('dropped_root', '?')})={lomo.get('pooled_excess_sharpe', 0.0):+.3f} "
                f"| Ex2022=${v['net_pnl_ex_2022_usd']:+9,.2f} "
                f"| Resid=${v['max_accounting_residual_usd']:.4f}"
            )
    print("\n=== PROGRAM E1 VERDICT ($250k PRIMARY DECIDING TIER ONLY) ===")
    print(json.dumps(res["verdict"], indent=2))
    print(f"Saved -> {out_path.relative_to(_REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

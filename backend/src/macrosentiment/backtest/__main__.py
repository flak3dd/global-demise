"""CLI entry point for stitched historical backtesting & OOS live-trading gate generation.

Usage:
  uv run python -m macrosentiment.backtest --years 5 --profile balanced --write-gate
  uv run python -m macrosentiment.backtest --csv-dir ./databento_csvs --write-gate
  uv run python -m macrosentiment.backtest --sweep-anxiety --sentinel-db ../data/sentinel.sqlite3
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from macrosentiment.backtest.runner import BacktestConfig, run_sentinel_replay, run_stitched_backtest
from macrosentiment.backtest.stitched_data import (
    fetch_historical_stitched_universe,
    fetch_pit_cot_history,
    load_contracts_from_csv_dir,
)
from macrosentiment.config import STRATEGY_PROFILES
from macrosentiment.data.sentiment_live import fetch_cboe_vol_history

_REPO_ROOT = Path(__file__).resolve().parents[4]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="MacroSentiment α v3.2 stitched historical backtester & OOS gate")
    ap.add_argument("--years", type=int, default=5, help="Years of historical CME data to fetch/cache (default: 5)")
    ap.add_argument(
        "--csv-dir", type=Path, default=None, help="Optional directory of per-contract CSVs (Databento/CSI)"
    )
    ap.add_argument("--cache", type=Path, default=_REPO_ROOT / "data" / "historical_cache", help="Cache directory")
    ap.add_argument("--refresh", action="store_true", help="Ignore local cache and re-fetch historical archive")
    ap.add_argument("--profile", default="balanced", choices=sorted(STRATEGY_PROFILES), help="Strategy profile")
    ap.add_argument("--sigma-target", type=float, default=0.10, help="Annualised vol target (default: 0.10)")
    ap.add_argument("--risk-frac", type=float, default=0.006, help="Per-trade stop risk fraction (default: 0.006)")
    ap.add_argument("--equity", type=float, default=10_000.0, help="Starting paper equity (default: 10000)")
    ap.add_argument("--whole-lots", action="store_true", help="Use whole contracts instead of fractional mode")
    ap.add_argument(
        "--margin-model",
        default="cme",
        choices=("cme", "cfd"),
        help="Execution margin/cost model: 'cme' (exchange futures, default) or 'cfd' (OTC spreads + financing)",
    )
    ap.add_argument("--cal-days", type=int, default=252, help="Causal prior calibration sessions (default: 252)")
    ap.add_argument("--anxiety-mult", type=float, default=None, help="Override ANXIETY regime multiplier")
    ap.add_argument("--disable-h5", action="store_true", help="Disable H5 Carry (evaluate H6 Trend-Only)")
    ap.add_argument("--sweep-anxiety", action="store_true", help="Sweep ANXIETY cut (0.65, 0.85, 0.90, 0.95, 1.00)")
    ap.add_argument("--sentinel-db", type=Path, default=_REPO_ROOT / "data" / "sentinel.sqlite3", help="Sentinel DB")
    ap.add_argument("--write-gate", action="store_true", help="Write OOS promotion gate verdict to data/oos_gate.json")
    ap.add_argument("--gate-path", type=Path, default=_REPO_ROOT / "data" / "oos_gate.json", help="OOS gate JSON path")
    ap.add_argument("--json-out", type=Path, default=None, help="Optional JSON output file")
    args = ap.parse_args(argv)

    if args.csv_dir is not None:
        pits = fetch_pit_cot_history(years=max(args.years, 10))
        iv_map = {
            "CL": fetch_cboe_vol_history("OVX", 12.0),
            "GC": fetch_cboe_vol_history("GVZ", 12.0),
        }
        bundle, meta = load_contracts_from_csv_dir(args.csv_dir, pit_records=pits, iv_by_root=iv_map)
    else:
        cache_file = args.cache / f"stitched_{args.years}y.pkl.gz"
        bundle, meta = fetch_historical_stitched_universe(
            years=args.years,
            cache_path=cache_file,
            refresh=args.refresh,
        )

    print(
        f"Dataset: {meta.source} | {meta.start_date} -> {meta.end_date} "
        f"| COT PIT rows: {meta.cot_records} | OVX: {meta.ovx_days}d | GVZ: {meta.gvz_days}d"
    )

    disable = ("H5",) if args.disable_h5 else ()
    anx_list = [0.65, 0.85, 0.90, 0.95, 1.00] if args.sweep_anxiety else [args.anxiety_mult]
    results = []
    for anx in anx_list:
        tag = f"{args.profile}" + (" [H6-only]" if args.disable_h5 else "") + (f" [anx={anx:.2f}]" if anx else "")
        cfg = BacktestConfig(
            label=tag,
            preset=args.profile,
            sigma_target=args.sigma_target,
            book_risk_frac=args.risk_frac,
            starting_equity=args.equity,
            fractional=not args.whole_lots,
            margin_model=args.margin_model,
            cal_days=args.cal_days,
            anxiety_mult=anx,
            disable_hyps=disable,
        )
        res = run_stitched_backtest(bundle, cfg, dataset_label=meta.source)
        results.append(res)
        g = res.oos_gate
        gate_txt = "APPROVED" if (g and g.approved_for_live) else "BLOCKED"
        print(
            f"  {res.label:34s} | {res.oos_window} ({res.oos_days}d) "
            f"| Ret={res.total_ret_pct:+6.2f}% "
            f"(vsTB={res.vs_tbill_pct:+6.2f}%, FearAbl={res.fear_ablation_pct:+6.2f}%) "
            f"| ExSharpe={res.excess_sharpe_vs_tbill:+5.2f} (PSR={res.psr_gt_zero:.2f}) "
            f"| MaxDD={res.max_dd_pct:+6.2f}% "
            f"| H5+H6={res.h56_excess_sharpe:+5.2f} H3={res.h3_excess_sharpe:+5.2f} ({res.h3_trades}t) "
            f"| LiveGate={gate_txt}"
        )

    sentinel_rows = []
    if args.sweep_anxiety and args.sentinel_db.is_file():
        print("\nSentinel recorded live-bar replay (ANXIETY multiplier sweep):")
        sentinel_rows = run_sentinel_replay(args.sentinel_db)
        for row in sentinel_rows:
            print(
                f"  anx={row['anxiety_mult']:.2f} | bars={row['bars']} ({row['hours']}h/{row['days']}d) "
                f"| ExRet={row['excess_return_pct']:+6.3f}% | Sharpe={row['sharpe']:+5.2f} "
                f"| MaxDD={row['max_dd_pct']:+6.3f}% | decisions={row['decisions']}"
            )

    primary = (
        results[-1]
        if not args.sweep_anxiety
        else next((r for r in results if abs(r.anxiety_mult - 0.90) < 1e-6), results[0])
    )
    if args.write_gate and primary.oos_gate is not None:
        primary.oos_gate.save(args.gate_path)
        print(
            f"\nWrote OOS promotion gate -> {args.gate_path} "
            f"(approved_for_live={primary.oos_gate.approved_for_live})"
        )
        for b in primary.oos_gate.blockers:
            print(f"  BLOCKER: {b}")

    if args.json_out is not None:
        payload = {
            "metadata": meta.__dict__,
            "results": [r.as_dict() for r in results],
            "sentinel_replay": sentinel_rows,
        }
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

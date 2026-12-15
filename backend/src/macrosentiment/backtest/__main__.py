"""CLI entry point for stitched historical backtesting & OOS live-trading gate generation.

Usage:
  uv run python -m macrosentiment.backtest --years 5 --profile balanced --write-gate
  uv run python -m macrosentiment.backtest --csv-dir ./databento_csvs --write-gate
  uv run python -m macrosentiment.backtest --sweep-anxiety --sentinel-db ../data/sentinel.sqlite3
"""

from __future__ import annotations

import argparse
import json
from dataclasses import replace
from datetime import date
from pathlib import Path

from macrosentiment.backtest.runner import (
    DEFAULT_MIN_TRIALS_FLOOR,
    BacktestConfig,
    calibrate_fear_layer_oos,
    run_anxiety_decoupling_ablation,
    run_holdout_evaluation,
    run_multi_asset_validation,
    run_prereg_bc_comparison,
    run_sentinel_replay,
    run_signal_validation_suite,
    run_stitched_backtest,
    run_stress_suite,
    run_trim_ablation,
    run_walk_forward_backtest,
)
from macrosentiment.backtest.stitched_data import (
    fetch_historical_stitched_universe,
    fetch_pit_cot_history,
    load_contracts_from_csv_dir,
)
from macrosentiment.config import (
    DEFAULT_MIN_TRADE_NOTIONAL,
    PILOT_CONCENTRATED_ROOTS,
    STRATEGY_PROFILES,
    Settings,
    config_hash,
    effective_config,
)
from macrosentiment.core.commodity import UNIVERSE_GROUPS, UNIVERSE_ORDER
from macrosentiment.core.holdout import HoldoutLock
from macrosentiment.core.oos_gate import current_code_commit, evaluate_oos_gate
from macrosentiment.core.redesign_bc import DIRECTION_VARIANTS
from macrosentiment.core.trial_registry import TrialRegistry
from macrosentiment.data.barchart import download_barchart_universe_csvs, resolve_barchart_api_key
from macrosentiment.data.news_archive import fetch_historical_news_archive, load_archived_news
from macrosentiment.data.sentiment_live import fetch_cboe_vol_history

_REPO_ROOT = Path(__file__).resolve().parents[4]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="MacroSentiment α v3.2 stitched historical backtester & OOS gate")
    ap.add_argument("--years", type=int, default=5, help="Years of historical CME data to fetch/cache (default: 5)")
    ap.add_argument(
        "--csv-dir",
        type=Path,
        default=None,
        help="Optional directory of per-contract CSVs (Barchart/Databento/CSI/FirstRate)",
    )
    ap.add_argument(
        "--barchart",
        action="store_true",
        help="Fetch/cache multi-year F1/F2/F3 contracts from Barchart OnDemand (BARCHART_API_KEY)",
    )
    ap.add_argument("--barchart-key", default=None, help="Optional Barchart OnDemand API key override")
    ap.add_argument("--cache", type=Path, default=_REPO_ROOT / "data" / "historical_cache", help="Cache directory")
    ap.add_argument("--refresh", action="store_true", help="Ignore local cache and re-fetch historical archive")
    ap.add_argument(
        "--news-archive",
        type=Path,
        default=_REPO_ROOT / "data" / "historical_cache" / "news_archive.sqlite3",
        help="PIT historical commodity news archive SQLite path",
    )
    ap.add_argument("--refresh-news", action="store_true", help="Fetch/refresh PIT historical news archive")
    ap.add_argument("--profile", default="balanced", choices=sorted(STRATEGY_PROFILES), help="Strategy profile")
    ap.add_argument("--sigma-target", type=float, default=0.10, help="Annualised vol target (default: 0.10)")
    ap.add_argument("--risk-frac", type=float, default=0.006, help="Per-trade stop risk fraction (default: 0.006)")
    ap.add_argument("--equity", type=float, default=10_000.0, help="Starting paper equity (default: 10000)")
    ap.add_argument("--whole-lots", action="store_true", help="Use whole contracts instead of fractional mode")
    ap.add_argument(
        "--no-micro",
        action="store_true",
        help="Use full-size contracts instead of micro contracts where available (e.g. institutional tiers)",
    )
    ap.add_argument(
        "--margin-model",
        default="cme",
        choices=("cme", "cfd"),
        help="Execution margin/cost model: 'cme' (exchange futures, default) or 'cfd' (OTC spreads + financing)",
    )
    ap.add_argument("--cal-days", type=int, default=252, help="Causal prior calibration sessions (default: 252)")
    ap.add_argument("--anxiety-mult", type=float, default=None, help="Override ANXIETY regime multiplier")
    ap.add_argument("--disable-h5", action="store_true", help="Disable H5 Carry (evaluate H6 Trend-Only)")
    ap.add_argument("--disable-h6", action="store_true", help="Disable H6 Trend (evaluate H5 Carry-Only)")
    ap.add_argument("--sweep-anxiety", action="store_true", help="Sweep ANXIETY cut (0.65, 0.85, 0.90, 0.95, 1.00)")
    ap.add_argument("--walk-forward", action="store_true", help="Run >=5-fold purged walk-forward CV")
    ap.add_argument(
        "--signal-suite",
        action="store_true",
        help="Run H5-only, H6-only, and H5+H6 across >=5 purged folds + concentration + LOMO + frozen gate",
    )
    ap.add_argument(
        "--lomo-all-roots",
        action="store_true",
        help="When --signal-suite is set, run Leave-One-Market-Out over all 8 roots (default: active traded roots)",
    )
    ap.add_argument("--folds", type=int, default=5, help="Number of purged walk-forward OOS folds (default: 5)")
    ap.add_argument("--purge-days", type=int, default=5, help="Purge gap sessions before each test fold (default: 5)")
    ap.add_argument(
        "--ablate-anxiety",
        action="store_true",
        help="Research-only ablation: ANXIETY M_regime=1.0 (M_fear-only) vs 0.90 baseline (full + 5-fold CV)",
    )
    ap.add_argument(
        "--pilot-roots",
        action="store_true",
        help="Concentrate active execution on CL, GC, HG (whole-lot pilot); other 5 roots watch-only",
    )
    ap.add_argument(
        "--universe",
        default=None,
        choices=sorted(UNIVERSE_GROUPS),
        help="Named futures universe preset (core8, commodities17, financials14, cme31, all35)",
    )
    ap.add_argument(
        "--multi-asset-suite",
        action="store_true",
        help="Run Option A 3-arm breadth validation (Arm A commodities17, Arm B financials14, Arm C cme31)",
    )
    ap.add_argument(
        "--ablate-trims",
        action="store_true",
        help="Run controlled A/B test of overlay trims (H2a/H2a-S/H4a) vs no-trim book & twin",
    )
    ap.add_argument(
        "--calibrate-fear",
        action="store_true",
        help="Run purged walk-forward OOS grid calibration of M_fear(kappa, floor) using CVaR tail-risk criterion",
    )
    ap.add_argument("--no-pre-event-trim", action="store_true", help="Disable pre-event existing-position trim")
    ap.add_argument(
        "--min-trade-notional",
        type=float,
        default=DEFAULT_MIN_TRADE_NOTIONAL,
        help=f"Min fractional trade notional USD (default: {DEFAULT_MIN_TRADE_NOTIONAL:g})",
    )
    ap.add_argument(
        "--stress-test",
        action="store_true",
        help="Run doubled (2x) roll-cost shock + 2020-style repeated negative-price bar stress suite",
    )
    ap.add_argument("--roll-cost-mult", type=float, default=1.0, help="Roll-cost multiplier (default: 1.0)")
    ap.add_argument(
        "--next-open",
        action="store_true",
        help="Sensitivity mode: charge close->next_open overnight gap on non-roll fills instead of same-close fills",
    )
    ap.add_argument(
        "--holdout-days",
        type=int,
        default=0,
        help="Reserve tail N trading days out of walk-forward folds for one-shot holdout evaluation (Step G)",
    )
    ap.add_argument(
        "--min-active-roots",
        type=int,
        default=1,
        help="Staggered-entry fold start: minimum active markets with full warmup before Fold 1 starts (default: 1)",
    )
    ap.add_argument(
        "--trial-registry",
        type=Path,
        default=None,
        help="Append-only research trial registry JSONL path (enables DSR vs M tracking)",
    )
    ap.add_argument(
        "--n-trials",
        type=int,
        default=None,
        help="Optional explicit prior trial count floor M for Deflated Sharpe Ratio (DSR)",
    )
    ap.add_argument(
        "--run-holdout",
        action="store_true",
        help="Execute one-shot evaluation of the reserved --holdout-days tail (persists data/holdout_consumed.jsonl)",
    )
    ap.add_argument(
        "--allow-holdout-reuse",
        action="store_true",
        help="Explicitly allow re-evaluating an already-consumed holdout window (logged with reuse=true)",
    )
    ap.add_argument(
        "--direction-variant",
        default="base",
        choices=DIRECTION_VARIANTS,
        help="Direction-book variant: 'base' (default H5/H6), 'B1', 'C1', or 'B1+C1'",
    )
    ap.add_argument(
        "--prereg-bc",
        action="store_true",
        help=(
            "Run frozen 4-arm pre-holdout comparison (Base, B1, C1, B1+C1 + H5/H6 refs); "
            "skips full-window eval to protect holdout"
        ),
    )
    ap.add_argument("--sentinel-db", type=Path, default=_REPO_ROOT / "data" / "sentinel.sqlite3", help="Sentinel DB")
    ap.add_argument("--write-gate", action="store_true", help="Write OOS promotion gate verdict to data/oos_gate.json")
    ap.add_argument("--gate-path", type=Path, default=_REPO_ROOT / "data" / "oos_gate.json", help="OOS gate JSON path")
    ap.add_argument("--json-out", type=Path, default=None, help="Optional JSON output file")
    args = ap.parse_args(argv)

    if args.universe is not None:
        active_roots = UNIVERSE_GROUPS[args.universe]
    else:
        active_roots = PILOT_CONCENTRATED_ROOTS if args.pilot_roots else UNIVERSE_ORDER

    csv_dir = args.csv_dir
    if args.barchart:
        bc_key = resolve_barchart_api_key(args.barchart_key)
        if not bc_key:
            raise SystemExit(
                "BLOCKED: --barchart requires BARCHART_API_KEY (or MSA_BARCHART_API_KEY / BARCHART_API_KEY_FILE)."
            )
        bc_dir = args.cache / f"barchart_contracts_{args.years}y"
        if args.refresh or not any(bc_dir.glob("*_contracts.csv")):
            today = date.today()
            start_iso = date(today.year - args.years - 1, today.month, 1).isoformat()
            download_barchart_universe_csvs(
                api_key=bc_key,
                start=start_iso,
                end=today.isoformat(),
                output_dir=bc_dir,
                roots=active_roots,
            )
        csv_dir = bc_dir

    if csv_dir is not None:
        pits = fetch_pit_cot_history(years=max(args.years, date.today().year - 2005))
        iv_map: dict[str, dict[date, float]] = {
            "CL": fetch_cboe_vol_history("OVX", 12.0),
            "GC": fetch_cboe_vol_history("GVZ", 12.0),
        }
        if "ES" in active_roots or args.multi_asset_suite:
            try:
                iv_map["ES"] = fetch_cboe_vol_history("VIX", 12.0)
            except Exception:
                iv_map["ES"] = {}
        bundle, meta = load_contracts_from_csv_dir(csv_dir, pit_records=pits, iv_by_root=iv_map)
        meta.cot_records = len(pits)
        meta.ovx_days = len(iv_map["CL"])
        meta.gvz_days = len(iv_map["GC"])
    else:
        cache_file = args.cache / f"stitched_{args.years}y.pkl.gz"
        bundle, meta = fetch_historical_stitched_universe(
            years=args.years,
            cache_path=cache_file,
            refresh=args.refresh,
            news_archive_path=args.news_archive,
        )

    if args.refresh_news and meta.start_date and meta.end_date:
        bundle.archived_news = fetch_historical_news_archive(
            args.news_archive,
            date.fromisoformat(meta.start_date),
            date.fromisoformat(meta.end_date),
            refresh=True,
            local_dbs=(_REPO_ROOT / "data" / "macrosentiment_v32.sqlite3",),
        )
    elif not getattr(bundle, "archived_news", None) and args.news_archive and args.news_archive.is_file():
        bundle.archived_news = load_archived_news(args.news_archive)

    print(
        f"Dataset: {meta.source} | {meta.start_date} -> {meta.end_date} "
        f"| COT PIT rows: {meta.cot_records} | OVX: {meta.ovx_days}d | GVZ: {meta.gvz_days}d "
        f"| PIT News: {len(getattr(bundle, 'archived_news', []))} items"
    )

    disable_list: list[str] = []
    if args.disable_h5:
        disable_list.append("H5")
    if args.disable_h6:
        disable_list.append("H6")
    disable = tuple(disable_list)
    anx_list = [0.65, 0.85, 0.90, 0.95, 1.00] if args.sweep_anxiety else [args.anxiety_mult]
    results = []
    if not args.prereg_bc and not args.multi_asset_suite:
        for anx in anx_list:
            tag = (
                f"{args.profile}"
                + (" [CL/GC/HG]" if args.pilot_roots else "")
                + (f" [{args.direction_variant}]" if args.direction_variant != "base" else "")
                + (" [H6-only]" if args.disable_h5 else "")
                + (" [next-open]" if args.next_open else "")
                + (f" [anx={anx:.2f}]" if anx else "")
            )
            cfg = BacktestConfig(
                label=tag,
                preset=args.profile,
                sigma_target=args.sigma_target,
                book_risk_frac=args.risk_frac,
                starting_equity=args.equity,
                fractional=not args.whole_lots,
                active_roots=active_roots,
                margin_model=args.margin_model,
                cal_days=args.cal_days,
                anxiety_mult=anx,
                disable_hyps=disable,
                roll_cost_mult=args.roll_cost_mult,
                min_trade_notional=args.min_trade_notional,
                pre_event_trim_enabled=not args.no_pre_event_trim,
                next_open_fills=args.next_open,
                direction_variant=args.direction_variant,
                prefer_micro=not args.no_micro,
            )
            res = run_stitched_backtest(bundle, cfg, dataset_label=meta.source)
            results.append(res)
            gate_txt = res.gate_label or (
                "APPROVED" if (res.oos_gate and res.oos_gate.approved_for_live) else "BLOCKED"
            )
            util_flag = " [UNDERUTIL<20%]" if res.underutilized else ""
            print(
                f"  {res.label:34s} | {res.oos_window} ({res.oos_days}d) "
                f"| Ret={res.total_ret_pct:+6.2f}% "
                f"(vsTB={res.vs_tbill_pct:+6.2f}%, FearAbl={res.fear_ablation_pct:+6.2f}%, "
                f"TrimAbl={res.trim_ablation_pct:+6.2f}%) "
                f"| ExSharpe={res.excess_sharpe_vs_tbill:+5.2f} (PSR={res.psr_gt_zero:.2f}) "
                f"| MaxDD={res.max_dd_pct:+6.2f}% "
                f"| CVaR95={res.cvar_95_pct:.3f}% (FearRed={res.fear_cvar_reduction_pct:+.1f}%) "
                f"| VolUtil={res.vol_utilization_ratio * 100:.1f}% "
                f"GrossUtil={res.gross_utilization_ratio * 100:.1f}%{util_flag} "
                f"| Fills={res.fills} PreEvTrims={res.pre_event_trims} "
                f"| H3={res.h3_trades}t ({res.h3_excess_sharpe:+.2f}sr) "
                f"| Cost=${res.total_cost_usd:.1f} ({res.total_cost_bps:.1f}bp) "
                f"| Dir={res.effective_direction_label} | LiveGate={gate_txt}"
            )

    base_cfg = BacktestConfig(
        label=args.profile,
        preset=args.profile,
        sigma_target=args.sigma_target,
        book_risk_frac=args.risk_frac,
        starting_equity=args.equity,
        fractional=not args.whole_lots,
        active_roots=active_roots,
        margin_model=args.margin_model,
        cal_days=args.cal_days,
        anxiety_mult=args.anxiety_mult,
        disable_hyps=disable,
        roll_cost_mult=args.roll_cost_mult,
        min_trade_notional=args.min_trade_notional,
        pre_event_trim_enabled=not args.no_pre_event_trim,
        next_open_fills=args.next_open,
        direction_variant=args.direction_variant,
        prefer_micro=not args.no_micro,
    )

    trial_reg = TrialRegistry(args.trial_registry) if args.trial_registry is not None else None
    eff_n_trials = (
        max(DEFAULT_MIN_TRIALS_FLOOR, int(args.n_trials))
        if args.n_trials is not None
        else DEFAULT_MIN_TRIALS_FLOOR
    )
    prereg_bc_result = None
    if args.prereg_bc:
        prereg_bc_result = run_prereg_bc_comparison(
            bundle,
            base_cfg,
            n_folds=args.folds,
            purge_days=args.purge_days,
            holdout_days=args.holdout_days or 756,
            min_active_roots_for_oos=args.min_active_roots,
            dataset_label=meta.source,
            trial_registry=trial_reg,
            n_trials=eff_n_trials,
            register_variants=trial_reg is not None,
        )
        h_win = prereg_bc_result["verdict"]["holdout_window_reserved"]
        print(
            f"\nPre-Registered B1 + C1 Comparison "
            f"({args.folds} pre-holdout folds, holdout={h_win} reserved):"
        )
        for aname, adata in prereg_bc_result["arms"].items():
            wf_a = adata["walk_forward"]
            dg_a = adata["diagnostics"]
            print(
                f"  {aname:8s} | TrdExSh={wf_a['pooled_excess_sharpe']:+6.3f} "
                f"(Cal={wf_a['calendar_pooled_excess_sharpe']:+6.3f}, PSR={wf_a['pooled_psr_gt_zero']:.3f}, "
                f"DSR={wf_a['pooled_dsr']:.4f}@M={wf_a['n_trials']}) "
                f"| Mean={wf_a['mean_excess_sharpe']:+6.3f} Pos={wf_a['positive_folds']}/{wf_a['n_folds']} "
                f"| Fills={wf_a['total_fills']:4d} Cost=${wf_a['total_cost_usd']:7.1f} "
                f"| Grains=${dg_a['grain_net_pnl_usd']:+8.1f} (lossSh={dg_a['grain_loss_share_of_losers']*100:4.1f}%) "
                f"| ZC=${dg_a['zc_net_pnl_usd']:+8.1f}/{dg_a['zc_fills']}f"
            )
        vd = prereg_bc_result["verdict"]
        print(
            f"  Verdict  | B1={'PASS' if vd['B1_pass'] else 'FAIL (KILL B)'} "
            f"(dH5={vd['B1_delta_vs_H5_exsh']:+.3f}) "
            f"| C1={'PASS' if vd['C1_pass'] else 'FAIL (KILL C)'} "
            f"(dH6={vd['C1_delta_vs_H6_exsh']:+.3f}, fills={vd['C1_fills']}<={vd['H6_fills']}) "
            f"| B1+C1={vd['B1_plus_C1_pooled_exsh']:+.3f} "
            f"| OpenHoldout={vd['open_holdout_authorized']} | PivotOptionA={vd['pivot_to_option_a_breadth']}"
        )

    wf_result = None
    if args.walk_forward:
        wf_result = run_walk_forward_backtest(
            bundle,
            base_cfg,
            n_folds=args.folds,
            purge_days=args.purge_days,
            dataset_label=meta.source,
            holdout_days=args.holdout_days,
            min_active_roots_for_oos=args.min_active_roots,
            trial_registry=trial_reg,
            n_trials=eff_n_trials,
        )
        print(
            f"\nPurged Walk-Forward CV ({wf_result.n_folds} folds, purge={wf_result.purge_days}d, "
            f"total_oos={wf_result.total_oos_days}d, traded={wf_result.traded_oos_days}d"
            + (f", holdout={wf_result.holdout_window}" if wf_result.holdout_window else "")
            + "):"
        )
        for f in wf_result.folds:
            print(
                f"  Fold {f.fold} | {f.oos_window} ({f.oos_days}d/{f.traded_days}t) "
                f"| Active={len(f.active_roots)}/{len(f.eligible_roots)} "
                f"| ExSh={f.excess_sharpe:+5.2f} TrdExSh={f.traded_excess_sharpe:+5.2f} "
                f"| vsTB={f.vs_tbill_pct:+5.2f}% | MaxDD={f.max_dd_pct:+5.2f}% "
                f"| Gross=${sum(f.gross_pnl_by_root.values()):+8.1f} Net=${sum(f.pnl_by_root.values()):+8.1f} "
                f"| Cost=${f.total_cost_usd:.1f} | Fills={f.fills}"
            )
        print(
            f"  Summary | Mean={wf_result.mean_excess_sharpe:+.3f} Median={wf_result.median_excess_sharpe:+.3f} "
            f"Range=[{wf_result.min_excess_sharpe:+.2f}, {wf_result.max_excess_sharpe:+.2f}] "
            f"| PosFolds={wf_result.positive_folds}/{wf_result.n_folds} "
            f"| PooledExSh={wf_result.pooled_excess_sharpe:+.3f} (PSR={wf_result.pooled_psr_gt_zero:.3f}, "
            f"DSR={wf_result.pooled_dsr:.3f} @ M={wf_result.n_trials}) "
            f"| CalExSh={wf_result.calendar_pooled_excess_sharpe:+.3f} | WorstDD={wf_result.worst_max_dd_pct:+.2f}%"
        )
        if wf_result.attribution.get("by_root"):
            print("  Per-Root Attribution (Walk-Forward):")
            for r_k, r_inf in wf_result.attribution["by_root"].items():
                if r_inf["fills"] > 0 or abs(r_inf["net_pnl_usd"]) > 1e-6:
                    print(
                        f"    {r_k:2s} | Gross=${r_inf['gross_pnl_usd']:+9.2f} "
                        f"| Cost=${r_inf['cost_usd']:7.2f} | Net=${r_inf['net_pnl_usd']:+9.2f} "
                        f"| Fills={r_inf['fills']}"
                    )

    signal_suite_result = None
    if args.signal_suite:
        signal_suite_result = run_signal_validation_suite(
            bundle,
            base_cfg,
            n_folds=args.folds,
            purge_days=args.purge_days,
            lomo_all_roots=args.lomo_all_roots,
            dataset_label=meta.source,
            holdout_days=args.holdout_days,
            min_active_roots_for_oos=args.min_active_roots,
            trial_registry=trial_reg,
            n_trials=eff_n_trials,
        )
        print(
            f"\nSignal Decomposition & Concentration/LOMO Suite "
            f"(criteria_digest={signal_suite_result.criteria_digest[:12]}, "
            f"VERDICT={'PASS' if signal_suite_result.passed else 'FAIL'}):"
        )
        for arm_name in ("H5-only", "H6-only", "H5+H6"):
            arm = signal_suite_result.arms[arm_name]
            awf = arm.walk_forward
            ac = arm.concentration
            print(
                f"  {arm_name:8s} | CarryActive={arm.h5_carry_active_pct:5.1f}% "
                f"| PooledExSh={awf.pooled_excess_sharpe:+6.3f} (PSR={awf.pooled_psr_gt_zero:.3f}, "
                f"DSR={awf.pooled_dsr:.3f}@M={awf.n_trials}, Cal={awf.calendar_pooled_excess_sharpe:+.3f}) "
                f"| MeanFold={awf.mean_excess_sharpe:+6.3f} ({awf.positive_folds}/{awf.n_folds} pos) "
                f"| WorstDD={awf.worst_max_dd_pct:+6.2f}% | Cost=${awf.total_cost_usd:.1f} ({awf.total_fills} fills) "
                f"| ActiveRoots={ac.n_active_roots}/8 Top1={ac.top1_root} ({ac.top1_positive_pnl_share * 100:.1f}%, "
                f"HHI={ac.positive_pnl_hhi:.3f}) Vol={ac.realized_ann_vol_pct:.2f}%"
            )
            if awf.attribution.get("by_root"):
                root_bits = [
                    f"{rk}:G={ri['gross_pnl_usd']:+.0f}/N={ri['net_pnl_usd']:+.0f}({ri['fills']})"
                    for rk, ri in awf.attribution["by_root"].items()
                    if ri["fills"] > 0 or abs(ri["net_pnl_usd"]) > 1e-6
                ]
                if root_bits:
                    print("    Attr: " + " | ".join(root_bits))

    holdout_result = None
    if args.run_holdout:
        if args.holdout_days < 20:
            raise SystemExit("ERROR: --run-holdout requires --holdout-days >= 20")
        holdout_result = run_holdout_evaluation(
            bundle,
            base_cfg,
            holdout_days=args.holdout_days,
            purge_days=args.purge_days,
            dataset_label=meta.source,
            holdout_lock=HoldoutLock(),
            allow_reuse=args.allow_holdout_reuse,
            trial_registry=trial_reg,
            n_trials=eff_n_trials,
        )
        hm = holdout_result["metrics"]
        print(
            f"\nOne-Shot Holdout Evaluation ({holdout_result['record']['window']}, "
            f"reuse={holdout_result['record']['reuse']}): "
            f"Ret={hm['total_ret_pct']:+.2f}% (vsTB={hm['vs_tbill_pct']:+.2f}%) "
            f"| ExSh={hm['excess_sharpe']:+.3f} TrdExSh={hm['traded_excess_sharpe']:+.3f} "
            f"(DSR={hm['dsr']:.3f}@M={hm['n_trials']}) | MaxDD={hm['max_dd_pct']:+.2f}% | Fills={hm['fills']}"
        )
        if signal_suite_result.lomo:
            print("  Leave-One-Market-Out (H5+H6):")
            for le in signal_suite_result.lomo:
                print(
                    f"    drop {le.dropped_root:2s} | PooledExSh={le.pooled_excess_sharpe:+6.3f} "
                    f"(d={le.delta_pooled_sharpe_vs_full:+.3f}, PSR={le.pooled_psr_gt_zero:.3f}) "
                    f"| PosFolds={le.positive_folds}/{le.n_folds} | WorstDD={le.worst_max_dd_pct:+6.2f}% "
                    f"| Cost=${le.total_cost_usd:.1f} ({le.total_fills} fills)"
                )
        for chk in signal_suite_result.checks:
            mark = "PASS" if chk["passed"] else "FAIL"
            print(f"  [{mark}] {chk['name']}: {chk['detail']}")

    ablation_result = None
    if args.ablate_anxiety:
        ablation_result = run_anxiety_decoupling_ablation(
            bundle, base_cfg, n_folds=args.folds, purge_days=args.purge_days, dataset_label=meta.source
        )
        print("\nANXIETY Decoupling Ablation (RESEARCH ONLY — M_regime=1.0 vs 0.90 baseline):")
        for tag, r, wf in (
            ("Baseline (0.90)", ablation_result.baseline_full, ablation_result.baseline_wf),
            ("Decoupled (1.00)", ablation_result.decoupled_full, ablation_result.decoupled_wf),
        ):
            print(
                f"  {tag:18s} | Full ExSh={r.excess_sharpe_vs_tbill:+.3f} (PSR={r.psr_gt_zero:.2f}) "
                f"vsTB={r.vs_tbill_pct:+.2f}% MaxDD={r.max_dd_pct:+.2f}% "
                f"Exp={r.avg_gross_x:.3f}x/{r.max_gross_x:.2f}x Fills={r.fills} Fees=${r.fees:.1f} "
                f"| WF Mean={wf.mean_excess_sharpe:+.3f} Pooled={wf.pooled_excess_sharpe:+.3f} "
                f"Pos={wf.positive_folds}/{wf.n_folds} WorstDD={wf.worst_max_dd_pct:+.2f}%"
            )
        print(f"  Deltas (1.00 - 0.90): {ablation_result.deltas}")

    trim_ablation_result = None
    if args.ablate_trims:
        trim_ablation_result = run_trim_ablation(bundle, base_cfg, dataset_label=meta.source)
        print("\nOverlay Trim Ablation (Small 8%/25% Trims ON vs OFF):")
        print(
            f"  dRet={trim_ablation_result['delta_return_pct']:+.3f}% "
            f"| dExSharpe={trim_ablation_result['delta_excess_sharpe']:+.3f} "
            f"| dCVaR95={trim_ablation_result['delta_cvar_95_pct']:+.4f}% "
            f"| TwinAbl={trim_ablation_result['twin_trim_ablation_pct']:+.2f}% "
            f"| Verdict: {trim_ablation_result['recommendation']}"
        )

    fear_cal_result = None
    if args.calibrate_fear:
        fear_cal_result = calibrate_fear_layer_oos(
            bundle, base_cfg, n_folds=args.folds, purge_days=args.purge_days, dataset_label=meta.source
        )
        print("\nM_fear OOS Calibration (CVaR Tail-Risk + Walk-Forward Loss):")
        for row in fear_cal_result["candidates"][:8]:
            mark = "PASS" if row["cvar_pass"] else "FAIL"
            print(
                f"  [{mark}] k={row['fear_kappa']:.2f} fl={row['fear_floor']:.2f} "
                f"| CVaR95={row['cvar_95_pct']:.4f}% (red={row['fear_cvar_reduction_pct']:+.1f}%) "
                f"| WF PooledExSh={row['wf_pooled_excess_sharpe']:+.3f} WorstDD={row['wf_worst_max_dd_pct']:+.2f}% "
                f"| Loss={row['loss']:.4f}"
            )
        if fear_cal_result["recommended"]:
            rec = fear_cal_result["recommended"]
            print(f"  Recommended: kappa={rec['fear_kappa']}, floor={rec['fear_floor']} (loss={rec['loss']})")

    stress_result = None
    if args.stress_test:
        stress_result = run_stress_suite(bundle, base_cfg, roll_cost_mult=2.0, dataset_label=meta.source)
        print("\nStress Suite (Doubled 2x Roll Costs + 2020-Style Repeated Negative-Price Bars):")
        for sc in stress_result.scenarios:
            print(
                f"  {sc.name:30s} | Ret={sc.total_ret_pct:+6.2f}% (dPnL=${sc.pnl_delta_vs_baseline_usd:+9.2f}) "
                f"| MaxDD={sc.max_dd_pct:+6.2f}% | Stops={sc.stop_exits} "
                f"| Roll=${sc.roll_costs:.1f} | Brk={sc.final_breaker_state} "
                f"(trips={sc.breaker_trips}, dStop={sc.daily_stops_triggered}) "
                f"| NegBars={sc.negative_bars_processed} (nonzeroTgt={sc.nonzero_targets_during_negative}) "
                f"| Finite={sc.all_outputs_finite}"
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
        (
            results[-1]
            if not args.sweep_anxiety
            else next((r for r in results if abs(r.anxiety_mult - 0.90) < 1e-6), results[0])
        )
        if results
        else None
    )
    if args.write_gate and primary is not None and primary.oos_gate is not None:
        g0 = primary.oos_gate
        git_sha = current_code_commit()
        prof = STRATEGY_PROFILES[args.profile]
        cfg_digest = config_hash(
            effective_config(
                Settings.from_env(),
                profile_name=prof.name,
                profile_weights={},
                profile_effective=prof.as_dict(),
                profile_base=prof.as_dict(),
            )
        )
        if signal_suite_result is not None:
            # The frozen 13-check Signal/LOMO verdict is a hard promotion input (never an advisory printout).
            arm_full = signal_suite_result.arms["H5+H6"]
            top1 = arm_full.concentration.top1_root
            drop_top1 = next((le for le in signal_suite_result.lomo if le.dropped_root == top1), None)
            v56 = g0.components["H5+H6"]
            v3 = g0.components["H3"]
            gate_out = evaluate_oos_gate(
                dataset=g0.dataset,
                oos_window=g0.oos_window,
                oos_days=g0.oos_days,
                strategy_profile=g0.strategy_profile,
                anxiety_mult=g0.anxiety_mult,
                portfolio_excess_sharpe=g0.portfolio_excess_sharpe,
                portfolio_return_pct=g0.portfolio_return_pct,
                tbill_return_pct=g0.tbill_return_pct,
                fear_ablation_pct=g0.fear_ablation_pct,
                max_dd_pct=g0.max_dd_pct,
                h56_excess_sharpe=v56.excess_sharpe_vs_tbill,
                h56_excess_return_pct=v56.excess_return_pct,
                h56_trades=v56.trades,
                h3_excess_sharpe=v3.excess_sharpe_vs_tbill,
                h3_excess_return_pct=v3.excess_return_pct,
                h3_trades=v3.trades,
                h5_carry_active=g0.h5_carry_active,
                h5_carry_active_pct=g0.h5_carry_active_pct,
                cvar_95_pct=g0.cvar_95_pct,
                fear_cvar_reduction_pct=g0.fear_cvar_reduction_pct,
                signal_suite_passed=bool(signal_suite_result.passed),
                pooled_psr=float(arm_full.walk_forward.pooled_psr_gt_zero),
                active_roots_traded=int(arm_full.concentration.n_active_roots),
                lomo_drop_top1_exsh=(float(drop_top1.pooled_excess_sharpe) if drop_top1 is not None else None),
                code_commit=git_sha,
                config_hash=cfg_digest,
            )
            suite_blockers = [
                f"Signal/LOMO check failed: {c['name']}: {c['detail']}"
                for c in signal_suite_result.checks
                if not c["passed"]
            ]
            if suite_blockers:
                gate_out = replace(
                    gate_out,
                    blockers=[*gate_out.blockers, *suite_blockers],
                    approved_for_live=False,
                )
        else:
            gate_out = replace(g0, code_commit=git_sha, config_hash=cfg_digest)
        gate_out = gate_out.save(args.gate_path)
        print(
            f"\nWrote OOS promotion gate -> {args.gate_path} "
            f"(approved_for_live={gate_out.approved_for_live}, signature_mode={gate_out.signature_mode})"
        )
        for b in gate_out.blockers:
            print(f"  BLOCKER: {b}")

    multi_asset_result = None
    if args.multi_asset_suite:
        multi_asset_result = run_multi_asset_validation(
            bundle,
            base_cfg,
            n_folds=args.folds,
            purge_days=args.purge_days,
            holdout_days=args.holdout_days or 756,
            min_active_roots_for_oos=args.min_active_roots,
            dataset_label=meta.source,
            trial_registry=trial_reg,
            n_trials=eff_n_trials,
            register_arms=trial_reg is not None,
        )
        print("\nOption A Multi-Asset Breadth Suite (Pre-Holdout):")
        for arm_name, arm_info in multi_asset_result["arms"].items():
            if arm_info.get("skipped"):
                print(f"  {arm_name:24s} | SKIPPED ({arm_info.get('reason')})")
                continue
            wf_a = arm_info["walk_forward"]
            print(
                f"  {arm_name:24s} | roots={arm_info['n_active_traded']:2d}/{arm_info['n_roots']:2d} "
                f"| PooledExSh={wf_a['pooled_excess_sharpe']:+6.3f} (PSR={wf_a['pooled_psr_gt_zero']:.3f}, "
                f"DSR={wf_a['pooled_dsr']:.3f}) | PosFolds={wf_a['positive_folds']}/{wf_a['n_folds']} "
                f"| Fills={wf_a['total_fills']} | WorstDD={wf_a['worst_max_dd_pct']:+.2f}%"
            )

    if args.json_out is not None:
        payload = {
            "metadata": meta.__dict__,
            "results": [r.as_dict() for r in results],
            "walk_forward": wf_result.as_dict() if wf_result is not None else None,
            "signal_validation_suite": signal_suite_result.as_dict() if signal_suite_result is not None else None,
            "prereg_bc_comparison": prereg_bc_result,
            "multi_asset_suite": multi_asset_result,
            "holdout_evaluation": holdout_result,
            "anxiety_ablation": ablation_result.as_dict() if ablation_result is not None else None,
            "trim_ablation": trim_ablation_result,
            "fear_calibration": fear_cal_result,
            "stress_suite": stress_result.as_dict() if stress_result is not None else None,
            "sentinel_replay": sentinel_rows,
        }
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

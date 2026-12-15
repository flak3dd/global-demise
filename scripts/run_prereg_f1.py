#!/usr/bin/env python3
"""Execute frozen Program F1: Adverse-Only Fear Sizing & Schmitt-Trigger Decoupling.

Frozen specification: ``docs/PREREGISTRATION_F1_ADVERSE_FEAR.md`` (commit ``a3fc4e8``).

Strictly pre-holdout (holdout_days=756 locked untouched 2023-12-13 -> 2026-12-15).
Program F1 NEVER opens the confirmation holdout; it decides solely which fear architecture
carries into the upcoming Financials-Trend Pivot ($1M whole-lot tier).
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
from macrosentiment.core.commodity import CORE_8_ROOTS, FINANCIAL_14_ROOTS, SPECS  # noqa: E402
from macrosentiment.core.sizing_c import FearMode  # noqa: E402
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


def evaluate_f1_verdict(
    primary: dict[str, dict[str, Any]],
    core8_base_tail_ratio: float,
    core8_adv_tail_ratio: float,
) -> dict[str, Any]:
    """Apply frozen Program F1 §4 decision rules (strictly $1M fin14 primary + core8 tail guardrail)."""
    base = primary["F1_base"]["walk_forward"]
    nf = primary["F1_no_fear"]["walk_forward"]
    dec = primary["F1_decoupled_sym"]["walk_forward"]
    adv = primary["F1_adverse_only"]["walk_forward"]

    core8_guardrail_ok = core8_adv_tail_ratio <= 1.15 * max(core8_base_tail_ratio, 1e-9)

    def _check_candidate(cand: dict[str, Any], *, require_core8_guard: bool) -> dict[str, Any]:
        delta_vs_base = round(cand["pooled_excess_sharpe"] - base["pooled_excess_sharpe"], 4)
        delta_vs_nf = round(cand["pooled_excess_sharpe"] - nf["pooled_excess_sharpe"], 4)
        c1_exsh_base = cand["pooled_excess_sharpe"] >= base["pooled_excess_sharpe"] + 0.05
        c2_exsh_nf = cand["pooled_excess_sharpe"] > nf["pooled_excess_sharpe"]
        c3_tail_nf = cand["tail_ratio"] <= nf["tail_ratio"]
        c4_dd_vol = cand["dd_per_vol"] <= 1.10 * max(base["dd_per_vol"], 1e-9)
        c5_folds = cand["positive_folds"] >= 4
        c6_core8 = core8_guardrail_ok if require_core8_guard else True
        passed = bool(c1_exsh_base and c2_exsh_nf and c3_tail_nf and c4_dd_vol and c5_folds and c6_core8)
        return {
            "passed": passed,
            "delta_exsh_vs_base": delta_vs_base,
            "delta_exsh_vs_no_fear": delta_vs_nf,
            "tail_ratio": cand["tail_ratio"],
            "no_fear_tail_ratio": nf["tail_ratio"],
            "dd_per_vol": cand["dd_per_vol"],
            "base_dd_per_vol": base["dd_per_vol"],
            "checks": {
                "beats_base_by_0_05": c1_exsh_base,
                "beats_no_fear_exsh": c2_exsh_nf,
                "beats_no_fear_tail_ratio": c3_tail_nf,
                "dd_per_vol_within_1_10x_base": c4_dd_vol,
                "positive_folds_ge_4": c5_folds,
                "core8_tail_guardrail_within_1_15x": c6_core8,
            },
        }

    adv_eval = _check_candidate(adv, require_core8_guard=True)
    dec_eval = _check_candidate(dec, require_core8_guard=False)

    nf_beats_all_exsh = nf["pooled_excess_sharpe"] > max(
        base["pooled_excess_sharpe"], dec["pooled_excess_sharpe"], adv["pooled_excess_sharpe"]
    )
    nf_beats_all_tail = nf["tail_ratio"] <= min(base["tail_ratio"], dec["tail_ratio"], adv["tail_ratio"])

    if adv_eval["passed"]:
        decision = "ADOPT_F1_ADVERSE_ONLY_FOR_FIN14_1M_PIVOT"
        adopted_mode: FearMode = "adverse_only"
    elif dec_eval["passed"]:
        decision = "ADOPT_F1_DECOUPLED_SYM_FOR_FIN14_1M_PIVOT"
        adopted_mode = "decoupled_sym"
    elif nf_beats_all_exsh and nf_beats_all_tail:
        decision = "FEAR_ADDS_NO_VOL_NORM_EDGE_ON_FIN14_KEEP_OR_VOL_ONLY"
        adopted_mode = "no_fear"
    else:
        decision = "KILL_ADVERSE_AND_DECOUPLED_KEEP_F1_BASE"
        adopted_mode = "base"

    return {
        "prereg_doc": "docs/PREREGISTRATION_F1_ADVERSE_FEAR.md",
        "deciding_benchmark": "fin14_C1 @ $1M whole-lot (prefer_micro=False)",
        "adoption_scope": "fin14_$1M_financials_pivot_only (does NOT auto-carry to $250k commodities)",
        "holdout_authorized": False,
        "holdout_untouched": not (_REPO_ROOT / "data" / "holdout_consumed.jsonl").exists(),
        "core8_tail_guardrail": {
            "base_tail_ratio": core8_base_tail_ratio,
            "adverse_only_tail_ratio": core8_adv_tail_ratio,
            "ratio_adv_to_base": round(core8_adv_tail_ratio / max(core8_base_tail_ratio, 1e-9), 4),
            "within_1_15x": core8_guardrail_ok,
        },
        "F1_adverse_only_eval": adv_eval,
        "F1_decoupled_sym_eval": dec_eval,
        "no_fear_beats_all_exsh_and_tail": bool(nf_beats_all_exsh and nf_beats_all_tail),
        "decision": decision,
        "adopted_fear_mode_for_fin14_1m": adopted_mode,
    }


def _pack_arm(roots: tuple[str, ...], wf: Any) -> dict[str, Any]:
    d = wf.as_dict()
    by_root = d["attribution"]["by_root"]
    net_total = round(sum(float(v.get("net_pnl_usd", 0.0)) for v in by_root.values()), 2)
    gross_total = round(sum(float(v.get("gross_pnl_usd", 0.0)) for v in by_root.values()), 2)
    return {
        "roots": list(roots),
        "gross_pnl_usd": gross_total,
        "net_pnl_usd": net_total,
        "by_sector": _sector_rollup(roots, by_root),
        "walk_forward": d,
    }


def main() -> int:
    cme31_dir = _REPO_ROOT / "data" / "licensed_cme31"
    core8_dir = _REPO_ROOT / "data" / "licensed_curve"
    news_path = _REPO_ROOT / "data" / "historical_cache" / "news_archive.sqlite3"
    registry_path = _REPO_ROOT / "data" / "trial_registry.jsonl"
    out_path = _REPO_ROOT / "data" / "prereg_f1_adverse_fear.json"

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
    bundle_8, meta_8 = load_contracts_from_csv_dir(core8_dir, pit_records=pits, iv_by_root=iv_map)
    if news_path.is_file():
        archived = load_archived_news(news_path)
        bundle_31.archived_news = archived
        bundle_8.archived_news = archived

    reg = TrialRegistry(registry_path)
    tactical_off = ("H1", "H3", "H2b")
    fin_disable = (*tactical_off, "H5")

    print(
        f"Loaded cme31 ({meta_31.start_date}->{meta_31.end_date}) & core8 ({meta_8.start_date}->{meta_8.end_date}) "
        f"| COT PIT={len(pits)} | Registry M={reg.count()}"
    )

    # 1. Primary Deciding Benchmark: fin14_C1 @ $1M whole-lot (prefer_micro=False)
    primary_arms: list[tuple[str, FearMode, bool]] = [
        ("F1_base", "base", False),  # 0 new trials — regression control vs Trial 16 (+0.733)
        ("F1_no_fear", "no_fear", True),  # M=30
        ("F1_decoupled_sym", "decoupled_sym", True),  # M=31
        ("F1_adverse_only", "adverse_only", True),  # M=32
    ]
    primary_out: dict[str, dict[str, Any]] = {}
    print("\n=== PRIMARY BENCHMARK: fin14_C1 @ $1M whole-lot (prefer_micro=False) ===")
    for arm_name, mode, do_reg in primary_arms:
        m_floor = max(20, reg.count() + (1 if do_reg else 0))
        cfg = BacktestConfig(
            label=f"balanced [{arm_name}|fin14_1m_whole]",
            preset="balanced",
            starting_equity=1_000_000.0,
            fractional=False,
            prefer_micro=False,
            active_roots=FINANCIAL_14_ROOTS,
            margin_model="cme",
            next_open_fills=True,
            direction_variant="C1",
            fear_mode=mode,
            disable_hyps=fin_disable,
        )
        wf = run_walk_forward_backtest(
            bundle_31,
            cfg,
            n_folds=5,
            purge_days=5,
            holdout_days=756,
            min_active_roots_for_oos=4,
            dataset_label="csv_dir:data/licensed_cme31",
            trial_registry=reg if do_reg else None,
            n_trials=m_floor,
            register_trial=do_reg,
        )
        packed = _pack_arm(FINANCIAL_14_ROOTS, wf)
        primary_out[arm_name] = packed
        print(
            f"  {arm_name:16s} | ExSh={wf.pooled_excess_sharpe:+.3f} (Cal={wf.calendar_pooled_excess_sharpe:+.3f}, "
            f"PSR={wf.pooled_psr_gt_zero:.3f}, DSR={wf.pooled_dsr:.3f}@M={wf.n_trials}) "
            f"| AnnVol={wf.pooled_ann_vol_pct:.2f}% | CVaR95={wf.pooled_cvar_95_pct:.4f}% "
            f"| TailRatio={wf.tail_ratio:.4f} | DD={wf.worst_max_dd_pct:+.2f}% "
            f"| DD/Vol={wf.dd_per_vol:.3f} | Calmar={wf.excess_calmar:+.3f} "
            f"| Folds={wf.positive_folds}/5 | Fills={wf.total_fills:4d} | Net=${packed['net_pnl_usd']:+10,.2f}"
        )

    # 2. Diagnostic-Only Cross-Checks (explicitly non-deciding; 2 new trials M=33, M=34)
    print("\n=== DIAGNOSTIC CROSS-CHECKS (NON-DECIDING) ===")
    diag_out: dict[str, dict[str, Any]] = {}

    # 2a. fin14_C1 @ $250k fractional (base control un-registered + adverse_only registered M=33)
    for tag, mode, do_reg in [("fin14_250k_frac_base", "base", False), ("fin14_250k_frac_adverse_only", "adverse_only", True)]:
        m_floor = max(20, reg.count() + (1 if do_reg else 0))
        cfg = BacktestConfig(
            label=f"balanced [{tag}]",
            preset="balanced",
            starting_equity=250_000.0,
            fractional=True,
            prefer_micro=True,
            active_roots=FINANCIAL_14_ROOTS,
            margin_model="cme",
            next_open_fills=True,
            direction_variant="C1",
            fear_mode=mode,
            disable_hyps=fin_disable,
        )
        wf = run_walk_forward_backtest(
            bundle_31,
            cfg,
            n_folds=5,
            purge_days=5,
            holdout_days=756,
            min_active_roots_for_oos=4,
            dataset_label="csv_dir:data/licensed_cme31",
            trial_registry=reg if do_reg else None,
            n_trials=m_floor,
            register_trial=do_reg,
        )
        diag_out[tag] = _pack_arm(FINANCIAL_14_ROOTS, wf)
        print(
            f"  {tag:30s} | ExSh={wf.pooled_excess_sharpe:+.3f} (PSR={wf.pooled_psr_gt_zero:.3f}, M={wf.n_trials}) "
            f"| AnnVol={wf.pooled_ann_vol_pct:.2f}% | TailRatio={wf.tail_ratio:.4f} | DD/Vol={wf.dd_per_vol:.3f} "
            f"| Folds={wf.positive_folds}/5"
        )

    # 2b. core8 18y licensed H5+H6 pre-holdout commodity tail-risk guardrail (base un-registered + adverse_only M=34)
    for tag, mode, do_reg in [("core8_18y_base", "base", False), ("core8_18y_adverse_only", "adverse_only", True)]:
        m_floor = max(20, reg.count() + (1 if do_reg else 0))
        cfg = BacktestConfig(
            label=f"balanced [{tag}]",
            preset="balanced",
            starting_equity=250_000.0,
            fractional=False,
            prefer_micro=True,
            active_roots=CORE_8_ROOTS,
            margin_model="cme",
            next_open_fills=True,
            direction_variant="base",
            fear_mode=mode,
            disable_hyps=tactical_off,
        )
        wf = run_walk_forward_backtest(
            bundle_8,
            cfg,
            n_folds=5,
            purge_days=5,
            holdout_days=756,
            min_active_roots_for_oos=4,
            dataset_label="csv_dir:data/licensed_curve",
            trial_registry=reg if do_reg else None,
            n_trials=m_floor,
            register_trial=do_reg,
        )
        diag_out[tag] = _pack_arm(CORE_8_ROOTS, wf)
        print(
            f"  {tag:30s} | ExSh={wf.pooled_excess_sharpe:+.3f} (PSR={wf.pooled_psr_gt_zero:.3f}, M={wf.n_trials}) "
            f"| AnnVol={wf.pooled_ann_vol_pct:.2f}% | TailRatio={wf.tail_ratio:.4f} | DD/Vol={wf.dd_per_vol:.3f} "
            f"| Folds={wf.positive_folds}/5"
        )

    verdict = evaluate_f1_verdict(
        primary_out,
        core8_base_tail_ratio=diag_out["core8_18y_base"]["walk_forward"]["tail_ratio"],
        core8_adv_tail_ratio=diag_out["core8_18y_adverse_only"]["walk_forward"]["tail_ratio"],
    )
    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "prereg_doc": "docs/PREREGISTRATION_F1_ADVERSE_FEAR.md",
        "baseline_commit": "a3fc4e8",
        "trial_registry_count": reg.count(),
        "primary_fin14_1m_whole": primary_out,
        "diagnostics_non_deciding": diag_out,
        "verdict": verdict,
    }
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print("\n=== PROGRAM F1 VERDICT ===")
    print(json.dumps(verdict, indent=2))
    print(f"Saved -> {out_path.relative_to(_REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

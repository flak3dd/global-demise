"""⑦ Reviewer (P2/P3) — the statistical gatekeeper for Walk-Forward PSR/DSR on real stitched bars.

Gates (design §3.7, all must pass, in this order):
1. maturity        — replay: ≥ 60 trading days AND ≥ 200 sizing decisions (configurable);
   outlook: ≥ 30 scored calls.
2. primary (pre-registered) — PSR of the paired challenger−champion series ≥ locked threshold, and the
   challenger must beat BOTH the champion and the ``tbill_cash`` hurdle. Fail ⇒ FALSIFY, never rescued.
3. BH FDR          — Benjamini–Hochberg across all experiments reviewed in the pass (q = 0.10).
4. walk-forward PSR/DSR — purged 4-fold walk-forward OOS evaluation on real stitched bars:
   ≥ 3 of 4 folds with positive paired mean and paired PSR ≥ 0.50, pooled OOS paired PSR ≥ threshold,
   anti-outlier fold-balance check, and OOS Deflated Sharpe Ratio ≥ 0.95 against global trial counter M.
5. risk envelope   — marginal max drawdown ≤ hypothesis risk budget and turnover ratio ≤ budget cap.

Outcomes: PROMOTE (→ 'recommended'; Applier turns it into a gated canary proposal), EXTEND,
FALSIFY (→ 'falsified'), AMBIGUOUS (past max duration). Separation of powers: Reviewer never
mutates the engine — it only appends ``decisions`` rows and updates hypothesis status.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from .analyst import bh_fdr, cvar_tail_comparison, deflated_sharpe, paired_psr, walk_forward_psr_dsr
from .archivist import Archivist, canon, iso
from .challenger import EvalResult, LabData, evaluate, record_result, testing_ids
from .conceptualiser import (
    DSR_MIN,
    SPECS,
    HypothesisSpec,
    default_canary_risk_budget,
    default_rollback_triggers,
    global_trial_count,
    latest_status,
    set_status,
)

MIN_DAYS_REPLAY = 60
MIN_DECISIONS_REPLAY = 200
MIN_CALLS_OUTLOOK = 30
BH_Q = 0.10


def _paired_psr(diffs: list[float]) -> float:
    return paired_psr(diffs)


def mature(
    spec: HypothesisSpec,
    res: EvalResult,
    *,
    min_days_replay: int = MIN_DAYS_REPLAY,
    min_decisions_replay: int = MIN_DECISIONS_REPLAY,
    min_calls_outlook: int = MIN_CALLS_OUTLOOK,
) -> bool:
    if spec.target == "outlook":
        return res.n_periods >= min_calls_outlook
    return res.trading_days >= min_days_replay and res.n_decisions >= min_decisions_replay


def primary(spec: HypothesisSpec, res: EvalResult) -> tuple[bool, dict[str, Any]]:
    p = _paired_psr(res.diffs)
    beats_champion = bool(res.diffs) and sum(res.diffs) > 0
    if spec.target == "outlook":
        beats_hurdle = res.summary.get("challenger_bss_vs_coin", 1.0) > 0  # coin-flip is the outlook's cash hurdle
    else:
        beats_hurdle = sum(res.challenger_excess) > 0  # excess over tbill_cash
    ok = p >= spec.threshold and beats_champion and beats_hurdle
    return ok, {
        "paired_psr": p,
        "threshold": spec.threshold,
        "beats_champion": beats_champion,
        "beats_tbill_cash": beats_hurdle,
    }


def _risk_envelope(spec: HypothesisSpec, res: EvalResult) -> dict[str, Any]:
    budget = default_canary_risk_budget(spec)
    if spec.target == "outlook":
        return {"pass": True, "mode": "outlook", "budget": budget}
    marg_dd = float(res.summary.get("marginal_dd", 0.0))
    turn_ratio = float(res.summary.get("turnover_ratio", 1.0))
    dd_ok = marg_dd <= float(budget["max_marginal_dd"]) + 1e-12
    turn_ok = turn_ratio <= float(budget["max_turnover_mult"]) + 1e-12
    # Risk-reduction / fear-layer mutations (fear_kappa / fear_floor) must ALSO clear the 95% CVaR tail-risk
    # criterion — a risk-reduction layer is judged on tail risk, not just Sharpe.
    is_fear_mutation = bool({"fear_kappa", "fear_floor"} & set(spec.mutation))
    tail_cmp = cvar_tail_comparison(res.challenger_excess, res.champion_excess, alpha=0.05)
    cvar_ok = bool(tail_cmp["tail_risk_ok"]) if is_fear_mutation else True
    return {
        "pass": dd_ok and turn_ok and cvar_ok,
        "marginal_dd": marg_dd,
        "max_marginal_dd": budget["max_marginal_dd"],
        "turnover_ratio": turn_ratio,
        "max_turnover_mult": budget["max_turnover_mult"],
        "dd_ok": dd_ok,
        "turnover_ok": turn_ok,
        "cvar_enforced": is_fear_mutation,
        "cvar_ok": cvar_ok,
        "challenger_cvar_95": tail_cmp["challenger_cvar"],
        "champion_cvar_95": tail_cmp["champion_cvar"],
        "cvar_reduction_pct": tail_cmp["cvar_reduction_pct"],
    }


def _age_days(created_ts: str) -> float:
    return (datetime.now(UTC) - datetime.fromisoformat(created_ts)).total_seconds() / 86400.0


def review(
    arch: Archivist,
    data: LabData,
    *,
    engine_trials: int = 0,
    specs: Mapping[str, HypothesisSpec] = SPECS,
    min_days_replay: int = MIN_DAYS_REPLAY,
    min_decisions_replay: int = MIN_DECISIONS_REPLAY,
    min_calls_outlook: int = MIN_CALLS_OUTLOOK,
    wf_folds: int = 4,
    wf_embargo: int = 1,
) -> list[dict[str, Any]]:
    status = latest_status(arch)
    m_trials = global_trial_count(arch, engine_trials)
    # Pre-stitch once across all replay hypotheses in this review pass
    if data.bars and data.stitched is None:
        data = LabData(bars=data.bars, forecasts=data.forecasts, stitched=data.stitched_dataset())

    evaluated: dict[str, tuple[HypothesisSpec, EvalResult, dict[str, Any]]] = {}
    for hyp_id in testing_ids(arch):
        spec = specs.get(hyp_id)
        if spec is None:
            continue
        res = evaluate(spec, data)
        gates: dict[str, Any] = {
            "maturity": {
                "pass": mature(
                    spec,
                    res,
                    min_days_replay=min_days_replay,
                    min_decisions_replay=min_decisions_replay,
                    min_calls_outlook=min_calls_outlook,
                ),
                "n_periods": res.n_periods,
                "trading_days": res.trading_days,
                "n_decisions": res.n_decisions,
                "min_days_required": min_days_replay if spec.target != "outlook" else 0,
                "min_decisions_required": min_decisions_replay if spec.target != "outlook" else min_calls_outlook,
            },
            "trials_M": m_trials,
        }
        if res.stitch_stats:
            gates["stitch"] = {
                "n_stitched_bars": res.stitch_stats.get("n_stitched_bars"),
                "n_hourly_bars": res.stitch_stats.get("n_hourly_bars"),
                "n_roots": res.stitch_stats.get("n_roots"),
                "trading_days": res.stitch_stats.get("trading_days"),
                "n_rolls_stitched": res.stitch_stats.get("n_rolls_stitched"),
                "n_unadjusted_seams_repaired": res.stitch_stats.get("n_unadjusted_seams_repaired"),
            }
        evaluated[hyp_id] = (spec, res, gates)

    pvals = {}
    for hyp_id, (spec, res, gates) in evaluated.items():
        if not gates["maturity"]["pass"]:
            continue
        ok, rep = primary(spec, res)
        gates["primary"] = {"pass": ok, **rep}
        # BH-FDR runs over the WHOLE mature family (including hypotheses that failed the primary gate); testing only
        # the primary-gate survivors made the procedure tautological.
        pvals[hyp_id] = max(0.0, min(1.0, 1.0 - rep["paired_psr"]))
    bh = bh_fdr(pvals, BH_Q) if pvals else {}

    out = []
    for hyp_id, (spec, res, gates) in evaluated.items():
        risk_budget = default_canary_risk_budget(spec)
        rollback_triggers = default_rollback_triggers(spec)
        if not gates["maturity"]["pass"]:
            outcome = "EXTEND"
        elif not gates["primary"]["pass"]:
            outcome = "FALSIFY"
        else:
            gates["bh_fdr"] = {"pass": bool(bh.get(hyp_id)), "q": BH_Q, "p": pvals[hyp_id], "m": len(pvals)}
            wf_rep = walk_forward_psr_dsr(
                res.challenger_excess,
                res.champion_excess,
                keys=res.keys,
                n_trials=m_trials,
                n_folds=wf_folds,
                embargo=wf_embargo,
                psr_threshold=spec.threshold,
                dsr_min=DSR_MIN,
                min_folds_passed=max(1, wf_folds - 1),
                max_marginal_dd=None if spec.target == "outlook" else float(risk_budget["max_marginal_dd"]),
                use_diffs_for_dsr=(spec.target == "outlook"),
                periods=252 * 23 if spec.target == "replay" else 252,
            )
            gates["walk_forward"] = {"pass": wf_rep.passed, **wf_rep.as_dict()}
            series = res.challenger_excess if spec.target == "replay" else res.diffs
            d = deflated_sharpe(series, m_trials)
            gates["dsr"] = {"pass": d["dsr"] >= DSR_MIN and wf_rep.oos_dsr >= DSR_MIN, "oos_dsr": wf_rep.oos_dsr, **d}
            gates["risk_envelope"] = _risk_envelope(spec, res)
            outcome = (
                "PROMOTE"
                if all(gates[g]["pass"] for g in ("bh_fdr", "walk_forward", "dsr", "risk_envelope"))
                else "EXTEND"
            )
        if outcome == "EXTEND" and _age_days(status[hyp_id]["created_ts"]) > spec.max_duration_days:
            outcome = "AMBIGUOUS"
        new_status = {"PROMOTE": "recommended", "FALSIFY": "falsified", "AMBIGUOUS": "ambiguous"}.get(outcome)
        closed = new_status is not None
        record_result(arch, res, "closed" if closed else "running", closed)
        dec_ts = iso(None)
        decision_id = f"dec-{hyp_id}-{dec_ts}"
        arch.append(
            "decisions",
            {
                "decision_id": decision_id,
                "exp_id": f"exp-{hyp_id}",
                "ts": dec_ts,
                "outcome": outcome,
                "gate_report_json": canon(gates),
                "veto_deadline_ts": None,
                "applied_ts": None,
            },
        )
        if new_status:
            set_status(arch, spec, new_status)
        out.append(
            {
                "decision_id": decision_id,
                "hyp_id": hyp_id,
                "spec_hash": spec.spec_hash,
                "target": spec.target,
                "mutation": dict(spec.mutation),
                "outcome": outcome,
                "gates": gates,
                "summary": res.summary,
                "stitch_stats": res.stitch_stats,
                "risk_budget": risk_budget,
                "rollback_triggers": rollback_triggers,
            }
        )
    return out

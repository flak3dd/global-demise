"""⑦ Reviewer (P2) — the statistical gatekeeper. A PROMOTE only marks the hypothesis ``recommended``.

Gates (design §3.7, all must pass, in this order):
1. maturity        — replay: ≥ 60 trading days AND ≥ 200 sizing decisions; outlook: ≥ 30 scored calls.
2. primary (pre-registered) — PSR of the paired challenger−champion series ≥ locked threshold, and the
   challenger must beat BOTH the champion and the ``tbill_cash`` hurdle. Fail ⇒ FALSIFY, never rescued.
3. BH FDR          — Benjamini–Hochberg across all experiments reviewed in the pass (q = 0.10).
4. walk-forward    — paired mean > 0 in ≥ 3 of 4 contiguous sub-windows.
5. deflated Sharpe — DSR ≥ 0.95 with M = global trial counter (Sentinel trials + engine trials).
Outcomes: PROMOTE (→ 'recommended'), EXTEND, FALSIFY (→ 'falsified'), AMBIGUOUS (past max duration).
No veto window or ``applied_ts`` is ever set: there is no Applier.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from .analyst import bh_fdr, deflated_sharpe, psr, skew_kurt, walk_forward_passes
from .archivist import Archivist, canon, iso
from .challenger import EvalResult, LabData, evaluate, record_result, testing_ids
from .conceptualiser import DSR_MIN, SPECS, HypothesisSpec, global_trial_count, latest_status, set_status

MIN_DAYS_REPLAY = 60
MIN_DECISIONS_REPLAY = 200
MIN_CALLS_OUTLOOK = 30
BH_Q = 0.10


def _paired_psr(diffs: list[float]) -> float:
    n = len(diffs)
    if n < 3:
        return 0.0
    m = sum(diffs) / n
    sd = math.sqrt(sum((d - m) ** 2 for d in diffs) / (n - 1))
    if sd <= 1e-15:
        return 1.0 if m > 0 else 0.0
    sk, ku = skew_kurt(diffs)
    return psr(m / sd, n, sk, ku, 0.0)


def mature(spec: HypothesisSpec, res: EvalResult) -> bool:
    if spec.target == "outlook":
        return res.n_periods >= MIN_CALLS_OUTLOOK
    return res.trading_days >= MIN_DAYS_REPLAY and res.n_decisions >= MIN_DECISIONS_REPLAY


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


def _age_days(created_ts: str) -> float:
    return (datetime.now(UTC) - datetime.fromisoformat(created_ts)).total_seconds() / 86400.0


def review(
    arch: Archivist, data: LabData, *, engine_trials: int = 0, specs: Mapping[str, HypothesisSpec] = SPECS
) -> list[dict[str, Any]]:
    status = latest_status(arch)
    m_trials = global_trial_count(arch, engine_trials)
    evaluated: dict[str, tuple[HypothesisSpec, EvalResult, dict[str, Any]]] = {}
    for hyp_id in testing_ids(arch):
        spec = specs.get(hyp_id)
        if spec is None:
            continue
        res = evaluate(spec, data)
        gates: dict[str, Any] = {
            "maturity": {
                "pass": mature(spec, res),
                "n_periods": res.n_periods,
                "trading_days": res.trading_days,
                "n_decisions": res.n_decisions,
            },
            "trials_M": m_trials,
        }
        evaluated[hyp_id] = (spec, res, gates)

    pvals = {}
    for hyp_id, (spec, res, gates) in evaluated.items():
        if not gates["maturity"]["pass"]:
            continue
        ok, rep = primary(spec, res)
        gates["primary"] = {"pass": ok, **rep}
        if ok:
            pvals[hyp_id] = 1.0 - rep["paired_psr"]
    bh = bh_fdr(pvals, BH_Q) if pvals else {}

    out = []
    for hyp_id, (spec, res, gates) in evaluated.items():
        if not gates["maturity"]["pass"]:
            outcome = "EXTEND"
        elif not gates["primary"]["pass"]:
            outcome = "FALSIFY"
        else:
            gates["bh_fdr"] = {"pass": bool(bh.get(hyp_id)), "q": BH_Q, "p": pvals[hyp_id], "m": len(pvals)}
            wf = walk_forward_passes(res.diffs, 4)
            gates["walk_forward"] = {"pass": wf >= 3, "windows_passed": wf}
            series = res.challenger_excess if spec.target == "replay" else res.diffs
            d = deflated_sharpe(series, m_trials)
            gates["dsr"] = {"pass": d["dsr"] >= DSR_MIN, **d}
            outcome = "PROMOTE" if all(gates[g]["pass"] for g in ("bh_fdr", "walk_forward", "dsr")) else "EXTEND"
        if outcome == "EXTEND" and _age_days(status[hyp_id]["created_ts"]) > spec.max_duration_days:
            outcome = "AMBIGUOUS"
        new_status = {"PROMOTE": "recommended", "FALSIFY": "falsified", "AMBIGUOUS": "ambiguous"}.get(outcome)
        closed = new_status is not None
        record_result(arch, res, "closed" if closed else "running", closed)
        arch.append(
            "decisions",
            {
                "decision_id": f"dec-{hyp_id}-{iso(None)}",
                "exp_id": f"exp-{hyp_id}",
                "ts": iso(None),
                "outcome": outcome,
                "gate_report_json": canon(gates),
                "veto_deadline_ts": None,
                "applied_ts": None,
            },
        )
        if new_status:
            set_status(arch, spec, new_status)
        out.append({"hyp_id": hyp_id, "outcome": outcome, "gates": gates, "summary": res.summary})
    return out

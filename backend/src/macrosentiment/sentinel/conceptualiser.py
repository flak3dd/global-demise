"""⑤ Conceptualiser (P2) — turns Analyst findings into PRE-REGISTERED, falsifiable hypotheses.

Pre-registration (hardening #3): before any evaluation, the hypothesis' mutation, primary metric,
threshold, falsification rule and duration are hashed (``spec_hash``) and appended to the global
``trials_registry`` (its autoincrement ``trial_no`` is the research-expenditure counter M that feeds
the deflated Sharpe ratio). The ``hyp_spec_locked`` trigger then refuses any later version of that
hypothesis with a different spec. Anti-churn: a hyp_id is registered at most once (plus one
re-registration after AMBIGUOUS).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .archivist import Archivist, canon, content_hash, iso

PRIMARY_PSR = 0.95  # locked threshold on the paired-difference PSR
DSR_MIN = 0.95


@dataclass(frozen=True)
class HypothesisSpec:
    hyp_id: str
    motivation: str
    target: str  # 'replay' (fractional book) | 'outlook' (ForecastLog)
    mutation: dict[str, Any]
    prior: float
    metric: str
    threshold: float
    falsification: str
    max_duration_days: int = 90
    risk_budget: dict[str, Any] = field(default_factory=lambda: {"mode": "offline_replay", "capital": 0})
    origin: str = "analyst"

    @property
    def success_criteria(self) -> dict[str, Any]:
        return {
            "primary_metric": self.metric,
            "primary_threshold": self.threshold,
            "dsr_min": DSR_MIN,
            "walk_forward_min": 3,
            "bh_q": 0.10,
            "must_beat": ["champion", "tbill_cash"],
        }

    @property
    def spec_hash(self) -> str:
        return content_hash(
            {
                "hyp_id": self.hyp_id,
                "target": self.target,
                "mutation": self.mutation,
                "success": self.success_criteria,
                "falsification": self.falsification,
                "max_duration_days": self.max_duration_days,
            }
        )


# Templates (design §3.5: one mutation each, all evaluable offline; no live parameter is touched).
TEMPLATES: tuple[HypothesisSpec, ...] = (
    HypothesisSpec(
        "H-outlook-lean-shrink-050",
        "outlook calibration: lean may be over-confident",
        "outlook",
        {"p_up_shrink": 0.5},
        0.3,
        "brier_paired_psr",
        PRIMARY_PSR,
        "paired Brier improvement PSR < 0.95 or BSS(vs coin) of challenger <= 0",
    ),
    HypothesisSpec(
        "H-outlook-vol-widen-115",
        "range model under-covers in fear regimes",
        "outlook",
        {"sd_mult": 1.15},
        0.3,
        "nll_paired_psr",
        PRIMARY_PSR,
        "paired Gaussian NLL improvement PSR < 0.95",
    ),
    HypothesisSpec(
        "H-anxiety-mult-080",
        "anxiety regime multiplier 0.65 may starve exposure",
        "replay",
        {"regime_mult": {"anxiety": 0.80}},
        0.2,
        "excess_paired_psr",
        PRIMARY_PSR,
        "paired excess-return PSR < 0.95 or challenger fails to beat tbill_cash",
    ),
    HypothesisSpec(
        "H-fear-kappa-025",
        "fear sizing kappa 0.5 may over-shrink size",
        "replay",
        {"fear_kappa": 0.25},
        0.2,
        "excess_paired_psr",
        PRIMARY_PSR,
        "paired excess-return PSR < 0.95 or challenger fails to beat tbill_cash",
    ),
    HypothesisSpec(
        "H-direction-deadband-015",
        "small |direction| trades may be noise after costs",
        "replay",
        {"deadband": 0.15},
        0.25,
        "excess_paired_psr",
        PRIMARY_PSR,
        "paired excess-return PSR < 0.95 or challenger fails to beat tbill_cash",
    ),
)


def latest_status(arch: Archivist) -> dict[str, dict[str, Any]]:
    rows = arch.query(
        "SELECT h.* FROM hypotheses h JOIN (SELECT hyp_id, MAX(version) v FROM hypotheses GROUP BY hyp_id) m "
        "ON h.hyp_id = m.hyp_id AND h.version = m.v ORDER BY h.id"
    )
    return {r["hyp_id"]: dict(r) for r in rows}


def global_trial_count(arch: Archivist, engine_trials: int = 0) -> int:
    """M = Sentinel's registered trials + the engine's own research-expenditure counter."""
    return int(arch.scalar("SELECT COUNT(*) FROM trials_registry") or 0) + max(0, int(engine_trials))


def register(arch: Archivist, spec: HypothesisSpec, kind: str = "registration") -> int:
    """Append the trial-registry row FIRST (locks metric+threshold), then hypothesis version 1."""
    trial_ids = arch.append(
        "trials_registry",
        {
            "hyp_id": spec.hyp_id,
            "spec_hash": spec.spec_hash,
            "metric": spec.metric,
            "threshold": spec.threshold,
            "kind": kind,
        },
    )
    arch.append("hypotheses", _hyp_row(spec, version=1, status="open", trial_no=trial_ids))
    arch.audit("conceptualiser", "register", {"hyp_id": spec.hyp_id, "spec_hash": spec.spec_hash})
    return trial_ids


def set_status(arch: Archivist, spec: HypothesisSpec, status: str) -> None:
    cur = latest_status(arch).get(spec.hyp_id)
    if cur is None:
        raise KeyError(spec.hyp_id)
    if cur["status"] == status:
        return
    arch.append(
        "hypotheses",
        _hyp_row(
            spec,
            version=int(cur["version"]) + 1,
            status=status,
            trial_no=int(cur["trial_no"]),
            created_ts=cur["created_ts"],
        ),
    )


def _hyp_row(
    spec: HypothesisSpec, *, version: int, status: str, trial_no: int, created_ts: str | None = None
) -> dict[str, Any]:
    return {
        "hyp_id": spec.hyp_id,
        "version": version,
        "created_ts": created_ts or iso(None),
        "motivation": spec.motivation,
        "target": spec.target,
        "mutation_json": canon(spec.mutation),
        "prior": spec.prior,
        "success_criteria_json": canon(spec.success_criteria),
        "falsification": spec.falsification,
        "risk_budget_json": canon(spec.risk_budget),
        "max_duration_days": spec.max_duration_days,
        "status": status,
        "origin": spec.origin,
        "spec_hash": spec.spec_hash,
        "trial_no": trial_no,
    }


def conceptualise(arch: Archivist, templates: tuple[HypothesisSpec, ...] = TEMPLATES) -> list[str]:
    """Register any template not yet registered (anti-churn). Returns newly registered hyp_ids."""
    have = latest_status(arch)
    new = []
    for spec in templates:
        if spec.hyp_id in have:
            continue
        register(arch, spec)
        new.append(spec.hyp_id)
    return new


SPECS = {s.hyp_id: s for s in TEMPLATES}

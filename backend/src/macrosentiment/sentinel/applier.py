"""⑧ Applier (P3) — closed-loop proposal builder, capped risk budgets, canary deployment & auto-rollback.

Separation of powers:
* ``sentinel/readonly.py`` stays strictly GET-only and ``mode=ro``.
* THIS module is the *only* code path in Sentinel permitted to POST to the trading engine, and only
  through the narrow canary endpoints (``/api/canary/apply``, ``/api/canary/rollback``,
  ``/api/canary/promote``), carrying ``X-API-Key`` whenever configured.
* Sentinel can NEVER change pilot equity, disable or reset a LOCKED circuit breaker, place orders,
  or mutate a live book outside a gate-verified, risk-budget-capped canary sleeve.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from macrosentiment.config import PROFILE_BOUNDS

from . import analyst as A
from .archivist import Archivist, canon, iso, utcnow
from .config import SentinelSettings
from .observer import project_state
from .readonly import EngineUnavailable, ReadOnlyViolation

log = logging.getLogger("sentinel.applier")

# Hard non-negotiable ceilings (defense in depth — neither env nor hypothesis can exceed these)
HARD_MAX_CANARY_RISK_SCALE = 0.50
HARD_MAX_SIZE_MULT = 1.50
HARD_MAX_RISK_MULT = 1.50
HARD_MAX_MARGIN_FRAC = 0.50
HARD_MAX_CANARY_DD = 0.05
HARD_MAX_MARGINAL_DD = 0.02
HARD_MAX_TURNOVER_MULT = 2.0

# Sizing parameter bounds for Sentinel replay hypotheses (outside StrategyProfile)
SIZING_PARAM_BOUNDS: dict[str, tuple[float, float]] = {
    "fear_kappa": (0.10, 2.0),
    "fear_floor": (0.20, 0.75),
    "deadband": (0.0, 0.50),
}
REGIME_MULT_BOUNDS: tuple[float, float] = (0.20, 1.0)
VALID_REGIMES = frozenset({"calm", "anxiety", "panic", "euphoria"})


class RiskBudgetViolation(ValueError):
    pass


class CanaryPolicyViolation(RuntimeError):
    pass


class CanaryClient:
    """Narrow HTTP client for Sentinel's gated canary surface ONLY."""

    ALLOWED_GET = ("/api/state", "/api/canary", "/api/sleeves", "/api/health")
    ALLOWED_POST = ("/api/canary/apply", "/api/canary/rollback", "/api/canary/promote")

    def __init__(self, base_url: str, *, api_token: str | None = None, timeout_s: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token
        self.timeout_s = timeout_s

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        hdrs = {"Accept": "application/json"}
        if json_body:
            hdrs["Content-Type"] = "application/json"
        if self.api_token:
            hdrs["X-API-Key"] = self.api_token
        return hdrs

    def _request(self, method: str, path: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if method == "GET":
            if path not in self.ALLOWED_GET:
                raise ReadOnlyViolation(f"GET path not allowlisted: {path}")
            data = None
        elif method == "POST":
            if path not in self.ALLOWED_POST:
                raise CanaryPolicyViolation(f"POST path not allowlisted for Applier: {path}")
            data = json.dumps(payload or {}, default=str).encode("utf-8")
        else:
            raise CanaryPolicyViolation(f"unsupported HTTP verb: {method}")

        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers=self._headers(json_body=(method == "POST")),
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            with contextlib.suppress(OSError):
                detail = exc.read().decode("utf-8")[:240]
            raise EngineUnavailable(f"{method} {path}: HTTP {exc.code} {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise EngineUnavailable(f"{method} {path}: {type(exc).__name__}") from exc

    def state(self) -> dict[str, Any]:
        return self._request("GET", "/api/state")

    def canary_status(self) -> dict[str, Any]:
        return self._request("GET", "/api/canary")

    def sleeves(self) -> dict[str, Any]:
        return self._request("GET", "/api/sleeves")

    def apply_canary(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/canary/apply", payload)

    def rollback_canary(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/canary/rollback", payload)

    def promote_canary(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/canary/promote", payload)


# ---- Risk Budget Clamping & Validation ----------------------------------------------------------


def enforce_risk_budget(
    mutation: Mapping[str, Any],
    risk_budget: Mapping[str, Any],
    *,
    risk_scale_cap: float = HARD_MAX_CANARY_RISK_SCALE,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate and clamp a parameter mutation + risk budget to hard non-negotiable ceilings.

    Returns ``(clamped_mutation, clamped_budget)``; raises :class:`RiskBudgetViolation` on unknown or
    non-finite parameter fields.
    """
    eff_scale_cap = max(0.05, min(HARD_MAX_CANARY_RISK_SCALE, float(risk_scale_cap)))
    budget = {
        "mode": str(risk_budget.get("mode") or "canary_sleeve"),
        "canary_risk_scale": max(0.05, min(eff_scale_cap, float(risk_budget.get("canary_risk_scale", 0.25)))),
        "max_size_mult": max(0.25, min(HARD_MAX_SIZE_MULT, float(risk_budget.get("max_size_mult", 1.25)))),
        "max_risk_mult": max(0.25, min(HARD_MAX_RISK_MULT, float(risk_budget.get("max_risk_mult", 1.25)))),
        "max_margin_frac": max(0.05, min(HARD_MAX_MARGIN_FRAC, float(risk_budget.get("max_margin_frac", 0.45)))),
        "max_canary_dd": max(0.005, min(HARD_MAX_CANARY_DD, float(risk_budget.get("max_canary_dd", 0.03)))),
        "max_marginal_dd": max(0.002, min(HARD_MAX_MARGINAL_DD, float(risk_budget.get("max_marginal_dd", 0.015)))),
        "max_turnover_mult": max(1.0, min(HARD_MAX_TURNOVER_MULT, float(risk_budget.get("max_turnover_mult", 1.50)))),
        "canary_window_days": max(1, int(risk_budget.get("canary_window_days", 14))),
        "canary_max_days": max(1, int(risk_budget.get("canary_max_days", 30))),
        "target_roots": list(risk_budget["target_roots"]) if risk_budget.get("target_roots") else None,
    }
    if budget["canary_max_days"] < budget["canary_window_days"]:
        budget["canary_max_days"] = budget["canary_window_days"]

    clamped: dict[str, Any] = {}
    for k, v in mutation.items():
        if k == "regime_mult":
            if not isinstance(v, Mapping) or not v:
                raise RiskBudgetViolation("regime_mult must be a non-empty mapping")
            rm: dict[str, float] = {}
            for rk, rv in v.items():
                if rk not in VALID_REGIMES:
                    raise RiskBudgetViolation(f"unknown regime in regime_mult: {rk!r}")
                if isinstance(rv, bool) or not isinstance(rv, (int, float)) or not math.isfinite(float(rv)):
                    raise RiskBudgetViolation(f"non-finite regime_mult[{rk!r}]")
                rm[rk] = max(REGIME_MULT_BOUNDS[0], min(REGIME_MULT_BOUNDS[1], float(rv)))
            clamped[k] = rm
        elif k in SIZING_PARAM_BOUNDS:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                raise RiskBudgetViolation(f"non-finite sizing param {k!r}")
            lo, hi = SIZING_PARAM_BOUNDS[k]
            clamped[k] = max(lo, min(hi, float(v)))
        elif k in PROFILE_BOUNDS:
            if v is None:
                if k not in ("min_lot_frac", "hold_frac"):
                    raise RiskBudgetViolation(f"profile field {k!r} cannot be null")
                clamped[k] = None
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                raise RiskBudgetViolation(f"non-finite profile field {k!r}")
            lo, hi = PROFILE_BOUNDS[k]
            val = max(lo, min(hi, float(v)))
            if k == "size_mult":
                val = min(val, budget["max_size_mult"])
            elif k == "risk_mult":
                val = min(val, budget["max_risk_mult"])
            elif k == "max_margin_frac":
                val = min(val, budget["max_margin_frac"])
            clamped[k] = val
        elif k in ("p_up_shrink", "sd_mult"):
            # Outlook advisory parameters (never sent to execution broker)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                raise RiskBudgetViolation(f"non-finite outlook param {k!r}")
            clamped[k] = float(v)
        else:
            raise RiskBudgetViolation(f"unsupported mutation key: {k!r}")

    if not clamped:
        raise RiskBudgetViolation("empty mutation")
    return clamped, budget


# ---- Pure Auto-Rollback Trigger Evaluator -------------------------------------------------------


@dataclass(frozen=True)
class TriggerEvaluation:
    should_rollback: bool
    fired_triggers: list[dict[str, Any]] = field(default_factory=list)
    ready_to_promote: bool = False
    promote_checks: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_rollback_triggers(
    *,
    canary_curve: Sequence[float],
    champion_curve: Sequence[float],
    tbill_curve: Sequence[float] | None,
    breaker_state: str | None,
    initial_breaker_state: str | None,
    data_fault: bool,
    elapsed_days: float,
    triggers: Mapping[str, Any],
    risk_budget: Mapping[str, Any],
    min_canary_obs: int = 20,
    promote_psr_min: float = 0.80,
    periods_per_year: int = A.PERIODS_PER_YEAR,
) -> TriggerEvaluation:
    """Pure, deterministic evaluation of all auto-rollback triggers and promotion readiness."""
    fired: list[dict[str, Any]] = []
    n = min(len(canary_curve), len(champion_curve))
    metrics: dict[str, Any] = {
        "n_obs": n,
        "elapsed_days": round(elapsed_days, 4),
        "breaker_state": breaker_state,
        "data_fault": bool(data_fault),
    }

    # 1. Circuit breaker escalation during canary
    bad_breakers = set(triggers.get("rollback_on_breaker") or ("risk_halved", "halted", "locked"))
    if breaker_state in bad_breakers and breaker_state != initial_breaker_state:
        fired.append(
            {
                "trigger": "breaker_escalation",
                "observed": breaker_state,
                "initial": initial_breaker_state,
            }
        )

    # 2. Data fault during canary
    if triggers.get("rollback_on_data_fault", True) and data_fault:
        fired.append({"trigger": "data_fault", "observed": True})

    # 3. Equity-curve risk & performance triggers
    canary_dd = 0.0
    champ_dd = 0.0
    marginal_dd = 0.0
    canary_tot = 0.0
    champ_tot = 0.0
    vs_champ = 0.0
    vs_tbill: float | None = None
    paired_psr_val = 0.0
    canary_sr: float | None = None
    champ_sr: float | None = None

    if n >= 2:
        c_eq = list(canary_curve[:n])
        k_eq = list(champion_curve[:n])
        canary_dd = A.max_drawdown(c_eq)
        champ_dd = A.max_drawdown(k_eq)
        marginal_dd = canary_dd - champ_dd
        canary_tot = (c_eq[-1] / c_eq[0] - 1.0) if c_eq[0] > 0 else 0.0
        champ_tot = (k_eq[-1] / k_eq[0] - 1.0) if k_eq[0] > 0 else 0.0
        vs_champ = canary_tot - champ_tot

        c_rets = A.returns_from_equity(c_eq)
        k_rets = A.returns_from_equity(k_eq)
        diffs = [a - b for a, b in zip(c_rets, k_rets, strict=True)]
        paired_psr_val = A.paired_psr(diffs)
        canary_sr = A.sharpe(c_rets, periods_per_year)
        champ_sr = A.sharpe(k_rets, periods_per_year)

        if tbill_curve is not None and len(tbill_curve) >= n and tbill_curve[0] > 0:
            tb_tot = tbill_curve[n - 1] / tbill_curve[0] - 1.0
            vs_tbill = canary_tot - tb_tot

        metrics.update(
            {
                "canary_return": canary_tot,
                "champion_return": champ_tot,
                "excess_vs_champion": vs_champ,
                "excess_vs_tbill": vs_tbill,
                "canary_max_dd": canary_dd,
                "champion_max_dd": champ_dd,
                "marginal_dd": marginal_dd,
                "paired_psr": paired_psr_val,
                "canary_sharpe": canary_sr,
                "champion_sharpe": champ_sr,
            }
        )

        # 3a. Absolute canary max drawdown breach
        max_dd_lim = float(triggers.get("max_canary_dd", risk_budget.get("max_canary_dd", 0.03)))
        if canary_dd > max_dd_lim:
            fired.append({"trigger": "max_canary_dd", "observed": canary_dd, "limit": max_dd_lim})

        # 3b. Marginal drawdown breach vs champion
        max_mdd_lim = float(triggers.get("max_marginal_dd", risk_budget.get("max_marginal_dd", 0.015)))
        if marginal_dd > max_mdd_lim:
            fired.append({"trigger": "max_marginal_dd", "observed": marginal_dd, "limit": max_mdd_lim})

        # 3c. Underperformance vs champion breach
        max_under = float(triggers.get("max_underperformance_vs_champion", 0.015))
        if vs_champ < -max_under:
            fired.append({"trigger": "underperformance_vs_champion", "observed": vs_champ, "limit": -max_under})

        # 3d. Sharpe deficit breach (only once enough marks exist)
        min_sh_obs = int(triggers.get("min_obs_for_sharpe", 20))
        max_sh_def = float(triggers.get("max_sharpe_deficit", 0.75))
        if n >= min_sh_obs and canary_sr is not None and champ_sr is not None and (champ_sr - canary_sr) > max_sh_def:
            fired.append(
                {
                    "trigger": "sharpe_deficit",
                    "canary_sharpe": canary_sr,
                    "champion_sharpe": champ_sr,
                    "deficit": champ_sr - canary_sr,
                    "limit": max_sh_def,
                }
            )

        # 3e. CUSUM negative drift on paired (canary - champion) returns
        if triggers.get("rollback_on_cusum", True) and len(diffs) >= 5:
            sd = A._sd(diffs)
            mean_d = A._mean(diffs)
            eff_sd = sd if sd > 1e-12 else (abs(mean_d) if mean_d < -1e-9 else 0.0)
            if eff_sd > 1e-12:
                cu = A.cusum(
                    diffs,
                    k=float(triggers.get("cusum_k", 0.5)),
                    h=float(triggers.get("cusum_h", 5.0)),
                    mean=0.0,
                    sd=eff_sd,
                )
                metrics["cusum_s_neg"] = cu.s_neg
                metrics["cusum_s_pos"] = cu.s_pos
                if cu.s_neg > cu.h:
                    fired.append({"trigger": "cusum_negative_drift", "s_neg": cu.s_neg, "h": cu.h})

    # 4. Canary window promotion readiness
    win_days = float(risk_budget.get("canary_window_days", 14))
    max_days = float(triggers.get("max_duration_days", risk_budget.get("canary_max_days", 30)))
    beats_champ = vs_champ >= 0.0
    beats_tb = True if vs_tbill is None else (vs_tbill > 0.0)
    promote_checks = {
        "window_elapsed": elapsed_days >= win_days,
        "enough_obs": n >= min_canary_obs,
        "no_rollback_triggers": len(fired) == 0,
        "beats_champion": beats_champ,
        "beats_tbill": beats_tb,
        "paired_psr_ok": paired_psr_val >= promote_psr_min,
        "paired_psr": paired_psr_val,
        "promote_psr_min": promote_psr_min,
    }
    promote_keys = (
        "window_elapsed",
        "enough_obs",
        "no_rollback_triggers",
        "beats_champion",
        "beats_tbill",
        "paired_psr_ok",
    )
    ready_to_promote = all(promote_checks[k] for k in promote_keys)

    # 5. Max duration expiry without clearing promotion bar -> auto-rollback
    if not ready_to_promote and elapsed_days >= max_days:
        fired.append({"trigger": "max_duration_expired", "elapsed_days": elapsed_days, "limit": max_days})

    return TriggerEvaluation(
        should_rollback=bool(fired),
        fired_triggers=fired,
        ready_to_promote=ready_to_promote and not fired,
        promote_checks=promote_checks,
        metrics=metrics,
    )


# ---- Applier (Proposals -> Canary Deploy -> Monitor -> Auto-Rollback / Promote) -----------------


class Applier:
    """Closed-loop research-to-canary orchestrator (Sentinel stage ⑧)."""

    def __init__(
        self,
        settings: SentinelSettings,
        archivist: Archivist,
        client: CanaryClient | None = None,
    ) -> None:
        self.s = settings
        self.arch = archivist
        self.client = client or CanaryClient(
            settings.engine_url,
            api_token=settings.api_token,
            timeout_s=settings.http_timeout_s,
        )

    # ---- query helpers (append-only latest state per entity) ----------------------------

    def latest_proposals(self) -> dict[str, dict[str, Any]]:
        rows = self.arch.query(
            "SELECT p.* FROM proposals p JOIN (SELECT proposal_id, MAX(id) i FROM proposals GROUP BY proposal_id) m "
            "ON p.id = m.i ORDER BY p.id"
        )
        return {r["proposal_id"]: dict(r) for r in rows}

    def latest_canaries(self) -> dict[str, dict[str, Any]]:
        rows = self.arch.query(
            "SELECT c.* FROM canary_runs c JOIN (SELECT canary_id, MAX(id) i FROM canary_runs GROUP BY canary_id) m "
            "ON c.id = m.i ORDER BY c.id"
        )
        return {r["canary_id"]: dict(r) for r in rows}

    def active_canary(self) -> dict[str, Any] | None:
        # ``rollback_pending`` = the rollback decision was taken but the engine was unreachable: it stays "active"
        # for bookkeeping so the rollback is retried (never silently forgotten while the sleeve still runs).
        for c in self.latest_canaries().values():
            if c["state"] in ("active", "rollback_pending"):
                return c
        return None

    def _monthly_applies(self, now: datetime) -> int:
        cutoff = iso(now - timedelta(days=30))
        cnt = self.arch.scalar(
            "SELECT COUNT(DISTINCT canary_id) FROM canary_runs WHERE state='active' AND available_ts >= ?",
            (cutoff,),
        )
        return int(cnt or 0)

    def _in_cooldown(self, now: datetime) -> bool:
        if self.s.cooldown_days <= 0:
            return False
        last = self.arch.scalar("SELECT MAX(available_ts) FROM canary_runs WHERE state IN ('active','promoted')")
        if not last:
            return False
        age_days = (now - datetime.fromisoformat(last)).total_seconds() / 86400.0
        return age_days < self.s.cooldown_days

    # ---- step 1: turn PROMOTE decisions into pre-registered proposals -------------------

    def propose_from_decisions(self, decisions: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Create pre-registered parameter update proposals with capped risk budgets & auto-rollback triggers."""
        now = utcnow()
        have_dec_ids = {r["decision_id"] for r in self.arch.query("SELECT DISTINCT decision_id FROM proposals")}
        created: list[dict[str, Any]] = []

        for dec in decisions:
            if dec.get("outcome") != "PROMOTE":
                continue
            dec_id = str(dec["decision_id"])
            if dec_id in have_dec_ids:
                continue
            hyp_id = str(dec["hyp_id"])
            target = str(dec.get("target") or "replay")
            raw_mut = dec.get("mutation") or {}
            raw_rb = dec.get("risk_budget") or {}
            raw_trig = dec.get("rollback_triggers") or {}

            try:
                clamped_mut, clamped_rb = enforce_risk_budget(
                    raw_mut, raw_rb, risk_scale_cap=self.s.canary_risk_scale_cap
                )
            except RiskBudgetViolation as exc:
                log.warning("proposal rejected for %s: %s", hyp_id, exc)
                continue

            # Ensure triggers inherit the clamped risk-budget ceilings
            triggers = dict(raw_trig)
            triggers["max_canary_dd"] = min(float(triggers.get("max_canary_dd", 0.03)), clamped_rb["max_canary_dd"])
            triggers["max_marginal_dd"] = min(
                float(triggers.get("max_marginal_dd", 0.015)), clamped_rb["max_marginal_dd"]
            )
            triggers.setdefault("max_underperformance_vs_champion", 0.015)
            triggers.setdefault("max_sharpe_deficit", 0.75)
            triggers.setdefault("min_obs_for_sharpe", 20)
            triggers.setdefault("rollback_on_breaker", ["risk_halved", "halted", "locked"])
            triggers.setdefault("rollback_on_cusum", True)
            triggers.setdefault("rollback_on_data_fault", True)
            triggers["max_duration_days"] = clamped_rb["canary_max_days"]

            digest = hashlib.sha256(f"{dec_id}:{hyp_id}".encode()).hexdigest()[:8]
            prop_id = f"prop-{digest}"
            veto_dl = iso(now + timedelta(seconds=self.s.veto_window_s))
            status = "veto_pending" if (target == "replay" and self.s.veto_window_s > 0) else "proposed"

            row = {
                "proposal_id": prop_id,
                "decision_id": dec_id,
                "hyp_id": hyp_id,
                "spec_hash": str(dec.get("spec_hash") or ""),
                "target": target,
                "mutation_json": canon(clamped_mut),
                "risk_budget_json": canon(clamped_rb),
                "rollback_triggers_json": canon(triggers),
                "status": status,
                "veto_deadline_ts": veto_dl,
                "gate_report_json": canon(dec.get("gates") or {}),
                "stitch_report_json": canon(dec.get("stitch_stats") or {}),
            }
            self.arch.append("proposals", row, event_ts=now)
            self.arch.audit(
                "applier",
                "propose",
                {
                    "proposal_id": prop_id,
                    "decision_id": dec_id,
                    "hyp_id": hyp_id,
                    "mutation": clamped_mut,
                    "risk_budget": clamped_rb,
                    "rollback_triggers": triggers,
                },
            )
            created.append(
                {
                    "proposal_id": prop_id,
                    "decision_id": dec_id,
                    "hyp_id": hyp_id,
                    "target": target,
                    "status": status,
                    "mutation": clamped_mut,
                    "risk_budget": clamped_rb,
                    "rollback_triggers": triggers,
                    "veto_deadline_ts": veto_dl,
                }
            )
            have_dec_ids.add(dec_id)
        return created

    def veto_proposal(self, proposal_id: str, reason: str = "operator_veto") -> bool:
        """Append a ``vetoed`` status row for a pending proposal before canary deployment."""
        cur = self.latest_proposals().get(proposal_id)
        if cur is None or cur["status"] not in ("proposed", "veto_pending"):
            return False
        now = utcnow()
        self._append_proposal_status(cur, "vetoed", now)
        self.arch.audit("operator", "veto_proposal", {"proposal_id": proposal_id, "reason": reason})
        return True

    def _append_proposal_status(self, cur: Mapping[str, Any], new_status: str, now: datetime) -> None:
        self.arch.append(
            "proposals",
            {
                "proposal_id": cur["proposal_id"],
                "decision_id": cur["decision_id"],
                "hyp_id": cur["hyp_id"],
                "spec_hash": cur["spec_hash"],
                "target": cur["target"],
                "mutation_json": cur["mutation_json"],
                "risk_budget_json": cur["risk_budget_json"],
                "rollback_triggers_json": cur["rollback_triggers_json"],
                "status": new_status,
                "veto_deadline_ts": cur["veto_deadline_ts"],
                "gate_report_json": cur["gate_report_json"],
                "stitch_report_json": cur["stitch_report_json"],
            },
            event_ts=now,
        )

    # ---- step 2: deploy eligible proposal as an isolated canary sleeve ------------------

    def deploy_due_canaries(self) -> dict[str, Any]:
        """Deploy at most one eligible replay proposal into an isolated engine canary sleeve."""
        if not self.s.canary_enabled:
            return {"deployed": None, "reason": "canary_disabled"}
        now = utcnow()
        if self.active_canary() is not None:
            return {"deployed": None, "reason": "canary_already_active"}
        if self._monthly_applies(now) >= self.s.max_promotions_per_month:
            return {"deployed": None, "reason": "monthly_change_budget_exhausted"}
        if self._in_cooldown(now):
            return {"deployed": None, "reason": "cooldown_active"}

        # Pick oldest eligible replay proposal whose veto window has elapsed
        due: dict[str, Any] | None = None
        for p in self.latest_proposals().values():
            if p["target"] != "replay" or p["status"] not in ("proposed", "veto_pending"):
                continue
            dl = p.get("veto_deadline_ts")
            if dl and datetime.fromisoformat(dl) > now:
                continue
            due = p
            break
        if due is None:
            return {"deployed": None, "reason": "no_due_proposals"}

        try:
            snap_before = project_state(self.client.state())
        except EngineUnavailable as exc:
            return {"deployed": None, "reason": f"engine_unavailable:{exc}"}

        eng_status = (snap_before.get("engine") or {}).get("status")
        brk_state = (snap_before.get("breaker") or {}).get("state")
        if eng_status == "killed" or brk_state == "locked":
            return {"deployed": None, "reason": f"engine_safety_block:{eng_status}/{brk_state}"}

        mutation = json.loads(due["mutation_json"])
        risk_budget = json.loads(due["risk_budget_json"])
        triggers = json.loads(due["rollback_triggers_json"])
        mutation, risk_budget = enforce_risk_budget(
            mutation, risk_budget, risk_scale_cap=self.s.canary_risk_scale_cap
        )

        canary_id = hashlib.sha256(f"{due['proposal_id']}:{iso(now)}".encode()).hexdigest()[:8]
        sleeve_id = f"canary_{canary_id}"
        api_call = {
            "canary_id": canary_id,
            "proposal_id": due["proposal_id"],
            "decision_id": due["decision_id"],
            "hyp_id": due["hyp_id"],
            "spec_hash": due["spec_hash"],
            "mutation": mutation,
            "risk_budget": risk_budget,
            "rollback_triggers": triggers,
        }
        try:
            resp = self.client.apply_canary(api_call)
        except EngineUnavailable as exc:
            return {"deployed": None, "reason": f"apply_failed:{exc}"}

        try:
            snap_after = project_state(self.client.state())
        except EngineUnavailable:
            snap_after = {"apply_response": resp}

        sleeve_id = str(resp.get("sleeve_id") or sleeve_id)
        self._append_proposal_status(due, "canary_active", now)
        self.arch.append(
            "canary_runs",
            {
                "canary_id": canary_id,
                "proposal_id": due["proposal_id"],
                "decision_id": due["decision_id"],
                "hyp_id": due["hyp_id"],
                "sleeve_id": sleeve_id,
                "state": "active",
                "api_call_json": canon(api_call),
                "snapshot_before_json": canon(snap_before),
                "snapshot_after_json": canon(snap_after),
                "risk_budget_json": canon(risk_budget),
                "rollback_triggers_json": canon(triggers),
                "metrics_json": canon({"initial_breaker": brk_state}),
                "rollback_reason": None,
            },
            event_ts=now,
        )
        if self.arch.allow_mutations:
            self.arch.append(
                "mutations",
                {
                    "mutation_id": f"mut-{canary_id}-apply",
                    "decision_id": due["decision_id"],
                    "ts": iso(now),
                    "api_call_json": canon({"endpoint": "/api/canary/apply", **api_call}),
                    "snapshot_before_json": canon(snap_before),
                    "snapshot_after_json": canon(snap_after),
                    "canary": 1,
                    "rollback_state": "armed",
                },
                event_ts=now,
            )
        self.arch.audit(
            "applier",
            "canary_deployed",
            {"canary_id": canary_id, "proposal_id": due["proposal_id"], "sleeve_id": sleeve_id},
        )
        return {
            "deployed": canary_id,
            "sleeve_id": sleeve_id,
            "proposal_id": due["proposal_id"],
            "hyp_id": due["hyp_id"],
        }

    # ---- step 3: monitor active canary & execute auto-rollback or promotion -------------

    def _canary_curves(self, sleeve_id: str, since_ts: str) -> tuple[list[float], list[float], list[float] | None]:
        """Aligned equity marks for ``sleeve_id``, ``full_v32`` champion, and ``tbill_cash`` since canary start."""
        c_eq, k_eq, tb_eq, _ts = self._canary_curves_with_ts(sleeve_id, since_ts)
        return c_eq, k_eq, tb_eq

    def _canary_curves_with_ts(
        self, sleeve_id: str, since_ts: str
    ) -> tuple[list[float], list[float], list[float] | None, list[str]]:
        """Like :meth:`_canary_curves` but also returns the mark timestamps (for cadence-aware annualisation)."""
        rows = self.arch.query(
            "SELECT event_ts, book, equity FROM equity_marks "
            "WHERE available_ts >= ? AND book IN (?, 'full_v32', 'tbill_cash') ORDER BY event_ts, id",
            (since_ts, sleeve_id),
        )
        by_ts: dict[str, dict[str, float]] = {}
        for r in rows:
            by_ts.setdefault(r["event_ts"], {})[r["book"]] = float(r["equity"])
        ts = [t for t in sorted(by_ts) if sleeve_id in by_ts[t] and "full_v32" in by_ts[t]]
        c_eq = [by_ts[t][sleeve_id] for t in ts]
        k_eq = [by_ts[t]["full_v32"] for t in ts]
        tb_eq = [by_ts[t]["tbill_cash"] for t in ts] if ts and all("tbill_cash" in by_ts[t] for t in ts) else None
        return c_eq, k_eq, tb_eq, ts

    @staticmethod
    def _annualisation(
        c_eq: list[float],
        k_eq: list[float],
        tb_eq: list[float] | None,
        ts: list[str],
        min_obs: int,
    ) -> tuple[list[float], list[float], list[float] | None, int]:
        """Resample multi-day intraday marks to one mark per UTC date (252/yr); otherwise infer periods/year."""
        if len(ts) < 2:
            return c_eq, k_eq, tb_eq, A.PERIODS_PER_YEAR
        parsed = [datetime.fromisoformat(t) for t in ts]
        days = [p.date() for p in parsed]
        if len(set(days)) >= max(min_obs, 5):
            keep = [i for i in range(len(parsed)) if i == len(parsed) - 1 or days[i + 1] != days[i]]
            return (
                [c_eq[i] for i in keep],
                [k_eq[i] for i in keep],
                [tb_eq[i] for i in keep] if tb_eq is not None else None,
                A.PERIODS_PER_YEAR,
            )
        gaps = sorted((b - a).total_seconds() for a, b in zip(parsed[:-1], parsed[1:], strict=True) if b > a)
        if not gaps:
            return c_eq, k_eq, tb_eq, A.PERIODS_PER_YEAR
        dt_s = gaps[len(gaps) // 2]
        if dt_s >= 43200.0:
            return c_eq, k_eq, tb_eq, A.PERIODS_PER_YEAR
        per_year = int(round(252.0 * 86400.0 / max(dt_s, 1.0)))
        return c_eq, k_eq, tb_eq, max(A.PERIODS_PER_YEAR, min(A.PERIODS_PER_YEAR * 276, per_year))

    def monitor_active_canary(self) -> dict[str, Any]:
        """Evaluate auto-rollback triggers & promotion criteria for the currently active canary."""
        if not self.s.canary_enabled:
            return {"active": None, "action": "disabled"}
        cur = self.active_canary()
        if cur is None:
            return {"active": None, "action": "idle"}

        now = utcnow()
        started_ts = cur["available_ts"]
        elapsed_days = max(0.0, (now - datetime.fromisoformat(started_ts)).total_seconds() / 86400.0)
        sleeve_id = cur["sleeve_id"]
        triggers = json.loads(cur["rollback_triggers_json"])
        risk_budget = json.loads(cur["risk_budget_json"])
        init_metrics = json.loads(cur["metrics_json"] or "{}")
        init_breaker = init_metrics.get("initial_breaker")

        # Retry a rollback that could not reach the engine on the previous tick (never deploy over it).
        if cur["state"] == "rollback_pending":
            rb = self._execute_rollback(
                cur,
                reason=str(cur.get("rollback_reason") or "retry_rollback"),
                trigger="auto_rollback_retry",
                details={"retry": True},
                now=now,
            )
            if rb.get("rolled_back"):
                return {"active": cur["canary_id"], "action": "rolled_back", "triggers": [], **rb}
            return {"active": cur["canary_id"], "action": "rollback_pending", **rb}

        # Pull latest telemetry (breaker + data_fault). An engine that is DOWN is a data fault by itself.
        tel = self.arch.query("SELECT engine_up, breaker_state, state_json FROM telemetry ORDER BY id DESC LIMIT 1")
        brk_state = tel[0]["breaker_state"] if tel else None
        data_fault = False
        if tel:
            if int(tel[0]["engine_up"] or 0) == 0:
                data_fault = True
            else:
                try:
                    data_fault = bool((json.loads(tel[0]["state_json"]).get("engine") or {}).get("data_fault"))
                except (TypeError, ValueError):
                    data_fault = False

        c_eq, k_eq, tb_eq, mark_ts = self._canary_curves_with_ts(sleeve_id, started_ts)
        c_eq, k_eq, tb_eq, per_year = self._annualisation(c_eq, k_eq, tb_eq, mark_ts, self.s.canary_min_obs)
        ev = evaluate_rollback_triggers(
            canary_curve=c_eq,
            champion_curve=k_eq,
            tbill_curve=tb_eq,
            breaker_state=brk_state,
            initial_breaker_state=init_breaker,
            data_fault=data_fault,
            elapsed_days=elapsed_days,
            triggers=triggers,
            risk_budget=risk_budget,
            min_canary_obs=self.s.canary_min_obs,
            promote_psr_min=self.s.canary_promote_psr,
            periods_per_year=per_year,
        )

        if ev.should_rollback:
            reason = "; ".join(str(t["trigger"]) for t in ev.fired_triggers)
            rb = self._execute_rollback(cur, reason=reason, trigger="auto_rollback", details=ev.as_dict(), now=now)
            return {"active": cur["canary_id"], "action": "rolled_back", "triggers": ev.fired_triggers, **rb}

        if ev.ready_to_promote:
            pr = self._execute_promote(cur, details=ev.as_dict(), now=now)
            return {"active": cur["canary_id"], "action": "promoted", **pr}

        return {
            "active": cur["canary_id"],
            "sleeve_id": sleeve_id,
            "action": "monitoring",
            "metrics": ev.metrics,
            "promote_checks": ev.promote_checks,
        }

    def rollback_active(self, reason: str = "operator_rollback", trigger: str = "manual_rollback") -> dict[str, Any]:
        """One-command rollback of the currently active canary."""
        cur = self.active_canary()
        if cur is None:
            return {"rolled_back": False, "reason": "no_active_canary"}
        return self._execute_rollback(cur, reason=reason, trigger=trigger, details={"manual": True}, now=utcnow())

    def _execute_rollback(
        self,
        cur: Mapping[str, Any],
        *,
        reason: str,
        trigger: str,
        details: Mapping[str, Any],
        now: datetime,
    ) -> dict[str, Any]:
        canary_id = str(cur["canary_id"])
        api_call = {"canary_id": canary_id, "reason": reason, "trigger": trigger, "details": dict(details)}
        snap_before: dict[str, Any] = {}
        snap_after: dict[str, Any] = {}
        with contextlib.suppress(EngineUnavailable):
            snap_before = project_state(self.client.state())
        engine_ok = True
        err_msg: str | None = None
        try:
            resp = self.client.rollback_canary(api_call)
            snap_after = {"rollback_response": resp}
            with contextlib.suppress(EngineUnavailable):
                snap_after = project_state(self.client.state())
        except EngineUnavailable as exc:
            engine_ok = False
            err_msg = str(exc)
            log.error("canary rollback API call failed (%s): %s", canary_id, exc)

        prop = self.latest_proposals().get(cur["proposal_id"])
        if prop is not None:
            self._append_proposal_status(prop, "rolled_back" if engine_ok else "rollback_pending", now)
        self.arch.append(
            "canary_runs",
            {
                "canary_id": canary_id,
                "proposal_id": cur["proposal_id"],
                "decision_id": cur["decision_id"],
                "hyp_id": cur["hyp_id"],
                "sleeve_id": cur["sleeve_id"],
                "state": "rolled_back" if engine_ok else "rollback_pending",
                "api_call_json": canon(api_call),
                "snapshot_before_json": canon(snap_before),
                "snapshot_after_json": canon(snap_after),
                "risk_budget_json": cur["risk_budget_json"],
                "rollback_triggers_json": cur["rollback_triggers_json"],
                "metrics_json": canon(details),
                "rollback_reason": reason,
            },
            event_ts=now,
        )
        if self.arch.allow_mutations:
            self.arch.append(
                "mutations",
                {
                    "mutation_id": f"mut-{canary_id}-rollback",
                    "decision_id": cur["decision_id"],
                    "ts": iso(now),
                    "api_call_json": canon({"endpoint": "/api/canary/rollback", **api_call}),
                    "snapshot_before_json": canon(snap_before),
                    "snapshot_after_json": canon(snap_after),
                    "canary": 1,
                    "rollback_state": "rolled_back" if engine_ok else "rollback_failed",
                },
                event_ts=now,
            )
        self.arch.append(
            "interrupts",
            {"kind": "canary_rollback", "severity": "high", "source": f"{canary_id}:{reason}"[:80]},
            event_ts=now,
        )
        self.arch.audit("applier", "canary_rolled_back", {"canary_id": canary_id, "reason": reason, "ok": engine_ok})
        return {
            "rolled_back": bool(engine_ok),
            "rollback_pending": not engine_ok,
            "canary_id": canary_id,
            "reason": reason,
            "engine_ok": engine_ok,
            "error": err_msg,
        }

    def _execute_promote(
        self,
        cur: Mapping[str, Any],
        *,
        details: Mapping[str, Any],
        now: datetime,
    ) -> dict[str, Any]:
        canary_id = str(cur["canary_id"])
        api_call = {
            "canary_id": canary_id,
            "decision_id": cur["decision_id"],
            "rationale": f"canary cleared window and statistical checks for {cur['hyp_id']}",
            "apply_to_live": bool(self.s.auto_promote_live),
        }
        snap_before: dict[str, Any] = {}
        snap_after: dict[str, Any] = {}
        try:
            snap_before = project_state(self.client.state())
            resp = self.client.promote_canary(api_call)
            snap_after = {"promote_response": resp}
            with contextlib.suppress(EngineUnavailable):
                snap_after = project_state(self.client.state())
        except EngineUnavailable as exc:
            log.warning("canary promote API call failed (%s): %s", canary_id, exc)
            return {"promoted": False, "canary_id": canary_id, "error": str(exc)}

        prop = self.latest_proposals().get(cur["proposal_id"])
        if prop is not None:
            self._append_proposal_status(prop, "promoted", now)
        self.arch.append(
            "canary_runs",
            {
                "canary_id": canary_id,
                "proposal_id": cur["proposal_id"],
                "decision_id": cur["decision_id"],
                "hyp_id": cur["hyp_id"],
                "sleeve_id": cur["sleeve_id"],
                "state": "promoted",
                "api_call_json": canon(api_call),
                "snapshot_before_json": canon(snap_before),
                "snapshot_after_json": canon(snap_after),
                "risk_budget_json": cur["risk_budget_json"],
                "rollback_triggers_json": cur["rollback_triggers_json"],
                "metrics_json": canon(details),
                "rollback_reason": None,
            },
            event_ts=now,
        )
        if self.arch.allow_mutations:
            self.arch.append(
                "mutations",
                {
                    "mutation_id": f"mut-{canary_id}-promote",
                    "decision_id": cur["decision_id"],
                    "ts": iso(now),
                    "api_call_json": canon({"endpoint": "/api/canary/promote", **api_call}),
                    "snapshot_before_json": canon(snap_before),
                    "snapshot_after_json": canon(snap_after),
                    "canary": 0,
                    "rollback_state": "promoted",
                },
                event_ts=now,
            )
        self.arch.audit(
            "applier",
            "canary_promoted",
            {"canary_id": canary_id, "apply_to_live": bool(self.s.auto_promote_live)},
        )
        return {"promoted": True, "canary_id": canary_id, "apply_to_live": bool(self.s.auto_promote_live)}

    def tick(self) -> dict[str, Any]:
        """Monitor any active canary first (auto-rollback takes priority), then deploy due canaries."""
        mon = self.monitor_active_canary()
        if mon.get("action") in ("idle", "rolled_back", "promoted"):
            dep = self.deploy_due_canaries()
        else:
            dep = {"deployed": None}
        return {"monitor": mon, "deploy": dep}

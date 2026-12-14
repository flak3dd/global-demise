"""Staged live capital limits: non-scalable pilot ceilings stricter than research bounds.

Live capital deployment begins at Stage 1 (capped micro pilot) and CANNOT auto-scale up.
Advancing to Stage 2 or Stage 3 requires an explicit signed review approval file verifying
the reviewer, date, approved maximum stage, and evidence hash.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class PilotStageLimits:
    stage: int
    name: str
    max_effective_equity_usd: float | None  # Non-scalable capital cap for sizing (None = uncapped)
    max_contracts_per_root: int | None
    max_total_open_contracts: int | None
    allowed_roots: tuple[str, ...] | None  # None = all 8 universe roots permitted
    max_gross_leverage: float
    max_daily_loss_stop: float  # Stricter than research 2.0%
    max_hwm_lock_dd: float  # Stricter than research 10.0%
    name_cap_frac: float  # Stricter than §7.2 20%
    sector_cap_frac: float  # Stricter than §7.2 40%
    allow_live_orders: bool
    # What this stage is (and is NOT) designed to validate. Surfaced in /api/pilot, burn-in reports and docs so
    # nobody can mistake an infrastructure test for evidence about strategy performance.
    # Infrastructure-only escape hatch (Stage 1): when whole-lot rounding floors the target to 0, still allow ONE
    # micro contract if its disaster-stop risk is <= this fraction of sizing equity AND the gap / margin caps allow it.
    # Without it a $25k account can never route a single order under balanced (0.6% risk, 4 ATR stops) and the
    # burn-in could not validate the live order path. Must stay below ``max_hwm_lock_dd``.
    infra_one_lot_max_stop_risk_frac: float | None = None
    purpose: str = ""
    validates: tuple[str, ...] = ()
    does_not_validate: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


_INFRA_VALIDATES: tuple[str, ...] = (
    "order_routing_and_order_states",
    "partial_fill_reject_cancel_handling",
    "crash_restart_recovery",
    "position_cash_margin_fee_reconciliation",
    "drop_copy_and_audit_integrity",
    "kill_switch_latency_under_live_network",
    "shadow_to_broker_parity",
    "clock_feed_and_rate_limit_controls",
)
_INFRA_DOES_NOT_VALIDATE: tuple[str, ...] = (
    "strategy_alpha_or_excess_sharpe",
    "eight_commodity_diversification",
    "H5_carry_vs_H6_trend_blend",
    "copper_HG_edge_from_whole_lot_backtest",
    "live_slippage_realism (paper fills are optimistic)",
)


PILOT_STAGES: dict[int, PilotStageLimits] = {
    0: PilotStageLimits(
        stage=0,
        name="STAGE_0_SHADOW_PARITY",
        max_effective_equity_usd=25_000.0,
        max_contracts_per_root=1,
        max_total_open_contracts=2,
        allowed_roots=("CL", "GC"),
        max_gross_leverage=1.0,
        max_daily_loss_stop=0.01,
        max_hwm_lock_dd=0.04,
        name_cap_frac=0.15,
        sector_cap_frac=0.30,
        allow_live_orders=False,  # Shadow parity only — zero live routing
        purpose="INFRASTRUCTURE_ONLY: shadow parity against a broker paper account; no live orders",
        validates=_INFRA_VALIDATES,
        does_not_validate=_INFRA_DOES_NOT_VALIDATE,
    ),
    1: PilotStageLimits(
        stage=1,
        name="STAGE_1_MICRO_PILOT",
        max_effective_equity_usd=25_000.0,  # Hard non-scalable cap even if broker account holds > $25k
        max_contracts_per_root=1,
        max_total_open_contracts=2,
        allowed_roots=("CL", "GC"),  # Micro-listed Gold (MGC) + Crude (MCL) pilot only
        max_gross_leverage=1.0,
        max_daily_loss_stop=0.01,  # 1.0% daily stop (2x stricter than research 2.0%)
        max_hwm_lock_dd=0.04,  # 4.0% HWM lock (2.5x stricter than research 10.0%)
        name_cap_frac=0.15,  # 15% single-name risk (vs 20% research)
        sector_cap_frac=0.30,  # 30% sector risk (vs 40% research)
        allow_live_orders=True,
        infra_one_lot_max_stop_risk_frac=0.035,  # < max_hwm_lock_dd (4.0%)
        # CL/GC with a 2-lot total cap cannot also hold HG at 1 lot/root, and HG is the only root with positive
        # whole-lot backtest P&L. Stage 1 is therefore deliberately an infrastructure test, NOT an alpha test.
        # Adding MHG requires a reviewed change to the lot cap and risk limits (signed StageReviewApproval).
        purpose="INFRASTRUCTURE_ONLY: validates the live order path and control plane on CL/GC micros; "
        "not a strategy-performance or diversification test",
        validates=_INFRA_VALIDATES,
        does_not_validate=_INFRA_DOES_NOT_VALIDATE,
    ),
    2: PilotStageLimits(
        stage=2,
        name="STAGE_2_LIMITED_LIVE",
        max_effective_equity_usd=100_000.0,
        max_contracts_per_root=2,
        max_total_open_contracts=6,
        allowed_roots=("CL", "GC", "SI", "HG"),  # Micro-listed metals + crude
        max_gross_leverage=2.0,
        max_daily_loss_stop=0.015,
        max_hwm_lock_dd=0.06,
        name_cap_frac=0.18,
        sector_cap_frac=0.35,
        allow_live_orders=True,
        purpose="LIMITED_LIVE: first stage able to hold the metals/copper exposure; requires signed review",
    ),
    3: PilotStageLimits(
        stage=3,
        name="STAGE_3_PRODUCTION",
        max_effective_equity_usd=None,
        max_contracts_per_root=None,
        max_total_open_contracts=None,
        allowed_roots=None,
        max_gross_leverage=3.0,
        max_daily_loss_stop=0.02,
        max_hwm_lock_dd=0.10,
        name_cap_frac=0.20,
        sector_cap_frac=0.40,
        allow_live_orders=True,
        purpose="PRODUCTION: full research limits; requires signed review",
    ),
}


_EVIDENCE_HASH_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")


@dataclass(frozen=True)
class StageReviewApproval:
    max_stage_approved: int
    reviewer: str
    review_date: str
    evidence_hash: str
    notes: str = ""
    signature: str = ""  # optional HMAC-SHA256 over the canonical payload (enforced when a secret is configured)

    def canonical_payload_bytes(self) -> bytes:
        payload = {
            "max_stage_approved": int(self.max_stage_approved),
            "reviewer": self.reviewer,
            "review_date": self.review_date,
            "evidence_hash": self.evidence_hash,
            "notes": self.notes,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def sign(self, secret: bytes) -> StageReviewApproval:
        sig = hmac.new(secret, self.canonical_payload_bytes(), hashlib.sha256).hexdigest()
        return replace(self, signature=sig)

    def verify(self, secret: bytes) -> bool:
        if not self.signature:
            return False
        expected = hmac.new(secret, self.canonical_payload_bytes(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, self.signature)

    @classmethod
    def load(cls, path: Path, *, secret: bytes | None = None) -> StageReviewApproval | None:
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        if not raw.get("reviewer") or not raw.get("review_date") or not raw.get("evidence_hash"):
            return None
        try:
            stage = int(raw.get("max_stage_approved", 1))
        except (TypeError, ValueError):
            return None
        obj = cls(
            max_stage_approved=stage,
            reviewer=str(raw["reviewer"]),
            review_date=str(raw["review_date"]),
            evidence_hash=str(raw["evidence_hash"]),
            notes=str(raw.get("notes", "")),
            signature=str(raw.get("signature", "")),
        )
        eff_secret = secret
        if eff_secret is None:
            env = os.environ.get("MSA_STAGE_APPROVAL_SECRET", "")
            eff_secret = env.encode("utf-8") if env else None
        if eff_secret is not None and (not _EVIDENCE_HASH_RE.match(obj.evidence_hash) or not obj.verify(eff_secret)):
            return None
        return obj

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")


def resolve_pilot_limits(
    requested_stage: int,
    *,
    approval: StageReviewApproval | None = None,
) -> tuple[PilotStageLimits, list[str]]:
    """Enforce explicit review gate before lifting staged pilot bounds above Stage 1."""
    notes: list[str] = []
    stage = max(0, min(3, int(requested_stage)))
    if stage > 1:
        if approval is None:
            notes.append(f"Requested Stage {stage} denied: missing signed stage review approval; clamped to Stage 1")
            stage = 1
        elif approval.max_stage_approved < stage:
            notes.append(
                f"Requested Stage {stage} exceeds approved stage {approval.max_stage_approved} "
                f"(reviewer={approval.reviewer}); clamped to Stage {approval.max_stage_approved}"
            )
            stage = max(0, min(3, approval.max_stage_approved))
    return PILOT_STAGES[stage], notes


def apply_staged_pilot_cap(
    *,
    limits: PilotStageLimits,
    root: str,
    cur_qty: float,
    proposed_qty: float,
    other_open_contracts: float,
    price: float,
    point_value: float,
    other_notional_usd: float,
    equity: float,
) -> tuple[float, str | None]:
    """Clamp a proposed target quantity strictly inside ``limits`` (reductions toward 0 always allowed)."""
    # Risk-reducing moves toward 0 are never blocked by pilot entry ceilings.
    if abs(proposed_qty) <= abs(cur_qty) and (proposed_qty == 0 or (proposed_qty > 0) == (cur_qty > 0)):
        return proposed_qty, None

    if not limits.allow_live_orders:
        return cur_qty, f"pilot_{limits.name.lower()}_shadow_only"

    if limits.allowed_roots is not None and root not in limits.allowed_roots:
        return (cur_qty if abs(cur_qty) < abs(proposed_qty) else 0.0), f"pilot_root_restricted({limits.name})"

    sgn = 1.0 if proposed_qty > 0 else -1.0
    capped_abs = abs(proposed_qty)
    reason: str | None = None

    if limits.max_contracts_per_root is not None and capped_abs > limits.max_contracts_per_root:
        capped_abs = float(limits.max_contracts_per_root)
        reason = f"pilot_max_contracts_per_root({limits.max_contracts_per_root})"

    if limits.max_total_open_contracts is not None:
        headroom = max(0.0, float(limits.max_total_open_contracts) - abs(other_open_contracts))
        if capped_abs > headroom:
            capped_abs = math.floor(headroom)
            reason = f"pilot_max_total_contracts({limits.max_total_open_contracts})"

    eff_eq = min(equity, limits.max_effective_equity_usd) if limits.max_effective_equity_usd is not None else equity
    max_gross = max(0.0, eff_eq * limits.max_gross_leverage - other_notional_usd)
    if price > 0.0 and point_value > 0.0 and capped_abs * price * point_value > max_gross:
        by_gross = math.floor(max_gross / (price * point_value))
        if by_gross < capped_abs:
            capped_abs = float(max(0, by_gross))
            reason = f"pilot_gross_cap({limits.max_gross_leverage:g}x)"

    # Never flip or increase past cur_qty if the cap clamped below cur_qty on an attempted add
    out = sgn * capped_abs if capped_abs > 0 else 0.0
    if reason is not None and abs(out) < abs(cur_qty) and (cur_qty > 0) == (proposed_qty > 0):
        return cur_qty, reason
    return out, reason

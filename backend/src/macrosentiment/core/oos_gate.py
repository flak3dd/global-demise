"""Out-of-sample excess-Sharpe promotion gate for live capital trading (spec §10–§11).

Enforces that the direction book (``H5+H6``) and tactical narrative sleeve (``H3``) each clear
strictly positive annualised excess Sharpe over T-bills out-of-sample before ``mode="live"``
trading or hypothesis activation is permitted. Paper mode (``mode="paper"``) is never blocked and
surfaces the gate verdict read-only in ``StateSnapshot.engine.oos_gate`` and ``GET /api/oos-gate``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import subprocess
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from macrosentiment.config import RESEARCH_ONLY_PROFILES

DEFAULT_MIN_OOS_DAYS = 252
DEFAULT_MIN_H3_TRADES = 10
DEFAULT_MIN_EXCESS_SHARPE = 0.0
MIN_CARRY_COVERAGE_PCT = 80.0
DEFAULT_MAX_GATE_AGE_DAYS = 90
_IBKR_PAPER_ACCT_RE = re.compile(r"^(DU|DF)[0-9A-Z]{5,12}$")
_REPO_ROOT = Path(__file__).resolve().parents[4]


def current_code_commit() -> str | None:
    """Latest git commit touching ``backend/src`` (plus ``-dirty`` if uncommitted code edits exist)."""
    try:
        res = subprocess.run(
            ["git", "-C", str(_REPO_ROOT), "log", "-n", "1", "--format=%h", "--", "backend/src"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        sha = res.stdout.strip() if res.returncode == 0 else ""
        if not sha:
            return None
        st = subprocess.run(
            ["git", "-C", str(_REPO_ROOT), "status", "--porcelain", "--", "backend/src"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if st.returncode == 0 and st.stdout.strip():
            return f"{sha}-dirty"
        return sha
    except (OSError, subprocess.SubprocessError):
        return None


class OOSGateKeyError(RuntimeError):
    """Raised when a configured OOS gate signing-key file is unreadable or empty (fail closed)."""


def is_ibkr_paper_account(account_id: str) -> bool:
    """True when ``account_id`` matches Interactive Brokers paper-account prefixes (``DU*`` / ``DF*``)."""
    return bool(_IBKR_PAPER_ACCT_RE.fullmatch((account_id or "").strip().upper()))


def resolve_oos_gate_signing_key() -> bytes | None:
    """Resolve optional HMAC-SHA256 signing key for ``oos_gate.json`` from file or env.

    Fails closed (raises :class:`OOSGateKeyError`) when a ``*_SIGNING_KEY_FILE`` env var is set
    but unreadable or empty, matching ``BARCHART_API_KEY_FILE`` semantics.
    """
    for file_env in ("MSA_OOS_GATE_SIGNING_KEY_FILE", "MSA_BURNIN_SIGNING_KEY_FILE"):
        p = (os.environ.get(file_env) or "").strip()
        if p:
            try:
                raw = Path(p).expanduser().read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise OOSGateKeyError(f"{file_env} is not readable ({type(exc).__name__})") from None
            if not raw:
                raise OOSGateKeyError(f"{file_env} is empty")
            return raw.encode("utf-8")
    for val_env in ("MSA_OOS_GATE_SIGNING_KEY", "MSA_BURNIN_SIGNING_KEY"):
        raw = (os.environ.get(val_env) or "").strip()
        if raw:
            return raw.encode("utf-8")
    return None


@dataclass(frozen=True)
class ComponentVerdict:
    component: str
    passed: bool
    excess_sharpe_vs_tbill: float
    excess_return_pct: float
    oos_days: int
    trades: int
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ComponentVerdict:
        return cls(
            component=str(data["component"]),
            passed=bool(data["passed"]),
            excess_sharpe_vs_tbill=float(data.get("excess_sharpe_vs_tbill", 0.0)),
            excess_return_pct=float(data.get("excess_return_pct", 0.0)),
            oos_days=int(data.get("oos_days", 0)),
            trades=int(data.get("trades", 0)),
            reason=str(data.get("reason", "")),
        )


@dataclass(frozen=True)
class OOSGateReport:
    generated_at: str
    dataset: str
    oos_window: str
    oos_days: int
    strategy_profile: str
    anxiety_mult: float
    portfolio_excess_sharpe: float
    portfolio_return_pct: float
    tbill_return_pct: float
    vs_tbill_pct: float
    fear_ablation_pct: float
    max_dd_pct: float
    components: dict[str, ComponentVerdict] = field(default_factory=dict)
    approved_for_live: bool = False
    blockers: list[str] = field(default_factory=list)
    h5_carry_active: bool = True
    h5_carry_active_pct: float = 100.0
    effective_direction_label: str = "H5+H6"
    cvar_95_pct: float | None = None
    fear_cvar_reduction_pct: float | None = None
    signal_suite_passed: bool | None = None  # frozen 13-check Signal/LOMO verdict (None = suite not run)
    pooled_psr: float | None = None
    active_roots_traded: int | None = None
    lomo_drop_top1_exsh: float | None = None
    code_commit: str | None = None
    config_hash: str | None = None
    integrity_sha256: str | None = None
    hmac_sha256: str | None = None
    signature_mode: str | None = None

    def _canonical_payload_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "dataset": self.dataset,
            "oos_window": self.oos_window,
            "oos_days": self.oos_days,
            "strategy_profile": self.strategy_profile,
            "anxiety_mult": self.anxiety_mult,
            "portfolio_excess_sharpe": self.portfolio_excess_sharpe,
            "portfolio_return_pct": self.portfolio_return_pct,
            "tbill_return_pct": self.tbill_return_pct,
            "vs_tbill_pct": self.vs_tbill_pct,
            "fear_ablation_pct": self.fear_ablation_pct,
            "max_dd_pct": self.max_dd_pct,
            "h5_carry_active": self.h5_carry_active,
            "h5_carry_active_pct": self.h5_carry_active_pct,
            "effective_direction_label": self.effective_direction_label,
            "cvar_95_pct": self.cvar_95_pct,
            "fear_cvar_reduction_pct": self.fear_cvar_reduction_pct,
            "signal_suite_passed": self.signal_suite_passed,
            "pooled_psr": self.pooled_psr,
            "active_roots_traded": self.active_roots_traded,
            "lomo_drop_top1_exsh": self.lomo_drop_top1_exsh,
            "code_commit": self.code_commit,
            "config_hash": self.config_hash,
            "components": {k: v.as_dict() for k, v in self.components.items()},
            "approved_for_live": self.approved_for_live,
            "blockers": list(self.blockers),
        }

    def canonical_bytes(self) -> bytes:
        return json.dumps(self._canonical_payload_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")

    def compute_integrity_sha256(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()

    def verify_integrity(
        self,
        *,
        signing_key: bytes | None = None,
        require_hmac: bool = False,
        max_age_days: int = DEFAULT_MAX_GATE_AGE_DAYS,
        now: datetime | None = None,
    ) -> list[str]:
        """Verify canonical SHA-256 digest, optional HMAC-SHA256 signature, and freshness."""
        issues: list[str] = []
        expected_digest = self.compute_integrity_sha256()
        if not self.integrity_sha256 or not hmac.compare_digest(self.integrity_sha256, expected_digest):
            issues.append("OOS gate artifact failed integrity_sha256 verification (missing or tampered)")
        if signing_key is not None:
            expected_hmac = hmac.new(signing_key, self.canonical_bytes(), hashlib.sha256).hexdigest()
            if not self.hmac_sha256 or not hmac.compare_digest(self.hmac_sha256, expected_hmac):
                issues.append("OOS gate artifact failed HMAC-SHA256 signature verification")
        elif require_hmac:
            issues.append("OOS gate artifact requires HMAC-SHA256 signature, but no signing key is configured")
        if max_age_days > 0:
            try:
                ts = datetime.fromisoformat(self.generated_at.replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
                ref_now = now or datetime.now(UTC)
                if (ref_now - ts) > timedelta(days=max_age_days):
                    issues.append(f"OOS gate artifact expired (older than {max_age_days} days)")
            except (ValueError, TypeError):
                issues.append("OOS gate artifact has invalid generated_at timestamp")
        return issues

    def as_dict(self) -> dict[str, Any]:
        d = self._canonical_payload_dict()
        d["integrity_sha256"] = self.integrity_sha256
        d["hmac_sha256"] = self.hmac_sha256
        d["signature_mode"] = self.signature_mode
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OOSGateReport:
        comps = {
            k: ComponentVerdict.from_dict(v)
            for k, v in (data.get("components") or {}).items()
            if isinstance(v, dict)
        }
        carry_active = bool(data.get("h5_carry_active", True))
        return cls(
            generated_at=str(data.get("generated_at", "")),
            dataset=str(data.get("dataset", "")),
            oos_window=str(data.get("oos_window", "")),
            oos_days=int(data.get("oos_days", 0)),
            strategy_profile=str(data.get("strategy_profile", "balanced")),
            anxiety_mult=float(data.get("anxiety_mult", 0.90)),
            portfolio_excess_sharpe=float(data.get("portfolio_excess_sharpe", 0.0)),
            portfolio_return_pct=float(data.get("portfolio_return_pct", 0.0)),
            tbill_return_pct=float(data.get("tbill_return_pct", 0.0)),
            vs_tbill_pct=float(data.get("vs_tbill_pct", 0.0)),
            fear_ablation_pct=float(data.get("fear_ablation_pct", 0.0)),
            max_dd_pct=float(data.get("max_dd_pct", 0.0)),
            components=comps,
            approved_for_live=bool(data.get("approved_for_live", False)),
            blockers=[str(b) for b in (data.get("blockers") or [])],
            h5_carry_active=carry_active,
            h5_carry_active_pct=float(data.get("h5_carry_active_pct", 100.0 if carry_active else 0.0)),
            effective_direction_label=str(
                data.get("effective_direction_label")
                or ("H5+H6" if carry_active else "H6-only (H5 carry inactive)")
            ),
            cvar_95_pct=(float(data["cvar_95_pct"]) if data.get("cvar_95_pct") is not None else None),
            fear_cvar_reduction_pct=(
                float(data["fear_cvar_reduction_pct"]) if data.get("fear_cvar_reduction_pct") is not None else None
            ),
            signal_suite_passed=(
                bool(data["signal_suite_passed"]) if data.get("signal_suite_passed") is not None else None
            ),
            pooled_psr=(float(data["pooled_psr"]) if data.get("pooled_psr") is not None else None),
            active_roots_traded=(
                int(data["active_roots_traded"]) if data.get("active_roots_traded") is not None else None
            ),
            lomo_drop_top1_exsh=(
                float(data["lomo_drop_top1_exsh"]) if data.get("lomo_drop_top1_exsh") is not None else None
            ),
            code_commit=(str(data["code_commit"]) if data.get("code_commit") is not None else None),
            config_hash=(str(data["config_hash"]) if data.get("config_hash") is not None else None),
            integrity_sha256=(str(data["integrity_sha256"]) if data.get("integrity_sha256") is not None else None),
            hmac_sha256=(str(data["hmac_sha256"]) if data.get("hmac_sha256") is not None else None),
            signature_mode=(str(data["signature_mode"]) if data.get("signature_mode") is not None else None),
        )

    def save(self, path: Path, *, signing_key: bytes | None = None) -> OOSGateReport:
        key = signing_key if signing_key is not None else resolve_oos_gate_signing_key()
        digest = self.compute_integrity_sha256()
        sig = hmac.new(key, self.canonical_bytes(), hashlib.sha256).hexdigest() if key else None
        signed = replace(
            self,
            integrity_sha256=digest,
            hmac_sha256=sig,
            signature_mode="hmac_sha256" if sig else "digest_only_unsigned",
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(signed.as_dict(), indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
        return signed

    @classmethod
    def load(cls, path: Path) -> OOSGateReport | None:
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        return cls.from_dict(raw)


def evaluate_oos_gate(
    *,
    dataset: str,
    oos_window: str,
    oos_days: int,
    strategy_profile: str,
    anxiety_mult: float,
    portfolio_excess_sharpe: float,
    portfolio_return_pct: float,
    tbill_return_pct: float,
    fear_ablation_pct: float,
    max_dd_pct: float,
    h56_excess_sharpe: float,
    h56_excess_return_pct: float,
    h56_trades: int,
    h3_excess_sharpe: float,
    h3_excess_return_pct: float,
    h3_trades: int,
    min_oos_days: int = DEFAULT_MIN_OOS_DAYS,
    min_h3_trades: int = DEFAULT_MIN_H3_TRADES,
    min_excess_sharpe: float = DEFAULT_MIN_EXCESS_SHARPE,
    h5_carry_active: bool = True,
    h5_carry_active_pct: float = 100.0,
    cvar_95_pct: float | None = None,
    fear_cvar_reduction_pct: float | None = None,
    signal_suite_passed: bool | None = None,
    pooled_psr: float | None = None,
    active_roots_traded: int | None = None,
    lomo_drop_top1_exsh: float | None = None,
    code_commit: str | None = None,
    config_hash: str | None = None,
) -> OOSGateReport:
    """Build an auditable OOS gate verdict for the direction book and ``H3`` against T-bill cash."""
    vs_tbill = round(portfolio_return_pct - tbill_return_pct, 2)
    blockers: list[str] = []
    dir_label = "H5+H6" if h5_carry_active else f"H6-only (H5 carry inactive: {h5_carry_active_pct:.1f}% coverage)"

    if strategy_profile.lower() in RESEARCH_ONLY_PROFILES:
        blockers.append(
            f"Strategy profile '{strategy_profile}' is research-only (negative OOS Sharpe / excessive churn) "
            "and blocked from live capital"
        )

    days_ok = oos_days >= min_oos_days
    if not days_ok:
        blockers.append(f"OOS window too short: {oos_days} sessions < required {min_oos_days}")

    h56_finite = math.isfinite(h56_excess_sharpe)
    h56_ok = days_ok and h56_finite and h56_excess_sharpe > min_excess_sharpe and h56_excess_return_pct > 0.0
    if h56_ok:
        h56_reason = (
            f"PASS ({dir_label}): excess Sharpe {h56_excess_sharpe:+.2f} > {min_excess_sharpe:g} "
            f"({h56_excess_return_pct:+.2f}% vs T-bills, {h56_trades} trades)"
        )
    else:
        h56_reason = (
            f"FAIL ({dir_label}): excess Sharpe {h56_excess_sharpe:+.2f} (need > {min_excess_sharpe:g}) "
            f"or excess return {h56_excess_return_pct:+.2f}% <= 0 over {oos_days} OOS sessions"
        )
        blockers.append(f"{dir_label} direction book failed OOS gate ({h56_reason})")

    h3_finite = math.isfinite(h3_excess_sharpe)
    h3_enough_trades = h3_trades >= min_h3_trades
    h3_ok = (
        days_ok
        and h3_enough_trades
        and h3_finite
        and h3_excess_sharpe > min_excess_sharpe
        and h3_excess_return_pct > 0.0
    )
    if h3_ok:
        h3_reason = (
            f"PASS: excess Sharpe {h3_excess_sharpe:+.2f} > {min_excess_sharpe:g} "
            f"({h3_excess_return_pct:+.2f}% vs T-bills, {h3_trades} trades)"
        )
    elif not h3_enough_trades:
        h3_reason = f"UNPROVEN: {h3_trades} OOS trades < required minimum {min_h3_trades} (must stay disabled in live)"
    else:
        h3_reason = (
            f"FAIL: excess Sharpe {h3_excess_sharpe:+.2f} (need > {min_excess_sharpe:g}), "
            f"excess return {h3_excess_return_pct:+.2f}% ({h3_trades} trades)"
        )

    port_ok = (
        days_ok
        and math.isfinite(portfolio_excess_sharpe)
        and portfolio_excess_sharpe > min_excess_sharpe
        and vs_tbill > 0.0
    )
    if not port_ok:
        blockers.append(
            f"Portfolio excess Sharpe {portfolio_excess_sharpe:+.2f} / vs T-bill {vs_tbill:+.2f}% "
            f"failed > {min_excess_sharpe:g}"
        )

    components = {
        "H5+H6": ComponentVerdict(
            component="H5+H6",
            passed=h56_ok,
            excess_sharpe_vs_tbill=round(h56_excess_sharpe, 3),
            excess_return_pct=round(h56_excess_return_pct, 2),
            oos_days=oos_days,
            trades=h56_trades,
            reason=h56_reason,
        ),
        "H3": ComponentVerdict(
            component="H3",
            passed=h3_ok,
            excess_sharpe_vs_tbill=round(h3_excess_sharpe, 3),
            excess_return_pct=round(h3_excess_return_pct, 2),
            oos_days=oos_days,
            trades=h3_trades,
            reason=h3_reason,
        ),
    }

    # Live trading requires the portfolio AND core direction book to clear OOS excess Sharpe > 0
    # and prohibits research-only profiles (`active`). H3 is checked individually when enabled.
    approved = port_ok and h56_ok and (strategy_profile.lower() not in RESEARCH_ONLY_PROFILES)
    # An H6-only free-data pass is NOT a promotion: live capital needs the carry leg actually exercised.
    if not h5_carry_active:
        blockers.append(
            f"H5 carry inactive ({h5_carry_active_pct:.1f}% < {MIN_CARRY_COVERAGE_PCT:g}% F1/F2/F3 curve coverage); "
            "a licensed individual-contract archive is required before live promotion"
        )
        approved = False
    if signal_suite_passed is False:
        blockers.append("Frozen 13-check Signal/LOMO validation suite did not pass")
        approved = False
    elif signal_suite_passed is not True:
        blockers.append("Frozen 13-check Signal/LOMO validation suite has not been run (signal_suite_passed=None)")
        approved = False
    rep = OOSGateReport(
        generated_at=datetime.now(UTC).isoformat(),
        dataset=dataset,
        oos_window=oos_window,
        oos_days=oos_days,
        strategy_profile=strategy_profile,
        anxiety_mult=round(anxiety_mult, 3),
        portfolio_excess_sharpe=round(portfolio_excess_sharpe, 3),
        portfolio_return_pct=round(portfolio_return_pct, 2),
        tbill_return_pct=round(tbill_return_pct, 2),
        vs_tbill_pct=vs_tbill,
        fear_ablation_pct=round(fear_ablation_pct, 2),
        max_dd_pct=round(max_dd_pct, 2),
        components=components,
        approved_for_live=approved,
        blockers=blockers,
        h5_carry_active=bool(h5_carry_active),
        h5_carry_active_pct=round(float(h5_carry_active_pct), 1),
        effective_direction_label=dir_label,
        cvar_95_pct=(round(float(cvar_95_pct), 4) if cvar_95_pct is not None else None),
        fear_cvar_reduction_pct=(
            round(float(fear_cvar_reduction_pct), 4) if fear_cvar_reduction_pct is not None else None
        ),
        signal_suite_passed=signal_suite_passed,
        pooled_psr=(round(float(pooled_psr), 4) if pooled_psr is not None else None),
        active_roots_traded=active_roots_traded,
        lomo_drop_top1_exsh=(round(float(lomo_drop_top1_exsh), 4) if lomo_drop_top1_exsh is not None else None),
        code_commit=code_commit,
        config_hash=config_hash,
    )
    return replace(rep, integrity_sha256=rep.compute_integrity_sha256(), signature_mode="digest_only_unsigned")


def check_live_trading_allowed(
    report: OOSGateReport | None,
    *,
    enabled_hypotheses: set[str] | frozenset[str],
    gate_path: Path | None = None,
    strategy_profile: str | None = None,
    pre_event_trim_enabled: bool = True,
    signing_key: bytes | None = None,
    require_hmac: bool = False,
    max_age_days: int = DEFAULT_MAX_GATE_AGE_DAYS,
    expected_code_commit: str | None = None,
    expected_config_hash: str | None = None,
) -> tuple[bool, list[str]]:
    """Verify whether live capital execution is allowed for the currently enabled hypotheses."""
    if report is None:
        loc = f" at {gate_path}" if gate_path else ""
        return False, [
            f"OOS promotion gate missing{loc}; run `uv run python -m macrosentiment.backtest --write-gate` "
            "and confirm H5+H6 / H3 clear positive excess Sharpe over T-bills before enabling live trading"
        ]

    reasons: list[str] = list(report.blockers)
    try:
        key = signing_key if signing_key is not None else resolve_oos_gate_signing_key()
    except OOSGateKeyError as exc:
        if str(exc) not in reasons:
            reasons.append(str(exc))
        key = None
    for issue in report.verify_integrity(signing_key=key, require_hmac=require_hmac, max_age_days=max_age_days):
        if issue not in reasons:
            reasons.append(issue)
    if expected_code_commit is not None and (not report.code_commit or report.code_commit != expected_code_commit):
        msg = (
            f"OOS gate code_commit mismatch (gate={report.code_commit!r}, "
            f"current={expected_code_commit!r}); regenerate oos_gate.json on current code"
        )
        if msg not in reasons:
            reasons.append(msg)
    if expected_config_hash is not None and (not report.config_hash or report.config_hash != expected_config_hash):
        msg = (
            f"OOS gate config_hash mismatch (gate={report.config_hash!r}, "
            f"current={expected_config_hash!r}); regenerate oos_gate.json on current config"
        )
        if msg not in reasons:
            reasons.append(msg)
    if report.signal_suite_passed is False:
        msg = "Frozen 13-check Signal/LOMO validation suite did not pass"
        if msg not in reasons:
            reasons.append(msg)
    elif report.signal_suite_passed is not True:
        msg = "Frozen 13-check Signal/LOMO validation suite has not been run (signal_suite_passed=None)"
        if msg not in reasons:
            reasons.append(msg)
    if strategy_profile and strategy_profile.lower() in RESEARCH_ONLY_PROFILES:
        msg = (
            f"Profile '{strategy_profile}' is research-only (negative OOS Sharpe / excessive churn) "
            "and blocked from live capital"
        )
        if msg not in reasons:
            reasons.append(msg)
    if not pre_event_trim_enabled:
        msg = "Pre-event existing-position trim (MSA_PRE_EVENT_TRIM) must be enabled before live capital"
        if msg not in reasons:
            reasons.append(msg)
    h56_active = bool({"H5", "H6"} & set(enabled_hypotheses))
    h3_active = "H3" in enabled_hypotheses

    if h56_active:
        v56 = report.components.get("H5+H6")
        if v56 is None or not v56.passed:
            msg = f"H5+H6 blocked for live: {v56.reason if v56 else 'missing component verdict'}"
            if msg not in reasons:
                reasons.append(msg)
    if h3_active:
        v3 = report.components.get("H3")
        if v3 is None or not v3.passed:
            msg = f"H3 blocked for live: {v3.reason if v3 else 'missing component verdict'}"
            if msg not in reasons:
                reasons.append(msg)
    if not report.approved_for_live and not reasons:
        reasons.append("OOS gate report is not approved for live trading")

    return (len(reasons) == 0), reasons

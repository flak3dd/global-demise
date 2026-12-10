"""Out-of-sample excess-Sharpe promotion gate for live capital trading (spec §10–§11).

Enforces that the direction book (``H5+H6``) and tactical narrative sleeve (``H3``) each clear
strictly positive annualised excess Sharpe over T-bills out-of-sample before ``mode="live"``
trading or hypothesis activation is permitted. Paper mode (``mode="paper"``) is never blocked and
surfaces the gate verdict read-only in ``StateSnapshot.engine.oos_gate`` and ``GET /api/oos-gate``.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_MIN_OOS_DAYS = 252
DEFAULT_MIN_H3_TRADES = 10
DEFAULT_MIN_EXCESS_SHARPE = 0.0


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

    def as_dict(self) -> dict[str, Any]:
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
            "components": {k: v.as_dict() for k, v in self.components.items()},
            "approved_for_live": self.approved_for_live,
            "blockers": list(self.blockers),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OOSGateReport:
        comps = {
            k: ComponentVerdict.from_dict(v)
            for k, v in (data.get("components") or {}).items()
            if isinstance(v, dict)
        }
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
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.as_dict(), indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)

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
) -> OOSGateReport:
    """Build an auditable OOS gate verdict for ``H5+H6`` and ``H3`` against T-bill cash."""
    vs_tbill = round(portfolio_return_pct - tbill_return_pct, 2)
    blockers: list[str] = []

    days_ok = oos_days >= min_oos_days
    if not days_ok:
        blockers.append(f"OOS window too short: {oos_days} sessions < required {min_oos_days}")

    h56_finite = math.isfinite(h56_excess_sharpe)
    h56_ok = days_ok and h56_finite and h56_excess_sharpe > min_excess_sharpe and h56_excess_return_pct > 0.0
    if h56_ok:
        h56_reason = (
            f"PASS: excess Sharpe {h56_excess_sharpe:+.2f} > {min_excess_sharpe:g} "
            f"({h56_excess_return_pct:+.2f}% vs T-bills, {h56_trades} trades)"
        )
    else:
        h56_reason = (
            f"FAIL: excess Sharpe {h56_excess_sharpe:+.2f} (need > {min_excess_sharpe:g}) "
            f"or excess return {h56_excess_return_pct:+.2f}% <= 0 over {oos_days} OOS sessions"
        )
        blockers.append(f"H5+H6 direction book failed OOS gate ({h56_reason})")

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

    # Live trading requires the portfolio AND core H5+H6 book to clear OOS excess Sharpe > 0;
    # H3 is checked individually when enabled (see check_live_trading_allowed).
    approved = port_ok and h56_ok
    return OOSGateReport(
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
    )


def check_live_trading_allowed(
    report: OOSGateReport | None,
    *,
    enabled_hypotheses: set[str] | frozenset[str],
    gate_path: Path | None = None,
) -> tuple[bool, list[str]]:
    """Verify whether live capital execution is allowed for the currently enabled hypotheses."""
    if report is None:
        loc = f" at {gate_path}" if gate_path else ""
        return False, [
            f"OOS promotion gate missing{loc}; run `uv run python -m macrosentiment.backtest --write-gate` "
            "and confirm H5+H6 / H3 clear positive excess Sharpe over T-bills before enabling live trading"
        ]

    reasons: list[str] = list(report.blockers)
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

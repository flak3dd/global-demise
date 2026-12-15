"""Declarative Strategy Manifest, hard-bounds validator, and sandboxed AST rule compiler.

This module defines the public authoring boundary between external/non-core strategy authors and
the immutable MacroSentiment Alpha core engine:

* Authors edit a versioned YAML/JSON :class:`StrategyManifest` (universe, signal weights, fear/world-risk
  shaping, bounded risk envelope, and declarative tactical predicates) without reading or modifying
  ``engine.py``, ``broker/``, or ``core/risk.py``.
* Every manifest is strictly validated (``extra="forbid"``) and clamped inside hard non-overridable
  ceilings. Circuit breakers, concentration caps (20% name / 40% sector), PIT data guards, Panama roll
  stitching, sentiment/edge/OOS gates, and broker execution are **immutable** inside the core engine.
* Predicate expressions (``when:`` / ``custom_filter:``) are compiled via a strictly whitelisted Python
  AST evaluator (no ``eval``/``exec``, no imports, no dunders, no power/shift DoS operators, no attribute
  chains beyond read-only namespaces, static symbol verification at compile time).
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from macrosentiment.config import DEFAULT_FEAR_KAPPA, RESEARCH_ONLY_PROFILES, STRATEGY_PROFILES, StrategyProfile
from macrosentiment.core.commodity import ALL_35_ROOTS, SPECS, UNIVERSE_ORDER
from macrosentiment.core.features import CommodityFeatures
from macrosentiment.core.risk import REGIME_MULTIPLIER
from macrosentiment.core.signals import (
    Action,
    Candidate,
    NarrativeClusterSummary,
    SignalContext,
    post_shock_hold,
)

STRATEGY_SCHEMA_VERSION = "msa.strategy.v1"
MAX_MANIFEST_BYTES = 65_536  # 64 KiB cap guards against YAML/JSON payload bombs
MAX_PREDICATE_CHARS = 512
MAX_AST_NODES = 64
MAX_AST_DEPTH = 10
MAX_LITERAL_SEQ_LEN = 16
MAX_TACTICAL_RULES = 8

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,47}$")
_RULE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,31}$")
_VALID_REGIMES = ("calm", "anxiety", "euphoria", "panic")

# Hard non-overridable public authoring ceilings (defense in depth — stricter than internal debug sliders).
HARD_BOUNDS: dict[str, tuple[float, float]] = {
    "size_mult": (0.25, 1.75),
    "risk_mult": (0.25, 1.75),
    "rebalance_band": (0.0, 0.50),
    "entry_threshold": (0.0, 0.50),
    "deadband": (0.0, 0.50),
    "h3_min_urgency": (0.50, 1.00),
    "dir_k_stop": (1.50, 8.00),
    "tactical_horizon_mult": (0.25, 4.00),
    "tactical_k_stop_mult": (0.50, 3.00),
    "tactical_target_r": (1.00, 5.00),
    "trail_atr_mult": (0.75, 5.00),
    "trim_frac": (0.0, 0.25),
    "trim_max_cum": (0.0, 0.40),
    "max_margin_frac": (0.05, 0.70),
    "tactical_reserve_frac": (0.0, 0.25),
    "max_gap_loss_frac": (0.005, 0.035),
    "tactical_risk_cap_mult": (0.25, 1.75),
    "min_lot_frac": (0.0, 1.00),
    "hold_frac": (0.0, 5.00),
    "fear_kappa": (0.10, 2.00),
    "fear_floor": (0.20, 0.75),
    "regime_mult": (0.20, 1.00),
    "conflict_weight": (0.0, 0.30),
    "adverse_cut_mult": (0.25, 1.00),
    "relief_decay_mult": (0.25, 1.00),
    "tactical_risk_frac": (0.0005, 0.0050),
}

# Engine-owned controls that declarative manifests can NEVER override or disable.
IMMUTABLE_ENGINE_GUARDS: tuple[str, ...] = (
    "circuit_breaker (daily 2% stop, 20d 3%/5% DD, 10% HWM permanent lock)",
    "concentration_cap (<=20% single-commodity, <=40% single-sector open stop risk)",
    "gross_notional_leverage_cap (<=3x CME / <=5x CFD + 2.0x CFD MCO buffer)",
    "pit_data_causality (strict t-1 rolling statistics, Fri 15:30 ET + 5m COT, Panama rolls)",
    "pre_trade_gates (sentiment freshness, edge-vs-cost friction suppression, OOS live gate)",
    "live_config_lock & sentinel_canary_rollback (edits route to isolated shadow sleeves)",
)

# Publicly documented read-only Feature Dictionary available inside ``when`` / ``custom_filter`` predicates.
FEATURE_DICTIONARY: dict[str, dict[str, str]] = {
    "root": {"type": "str", "description": "Futures root code (e.g. CL, NG, GC, ES, 6E, ZN across ALL_35_ROOTS)."},
    "sector": {
        "type": "str",
        "description": "Market sector (energy, metals, grains, livestock, softs, equities, fx, rates).",
    },
    "regime": {"type": "str", "description": "Current regime state: calm, anxiety, euphoria, or panic."},
    "direction": {"type": "float", "description": "Manifest-weighted direction score D_c in [-1, 1]."},
    "carry": {"type": "float", "description": "H5 seasonally adjusted roll-yield component in [-1, 1]."},
    "trend": {"type": "float", "description": "H6 multi-horizon TSMOM component in [-1, 1]."},
    "z_carry": {"type": "float", "description": "Seasonally adjusted roll-yield z-score."},
    "roll_yield_sa": {"type": "float", "description": "Seasonally adjusted annualized F1-F3 roll yield."},
    "f_raw": {"type": "float", "description": "Unsmoothed composite Fear z-score F (incl. conflict ΔF)."},
    "f_tilde": {"type": "float", "description": "15-minute EWMA smoothed composite Fear F̃."},
    "f_slow": {"type": "float", "description": "Slow implied-vol/skew Fear channel."},
    "f_fast": {"type": "float", "description": "Fast intraday RV/impulse/news Fear channel."},
    "f_vel": {"type": "float", "description": "Fear velocity (z-units per hour) from fast channel."},
    "g_tilde": {"type": "float", "description": "Smoothed composite Greed/crowding index G̃."},
    "stretch": {"type": "float", "description": "Price stretch (panama_close - EMA50) / ATR20."},
    "news_shock": {"type": "float", "description": "Current decayed intraday news shock level."},
    "conflict_df": {"type": "float", "description": "Point-in-time conflict channel ΔF contribution."},
    "iv30_pct": {"type": "float", "description": "30-day implied vol (or causal RV stand-in) in %."},
    "vol_fc_ann": {"type": "float", "description": "Blended annualized volatility forecast (decimal)."},
    "cot_pct_rank": {"type": "float", "description": "PIT COT managed-money net %OI rank in [0, 1] (0.5 if absent)."},
    "d_ry_5d_z": {"type": "float", "description": "5-session change in seasonally adjusted roll yield z-score."},
    "ret_5d_z": {"type": "float", "description": "5-session vol-normalized held return z-score."},
    "structural_stress": {"type": "bool", "description": "True when any physical/macro stress flag is raised."},
    "curve_not_breaking": {"type": "bool", "description": "True when roll yield & F1-F2 spread are off lows."},
    "in_roll_window": {"type": "bool", "description": "True inside [roll_date - 1bd, roll_date + 1bd]."},
    "event_blackout": {"type": "bool", "description": "True inside Tier-A scheduled release blackout window."},
    "credit_stress": {"type": "bool", "description": "True when an active non-retracted credit-stress cluster exists."},
    "direction_position": {"type": "float", "description": "Signed direction-book contracts held for this root."},
    "panic_h1_eligible": {"type": "bool", "description": "True when PanicKind is DEMAND_COLLAPSE/MACRO_LIQUIDATION."},
    # Dotted namespace: cluster.* (populated during tactical rule evaluation; neutral defaults in direction filter)
    "cluster.present": {"type": "bool", "description": "True when evaluating a live narrative cluster."},
    "cluster.channel": {"type": "str", "description": "Narrative channel (GEOPOLITICAL, SUPPLY_DISRUPTION, ...)."},
    "cluster.urgency": {"type": "float", "description": "Cluster urgency in [0, 1]."},
    "cluster.side": {"type": "int", "description": "Cluster price direction for this root in {-1, 0, +1}."},
    "cluster.tier1": {"type": "bool", "description": "True when corroborated by a Tier-1 institutional source."},
    "cluster.explicit_match": {"type": "bool", "description": "True when a nation or commodity keyword matched."},
    "cluster.exposure": {"type": "float", "description": "Max exposure weight in [0, 1] for this root."},
    "cluster.age_hours": {"type": "float", "description": "Hours elapsed since cluster first_ts."},
    "cluster.retracted": {"type": "bool", "description": "True if cluster was retracted."},
    "cluster.rumor_only": {"type": "bool", "description": "True if cluster has only unconfirmed rumor headlines."},
    # Dotted namespace: world_risk.*
    "world_risk.active": {"type": "bool", "description": "True when a geopolitical shock window is active."},
    "world_risk.side": {"type": "int", "description": "Dominant geopolitical shock direction in {-1, 0, +1}."},
    "world_risk.tier1": {"type": "bool", "description": "True if the active shock includes a Tier-1 source."},
    "world_risk.exposure": {"type": "float", "description": "Dominant geopolitical exposure weight in [0, 1]."},
    "world_risk.pressure": {"type": "float", "description": "Current CFR conflict pressure P_fear in [0, 1]."},
    "world_risk.pressure_delta": {"type": "float", "description": "Excess CFR pressure above trailing 30d baseline."},
    "world_risk.age_days": {"type": "float", "description": "Days since latest geopolitical escalation (999 if none)."},
}

_FLAT_SYMBOLS: frozenset[str] = frozenset(k for k in FEATURE_DICTIONARY if "." not in k)
_NAMESPACE_FIELDS: dict[str, frozenset[str]] = {
    "cluster": frozenset(k.split(".", 1)[1] for k in FEATURE_DICTIONARY if k.startswith("cluster.")),
    "world_risk": frozenset(k.split(".", 1)[1] for k in FEATURE_DICTIONARY if k.startswith("world_risk.")),
}


class StrategySpecError(ValueError):
    """Raised when a declarative strategy manifest or predicate violates schema, bounds, or sandbox rules."""


# ---- Sandboxed AST Predicate Compiler -----------------------------------------------------------


def _clamp_fn(val: float, lo: float, hi: float) -> float:
    v = float(val)
    if not math.isfinite(v):
        return float(lo)
    return max(float(lo), min(float(hi), v))


def _safe_abs(val: float) -> float:
    return abs(float(val))


def _safe_min(*args: float) -> float:
    if len(args) < 2 or len(args) > 4:
        raise StrategySpecError("min() requires 2 to 4 arguments")
    return min(float(a) for a in args)


def _safe_max(*args: float) -> float:
    if len(args) < 2 or len(args) > 4:
        raise StrategySpecError("max() requires 2 to 4 arguments")
    return max(float(a) for a in args)


_ALLOWED_FUNCS: dict[str, Any] = {
    "abs": _safe_abs,
    "min": _safe_min,
    "max": _safe_max,
    "clamp": _clamp_fn,
}

_ALLOWED_FUNC_ARITY: dict[str, tuple[int, int]] = {
    "abs": (1, 1),
    "min": (2, 4),
    "max": (2, 4),
    "clamp": (3, 3),
}

_ALLOWED_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div)
_ALLOWED_UNARYOPS = (ast.Not, ast.UAdd, ast.USub)
_ALLOWED_CMPOPS = (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn)


def _validate_ast(node: ast.AST, depth: int = 0) -> int:
    """Strictly validate an AST subtree; returns total node count or raises StrategySpecError."""
    if depth > MAX_AST_DEPTH:
        raise StrategySpecError(f"Predicate nesting depth exceeds limit ({MAX_AST_DEPTH})")

    if isinstance(node, ast.Expression):
        return 1 + _validate_ast(node.body, depth + 1)

    if isinstance(node, ast.BoolOp):
        if not isinstance(node.op, (ast.And, ast.Or)):
            raise StrategySpecError(f"Unsupported boolean operator: {type(node.op).__name__}")
        return 1 + sum(_validate_ast(v, depth + 1) for v in node.values)

    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, _ALLOWED_UNARYOPS):
            raise StrategySpecError(f"Unsupported unary operator: {type(node.op).__name__}")
        return 1 + _validate_ast(node.operand, depth + 1)

    if isinstance(node, ast.BinOp):
        if not isinstance(node.op, _ALLOWED_BINOPS):
            raise StrategySpecError(f"Forbidden binary operator: {type(node.op).__name__} (only +, -, *, / allowed)")
        return 1 + _validate_ast(node.left, depth + 1) + _validate_ast(node.right, depth + 1)

    if isinstance(node, ast.Compare):
        total = 1 + _validate_ast(node.left, depth + 1)
        for op, comp in zip(node.ops, node.comparators, strict=True):
            if not isinstance(op, _ALLOWED_CMPOPS):
                raise StrategySpecError(f"Forbidden comparison operator: {type(op).__name__}")
            total += _validate_ast(comp, depth + 1)
        return total

    if isinstance(node, ast.Constant):
        v = node.value
        if v is not None and not isinstance(v, (bool, int, float, str)):
            raise StrategySpecError(f"Unsupported constant type: {type(v).__name__}")
        if isinstance(v, float) and not math.isfinite(v):
            raise StrategySpecError("Non-finite float constant is forbidden")
        if isinstance(v, str) and len(v) > 64:
            raise StrategySpecError("String constant exceeds 64 characters")
        return 1

    if isinstance(node, ast.Tuple):
        if len(node.elts) > MAX_LITERAL_SEQ_LEN:
            raise StrategySpecError(f"Literal tuple exceeds max length ({MAX_LITERAL_SEQ_LEN})")
        total = 1
        for el in node.elts:
            if not isinstance(el, ast.Constant):
                raise StrategySpecError("Tuples inside predicates may contain only literal constants")
            total += _validate_ast(el, depth + 1)
        return total

    if isinstance(node, ast.Name):
        if node.id.startswith("_"):
            raise StrategySpecError(f"Private/dunder identifier forbidden: {node.id!r}")
        if node.id not in _FLAT_SYMBOLS:
            raise StrategySpecError(f"Unknown feature symbol {node.id!r} (not in FEATURE_DICTIONARY)")
        return 1

    if isinstance(node, ast.Attribute):
        if node.attr.startswith("_"):
            raise StrategySpecError(f"Private/dunder attribute access forbidden: {node.attr!r}")
        if not isinstance(node.value, ast.Name):
            raise StrategySpecError("Only single-level namespace attributes (e.g. cluster.urgency) are allowed")
        ns = node.value.id
        allowed_attrs = _NAMESPACE_FIELDS.get(ns)
        if allowed_attrs is None:
            raise StrategySpecError(f"Unknown namespace {ns!r}; allowed: {sorted(_NAMESPACE_FIELDS)}")
        if node.attr not in allowed_attrs:
            raise StrategySpecError(f"Unknown field {ns}.{node.attr}; allowed: {sorted(allowed_attrs)}")
        return 2

    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            raise StrategySpecError("Method calls and dynamic callables are forbidden")
        fn = node.func.id
        if fn not in _ALLOWED_FUNCS:
            raise StrategySpecError(f"Function {fn!r} is not allowed; permitted: {sorted(_ALLOWED_FUNCS)}")
        if node.keywords:
            raise StrategySpecError("Keyword arguments are not allowed in predicate functions")
        lo, hi = _ALLOWED_FUNC_ARITY[fn]
        if not (lo <= len(node.args) <= hi):
            raise StrategySpecError(f"{fn}() expects {lo}..{hi} positional argument(s), got {len(node.args)}")
        return 1 + sum(_validate_ast(a, depth + 1) for a in node.args)

    raise StrategySpecError(f"Forbidden syntax in predicate: {type(node).__name__}")


def _eval_node(node: ast.AST, env: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, env)

    if isinstance(node, ast.Constant):
        return node.value

    if isinstance(node, ast.Tuple):
        return tuple(el.value for el in node.elts if isinstance(el, ast.Constant))

    if isinstance(node, ast.Name):
        return env[node.id]

    if isinstance(node, ast.Attribute):
        assert isinstance(node.value, ast.Name)
        ns_map = env[node.value.id]
        return ns_map[node.attr]

    if isinstance(node, ast.UnaryOp):
        v = _eval_node(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not bool(v)
        if isinstance(node.op, ast.UAdd):
            return +float(v)
        if isinstance(node.op, ast.USub):
            return -float(v)
        raise StrategySpecError(f"Unsupported unary op {type(node.op).__name__}")

    if isinstance(node, ast.BinOp):
        lhs = float(_eval_node(node.left, env))
        rhs = float(_eval_node(node.right, env))
        if not (math.isfinite(lhs) and math.isfinite(rhs)):
            return math.nan
        if isinstance(node.op, ast.Add):
            return lhs + rhs
        if isinstance(node.op, ast.Sub):
            return lhs - rhs
        if isinstance(node.op, ast.Mult):
            return lhs * rhs
        if isinstance(node.op, ast.Div):
            return math.nan if abs(rhs) <= 1e-12 else (lhs / rhs)
        raise StrategySpecError(f"Unsupported binop {type(node.op).__name__}")

    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            return all(bool(_eval_node(v, env)) for v in node.values)
        return any(bool(_eval_node(v, env)) for v in node.values)

    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, env)
        for op, comp in zip(node.ops, node.comparators, strict=True):
            right = _eval_node(comp, env)
            if isinstance(left, float) and not math.isfinite(left):
                return False
            if isinstance(right, float) and not math.isfinite(right):
                return False
            if isinstance(op, ast.Eq):
                ok = left == right
            elif isinstance(op, ast.NotEq):
                ok = left != right
            elif isinstance(op, ast.Lt):
                ok = left < right
            elif isinstance(op, ast.LtE):
                ok = left <= right
            elif isinstance(op, ast.Gt):
                ok = left > right
            elif isinstance(op, ast.GtE):
                ok = left >= right
            elif isinstance(op, ast.In):
                ok = left in right
            elif isinstance(op, ast.NotIn):
                ok = left not in right
            else:
                return False
            if not ok:
                return False
            left = right
        return True

    if isinstance(node, ast.Call):
        assert isinstance(node.func, ast.Name)
        fn = _ALLOWED_FUNCS[node.func.id]
        args = [_eval_node(a, env) for a in node.args]
        return fn(*args)

    raise StrategySpecError(f"Unsupported AST node {type(node).__name__}")


@dataclass(frozen=True)
class SafePredicate:
    """Compiled, read-only, side-effect-free boolean predicate."""

    source: str
    tree: ast.Expression
    node_count: int

    def evaluate(self, env: Mapping[str, Any]) -> bool:
        """Evaluate against ``env``; returns False safely on type mismatch or non-finite arithmetic."""
        try:
            res = _eval_node(self.tree, env)
            if isinstance(res, float) and not math.isfinite(res):
                return False
            return bool(res)
        except (TypeError, ValueError, KeyError, ZeroDivisionError):
            return False


def compile_predicate(expr: str) -> SafePredicate:
    """Parse and strictly validate a declarative predicate expression."""
    src = (expr or "").strip()
    if not src:
        raise StrategySpecError("Predicate expression cannot be empty")
    if len(src) > MAX_PREDICATE_CHARS:
        raise StrategySpecError(f"Predicate exceeds {MAX_PREDICATE_CHARS} characters")
    try:
        tree = ast.parse(src, mode="eval")
    except SyntaxError as exc:
        raise StrategySpecError(f"Invalid predicate syntax: {exc.msg}") from exc
    count = _validate_ast(tree)
    if count > MAX_AST_NODES:
        raise StrategySpecError(f"Predicate AST node count ({count}) exceeds limit ({MAX_AST_NODES})")
    return SafePredicate(source=src, tree=tree, node_count=count)


# ---- Declarative Manifest Schema (Pydantic v2, extra="forbid") ----------------------------------


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class HypothesesSpec(_StrictModel):
    """Enabled/disabled switches for built-in core hypotheses (H2b remains locked research-only)."""

    H5: bool = True
    H6: bool = True
    H1: bool = True
    H2a: bool = True
    H2a_S: bool = Field(default=True, alias="H2a-S")
    H4a: bool = True
    H3: bool = False  # off unless a manifest opts in (live H3 also needs its own OOS pass)

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    def as_engine_map(self) -> dict[str, bool]:
        return {
            "H5": self.H5,
            "H6": self.H6,
            "H1": self.H1,
            "H2a": self.H2a,
            "H2a-S": self.H2a_S,
            "H4a": self.H4a,
            "H3": self.H3,
        }


class DirectionModelSpec(_StrictModel):
    enabled: bool = True
    carry_weight: float = Field(default=0.50, ge=0.0, le=1.0)
    trend_weight: float = Field(default=0.50, ge=0.0, le=1.0)
    deadband: float = Field(default=0.0, ge=HARD_BOUNDS["deadband"][0], le=HARD_BOUNDS["deadband"][1])
    entry_threshold: float = Field(
        default=0.06, ge=HARD_BOUNDS["entry_threshold"][0], le=HARD_BOUNDS["entry_threshold"][1]
    )
    rebalance_band: float = Field(
        default=0.25, ge=HARD_BOUNDS["rebalance_band"][0], le=HARD_BOUNDS["rebalance_band"][1]
    )
    custom_filter: str | None = Field(
        default=None,
        description="Optional safe predicate gating risk-increasing direction entries (reductions always pass).",
    )

    @model_validator(mode="after")
    def _check_weights_and_filter(self) -> DirectionModelSpec:
        if self.enabled and (self.carry_weight + self.trend_weight) <= 1e-9:
            raise ValueError("carry_weight + trend_weight must be > 0 when direction_model is enabled")
        if self.custom_filter is not None:
            compile_predicate(self.custom_filter)
        return self


class FearSizingSpec(_StrictModel):
    fear_kappa: float = Field(
        default=DEFAULT_FEAR_KAPPA, ge=HARD_BOUNDS["fear_kappa"][0], le=HARD_BOUNDS["fear_kappa"][1]
    )
    fear_floor: float = Field(default=0.35, ge=HARD_BOUNDS["fear_floor"][0], le=HARD_BOUNDS["fear_floor"][1])
    regime_mult: dict[str, float] = Field(
        default_factory=lambda: {r.value: float(v) for r, v in REGIME_MULTIPLIER.items()}
    )

    @field_validator("regime_mult")
    @classmethod
    def _check_regime_mult(cls, v: dict[str, float]) -> dict[str, float]:
        out = {r.value: float(m) for r, m in REGIME_MULTIPLIER.items()}
        lo, hi = HARD_BOUNDS["regime_mult"]
        for k, val in v.items():
            key = k.strip().lower()
            if key not in _VALID_REGIMES:
                raise ValueError(f"Unknown regime {k!r}; allowed: {_VALID_REGIMES}")
            fval = float(val)
            if not math.isfinite(fval) or not (lo <= fval <= hi):
                raise ValueError(f"regime_mult[{key!r}]={fval} outside allowed bounds [{lo}, {hi}]")
            out[key] = round(fval, 4)
        return out


class WorldRiskSpec(_StrictModel):
    mode: Literal["off", "static_v1", "velocity_surprise"] = "static_v1"
    conflict_weight: float = Field(
        default=0.15, ge=HARD_BOUNDS["conflict_weight"][0], le=HARD_BOUNDS["conflict_weight"][1]
    )
    adverse_cut_mult: float = Field(
        default=1.00, ge=HARD_BOUNDS["adverse_cut_mult"][0], le=HARD_BOUNDS["adverse_cut_mult"][1]
    )
    adverse_window_days: int = Field(default=5, ge=1, le=14)
    whole_lot_safe_adverse: bool = True
    relief_decay_mult: float = Field(
        default=1.00, ge=HARD_BOUNDS["relief_decay_mult"][0], le=HARD_BOUNDS["relief_decay_mult"][1]
    )
    require_explicit_match_for_shock: bool = True


class RiskEnvelopeSpec(_StrictModel):
    base_preset: Literal["balanced", "active", "patient"] = "balanced"
    size_mult: float = Field(default=1.00, ge=HARD_BOUNDS["size_mult"][0], le=HARD_BOUNDS["size_mult"][1])
    risk_mult: float = Field(default=1.00, ge=HARD_BOUNDS["risk_mult"][0], le=HARD_BOUNDS["risk_mult"][1])
    h3_min_urgency: float = Field(
        default=0.65, ge=HARD_BOUNDS["h3_min_urgency"][0], le=HARD_BOUNDS["h3_min_urgency"][1]
    )
    dir_k_stop: float = Field(default=4.00, ge=HARD_BOUNDS["dir_k_stop"][0], le=HARD_BOUNDS["dir_k_stop"][1])
    tactical_horizon_mult: float = Field(
        default=1.25,
        ge=HARD_BOUNDS["tactical_horizon_mult"][0],
        le=HARD_BOUNDS["tactical_horizon_mult"][1],
    )
    tactical_k_stop_mult: float = Field(
        default=1.20,
        ge=HARD_BOUNDS["tactical_k_stop_mult"][0],
        le=HARD_BOUNDS["tactical_k_stop_mult"][1],
    )
    tactical_target_r: float = Field(
        default=2.50, ge=HARD_BOUNDS["tactical_target_r"][0], le=HARD_BOUNDS["tactical_target_r"][1]
    )
    trail_atr_mult: float = Field(
        default=2.00, ge=HARD_BOUNDS["trail_atr_mult"][0], le=HARD_BOUNDS["trail_atr_mult"][1]
    )
    trim_frac: float = Field(default=0.08, ge=HARD_BOUNDS["trim_frac"][0], le=HARD_BOUNDS["trim_frac"][1])
    trim_max_cum: float = Field(default=0.25, ge=HARD_BOUNDS["trim_max_cum"][0], le=HARD_BOUNDS["trim_max_cum"][1])
    max_margin_frac: float = Field(
        default=0.40, ge=HARD_BOUNDS["max_margin_frac"][0], le=HARD_BOUNDS["max_margin_frac"][1]
    )
    tactical_reserve_frac: float = Field(
        default=0.10,
        ge=HARD_BOUNDS["tactical_reserve_frac"][0],
        le=HARD_BOUNDS["tactical_reserve_frac"][1],
    )
    max_gap_loss_frac: float = Field(
        default=0.020, ge=HARD_BOUNDS["max_gap_loss_frac"][0], le=HARD_BOUNDS["max_gap_loss_frac"][1]
    )
    tactical_risk_cap_mult: float = Field(
        default=1.00,
        ge=HARD_BOUNDS["tactical_risk_cap_mult"][0],
        le=HARD_BOUNDS["tactical_risk_cap_mult"][1],
    )
    min_lot_frac: float | None = Field(
        default=0.60, ge=HARD_BOUNDS["min_lot_frac"][0], le=HARD_BOUNDS["min_lot_frac"][1]
    )
    hold_frac: float | None = Field(default=0.50, ge=HARD_BOUNDS["hold_frac"][0], le=HARD_BOUNDS["hold_frac"][1])

    @model_validator(mode="after")
    def _check_consistency(self) -> RiskEnvelopeSpec:
        if self.tactical_reserve_frac >= self.max_margin_frac:
            raise ValueError("tactical_reserve_frac must be strictly less than max_margin_frac")
        if self.trim_frac > self.trim_max_cum:
            raise ValueError("trim_frac cannot exceed trim_max_cum")
        return self


class TacticalRuleSpec(_StrictModel):
    """Declarative tactical/overlay rule evaluated safely against the read-only Feature Dictionary."""

    id: str
    enabled: bool = True
    description: str = ""
    when: str
    action: Literal["LONG", "SHORT", "FOLLOW_CLUSTER_SIDE", "FADE_CLUSTER_SIDE", "REDUCE"]
    contract: Literal["held", "second"] = "held"
    risk_frac: float = Field(
        default=0.0020,
        ge=HARD_BOUNDS["tactical_risk_frac"][0],
        le=HARD_BOUNDS["tactical_risk_frac"][1],
    )
    stop_atr_source: Literal["atr_1h", "atr_1d"] = "atr_1h"
    k_stop: float = Field(default=2.5, ge=1.0, le=5.0)
    target_r: float = Field(default=2.0, ge=1.0, le=5.0)
    horizon_days: float = Field(default=4.0, ge=0.5, le=15.0)
    cooldown_days: float = Field(default=5.0, ge=0.0, le=30.0)
    require_post_shock_hold: bool = False
    reduce_fraction: float = Field(default=0.08, ge=0.01, le=0.25)
    max_cum_reduce: float = Field(default=0.25, ge=0.05, le=0.40)

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        s = v.strip()
        if not _RULE_ID_RE.match(s):
            raise ValueError(f"Rule id {v!r} must match {_RULE_ID_RE.pattern}")
        return s

    @model_validator(mode="after")
    def _validate_rule(self) -> TacticalRuleSpec:
        compile_predicate(self.when)
        if self.action == "REDUCE" and self.reduce_fraction > self.max_cum_reduce:
            raise ValueError("reduce_fraction cannot exceed max_cum_reduce")
        return self


class StrategyManifest(_StrictModel):
    """Versioned, self-contained declarative strategy document."""

    schema_version: Literal["msa.strategy.v1"] = STRATEGY_SCHEMA_VERSION
    id: str
    name: str = Field(min_length=1, max_length=80)
    version: str = Field(default="1.0.0", min_length=1, max_length=24)
    author: str = Field(default="anonymous", min_length=1, max_length=64)
    description: str = Field(default="", max_length=600)
    # Research-only manifests may run offline / in shadow sleeves but are never eligible for live capital.
    research_only: bool = False
    universe: tuple[str, ...] = Field(default=UNIVERSE_ORDER)
    hypotheses: HypothesesSpec = Field(default_factory=HypothesesSpec)
    direction_model: DirectionModelSpec = Field(default_factory=DirectionModelSpec)
    fear_sizing: FearSizingSpec = Field(default_factory=FearSizingSpec)
    world_risk: WorldRiskSpec = Field(default_factory=WorldRiskSpec)
    risk_envelope: RiskEnvelopeSpec = Field(default_factory=RiskEnvelopeSpec)
    tactical_rules: tuple[TacticalRuleSpec, ...] = Field(default=())

    @field_validator("id")
    @classmethod
    def _check_slug(cls, v: str) -> str:
        s = v.strip().lower()
        if not _SLUG_RE.match(s):
            raise ValueError(f"Strategy id {v!r} must match {_SLUG_RE.pattern}")
        return s

    @field_validator("universe")
    @classmethod
    def _check_universe(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(dict.fromkeys(r.strip().upper() for r in v))
        if not cleaned:
            raise ValueError("universe must include at least one valid commodity root")
        unknown = [r for r in cleaned if r not in SPECS]
        if unknown:
            raise ValueError(f"Unknown futures root(s): {unknown}; valid: {list(ALL_35_ROOTS)}")
        return cleaned

    @field_validator("tactical_rules")
    @classmethod
    def _check_rules(cls, v: tuple[TacticalRuleSpec, ...]) -> tuple[TacticalRuleSpec, ...]:
        if len(v) > MAX_TACTICAL_RULES:
            raise ValueError(f"At most {MAX_TACTICAL_RULES} custom tactical rules are allowed per manifest")
        seen: set[str] = set()
        for r in v:
            if r.id in seen:
                raise ValueError(f"Duplicate tactical rule id {r.id!r}")
            seen.add(r.id)
        return v

    @model_validator(mode="after")
    def _check_research_only_presets(self) -> StrategyManifest:
        if self.risk_envelope.base_preset in RESEARCH_ONLY_PROFILES and not self.research_only:
            raise ValueError(
                f"base_preset {self.risk_envelope.base_preset!r} is a research-only profile; set research_only: true"
            )
        return self

    def canonical_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True)

    def strategy_hash(self) -> str:
        raw = json.dumps(self.canonical_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# ---- Read-Only Runtime Views & Compiled Strategy Evaluator --------------------------------------


@dataclass(frozen=True)
class WorldRiskContext:
    """Causal per-root World Risk snapshot exposed to declarative predicates and adverse shaping."""

    active: bool = False
    side: int = 0  # +1 supply/haven escalation, -1 demand escalation, 0 none
    tier1: bool = False
    explicit_match: bool = False
    exposure: float = 0.0
    pressure: float = 0.0
    pressure_delta: float = 0.0
    age_days: float = 999.0

    def as_env(self) -> dict[str, Any]:
        return {
            "active": bool(self.active),
            "side": int(self.side),
            "tier1": bool(self.tier1),
            "exposure": float(self.exposure),
            "pressure": float(self.pressure),
            "pressure_delta": float(self.pressure_delta),
            "age_days": float(self.age_days),
        }


@dataclass(frozen=True)
class ClusterMeta:
    """Optional enriched metadata for a narrative cluster (Tier-1 provenance & explicit match)."""

    tier1: bool = False
    explicit_match: bool = True
    exposure: float = 1.0


def build_feature_env(
    *,
    features: CommodityFeatures,
    regime: str,
    direction: float,
    direction_position: float = 0.0,
    in_roll_window: bool = False,
    event_blackout: bool = False,
    credit_stress: bool = False,
    panic_h1_eligible: bool = False,
    cluster: NarrativeClusterSummary | None = None,
    cluster_meta: ClusterMeta | None = None,
    world_risk: WorldRiskContext | None = None,
) -> dict[str, Any]:
    """Construct the frozen read-only evaluation namespace matching ``FEATURE_DICTIONARY``."""
    spec = SPECS[features.root]
    wr = world_risk or WorldRiskContext()
    if cluster is not None:
        if cluster_meta is not None:
            meta = cluster_meta
        else:
            rel_roots = getattr(cluster, "relevant", ())
            is_explicit = features.root in rel_roots
            meta = ClusterMeta(
                tier1=bool(getattr(cluster, "tier1", False)),
                explicit_match=is_explicit,
                exposure=1.0 if is_explicit else 0.5,
            )
        age_h = max(0.0, (features.ts - cluster.first_ts).total_seconds() / 3600.0)
        cl_env = {
            "present": True,
            "channel": str(cluster.channel),
            "urgency": float(cluster.urgency),
            "side": int(cluster.price_direction.get(features.root, 0)),
            "tier1": bool(meta.tier1),
            "explicit_match": bool(meta.explicit_match),
            "exposure": float(meta.exposure),
            "age_hours": float(age_h),
            "retracted": bool(cluster.retracted),
            "rumor_only": bool(cluster.rumor_only),
        }
    else:
        cl_env = {
            "present": False,
            "channel": "",
            "urgency": 0.0,
            "side": 0,
            "tier1": False,
            "explicit_match": False,
            "exposure": 0.0,
            "age_hours": 999.0,
            "retracted": False,
            "rumor_only": False,
        }

    return {
        "root": features.root,
        "sector": spec.sector,
        "regime": str(regime).lower(),
        "direction": float(direction),
        "carry": float(features.carry_comp),
        "trend": float(features.trend_comp),
        "z_carry": float(features.z_carry),
        "roll_yield_sa": float(features.roll_yield_sa),
        "f_raw": float(features.f),
        "f_tilde": float(features.f_tilde),
        "f_slow": float(features.f_slow),
        "f_fast": float(features.f_fast),
        "f_vel": float(features.f_vel),
        "g_tilde": float(features.g_tilde),
        "stretch": float(features.stretch),
        "news_shock": float(features.news_shock),
        "conflict_df": float(features.conflict_f),
        "iv30_pct": float(features.iv30_pct),
        "vol_fc_ann": float(features.vol_fc_ann),
        "cot_pct_rank": float(features.cot_pct_rank) if features.cot_pct_rank is not None else 0.5,
        "d_ry_5d_z": float(features.d_ry_5d_z),
        "ret_5d_z": float(features.ret_5d_z),
        "structural_stress": bool(features.structural_stress),
        "curve_not_breaking": bool(features.curve_not_breaking),
        "in_roll_window": bool(in_roll_window),
        "event_blackout": bool(event_blackout),
        "credit_stress": bool(credit_stress),
        "direction_position": float(direction_position),
        "panic_h1_eligible": bool(panic_h1_eligible),
        "cluster": cl_env,
        "world_risk": wr.as_env(),
    }


@dataclass(frozen=True)
class CompiledTacticalRule:
    spec: TacticalRuleSpec
    predicate: SafePredicate


@dataclass(frozen=True)
class CompiledStrategy:
    """Validated, pre-compiled strategy ready for shadow sleeves, backtests, or rule evaluation."""

    manifest: StrategyManifest
    strategy_hash: str
    direction_filter: SafePredicate | None
    tactical_rules: tuple[CompiledTacticalRule, ...]

    def to_strategy_profile(self) -> StrategyProfile:
        r = self.manifest.risk_envelope
        dm = self.manifest.direction_model
        return StrategyProfile(
            name=f"{r.base_preset}:{self.manifest.id}",
            size_mult=r.size_mult,
            risk_mult=r.risk_mult,
            rebalance_band=dm.rebalance_band,
            entry_threshold=dm.entry_threshold,
            h3_min_urgency=r.h3_min_urgency,
            dir_k_stop=r.dir_k_stop,
            tactical_horizon_mult=r.tactical_horizon_mult,
            tactical_k_stop_mult=r.tactical_k_stop_mult,
            tactical_target_r=r.tactical_target_r,
            trail_atr_mult=r.trail_atr_mult,
            trim_frac=r.trim_frac,
            trim_max_cum=r.trim_max_cum,
            max_margin_frac=r.max_margin_frac,
            tactical_reserve_frac=r.tactical_reserve_frac,
            max_gap_loss_frac=r.max_gap_loss_frac,
            tactical_risk_cap_mult=r.tactical_risk_cap_mult,
            min_lot_frac=r.min_lot_frac,
            hold_frac=r.hold_frac,
        )

    def to_hypotheses_map(self) -> dict[str, bool]:
        return self.manifest.hypotheses.as_engine_map()

    def to_backtest_kwargs(
        self,
        *,
        starting_equity: float = 10_000.0,
        fractional: bool = True,
        margin_model: str = "cme",
    ) -> dict[str, Any]:
        """Return kwargs directly accepted by ``macrosentiment.backtest.runner.BacktestConfig``."""
        prof = self.to_strategy_profile()
        base = STRATEGY_PROFILES[self.manifest.risk_envelope.base_preset]
        overrides = {
            k: v
            for k, v in prof.as_dict().items()
            if k != "name" and getattr(base, k) != v
        }
        hyps = self.to_hypotheses_map()
        enable_hyps = tuple(k for k, on in hyps.items() if on)
        disable_hyps = tuple(k for k, on in hyps.items() if not on)
        return {
            "label": f"{self.manifest.name} ({self.manifest.id} #{self.strategy_hash[:8]})",
            "preset": self.manifest.risk_envelope.base_preset,
            "starting_equity": float(starting_equity),
            "fractional": bool(fractional),
            "margin_model": margin_model,
            "anxiety_mult": float(self.manifest.fear_sizing.regime_mult.get("anxiety", 0.90)),
            "fear_kappa": float(self.manifest.fear_sizing.fear_kappa),
            "fear_floor": float(self.manifest.fear_sizing.fear_floor),
            "overrides": overrides or None,
            "enable_hyps": enable_hyps,
            "disable_hyps": disable_hyps,
            "active_roots": tuple(self.manifest.universe),
        }

    def to_shadow_sleeve_kwargs(
        self,
        *,
        starting_equity: float,
        created_ts: str,
        risk_scale: float = 1.0,
    ) -> dict[str, Any]:
        """Return kwargs directly accepted by ``ParallelLedgerSuite.register_managed_sleeve``."""
        sh8 = self.strategy_hash[:8]
        return {
            "sleeve_id": f"shadow_strat_{self.manifest.id[:20]}_{sh8}",
            "label": f"{self.manifest.name} (v{self.manifest.version} #{sh8})",
            "kind": "manual",
            "profile": self.to_strategy_profile(),
            "config_hash": self.strategy_hash,
            "starting_equity": max(1.0, float(starting_equity)),
            "fear_kappa": self.manifest.fear_sizing.fear_kappa,
            "regime_mult": dict(self.manifest.fear_sizing.regime_mult),
            "deadband": self.manifest.direction_model.deadband,
            "risk_scale": max(0.05, min(1.0, float(risk_scale))),
            "target_roots": tuple(self.manifest.universe),
            "hypotheses_override": self.to_hypotheses_map(),
            "metadata": {
                "strategy_id": self.manifest.id,
                "strategy_version": self.manifest.version,
                "strategy_hash": self.strategy_hash,
                "author": self.manifest.author,
                "world_risk": self.manifest.world_risk.model_dump(mode="json"),
                "n_tactical_rules": len(self.tactical_rules),
            },
            "created_ts": created_ts,
        }

    def evaluate_direction(
        self,
        features: CommodityFeatures,
        *,
        regime: str = "calm",
        direction_position: float = 0.0,
        world_risk: WorldRiskContext | None = None,
    ) -> tuple[float, float, bool]:
        """Compute ``(direction, geo_adverse_mult, allow_risk_increase)`` for ``features``.

        * Respects custom carry/trend weights and deadband while keeping direction strictly free of fear/LLM signs.
        * Returns ``geo_adverse_mult < 1.0`` ONLY when an active geopolitical shock opposes ``sign(direction)``.
        * Returns ``allow_risk_increase=False`` when ``custom_filter`` rejects new entries (reductions stay allowed).
        """
        if features.root not in self.manifest.universe or features.non_positive_price:
            return 0.0, 1.0, False
        dm = self.manifest.direction_model
        if not dm.enabled:
            return 0.0, 1.0, False

        h = self.manifest.hypotheses
        cw = dm.carry_weight if h.H5 else 0.0
        tw = dm.trend_weight if h.H6 else 0.0
        tot_w = cw + tw
        if tot_w <= 1e-9:
            return 0.0, 1.0, False

        d_raw = (cw * features.carry_comp + tw * features.trend_comp) / tot_w
        d_val = max(-1.0, min(1.0, d_raw))
        if abs(d_val) < dm.deadband:
            d_val = 0.0

        wr_spec = self.manifest.world_risk
        adv_mult = 1.0
        if (
            world_risk is not None
            and world_risk.active
            and world_risk.side != 0
            and world_risk.age_days <= wr_spec.adverse_window_days
            and d_val * world_risk.side < 0.0
        ):
            adv_mult = wr_spec.adverse_cut_mult

        allow_inc = True
        if self.direction_filter is not None and d_val != 0.0:
            env = build_feature_env(
                features=features,
                regime=regime,
                direction=d_val,
                direction_position=direction_position,
                world_risk=world_risk,
            )
            allow_inc = self.direction_filter.evaluate(env)

        return d_val, adv_mult, allow_inc

    def evaluate_tactical_rules(
        self,
        ctx: SignalContext,
        *,
        world_risk: WorldRiskContext | None = None,
        cluster_meta_by_id: Mapping[str, ClusterMeta] | None = None,
    ) -> list[Candidate]:
        """Evaluate all enabled declarative tactical/overlay rules against ``ctx``."""
        if ctx.root not in self.manifest.universe or ctx.features.non_positive_price:
            return []
        d_val, _, _ = self.evaluate_direction(
            ctx.features,
            regime=ctx.regime.value,
            direction_position=ctx.direction_position,
            world_risk=world_risk,
        )
        out: list[Candidate] = []
        meta_map = cluster_meta_by_id or {}

        for compiled in self.tactical_rules:
            rule = compiled.spec
            if not rule.enabled:
                continue
            if rule.action != "REDUCE" and (ctx.in_roll_window or ctx.event_blackout):
                continue

            uses_cluster = "cluster." in rule.when or rule.action in ("FOLLOW_CLUSTER_SIDE", "FADE_CLUSTER_SIDE")
            clusters_to_check: list[NarrativeClusterSummary | None] = (
                list(ctx.active_clusters) if uses_cluster else [None]
            )
            for cl in clusters_to_check:
                if cl is not None and ctx.root not in cl.commodities:
                    continue
                cmeta = meta_map.get(cl.cluster_id) if cl is not None else None
                env = build_feature_env(
                    features=ctx.features,
                    regime=ctx.regime.value,
                    direction=d_val,
                    direction_position=ctx.direction_position,
                    in_roll_window=ctx.in_roll_window,
                    event_blackout=ctx.event_blackout,
                    credit_stress=ctx.credit_stress_active,
                    panic_h1_eligible=ctx.panic_h1_eligible,
                    cluster=cl,
                    cluster_meta=cmeta,
                    world_risk=world_risk,
                )
                if not compiled.predicate.evaluate(env):
                    continue

                if rule.require_post_shock_hold and (
                    cl is None or not post_shock_hold(cl, ctx.root, ctx.bar.panama_close, ctx.atr_1h, ctx.bar.ts)
                ):
                    continue

                action = _resolve_rule_action(rule.action, cl, ctx.root)
                if action is None:
                    continue

                if action is Action.REDUCE:
                    if ctx.direction_position == 0:
                        continue
                    out.append(
                        Candidate(
                            hypothesis=f"RULE:{rule.id}",
                            action=Action.REDUCE,
                            root=ctx.root,
                            contract=ctx.features.held_contract,
                            lock_key=f"{ctx.root}:rule:{rule.id}:{ctx.bar.ts.date().isoformat()}",
                            reason=rule.description or f"Declarative overlay rule {rule.id}",
                            sleeve="overlay",
                            reduce_fraction=rule.reduce_fraction,
                            max_cum_reduce=rule.max_cum_reduce,
                        )
                    )
                    break

                stop_atr = ctx.atr_1h if rule.stop_atr_source == "atr_1h" else ctx.atr_1d
                if stop_atr is None or stop_atr <= 0.0:
                    continue
                contract = ctx.features.second_contract if rule.contract == "second" else ctx.features.held_contract
                lock_suffix = f"cluster:{cl.cluster_id}" if cl is not None else ctx.bar.ts.date().isoformat()
                out.append(
                    Candidate(
                        hypothesis=f"RULE:{rule.id}",
                        action=action,
                        root=ctx.root,
                        contract=contract,
                        lock_key=f"{ctx.root}:rule:{rule.id}:{lock_suffix}",
                        reason=rule.description or f"Declarative tactical rule {rule.id}",
                        sleeve="tactical",
                        stop_atr=stop_atr,
                        k_stop=rule.k_stop,
                        target_r=rule.target_r,
                        horizon=timedelta(days=rule.horizon_days),
                        risk_frac=rule.risk_frac,
                    )
                )
                break
        return out


def _resolve_rule_action(
    spec_action: str, cluster: NarrativeClusterSummary | None, root: str
) -> Action | None:
    if spec_action == "LONG":
        return Action.LONG
    if spec_action == "SHORT":
        return Action.SHORT
    if spec_action == "REDUCE":
        return Action.REDUCE
    if cluster is None:
        return None
    side = int(cluster.price_direction.get(root, 0))
    if side == 0:
        return None
    if spec_action == "FOLLOW_CLUSTER_SIDE":
        return Action.LONG if side > 0 else Action.SHORT
    if spec_action == "FADE_CLUSTER_SIDE":
        return Action.SHORT if side > 0 else Action.LONG
    return None


def compile_strategy(manifest: StrategyManifest) -> CompiledStrategy:
    """Compile all predicates in ``manifest`` into an executable :class:`CompiledStrategy`."""
    dir_filter = (
        compile_predicate(manifest.direction_model.custom_filter)
        if manifest.direction_model.custom_filter is not None
        else None
    )
    rules = tuple(CompiledTacticalRule(spec=r, predicate=compile_predicate(r.when)) for r in manifest.tactical_rules)
    return CompiledStrategy(
        manifest=manifest,
        strategy_hash=manifest.strategy_hash(),
        direction_filter=dir_filter,
        tactical_rules=rules,
    )


# ---- Parsing, Preset Conversion & Discovery Helpers ---------------------------------------------


def load_manifest_text(raw: str, *, fmt: Literal["auto", "json", "yaml"] = "auto") -> StrategyManifest:
    """Parse and strictly validate a YAML or JSON strategy manifest (capped at 64 KiB)."""
    if not isinstance(raw, str) or not raw.strip():
        raise StrategySpecError("Manifest text cannot be empty")
    if len(raw.encode("utf-8")) > MAX_MANIFEST_BYTES:
        raise StrategySpecError(f"Manifest exceeds max allowed size ({MAX_MANIFEST_BYTES} bytes)")

    text = raw.strip()
    data: Any
    use_json = fmt == "json" or (fmt == "auto" and text.startswith("{"))
    if use_json:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise StrategySpecError(f"Invalid JSON manifest: {exc.msg}") from exc
    else:
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover
            raise StrategySpecError("YAML manifest parsing requires PyYAML; submit JSON instead") from exc
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise StrategySpecError(f"Invalid YAML manifest: {exc}") from exc

    if not isinstance(data, dict):
        raise StrategySpecError("Strategy manifest root must be a YAML/JSON mapping")
    try:
        return StrategyManifest.model_validate(data)
    except Exception as exc:
        raise StrategySpecError(str(exc)) from exc


def load_manifest_file(path: Path) -> StrategyManifest:
    """Load and validate a strategy manifest from a ``.yaml`` / ``.yml`` / ``.json`` file."""
    p = Path(path)
    if not p.is_file():
        raise StrategySpecError(f"Strategy manifest not found: {p}")
    raw = p.read_text(encoding="utf-8")
    ext = p.suffix.lower()
    fmt: Literal["auto", "json", "yaml"] = (
        "json" if ext == ".json" else ("yaml" if ext in (".yaml", ".yml") else "auto")
    )
    return load_manifest_text(raw, fmt=fmt)


def manifest_from_preset(preset: Literal["balanced", "active", "patient"] = "balanced") -> StrategyManifest:
    """Materialize a built-in ``StrategyProfile`` preset as a valid ``StrategyManifest``."""
    p = STRATEGY_PROFILES[preset]
    return StrategyManifest(
        id=f"builtin_{preset}",
        name=f"MacroSentiment Alpha v3.2 ({preset.title()})",
        version="3.2.2",
        author="core",
        research_only=(preset == "active"),
        description=f"Canonical declarative manifest matching built-in '{preset}' profile.",
        universe=UNIVERSE_ORDER,
        direction_model=DirectionModelSpec(
            entry_threshold=p.entry_threshold,
            rebalance_band=p.rebalance_band,
        ),
        risk_envelope=RiskEnvelopeSpec(
            base_preset=preset,
            size_mult=p.size_mult,
            risk_mult=p.risk_mult,
            h3_min_urgency=p.h3_min_urgency,
            dir_k_stop=p.dir_k_stop,
            tactical_horizon_mult=p.tactical_horizon_mult,
            tactical_k_stop_mult=p.tactical_k_stop_mult,
            tactical_target_r=p.tactical_target_r,
            trail_atr_mult=p.trail_atr_mult,
            trim_frac=p.trim_frac,
            trim_max_cum=p.trim_max_cum,
            max_margin_frac=p.max_margin_frac,
            tactical_reserve_frac=p.tactical_reserve_frac,
            max_gap_loss_frac=p.max_gap_loss_frac,
            tactical_risk_cap_mult=p.tactical_risk_cap_mult,
            min_lot_frac=p.min_lot_frac,
            hold_frac=p.hold_frac,
        ),
    )


def discover_manifests(directory: Path) -> list[tuple[Path, CompiledStrategy]]:
    """Load and compile all ``*.yaml`` / ``*.yml`` / ``*.json`` strategy manifests in ``directory``."""
    if not directory.is_dir():
        return []
    found: list[tuple[Path, CompiledStrategy]] = []
    for p in sorted(directory.iterdir()):
        if not p.is_file() or p.suffix.lower() not in (".yaml", ".yml", ".json"):
            continue
        manifest = load_manifest_file(p)
        found.append((p, compile_strategy(manifest)))
    return found


def strategy_schema_bundle() -> dict[str, Any]:
    """Return the complete self-describing authoring bundle for a public Strategy Studio UI."""
    return {
        "schema_version": STRATEGY_SCHEMA_VERSION,
        "json_schema": StrategyManifest.model_json_schema(by_alias=True),
        "feature_dictionary": FEATURE_DICTIONARY,
        "hard_bounds": {k: list(v) for k, v in HARD_BOUNDS.items()},
        "allowed_functions": sorted(_ALLOWED_FUNCS),
        "allowed_universe": list(ALL_35_ROOTS),
        "immutable_engine_guards": list(IMMUTABLE_ENGINE_GUARDS),
    }

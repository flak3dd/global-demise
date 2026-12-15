"""Runtime settings for MacroSentiment Alpha v3.2 Commodities Edition (``MSA_*`` env vars)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from macrosentiment.core.commodity import SPECS, UNIVERSE_GROUPS

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# Hard risk-driven portfolio gross-notional ceiling in CFD mode (decoupled from Gold's 20:1 broker margin floor).
DEFAULT_CFD_PORTFOLIO_LEVERAGE_CAP: float = 5.0
# Internal Margin Close-Out (MCO) buffer: keep equity / initial_margin >= 2.0x (4x above the 50% statutory stop-out).
DEFAULT_CFD_MIN_MCO_BUFFER: float = 2.0
# Canonical single-source-of-truth pilot defaults (§11.1 whole-lot pilot equity & active whole-lot roots).
PILOT_STARTING_EQUITY: float = 250_000.0
PILOT_CONCENTRATED_ROOTS: tuple[str, ...] = ("CL", "GC", "HG")
DEFAULT_FEAR_KAPPA: float = 0.50
DEFAULT_FEAR_FLOOR: float = 0.35
# M_fear kappa: 0.50 retained on an explicit criterion, re-checked 2026-12-14 AFTER the concentration-cap fix. The OOS
#   calibrator's composite loss  min(10*CVaR95_pct + 1.5*|WorstFoldDD_pct| - 0.50*PooledWFExcessSharpe)  subject to CVaR
#   reduction vs the no-fear twin >= 0  (`--calibrate-fear`, $250k CME, floor 0.35) ranks:
#   k=0.50 1.5050 (CVaR95 0.1158%, -32.3%, WF pooled +0.656) < k=0.75 1.5060
#   < k=0.35 1.5490 (0.1247%, -27.1%, WF pooled +0.746) < k=0.25 1.6445.
#   At $10k fractional ($300): CME k=0.50 +1.13% vs T-bills (ExSh +0.148) vs k=0.35 -0.52%; CFD +0.09% vs -0.17%.
#   (An earlier pre-fix table had ranked k=0.35 ahead on composite loss; that ordering did not survive the fix.)
# Minimum notional for routine fractional resizes/opens (USD), adopted 2026-12-14. On the cached 5y OOS archive at
#   $10k (post-follow-up kappa=0.50 & fixed concentration_cap budget, STRATEGY.md §11.2):
#     CME $100 -> $300 = -3.86% -> +1.13% vs T-bills, ExSh -0.434 -> +0.148, fills 1,703 -> 632;
#     CFD $100 -> $300 = -1.55% -> +0.09% vs T-bills, ExSh -0.244 -> +0.021, fills 599 -> 270.
#   (Pre-follow-up archive run before concentration_cap fix: CME -4.83% -> +0.42%, 1,635 -> 584;
#    CFD -1.78% -> +0.10%, 592 -> 255.)
#   Exits and risk-reducing trims are exempt, so the threshold never blocks de-risking.
DEFAULT_MIN_TRADE_NOTIONAL: float = 300.0
# Research-only / deprecated profiles blocked from live capital (Active: -7.69% vs T-bills, Sharpe -0.50, 3,424 fills)
RESEARCH_ONLY_PROFILES: frozenset[str] = frozenset({"active"})


def max_gross_leverage(
    margin_model: str = "cfd", cfd_portfolio_cap: float = DEFAULT_CFD_PORTFOLIO_LEVERAGE_CAP
) -> float:
    """Portfolio gross-notional leverage ceiling.

    Decouples broker regulatory margin floors (20:1 Gold / 10:1 others) from the portfolio leverage limit:
    ``"cfd"`` caps portfolio gross notional at ``cfd_portfolio_cap`` (default 5.0x, never above broker max),
    while ``"cme"`` retains the §7.2 3.0x CME ceiling.
    """
    if margin_model == "cfd":
        broker_max = max(s.cfd_max_leverage for s in SPECS.values())
        return min(broker_max, max(1.0, float(cfd_portfolio_cap)))
    return 3.0


def _read_api_token() -> str | None:
    """API token from ``MSA_API_TOKEN_FILE`` (preferred: keeps the secret out of argv/env dumps) or ``MSA_API_TOKEN``.

    The file's first line is the token (surrounding whitespace stripped). A set-but-unreadable/empty file is a
    hard error rather than a silent fall-through to "no auth", so a typo cannot quietly open the control API.
    """
    path = os.environ.get("MSA_API_TOKEN_FILE")
    if path:
        try:
            lines = Path(path).expanduser().read_text(encoding="utf-8").strip().splitlines()
        except OSError as exc:
            raise SystemExit(f"MSA_API_TOKEN_FILE={path!r} is not readable ({exc.__class__.__name__})") from exc
        token = lines[0].strip() if lines else ""
        if not token:
            raise SystemExit(f"MSA_API_TOKEN_FILE={path!r} is empty")
        return token
    return os.environ.get("MSA_API_TOKEN") or None


def _read_secret_file_or_env(file_var: str, *env_vars: str) -> str | None:
    """Secret from ``$file_var`` (first line; fail-closed when set but unreadable/empty) or the first set env var."""
    path = os.environ.get(file_var)
    if path:
        try:
            lines = Path(path).expanduser().read_text(encoding="utf-8").strip().splitlines()
        except OSError as exc:
            raise SystemExit(f"{file_var}={path!r} is not readable ({exc.__class__.__name__})") from exc
        secret = lines[0].strip() if lines else ""
        if not secret:
            raise SystemExit(f"{file_var}={path!r} is empty")
        return secret
    for name in env_vars:
        val = (os.environ.get(name) or "").strip()
        if val:
            return val
    return None


def _parse_roots(raw: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if not raw:
        return default
    items = tuple(dict.fromkeys(s.strip().upper() for s in raw.split(",") if s.strip().upper() in SPECS))
    return items or default


# ---- Strategy profiles ------------------------------------------------------------------------------
# One table controls every knob that sets position size, entry frequency, holding time, stops and turnover.
# ``balanced`` reproduces the pre-profile engine exactly (every multiplier 1, every constant unchanged).
# ``size_mult`` scales the vol target (MSA_SIGMA_TARGET) and ``risk_mult`` the per-trade stop-risk fraction
# (MSA_BOOK_RISK_FRAC), so a profile's size change survives the Makefile's base values. ``active`` lifts every
# hard cap (stop-risk, margin, tactical reserve, gap loss, tactical open-risk) by its ×1.75 size factor;
# ``patient`` keeps balanced's caps (its smaller size comes from the ×0.5 vol target, and its 1.5× wider stop
# would otherwise make the stop cap — not the vol target — set its size). The §7.2 gross-notional ≤ 3× equity
# cap is never changed.
@dataclass(frozen=True)
class StrategyProfile:
    name: str
    size_mult: float  # × sigma_target_ann (vol-target position size)
    risk_mult: float  # × book_risk_frac and × tactical risk_frac (per-trade stop-risk budget, a hard cap)
    rebalance_band: float  # apply_timing no-trade band (fraction of target) — smaller ⇒ more rebalances
    entry_threshold: float  # |D| needed to OPEN or ADD to a direction position (reductions always allowed)
    h3_min_urgency: float  # H3 narrative-cluster urgency needed for a tactical entry
    dir_k_stop: float  # direction-book stop distance in daily ATRs (sizing cap + broker disaster stop)
    tactical_horizon_mult: float  # × H1 (10d) / H3 (3d) time exits
    tactical_k_stop_mult: float  # × H1 (2.0) / H3 (2.5) ATR stops
    tactical_target_r: float  # profit target in R (stop distances)
    trail_atr_mult: float  # tactical trailing stop distance in stop-ATRs
    trim_frac: float  # overlay (H2a/H2a-S/H4a) trim step
    trim_max_cum: float  # cumulative overlay trim cap
    max_margin_frac: float  # total initial-margin cap (fraction of equity)
    tactical_reserve_frac: float  # margin reserved for tactical sleeve
    max_gap_loss_frac: float  # gap-loss cap per position
    tactical_risk_cap_mult: float  # × tactical open-risk caps (1.5% calm / 0.75% any-panic)
    min_lot_frac: float | None  # hold 1 lot when floor() gives 0 but fractional ≥ this (and stop/gap/margin allow)
    hold_frac: float | None  # exit hysteresis: keep a position while vol-target size is within this many lots

    def as_dict(self) -> dict[str, object]:
        return dict(self.__dict__)


STRATEGY_PROFILES: dict[str, StrategyProfile] = {
    "balanced": StrategyProfile(  # rebalanced default: patient-style turnover bands & wider stops at ×1.0 size
        name="balanced", size_mult=1.0, risk_mult=1.0, rebalance_band=0.25, entry_threshold=0.06, h3_min_urgency=0.65,
        dir_k_stop=4.0, tactical_horizon_mult=1.25, tactical_k_stop_mult=1.20, tactical_target_r=2.5,
        trail_atr_mult=2.0, trim_frac=0.08, trim_max_cum=0.25, max_margin_frac=0.40, tactical_reserve_frac=0.10,
        max_gap_loss_frac=0.02, tactical_risk_cap_mult=1.0, min_lot_frac=0.6, hold_frac=0.50,
    ),
    "active": StrategyProfile(  # larger, more frequent: ×1.75 size, caps lifted ×1.75, tighter/shorter
        name="active", size_mult=1.75, risk_mult=1.75, rebalance_band=0.06, entry_threshold=0.0, h3_min_urgency=0.50,
        dir_k_stop=2.25, tactical_horizon_mult=0.5, tactical_k_stop_mult=0.8, tactical_target_r=1.5,
        trail_atr_mult=1.0, trim_frac=0.15, trim_max_cum=0.40, max_margin_frac=0.70, tactical_reserve_frac=0.175,
        max_gap_loss_frac=0.035, tactical_risk_cap_mult=1.75, min_lot_frac=0.6, hold_frac=None,
    ),
    "patient": StrategyProfile(  # smaller, held longer: ×0.5 size, highest entry bar, widest/slowest
        name="patient", size_mult=0.5, risk_mult=1.0, rebalance_band=0.35, entry_threshold=0.12, h3_min_urgency=0.75,
        dir_k_stop=5.0, tactical_horizon_mult=2.5, tactical_k_stop_mult=1.5, tactical_target_r=3.0,
        trail_atr_mult=2.75, trim_frac=0.05, trim_max_cum=0.20, max_margin_frac=0.40, tactical_reserve_frac=0.10,
        max_gap_loss_frac=0.02, tactical_risk_cap_mult=1.0, min_lot_frac=0.4, hold_frac=0.75,
    ),
}  # fmt: skip

# Individual env overrides (each wins over the selected profile's value).
PROFILE_ENV: dict[str, str] = {
    "size_mult": "MSA_SIZE_MULT",
    "risk_mult": "MSA_RISK_MULT",
    "rebalance_band": "MSA_REBALANCE_BAND",
    "entry_threshold": "MSA_ENTRY_THRESHOLD",
    "h3_min_urgency": "MSA_H3_MIN_URGENCY",
    "dir_k_stop": "MSA_DIR_K_STOP",
    "tactical_horizon_mult": "MSA_TACTICAL_HORIZON_MULT",
    "tactical_k_stop_mult": "MSA_TACTICAL_K_STOP_MULT",
    "tactical_target_r": "MSA_TACTICAL_TARGET_R",
    "trail_atr_mult": "MSA_TRAIL_ATR_MULT",
    "trim_frac": "MSA_TRIM_FRAC",
    "trim_max_cum": "MSA_TRIM_MAX_CUM",
    "max_margin_frac": "MSA_MAX_MARGIN_FRAC",
    "tactical_reserve_frac": "MSA_TACTICAL_RESERVE_FRAC",
    "max_gap_loss_frac": "MSA_MAX_GAP_LOSS_FRAC",
    "tactical_risk_cap_mult": "MSA_TACTICAL_RISK_CAP_MULT",
    "min_lot_frac": "MSA_MIN_LOT_FRAC",
    "hold_frac": "MSA_HOLD_FRAC",
}

# Runtime slider bounds for live profile adjustments (POST /api/profile): (min, max) per field. Wide enough
# to cover every preset profile (balanced / active / patient), narrow enough that a dragged slider cannot
# blow up the book. Mirrored by the frontend ProfilePanel slider spec and api.schemas.ProfileUpdateRequest.
PROFILE_BOUNDS: dict[str, tuple[float, float]] = {
    "size_mult": (0.25, 3.0),
    "risk_mult": (0.25, 3.0),
    "rebalance_band": (0.0, 0.5),
    "entry_threshold": (0.0, 0.5),
    "h3_min_urgency": (0.0, 1.0),
    "dir_k_stop": (1.0, 8.0),
    "tactical_horizon_mult": (0.25, 4.0),
    "tactical_k_stop_mult": (0.25, 3.0),
    "tactical_target_r": (0.5, 5.0),
    "trail_atr_mult": (0.5, 5.0),
    "trim_frac": (0.0, 0.5),
    "trim_max_cum": (0.0, 1.0),
    "max_margin_frac": (0.05, 0.95),
    "tactical_reserve_frac": (0.0, 0.5),
    "max_gap_loss_frac": (0.0, 0.10),
    "tactical_risk_cap_mult": (0.25, 3.0),
    "min_lot_frac": (0.0, 1.0),
    "hold_frac": (0.0, 5.0),
}

# Fields that may also be switched off (None) at runtime, not just moved within their bounds.
PROFILE_NULLABLE: frozenset[str] = frozenset({"min_lot_frac", "hold_frac"})

# Three macro influence sliders sharing the 100-point console weight budget (33.33 pts = ×1.0 each).
# Every StrategyProfile field belongs to exactly one of the three groups:
#   - ``margin``: initial-margin cap, tactical reserve, vol-target position size & fractional lot floor
#   - ``risk``:   per-trade stop-risk cap, ATR disaster/trailing stops, gap-loss cap & overlay trim
#   - ``tempo``:  rebalance no-trade band, entry conviction/urgency, hold horizon, R-target & hysteresis
# Wire capability flag published in every snapshot (``engine.profile_schema``) so clients only enable the
# 3-slider weight controls and the live preset switcher on servers that actually accept them.
PROFILE_SCHEMA = "groups-v1"

PROFILE_WEIGHT_GROUPS: dict[str, tuple[str, ...]] = {
    "margin": (
        "max_margin_frac",
        "tactical_reserve_frac",
        "size_mult",
        "min_lot_frac",
    ),
    "risk": (
        "risk_mult",
        "tactical_risk_cap_mult",
        "max_gap_loss_frac",
        "dir_k_stop",
        "tactical_k_stop_mult",
        "trail_atr_mult",
        "trim_frac",
        "trim_max_cum",
    ),
    "tempo": (
        "rebalance_band",
        "entry_threshold",
        "h3_min_urgency",
        "tactical_horizon_mult",
        "tactical_target_r",
        "hold_frac",
    ),
}

PROFILE_FIELD_GROUP: dict[str, str] = {
    fld: grp for grp, flds in PROFILE_WEIGHT_GROUPS.items() for fld in flds
}

# Directional sensitivity axis ``(zero_weight_anchor, unit_boost_delta)`` used when a parameter's
# technical value sits on its balanced anchor (``v == neutral``). At uniform weight (``f = 1``,
# 33.33 pts per slider) every field evaluates to ``v`` exactly; starving a slider (``0 <= f < 1``)
# interpolates toward the conservative/patient pole ``zero_weight_anchor``, while concentrating weight
# (``f > 1``) steps along ``unit_boost_delta`` toward the active pole (``f = 2`` at 66.67 pts).
PROFILE_AXIS: dict[str, tuple[float, float]] = {
    "size_mult": (0.50, 0.75),
    "risk_mult": (0.50, 0.75),
    "rebalance_band": (0.35, -0.19),
    "entry_threshold": (0.12, -0.06),
    "h3_min_urgency": (0.75, -0.15),
    "dir_k_stop": (5.00, -1.75),
    "tactical_horizon_mult": (2.50, -0.75),
    "tactical_k_stop_mult": (1.50, -0.40),
    "tactical_target_r": (3.00, -1.00),
    "trail_atr_mult": (2.75, -1.00),
    "trim_frac": (0.05, 0.07),
    "trim_max_cum": (0.20, 0.15),
    "max_margin_frac": (0.20, 0.30),
    "tactical_reserve_frac": (0.05, 0.075),
    "max_gap_loss_frac": (0.01, 0.015),
    "tactical_risk_cap_mult": (0.50, 0.75),
    "min_lot_frac": (0.85, -0.15),
    "hold_frac": (0.75, -0.50),
}


def uniform_profile_weights() -> dict[str, float]:
    """Default 3-slider influence weights: 100-point budget split evenly across margin, risk, tempo.

    Uniform allocation (33.33 pts per slider, influence f = 1) reproduces the configured profile.
    """
    share = 100.0 / len(PROFILE_WEIGHT_GROUPS)
    return {grp: share for grp in PROFILE_WEIGHT_GROUPS}


def rebalance_profile_weights(
    current: dict[str, float],
    updates: dict[str, float],
    locked: set[str] | frozenset[str] = frozenset(),
    budget: float = 100.0,
) -> dict[str, float]:
    """Redistribute unlocked 3-slider weights proportionally so total equals ``budget`` (100 pts).

    Locked sliders (excluding any explicitly present in ``updates``) keep their current weight; the
    remaining pool ``budget - sum(locked)`` is shared between ``updates`` (clamped to the pool) and
    unlocked peer sliders in proportion to their prior weights (or evenly when peers were all 0).
    """
    groups = list(PROFILE_WEIGHT_GROUPS)
    share = budget / len(groups)
    base = {k: max(0.0, float(current.get(k, share))) for k in groups}
    pinned = {k for k in locked if k in PROFILE_WEIGHT_GROUPS and k not in updates}
    pinned_sum = min(budget, sum(base[k] for k in pinned))
    pool = max(0.0, budget - pinned_sum)

    upd_clean = {k: min(pool, max(0.0, float(v))) for k, v in updates.items() if k in PROFILE_WEIGHT_GROUPS}
    upd_sum = sum(upd_clean.values())
    if upd_sum > pool and upd_sum > 0.0:
        scale = pool / upd_sum
        upd_clean = {k: v * scale for k, v in upd_clean.items()}
        upd_sum = pool

    peers = [k for k in groups if k not in upd_clean and k not in pinned]
    rem = max(0.0, pool - upd_sum)

    out = dict(base)
    for k, v in upd_clean.items():
        out[k] = v

    if peers:
        peer_sum = sum(base[k] for k in peers)
        if peer_sum > 1e-9:
            factor = rem / peer_sum
            for k in peers:
                out[k] = base[k] * factor
        else:
            even = rem / len(peers)
            for k in peers:
                out[k] = even

    # Guard against tiny IEEE-754 float overshoot past 100.0
    total = sum(out.values())
    if total > budget:
        adjustable = peers or list(upd_clean)
        if adjustable:
            top = max(adjustable, key=lambda k: out[k])
            out[top] = max(0.0, out[top] - (total - budget))
    return out


def weighted_profile(base: StrategyProfile, weights: dict[str, float]) -> StrategyProfile:
    """Apply the 3 macro slider weights (``margin``, ``risk``, ``tempo``) to ``base`` (untouched).

    * Uniform weights (``33.33`` pts each, ``f = 1``) reproduce ``base`` identically on every preset.
    * Boosting a slider (``f > 1``) steps monotonically along ``d_active`` toward higher margin/size,
      higher risk budget / tighter active stops, or faster execution tempo.
    * Lowering a slider (``0 <= f < 1``) interpolates monotonically toward its conservative pole.
    """
    w_uniform = 100.0 / len(PROFILE_WEIGHT_GROUPS)
    vals: dict[str, object] = {"name": base.name}
    for fld, (lo, hi) in PROFILE_BOUNDS.items():
        v = getattr(base, fld)
        if v is None:
            vals[fld] = None
            continue
        vf = float(v)
        grp = PROFILE_FIELD_GROUP[fld]
        f = float(weights.get(grp, 0.0)) / w_uniform
        p_zero, d_active = PROFILE_AXIS[fld]
        if abs(f - 1.0) <= 1e-9:
            eff = vf
        elif f > 1.0:
            eff = vf + d_active * (f - 1.0)
        else:
            anchor = min(p_zero, vf - 0.5 * d_active) if d_active >= 0.0 else max(p_zero, vf - 0.5 * d_active)
            eff = anchor + (vf - anchor) * f
        vals[fld] = min(hi, max(lo, eff))
    return StrategyProfile(**vals)  # type: ignore[arg-type]


def profile_from_env(name: str | None = None) -> StrategyProfile:
    """Selected profile (MSA_STRATEGY_PROFILE, default balanced) with per-field MSA_* overrides applied."""
    key = (name or os.environ.get("MSA_STRATEGY_PROFILE") or "balanced").strip().lower()
    if key not in STRATEGY_PROFILES:
        raise ValueError(f"unknown MSA_STRATEGY_PROFILE {key!r}; choose one of {sorted(STRATEGY_PROFILES)}")
    vals = STRATEGY_PROFILES[key].as_dict()
    for fld, env in PROFILE_ENV.items():
        raw = os.environ.get(env)
        if raw is None or raw.strip() == "":
            continue
        if fld in ("min_lot_frac", "hold_frac") and raw.strip().lower() in ("none", "off", "0"):
            vals[fld] = None
        else:
            vals[fld] = float(raw)
    return StrategyProfile(**vals)  # type: ignore[arg-type]


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8000
    api_token: str | None = None
    db_path: Path = field(default_factory=lambda: _REPO_ROOT / "data" / "macrosentiment_v32.sqlite3")
    frontend_dist: Path = field(default_factory=lambda: _REPO_ROOT / "frontend" / "dist")
    strategies_dir: Path = field(default_factory=lambda: _REPO_ROOT / "strategies")

    # §11.1 Single source of truth for pilot defaults: $250,000 whole-lot pilot equity (MSA_STARTING_EQUITY;
    # $10,000 is the small-account fractional paper research tier).
    starting_equity: float = PILOT_STARTING_EQUITY
    active_roots: tuple[str, ...] = ("CL", "GC", "NG", "SI", "HG", "ZC", "ZS", "ZW")  # all on (MSA_ACTIVE_ROOTS)
    selected_root: str = "CL"
    prefer_micro: bool = True
    sigma_target_ann: float = 0.10
    book_risk_frac: float = 0.006  # per-trade stop-risk fraction of equity (MSA_BOOK_RISK_FRAC)
    tbill_rate: float = 0.0425
    seed: int = 42
    profile: StrategyProfile = field(default_factory=lambda: STRATEGY_PROFILES["balanced"])
    fear_kappa: float = DEFAULT_FEAR_KAPPA  # MSA_FEAR_KAPPA (calibrate OOS via CVaR tail-risk criterion)
    fear_floor: float = DEFAULT_FEAR_FLOOR  # MSA_FEAR_FLOOR
    pre_event_trim_enabled: bool = True  # MSA_PRE_EVENT_TRIM: cut existing exposure before Tier-A releases
    pre_event_keep_mult: float = 0.50  # MSA_PRE_EVENT_KEEP_MULT: target fraction kept ahead of Tier-A release

    # Margin / leverage model:
    # - "cfd": Gold (GC) 5% initial margin, others 10%, with portfolio leverage decoupled to
    #   ``cfd_max_portfolio_leverage`` (default 5.0x) and an internal ``cfd_min_mco_buffer`` (default 2.0x).
    # - "cme": fixed-USD CME schedule with 1.5x Anxiety/Panic stress and 3.0x gross notional cap.
    margin_model: str = "cfd"
    cfd_max_portfolio_leverage: float = DEFAULT_CFD_PORTFOLIO_LEVERAGE_CAP
    cfd_min_mco_buffer: float = DEFAULT_CFD_MIN_MCO_BUFFER
    cfd_dated: bool = False  # True = dated futures CFDs (no daily swap markup); False = undated rolling CFDs

    # Pluggable execution adapter: "paper" | "ibkr" | "tradovate" | "rithmic"
    execution_adapter: str = "paper"
    broker_account_id: str = "DEMO"
    ibkr_mode: str = "client_portal"  # MSA_IBKR_MODE: "client_portal" | "tws"
    ibkr_host: str = "127.0.0.1"  # MSA_IBKR_HOST
    ibkr_port: int = 5000  # MSA_IBKR_PORT (5000 = Client Portal Gateway; 4002 = IB Gateway Paper)
    ibkr_base_url: str | None = None  # MSA_IBKR_BASE_URL (overrides https://{host}:{port}/v1/api)
    ibkr_verify_ssl: bool = False  # MSA_IBKR_VERIFY_SSL (Gateway uses self-signed localhost TLS)

    # Out-of-sample (OOS) promotion gate: require stitched historical backtest to show positive excess Sharpe
    # over T-bills for H5+H6 and H3 before enabling live (non-paper) execution.
    oos_gate_path: Path = field(default_factory=lambda: _REPO_ROOT / "data" / "oos_gate.json")
    require_oos_gate_for_live: bool = True
    anxiety_mult: float = 0.90  # MSA_ANXIETY_MULT: REGIME_MULTIPLIER[ANXIETY] (lifted 0.65 -> 0.90)
    # Pre-registered research direction-book variant: "base" (default H5/H6) | "B1" | "C1" | "B1+C1".
    direction_variant: Literal["base", "B1", "C1", "B1+C1"] = "base"
    # Pre-registered Program F1 fear-architecture switch: "base" | "no_fear" | "decoupled_sym" | "adverse_only".
    fear_mode: Literal["base", "no_fear", "decoupled_sym", "adverse_only"] = "base"

    # Staged live pilot capital limits & operational resilience controls (enforced in live mode)
    live_pilot_stage: int = 1  # MSA_LIVE_PILOT_STAGE: 0=shadow, 1=micro pilot ($25k), 2=limited, 3=production
    stage_approval_path: Path = field(default_factory=lambda: _REPO_ROOT / "data" / "stage_approval.json")
    reconcile_interval_s: float = 60.0  # MSA_RECONCILE_INTERVAL_S
    max_orders_per_min: int = 20  # MSA_MAX_ORDERS_PER_MIN (runaway order guard)
    max_clock_skew_ms: float = 2_000.0  # MSA_MAX_CLOCK_SKEW_MS

    # Fractional-contract mode (paper only): targets keep their fractional size, rounded down to ``lot_step``
    # exec contracts (micro where listed) instead of whole lots, so small accounts can trade every market.
    # Off in the dataclass default (whole lots, as before); ``from_env`` turns it on unless MSA_FRACTIONAL=0.
    fractional: bool = False
    lot_step: float = 0.001  # MSA_LOT_STEP: fractional quantity granularity (exec contracts)
    min_trade_notional: float = DEFAULT_MIN_TRADE_NOTIONAL  # MSA_MIN_TRADE_NOTIONAL: skip fractional fills below (USD)
    min_commission: float = 0.10  # MSA_MIN_COMMISSION: per-fill commission floor in fractional mode (USD)

    # "synthetic" for deterministic offline tests (dataclass default); ``from_env`` — i.e. ``make run`` /
    # ``python -m macrosentiment`` / uvicorn via ``create_app()`` — defaults to "live" real-world feeds.
    feed: str = "synthetic"
    bar_interval_s: float = 0.5
    live_poll_s: float = 15.0
    live_tick_s: float = 3.0
    live_stale_grace_min: float = 15.0
    warmup_days: int = 240
    autostart: bool = True
    history_len: int = 600
    tick_history_len: int = 2400

    # GROK World: CFR Global Conflict Tracker polling. Off in the dataclass default so tests never touch
    # the network; ``from_env`` enables it unless MSA_CONFLICTS=0.
    conflicts_enabled: bool = False
    world_db_path: Path | None = None
    # Conflict trading channel (core/conflict_channel.py): capped, point-in-time ΔF on fear for exposed
    # markets. MSA_CONFLICT_TRADING=0 restores the pre-channel engine exactly. ΔF = min(0.15, weight · P).
    conflict_trading_enabled: bool = True
    conflict_weight: float = 0.15

    # ---- World-risk hardening (2026-12-12). Every default is the risk-reducing / pre-existing-safe choice. ----
    # Guarded regime calibration: reject degenerate quantile remaps and fall back to documented reference
    # thresholds (docs/REGIME_CALIBRATION.md). MSA_REGIME_CALIBRATION_GUARD=0 restores the legacy remap.
    regime_calibration_guard: bool = True
    # Tier-1 event-shock override (engine.on_item path): "contain" (default) = only explicitly relevant roots,
    # at most event_shock_max_roots per item, and NO forced regime change: the root goes reduce-only (new risk
    # blocked, exits/reductions allowed) for event_hold_min. "legacy" = pre-hardening forced PANIC on every
    # mapped root. "off" = never act on single items (fear still sees them via news shock).
    event_shock_mode: str = "contain"
    event_shock_max_roots: int = 1
    event_hold_min: float = 60.0
    # H3 headline trades: require explicit commodity relevance and a genuine tier-1 source.
    h3_require_relevance: bool = True
    h3_require_tier1: bool = True
    # Stale CFR conflict feed: "global" (default, unchanged) blocks new risk on every root; "per_root" is the
    # tested degraded mode: blocks only roots whose last-known conflict dF is material, others are flagged.
    conflict_gate_mode: str = "global"
    conflict_gate_material_df: float = 0.05
    # Study toggle: False zeroes BOTH the CFR conflict dF and the news-impulse input to news shock; nothing else
    # changes (weights, gates, regime logic identical). Research/A-B use only.
    world_risk_inputs: bool = True
    # Point-in-time provenance archive (prov_* tables) and feed-stall alerts.
    provenance_enabled: bool = True
    feed_alert_news_stall_min: float = 30.0
    feed_alert_cfr_stall_h: float = 48.0

    # Pre-trade edge-vs-cost suppression gate (suppresses risk-increasing entries whose expected edge < friction).
    # Off in the dataclass default so legacy synthetic tests keep their exact trade counts; ``from_env`` turns it
    # on by default unless MSA_EDGE_COST_GATE=0. The pre-trade meter itself is always computed and surfaced.
    edge_cost_gate_enabled: bool = False
    edge_cost_min_ratio: float = 1.0
    roll_alert_days: int = 3

    # Live-run parameter lock (prevents mid-session parameter churn from corrupting the live track record).
    # None => auto: locked on ``feed == "live"``, unlocked on ``feed == "synthetic"``. Manual slider/preset
    # edits while locked are routed into isolated shadow/paper sleeves instead of mutating the live book.
    live_config_lock: bool | None = None

    # Optional official agency keys
    eia_api_key: str | None = None
    fred_api_key: str | None = None

    # Barchart OnDemand (https://www.barchart.com/ondemand/api): opt-in primary futures bars/quotes/options provider
    # with automatic CNBC/Cboe fallback. The key is a secret: never part of ``effective_config`` / ``config_hash``.
    barchart_api_key: str | None = None
    barchart_base_url: str = "https://ondemand.websol.barchart.com"
    barchart_options_enabled: bool = True

    @property
    def is_live_locked(self) -> bool:
        return (self.feed == "live") if self.live_config_lock is None else bool(self.live_config_lock)

    @property
    def strategy_profile(self) -> str:
        return self.profile.name

    @property
    def eff_sigma_target(self) -> float:
        """Vol target actually used by the direction book (base × profile size multiplier)."""
        return self.sigma_target_ann * self.profile.size_mult

    @property
    def eff_book_risk_frac(self) -> float:
        """Per-trade stop-risk fraction actually used (base × profile risk multiplier)."""
        return self.book_risk_frac * self.profile.risk_mult

    @classmethod
    def from_env(cls, default_feed: str | None = None) -> Settings:
        d = cls()
        fb_feed = default_feed or "live"
        universe_env = (os.environ.get("MSA_UNIVERSE") or "").strip().lower()
        if universe_env:
            if universe_env not in UNIVERSE_GROUPS:
                raise ValueError(
                    f"unknown MSA_UNIVERSE {universe_env!r}; choose one of {sorted(UNIVERSE_GROUPS)}"
                )
            default_roots = UNIVERSE_GROUPS[universe_env]
        elif _env_bool("MSA_PILOT_CONCENTRATED", False):
            default_roots = PILOT_CONCENTRATED_ROOTS
        else:
            default_roots = d.active_roots
        active_roots = _parse_roots(os.environ.get("MSA_ACTIVE_ROOTS"), default_roots)
        raw_sel = os.environ.get("MSA_SELECTED_ROOT")
        if raw_sel:
            sel_root = raw_sel.strip().upper()
        elif d.selected_root in active_roots:
            sel_root = d.selected_root
        else:
            sel_root = active_roots[0]
        return cls(
            host=os.environ.get("MSA_HOST", d.host),
            port=int(os.environ.get("MSA_PORT", d.port)),
            api_token=_read_api_token(),
            db_path=Path(os.environ.get("MSA_DB_PATH", d.db_path)),
            frontend_dist=Path(os.environ.get("MSA_FRONTEND_DIST", d.frontend_dist)),
            strategies_dir=Path(os.environ.get("MSA_STRATEGIES_DIR", d.strategies_dir)),
            starting_equity=float(os.environ.get("MSA_STARTING_EQUITY", d.starting_equity)),
            active_roots=active_roots,
            selected_root=sel_root,
            prefer_micro=_env_bool("MSA_PREFER_MICRO", d.prefer_micro),
            sigma_target_ann=float(os.environ.get("MSA_SIGMA_TARGET", d.sigma_target_ann)),
            book_risk_frac=float(os.environ.get("MSA_BOOK_RISK_FRAC", d.book_risk_frac)),
            tbill_rate=float(os.environ.get("MSA_TBILL_RATE", d.tbill_rate)),
            profile=profile_from_env(),
            fear_kappa=max(0.05, min(2.0, float(os.environ.get("MSA_FEAR_KAPPA", d.fear_kappa)))),
            fear_floor=max(0.20, min(0.75, float(os.environ.get("MSA_FEAR_FLOOR", d.fear_floor)))),
            pre_event_trim_enabled=_env_bool("MSA_PRE_EVENT_TRIM", d.pre_event_trim_enabled),
            pre_event_keep_mult=max(
                0.10, min(1.0, float(os.environ.get("MSA_PRE_EVENT_KEEP_MULT", d.pre_event_keep_mult)))
            ),
            execution_adapter=(
                exec_adapter := os.environ.get("MSA_EXECUTION_ADAPTER", d.execution_adapter).strip().lower()
            ),
            broker_account_id=os.environ.get("MSA_BROKER_ACCOUNT_ID", d.broker_account_id).strip(),
            ibkr_mode=os.environ.get("MSA_IBKR_MODE", d.ibkr_mode).strip().lower() or d.ibkr_mode,
            ibkr_host=os.environ.get("MSA_IBKR_HOST", d.ibkr_host).strip() or d.ibkr_host,
            ibkr_port=int(os.environ.get("MSA_IBKR_PORT", d.ibkr_port)),
            ibkr_base_url=(os.environ.get("MSA_IBKR_BASE_URL", "").strip() or None),
            ibkr_verify_ssl=_env_bool("MSA_IBKR_VERIFY_SSL", d.ibkr_verify_ssl),
            oos_gate_path=Path(os.environ.get("MSA_OOS_GATE_PATH", d.oos_gate_path)),
            require_oos_gate_for_live=_env_bool("MSA_REQUIRE_OOS_GATE", d.require_oos_gate_for_live),
            anxiety_mult=float(os.environ.get("MSA_ANXIETY_MULT", d.anxiety_mult)),
            live_pilot_stage=int(os.environ.get("MSA_LIVE_PILOT_STAGE", d.live_pilot_stage)),
            stage_approval_path=Path(os.environ.get("MSA_STAGE_APPROVAL_PATH", d.stage_approval_path)),
            reconcile_interval_s=float(os.environ.get("MSA_RECONCILE_INTERVAL_S", d.reconcile_interval_s)),
            max_orders_per_min=max(1, int(os.environ.get("MSA_MAX_ORDERS_PER_MIN", d.max_orders_per_min))),
            max_clock_skew_ms=float(os.environ.get("MSA_MAX_CLOCK_SKEW_MS", d.max_clock_skew_ms)),
            margin_model=(
                os.environ.get(
                    "MSA_MARGIN_MODEL",
                    "cme" if exec_adapter in {"ibkr", "tradovate", "rithmic"} else d.margin_model,
                )
                .strip()
                .lower()
                or ("cme" if exec_adapter in {"ibkr", "tradovate", "rithmic"} else d.margin_model)
            ),
            cfd_max_portfolio_leverage=max(
                1.0, float(os.environ.get("MSA_CFD_MAX_PORTFOLIO_LEVERAGE", d.cfd_max_portfolio_leverage))
            ),
            cfd_min_mco_buffer=max(1.0, float(os.environ.get("MSA_CFD_MIN_MCO_BUFFER", d.cfd_min_mco_buffer))),
            cfd_dated=_env_bool("MSA_CFD_DATED", d.cfd_dated),
            fractional=False if exec_adapter != "paper" else _env_bool("MSA_FRACTIONAL", True),
            lot_step=float(os.environ.get("MSA_LOT_STEP", d.lot_step)),
            min_trade_notional=float(os.environ.get("MSA_MIN_TRADE_NOTIONAL", d.min_trade_notional)),
            min_commission=float(os.environ.get("MSA_MIN_COMMISSION", d.min_commission)),
            seed=int(os.environ.get("MSA_SEED", d.seed)),
            feed=os.environ.get("MSA_FEED", fb_feed).strip().lower(),
            bar_interval_s=float(os.environ.get("MSA_BAR_INTERVAL_S", d.bar_interval_s)),
            live_poll_s=float(os.environ.get("MSA_LIVE_POLL_S", d.live_poll_s)),
            live_tick_s=float(os.environ.get("MSA_LIVE_TICK_S", d.live_tick_s)),
            live_stale_grace_min=float(os.environ.get("MSA_LIVE_STALE_GRACE_MIN", d.live_stale_grace_min)),
            warmup_days=int(os.environ.get("MSA_WARMUP_DAYS", d.warmup_days)),
            autostart=_env_bool("MSA_AUTOSTART", d.autostart),
            history_len=int(os.environ.get("MSA_HISTORY_LEN", d.history_len)),
            tick_history_len=int(os.environ.get("MSA_TICK_HISTORY_LEN", d.tick_history_len)),
            conflicts_enabled=_env_bool("MSA_CONFLICTS", True),
            world_db_path=Path(os.environ["MSA_WORLD_DB_PATH"]) if os.environ.get("MSA_WORLD_DB_PATH") else None,
            conflict_trading_enabled=_env_bool("MSA_CONFLICT_TRADING", d.conflict_trading_enabled),
            conflict_weight=float(os.environ.get("MSA_CONFLICT_WEIGHT", d.conflict_weight)),
            regime_calibration_guard=_env_bool("MSA_REGIME_CALIBRATION_GUARD", d.regime_calibration_guard),
            event_shock_mode=(os.environ.get("MSA_EVENT_SHOCK_MODE", d.event_shock_mode).strip().lower()
                              if os.environ.get("MSA_EVENT_SHOCK_MODE", d.event_shock_mode).strip().lower()
                              in ("contain", "legacy", "off") else "contain"),
            event_shock_max_roots=max(0, int(os.environ.get("MSA_EVENT_SHOCK_MAX_ROOTS", d.event_shock_max_roots))),
            event_hold_min=max(0.0, float(os.environ.get("MSA_EVENT_HOLD_MIN", d.event_hold_min))),
            h3_require_relevance=_env_bool("MSA_H3_REQUIRE_RELEVANCE", d.h3_require_relevance),
            h3_require_tier1=_env_bool("MSA_H3_REQUIRE_TIER1", d.h3_require_tier1),
            conflict_gate_mode=("per_root" if os.environ.get("MSA_CONFLICT_GATE_MODE", "").strip().lower()
                                == "per_root" else "global"),
            conflict_gate_material_df=float(
                os.environ.get("MSA_CONFLICT_GATE_MATERIAL_DF", d.conflict_gate_material_df)
            ),
            world_risk_inputs=_env_bool("MSA_WORLD_RISK_INPUTS", d.world_risk_inputs),
            provenance_enabled=_env_bool("MSA_PROVENANCE", d.provenance_enabled),
            feed_alert_news_stall_min=float(
                os.environ.get("MSA_FEED_ALERT_NEWS_STALL_MIN", d.feed_alert_news_stall_min)
            ),
            feed_alert_cfr_stall_h=float(os.environ.get("MSA_FEED_ALERT_CFR_STALL_H", d.feed_alert_cfr_stall_h)),
            edge_cost_gate_enabled=_env_bool("MSA_EDGE_COST_GATE", True),
            edge_cost_min_ratio=float(os.environ.get("MSA_EDGE_COST_MIN_RATIO", d.edge_cost_min_ratio)),
            roll_alert_days=max(1, int(os.environ.get("MSA_ROLL_ALERT_DAYS", d.roll_alert_days))),
            live_config_lock=(
                _env_bool("MSA_LIVE_CONFIG_LOCK", True) if os.environ.get("MSA_LIVE_CONFIG_LOCK") is not None else None
            ),
            eia_api_key=os.environ.get("EIA_API_KEY") or os.environ.get("MSA_EIA_API_KEY") or None,
            fred_api_key=os.environ.get("FRED_API_KEY") or os.environ.get("MSA_FRED_API_KEY") or None,
            barchart_api_key=_read_secret_file_or_env(
                "BARCHART_API_KEY_FILE", "BARCHART_API_KEY", "MSA_BARCHART_API_KEY"
            ),
            barchart_base_url=(
                os.environ.get("BARCHART_BASE_URL") or os.environ.get("MSA_BARCHART_BASE_URL") or d.barchart_base_url
            ).strip().rstrip("/"),
            barchart_options_enabled=_env_bool("MSA_BARCHART_OPTIONS", d.barchart_options_enabled),
        )


# ---- Effective-config snapshot & hash (audit trail) --------------------------------------------------------
# Every run records exactly which knobs it traded with. The hash covers only values that change behaviour
# (never secrets, host/port or paths), so two runs with the same hash are comparable and a runtime change
# (profile slider, preset switch) produces a new hash that the Sentinel can alert on.

CONFIG_SCHEMA = "msa-config.v1"


def _git_describe() -> dict[str, Any]:
    """Best-effort ``{sha, dirty}`` of the checkout (None values when git is unavailable)."""
    out: dict[str, Any] = {"git_sha": None, "git_dirty": None}
    try:
        sha = subprocess.run(
            ["git", "-C", str(_REPO_ROOT), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=3, check=False,
        )
        if sha.returncode == 0:
            out["git_sha"] = sha.stdout.strip() or None
            st = subprocess.run(
                ["git", "-C", str(_REPO_ROOT), "status", "--porcelain", "--untracked-files=no"],
                capture_output=True, text=True, timeout=3, check=False,
            )
            out["git_dirty"] = bool(st.stdout.strip()) if st.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        pass
    return out


def effective_config(
    settings: Settings,
    *,
    profile_name: str,
    profile_weights: dict[str, float],
    profile_effective: dict[str, Any],
    profile_base: dict[str, Any],
    sizing_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Behaviour-relevant configuration the engine is *actually* trading with right now."""
    cfg: dict[str, Any] = {
        "schema": CONFIG_SCHEMA,
        "feed": settings.feed,
        "starting_equity": settings.starting_equity,
        "active_roots": sorted(settings.active_roots),
        "prefer_micro": settings.prefer_micro,
        "sigma_target_ann": settings.sigma_target_ann,
        "book_risk_frac": settings.book_risk_frac,
        "sigma_target_eff": settings.eff_sigma_target,
        "book_risk_frac_eff": settings.eff_book_risk_frac,
        "tbill_rate": settings.tbill_rate,
        "fractional": settings.fractional,
        "lot_step": settings.lot_step,
        "min_trade_notional": settings.min_trade_notional,
        "min_commission": settings.min_commission,
        "conflict_trading": settings.conflict_trading_enabled,
        "conflict_weight": settings.conflict_weight,
        "regime_calibration_guard": settings.regime_calibration_guard,
        "event_shock_mode": settings.event_shock_mode,
        "event_shock_max_roots": settings.event_shock_max_roots,
        "event_hold_min": settings.event_hold_min,
        "h3_require_relevance": settings.h3_require_relevance,
        "h3_require_tier1": settings.h3_require_tier1,
        "conflict_gate_mode": settings.conflict_gate_mode,
        "world_risk_inputs": settings.world_risk_inputs,
        "edge_cost_gate_enabled": settings.edge_cost_gate_enabled,
        "edge_cost_min_ratio": settings.edge_cost_min_ratio,
        "fear_floor": settings.fear_floor,
        "pre_event_trim_enabled": settings.pre_event_trim_enabled,
        "pre_event_keep_mult": settings.pre_event_keep_mult,
        "anxiety_mult": settings.anxiety_mult,
        "margin_model": settings.margin_model,
        "cfd_max_portfolio_leverage": settings.cfd_max_portfolio_leverage,
        "cfd_min_mco_buffer": settings.cfd_min_mco_buffer,
        "cfd_dated": settings.cfd_dated,
        "require_oos_gate_for_live": settings.require_oos_gate_for_live,
        "live_pilot_stage": settings.live_pilot_stage,
        "max_orders_per_min": settings.max_orders_per_min,
        "reconcile_interval_s": settings.reconcile_interval_s,
        "warmup_days": settings.warmup_days,
        "seed": settings.seed,
        "strategy_profile": profile_name,
        "profile": profile_base,
        "profile_weights": {k: round(float(v), 6) for k, v in sorted(profile_weights.items())},
        "profile_effective": profile_effective,
    }
    if sizing_overrides:
        cfg["sizing_overrides"] = sizing_overrides
    if settings.direction_variant != "base":
        cfg["direction_variant"] = settings.direction_variant
    if settings.fear_mode != "base":
        cfg["fear_mode"] = settings.fear_mode
    return cfg


def config_hash(cfg: dict[str, Any]) -> str:
    """Stable 16-hex digest of an :func:`effective_config` dict (canonical JSON, sorted keys)."""
    blob = json.dumps(cfg, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def config_diff(old: dict[str, Any], new: dict[str, Any]) -> dict[str, tuple[Any, Any]]:
    """Flat ``{dotted.key: (old, new)}`` of every behaviour-relevant value that changed."""
    out: dict[str, tuple[Any, Any]] = {}

    def walk(prefix: str, a: Any, b: Any) -> None:
        if isinstance(a, dict) and isinstance(b, dict):
            for k in sorted(set(a) | set(b)):
                walk(f"{prefix}{k}.", a.get(k), b.get(k))
        elif a != b:
            out[prefix[:-1]] = (a, b)

    walk("", old, new)
    return out

"""Runtime settings for MacroSentiment Alpha v3.2 Commodities Edition (``MSA_*`` env vars)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from macrosentiment.core.commodity import SPECS

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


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
    "balanced": StrategyProfile(
        name="balanced", size_mult=1.0, risk_mult=1.0, rebalance_band=0.25, entry_threshold=0.0, h3_min_urgency=0.70,
        dir_k_stop=3.0, tactical_horizon_mult=1.0, tactical_k_stop_mult=1.0, tactical_target_r=2.0,
        trail_atr_mult=1.5, trim_frac=0.10, trim_max_cum=0.30, max_margin_frac=0.40, tactical_reserve_frac=0.10,
        max_gap_loss_frac=0.02, tactical_risk_cap_mult=1.0, min_lot_frac=None, hold_frac=None,
    ),
    "active": StrategyProfile(  # larger, more frequent: ×1.75 size, caps lifted ×1.75, tighter/shorter
        name="active", size_mult=1.75, risk_mult=1.75, rebalance_band=0.10, entry_threshold=0.0, h3_min_urgency=0.60,
        dir_k_stop=2.25, tactical_horizon_mult=0.5, tactical_k_stop_mult=0.8, tactical_target_r=1.5,
        trail_atr_mult=1.0, trim_frac=0.15, trim_max_cum=0.40, max_margin_frac=0.70, tactical_reserve_frac=0.175,
        max_gap_loss_frac=0.035, tactical_risk_cap_mult=1.75, min_lot_frac=None, hold_frac=None,
    ),
    "patient": StrategyProfile(  # smaller, held longer: ×0.5 size, higher bar to enter, wider/slower
        name="patient", size_mult=0.5, risk_mult=1.0, rebalance_band=0.50, entry_threshold=0.20, h3_min_urgency=0.80,
        dir_k_stop=4.5, tactical_horizon_mult=2.5, tactical_k_stop_mult=1.5, tactical_target_r=3.0,
        trail_atr_mult=2.5, trim_frac=0.05, trim_max_cum=0.20, max_margin_frac=0.40, tactical_reserve_frac=0.10,
        max_gap_loss_frac=0.02, tactical_risk_cap_mult=1.0, min_lot_frac=0.5, hold_frac=0.75,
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

    # §11.1 Pilot defaults: $250,000 paper equity, Gold + Crude Micro Pilot (MGC + MCL) active
    starting_equity: float = 250_000.0
    active_roots: tuple[str, ...] = ("CL", "GC")
    selected_root: str = "CL"
    prefer_micro: bool = True
    sigma_target_ann: float = 0.10
    book_risk_frac: float = 0.006  # per-trade stop-risk fraction of equity (MSA_BOOK_RISK_FRAC)
    tbill_rate: float = 0.0425
    seed: int = 42
    profile: StrategyProfile = field(default_factory=lambda: STRATEGY_PROFILES["balanced"])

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

    # Optional official agency keys
    eia_api_key: str | None = None
    fred_api_key: str | None = None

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
        return cls(
            host=os.environ.get("MSA_HOST", d.host),
            port=int(os.environ.get("MSA_PORT", d.port)),
            api_token=os.environ.get("MSA_API_TOKEN") or None,
            db_path=Path(os.environ.get("MSA_DB_PATH", d.db_path)),
            frontend_dist=Path(os.environ.get("MSA_FRONTEND_DIST", d.frontend_dist)),
            starting_equity=float(os.environ.get("MSA_STARTING_EQUITY", d.starting_equity)),
            active_roots=_parse_roots(os.environ.get("MSA_ACTIVE_ROOTS"), d.active_roots),
            selected_root=os.environ.get("MSA_SELECTED_ROOT", d.selected_root).strip().upper(),
            prefer_micro=_env_bool("MSA_PREFER_MICRO", d.prefer_micro),
            sigma_target_ann=float(os.environ.get("MSA_SIGMA_TARGET", d.sigma_target_ann)),
            book_risk_frac=float(os.environ.get("MSA_BOOK_RISK_FRAC", d.book_risk_frac)),
            tbill_rate=float(os.environ.get("MSA_TBILL_RATE", d.tbill_rate)),
            profile=profile_from_env(),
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
            eia_api_key=os.environ.get("EIA_API_KEY") or os.environ.get("MSA_EIA_API_KEY") or None,
            fred_api_key=os.environ.get("FRED_API_KEY") or os.environ.get("MSA_FRED_API_KEY") or None,
        )

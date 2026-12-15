"""Commodity hypotheses, causal predicates, episodes, declustering, and locks (spec v3.2 §4.4, §5, §6)."""

from __future__ import annotations

import os
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from macrosentiment.config import STRATEGY_PROFILES
from macrosentiment.core.commodity import SPECS
from macrosentiment.core.features import CommodityBar, CommodityFeatures, WilderAtr
from macrosentiment.core.regime import Regime, RegimeParams

# Single source of truth for default overlay/tactical parameters (rebalanced `balanced` profile).
_BALANCED_DEFAULTS = STRATEGY_PROFILES["balanced"]


class Action(StrEnum):
    DIRECTION_BOOK = "DIRECTION_BOOK"
    LONG = "LONG"
    SHORT = "SHORT"
    REDUCE = "REDUCE"
    TACTICAL_SHORT = "TACTICAL_SHORT"


@dataclass(frozen=True)
class NarrativeClusterSummary:
    cluster_id: str
    channel: str  # SUPPLY_DISRUPTION | POLICY_OPEC | WEATHER_CROP | DEMAND_SHOCK | ...
    commodities: tuple[str, ...]
    urgency: float
    price_direction: dict[str, int]  # root -> {-1, 0, +1}
    first_ts: datetime
    latest_ts: datetime
    shock_high: float = 0.0
    shock_low: float = 0.0
    retracted: bool = False
    rumor_only: bool = False
    relevant: tuple[str, ...] = ()  # roots with explicit commodity relevance (world-risk hardening)
    tier1: bool = False  # at least one item came from a genuine tier-1 source
    item_count: int = 1  # distinct (de-duplicated) headlines merged into the cluster (corroboration)
    shock_high_by_root: dict[str, float] = field(default_factory=dict)  # per-root price range in the shock window
    shock_low_by_root: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Candidate:
    hypothesis: str
    action: Action
    root: str
    contract: str  # contract month code to trade (2nd listed for H1; held for others)
    lock_key: str
    reason: str
    sleeve: str = "overlay"  # direction | overlay | tactical
    stop_atr: float = 0.0
    k_stop: float = 2.0
    target_r: float = _BALANCED_DEFAULTS.tactical_target_r
    horizon: timedelta = timedelta(days=5)
    risk_frac: float = 0.0015
    reduce_fraction: float = _BALANCED_DEFAULTS.trim_frac
    max_cum_reduce: float = _BALANCED_DEFAULTS.trim_max_cum


# ---- Episodes & Universe-wide Declustering (§4.4, §10.1) ----------------------------------


@dataclass
class Episode:
    id: str
    commodity: str
    kind: str  # panic | euphoria | crowded_short
    opened_at: datetime
    closed_at: datetime | None = None

    @property
    def active(self) -> bool:
        return self.closed_at is None


class EpisodeTracker:
    """Tracks regime/predicate episodes per commodity with a 24h merge window (§4.4).

    Episode IDs carry the commodity root (e.g. ``CL:panic:1``) and NEVER reset on a contract roll.
    """

    def __init__(self, commodity: str, kind: str, merge_window: timedelta = timedelta(hours=24)) -> None:
        self.commodity = commodity
        self.kind = kind
        self.merge_window = merge_window
        self.seq = 0
        self.episodes: list[Episode] = []

    @property
    def current_id(self) -> str:
        if self.episodes:
            return self.episodes[-1].id
        return f"{self.commodity}:{self.kind}:0"

    def update(self, now: datetime, is_in_state: bool) -> str:
        if is_in_state:
            if not self.episodes:
                self.seq += 1
                ep = Episode(f"{self.commodity}:{self.kind}:{self.seq}", self.commodity, self.kind, now)
                self.episodes.append(ep)
            else:
                last = self.episodes[-1]
                if last.closed_at is not None:
                    if now - last.closed_at <= self.merge_window:
                        last.closed_at = None  # merge within 24h window
                    else:
                        self.seq += 1
                        ep = Episode(
                            f"{self.commodity}:{self.kind}:{self.seq}",
                            self.commodity,
                            self.kind,
                            now,
                        )
                        self.episodes.append(ep)
        elif self.episodes and self.episodes[-1].closed_at is None:
            self.episodes[-1].closed_at = now
        return self.current_id

    def snapshot(self) -> dict[str, Any]:
        return {
            "commodity": self.commodity,
            "kind": self.kind,
            "seq": self.seq,
            "episodes": [
                {
                    "id": e.id,
                    "commodity": e.commodity,
                    "kind": e.kind,
                    "opened_at": e.opened_at.isoformat(),
                    "closed_at": e.closed_at.isoformat() if e.closed_at else None,
                }
                for e in self.episodes[-50:]
            ],
        }

    @classmethod
    def from_snapshot(cls, snap: dict[str, Any]) -> EpisodeTracker:
        tr = cls(snap["commodity"], snap["kind"])
        tr.seq = int(snap.get("seq", 0))
        tr.episodes = [
            Episode(
                id=e["id"],
                commodity=e["commodity"],
                kind=e["kind"],
                opened_at=datetime.fromisoformat(e["opened_at"]),
                closed_at=datetime.fromisoformat(e["closed_at"]) if e.get("closed_at") else None,
            )
            for e in snap.get("episodes", [])
        ]
        return tr


def decluster(
    episodes: Sequence[Episode],
    now: datetime,
    pad: timedelta = timedelta(days=2),
) -> list[list[Episode]]:
    """Single-linkage universe-wide declustering over [opened_at, (closed_at or now) + 2d] (§4.4)."""
    if not episodes:
        return []
    ordered = sorted(episodes, key=lambda e: e.opened_at)
    clusters: list[list[Episode]] = [[ordered[0]]]
    cur_end = (ordered[0].closed_at or now) + pad
    for ep in ordered[1:]:
        ep_end = (ep.closed_at or now) + pad
        if ep.opened_at <= cur_end:
            clusters[-1].append(ep)
            if ep_end > cur_end:
                cur_end = ep_end
        else:
            clusters.append([ep])
            cur_end = ep_end
    return clusters


# ---- Panama-adjusted 1h aggregation & causal t+2 fractal swing divergence (§6.1) ----------


@dataclass(frozen=True)
class HourBar:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    g_tilde: float

    @property
    def true_range(self) -> float:
        return self.high - self.low


@dataclass(frozen=True)
class SwingDivergence:
    kind: str  # "high" | "low"
    fractal_ts: datetime


class HourlyAggregator:
    """Builds 1h Panama-adjusted bars from 5m bars so contract rolls never create fake swings."""

    def __init__(self, maxlen: int = 96, atr_period: int = 14) -> None:
        self.bars: deque[HourBar] = deque(maxlen=maxlen)
        self.atr = WilderAtr(atr_period)
        self._cur: list[tuple[CommodityBar, float]] = []
        self._last_high_fractal: HourBar | None = None
        self._last_low_fractal: HourBar | None = None
        self.latest_divergence: SwingDivergence | None = None

    def update(self, bar: CommodityBar, g_tilde: float) -> HourBar | None:
        self.latest_divergence = None
        if not bar.active_session:
            return None
        self._cur.append((bar, g_tilde))
        if (bar.bar_of_day + 1) % 12 == 0 or bar.session_close:
            hb = HourBar(
                ts=bar.ts,
                open=self._cur[0][0].panama_open,
                high=max(b.panama_high for b, _ in self._cur),
                low=min(b.panama_low for b, _ in self._cur),
                close=bar.panama_close,
                g_tilde=g_tilde,
            )
            self._cur = []
            self.bars.append(hb)
            self.atr.update(hb.high, hb.low, hb.close)
            self._check_causal_fractal()
            return hb
        return None

    def _check_causal_fractal(self) -> None:
        """Causal t+2 5-bar fractal confirmation: bar[-3] confirmed only after bar[-2] and bar[-1]."""
        if len(self.bars) < 5:
            return
        b0, b1, mid, b3, b4 = list(self.bars)[-5:]
        if mid.high > max(b0.high, b1.high, b3.high, b4.high):
            if (
                self._last_high_fractal is not None
                and mid.high > self._last_high_fractal.high
                and mid.g_tilde < self._last_high_fractal.g_tilde - 0.15
            ):
                self.latest_divergence = SwingDivergence("high", mid.ts)
            self._last_high_fractal = mid
        if mid.low < min(b0.low, b1.low, b3.low, b4.low):
            if (
                self._last_low_fractal is not None
                and mid.low < self._last_low_fractal.low
                and mid.g_tilde > self._last_low_fractal.g_tilde + 0.15
            ):
                self.latest_divergence = SwingDivergence("low", mid.ts)
            self._last_low_fractal = mid


# ---- Predicates (§6.1) --------------------------------------------------------------------

ACTIVE_HOURS_24_BARS = 24 * 12


def fear_decelerating(f_vel_hist: deque[float], v_fast: float = 1.5) -> bool:
    if len(f_vel_hist) < 7:
        return False
    recent = list(f_vel_hist)[-ACTIVE_HOURS_24_BARS:]
    return max(recent) >= v_fast and all(v < 0.0 for v in recent[-6:])


def price_holding(hours: HourlyAggregator) -> bool:
    bars = list(hours.bars)
    if len(bars) < 24:
        return False
    window = bars[-24:]
    shock = max(window, key=lambda b: b.true_range)
    recent, prior = bars[-4:], bars[-24:-4]
    no_new_low = min(b.low for b in recent) > min(b.low for b in prior)
    return no_new_low and bars[-1].close > (shock.high + shock.low) / 2.0


def fear_rising(features: CommodityFeatures, params: RegimeParams) -> bool:
    return features.f_vel > 0.0 and features.f_tilde >= params.anx_enter


def crowded_short(features: CommodityFeatures, params: RegimeParams) -> bool:
    return features.g_tilde <= -params.euph_enter_g and features.f_tilde <= 0.5 and not features.structural_stress


def greed_rolling_over(g_hist: deque[float], peak_min: float = 1.5, drop: float = 0.5) -> bool:
    if not g_hist:
        return False
    peak = max(g_hist)
    return peak >= peak_min and g_hist[-1] < peak - drop


def greed_turning_up(g_hist: deque[float], trough_max: float = -1.5, bounce: float = 0.5) -> bool:
    if not g_hist:
        return False
    trough = min(g_hist)
    return trough <= trough_max and g_hist[-1] > trough + bounce


def post_shock_hold(
    cluster: NarrativeClusterSummary,
    root: str,
    panama_close: float,
    atr_1h: float | None,
    now: datetime,
) -> bool:
    """§6.1 / §6.3: Cluster aged 30m..12h, not rumoured/retracted, holding move direction."""
    if cluster.retracted or cluster.rumor_only or atr_1h is None or atr_1h <= 0:
        return False
    age_min = (now - cluster.first_ts).total_seconds() / 60.0
    if not (30.0 <= age_min <= 720.0):
        return False
    side = cluster.price_direction.get(root, 0)
    if side == 0:
        return False
    if root in cluster.shock_high_by_root and root in cluster.shock_low_by_root:
        sh, sl = cluster.shock_high_by_root[root], cluster.shock_low_by_root[root]
    else:
        sh, sl = cluster.shock_high, cluster.shock_low
        if sh == 0.0 and sl == 0.0:
            return False  # no recorded shock range: price confirmation impossible -> never assume it is holding
    if sh > sl:
        mid = 0.5 * (sh + sl)
        return panama_close >= mid if side > 0 else panama_close <= mid
    # Degenerate range (a single observation): require a break beyond it in the cluster's direction.
    return panama_close > sh if side > 0 else panama_close < sl


# ---- Signal Context & Hypothesis Register (§5) --------------------------------------------


@dataclass
class SignalContext:
    root: str
    bar: CommodityBar
    features: CommodityFeatures
    regime: Regime
    regime_params: RegimeParams
    panic_episode_id: str
    euphoria_episode_id: str
    crowded_short_episode_id: str
    panic_h1_eligible: bool
    hours: HourlyAggregator
    f_vel_hist: deque[float]
    g_hist: deque[float]
    direction_position: int  # signed contracts held in the direction book
    in_roll_window: bool
    event_blackout: bool
    active_clusters: Sequence[NarrativeClusterSummary] = ()
    credit_stress_active: bool = False
    h3_min_urgency: float = _BALANCED_DEFAULTS.h3_min_urgency  # single source of truth: balanced profile (0.65)
    h3_require_relevance: bool = False  # engine passes Settings.h3_require_relevance (default True)
    h3_require_tier1: bool = False  # engine passes Settings.h3_require_tier1 (default True)
    trim_frac: float = _BALANCED_DEFAULTS.trim_frac  # engine passes the active profile's overlay trim step
    trim_max_cum: float = _BALANCED_DEFAULTS.trim_max_cum  # ... and its cumulative overlay trim cap
    suppressed: list[tuple[str, str, str]] = field(default_factory=list)  # (hypothesis, cluster_id, reason)

    @property
    def atr_1d(self) -> float | None:
        return self.features.atr_1d

    @property
    def atr_1h(self) -> float | None:
        return self.hours.atr.value


@dataclass
class Hypothesis:
    id: str
    name: str
    action: Action
    track: str
    description: str
    enabled: bool = True
    implemented: bool = True
    research_only: bool = False

    def evaluate(self, ctx: SignalContext) -> Candidate | None:  # pragma: no cover
        return None


@dataclass
class DirectionBookHypothesis(Hypothesis):
    """Registered core direction-book predictor (H5 Carry / H6 Trend), rebalanced daily (§5.1)."""

    def evaluate(self, ctx: SignalContext) -> Candidate | None:
        return None  # evaluated at daily settlement rebalance via sizing_c.target_contracts


@dataclass
class H1DemandMacroPanic(Hypothesis):
    """§5 H1: DEMAND_COLLAPSE / MACRO_LIQUIDATION Panic + curve_not_breaking -> LONG 2nd contract."""

    def evaluate(self, ctx: SignalContext) -> Candidate | None:
        if (
            ctx.regime is not Regime.PANIC
            or not ctx.panic_h1_eligible
            or ctx.atr_1d is None
            or ctx.in_roll_window
            or ctx.event_blackout
            or ctx.credit_stress_active
            or ctx.features.non_positive_price
        ):
            return None
        if not (
            fear_decelerating(ctx.f_vel_hist, ctx.regime_params.panic_vel_fast)
            and price_holding(ctx.hours)
            and ctx.features.curve_not_breaking
        ):
            return None
        return Candidate(
            hypothesis=self.id,
            action=Action.LONG,
            root=ctx.root,
            contract=ctx.features.second_contract,
            lock_key=ctx.panic_episode_id,
            reason="Demand/Macro PANIC + decelerating F + 1h hold + curve_not_breaking (2nd contract)",
            sleeve="tactical",
            stop_atr=ctx.atr_1d,
            k_stop=2.0,
            target_r=_BALANCED_DEFAULTS.tactical_target_r,
            horizon=timedelta(days=10),
            risk_frac=0.0015,
        )


@dataclass
class H2aCrowdedLongTrim(Hypothesis):
    """§5 H2a: EUPHORIA + stretched up + greed rollover -> profile-sized trim of direction-book long
    (balanced 8% step / 25% cap; patient 5% / 20%; active 15% / 40%)."""

    def evaluate(self, ctx: SignalContext) -> Candidate | None:
        if ctx.regime is not Regime.EUPHORIA or ctx.direction_position <= 0:
            return None
        if ctx.features.stretch < 2.5:
            return None
        if not greed_rolling_over(ctx.g_hist, peak_min=ctx.regime_params.euph_enter_g):
            return None
        pct = int(round(ctx.trim_frac * 100))
        return Candidate(
            hypothesis=self.id,
            action=Action.REDUCE,
            root=ctx.root,
            contract=ctx.features.held_contract,
            lock_key=ctx.euphoria_episode_id,
            reason=f"EUPHORIA + stretch >= 2.5 + G rolling over -> {pct}% long trim",
            sleeve="overlay",
            reduce_fraction=ctx.trim_frac,
            max_cum_reduce=ctx.trim_max_cum,
        )


@dataclass
class H2aSCrowdedShortTrim(Hypothesis):
    """§5 H2a-S: crowded_short + stretched down + G turning up -> profile-sized trim of direction-book short."""

    def evaluate(self, ctx: SignalContext) -> Candidate | None:
        if ctx.direction_position >= 0 or not crowded_short(ctx.features, ctx.regime_params):
            return None
        if ctx.features.stretch > -2.5:
            return None
        if not greed_turning_up(ctx.g_hist, trough_max=-ctx.regime_params.euph_enter_g):
            return None
        pct = int(round(ctx.trim_frac * 100))
        return Candidate(
            hypothesis=self.id,
            action=Action.REDUCE,
            root=ctx.root,
            contract=ctx.features.held_contract,
            lock_key=ctx.crowded_short_episode_id,
            reason=f"crowded_short + stretch <= -2.5 + G turning up -> {pct}% short trim",
            sleeve="overlay",
            reduce_fraction=ctx.trim_frac,
            max_cum_reduce=ctx.trim_max_cum,
        )


@dataclass
class H4aSwingDivergenceTrim(Hypothesis):
    """§5 H4a: Causal t+2 1h fractal greed divergence -> profile-sized trim of direction book."""

    def evaluate(self, ctx: SignalContext) -> Candidate | None:
        div = ctx.hours.latest_divergence
        if div is None or ctx.direction_position == 0:
            return None
        pct = int(round(ctx.trim_frac * 100))
        if div.kind == "high" and ctx.direction_position > 0:
            return Candidate(
                hypothesis=self.id,
                action=Action.REDUCE,
                root=ctx.root,
                contract=ctx.features.held_contract,
                lock_key=f"{ctx.root}:swing:{div.fractal_ts.isoformat()}",
                reason=f"Causal t+2 1h fractal high greed-fade divergence -> {pct}% long trim",
                sleeve="overlay",
                reduce_fraction=ctx.trim_frac,
                max_cum_reduce=ctx.trim_max_cum,
            )
        if div.kind == "low" and ctx.direction_position < 0:
            return Candidate(
                hypothesis=self.id,
                action=Action.REDUCE,
                root=ctx.root,
                contract=ctx.features.held_contract,
                lock_key=f"{ctx.root}:swing:{div.fractal_ts.isoformat()}",
                reason=f"Causal t+2 1h fractal low greed-bounce divergence -> {pct}% short trim",
                sleeve="overlay",
                reduce_fraction=ctx.trim_frac,
                max_cum_reduce=ctx.trim_max_cum,
            )
        return None


H3_ALLOWED_CHANNELS: frozenset[str] = frozenset(
    {
        "POLICY_OPEC",
        "WEATHER_CROP",
        "INFLATION_HAWKISH",
        "DEFLATION_DOVISH",
        "DEMAND_SHOCK",
        "SUPPLY_DISRUPTION",
        "INVENTORY_SURPRISE",
    }
)


@dataclass
class H3CommodityPlaybook(Hypothesis):
    """§5 & §6.3 H3: Tier-1 commodity narrative cluster + post_shock_hold -> continuation."""

    def evaluate(self, ctx: SignalContext) -> Candidate | None:
        spec = SPECS.get(ctx.root)
        if spec is not None and spec.asset_class != "commodity":
            return None  # H3 commodity playbook applies strictly to commodity roots
        if ctx.atr_1h is None or ctx.in_roll_window or ctx.event_blackout or ctx.features.non_positive_price:
            return None
        for cl in ctx.active_clusters:
            if ctx.root not in cl.commodities or cl.urgency < ctx.h3_min_urgency or cl.retracted or cl.rumor_only:
                continue
            if cl.channel not in H3_ALLOWED_CHANNELS:
                continue  # GEOPOLITICAL, CREDIT_LIQUIDITY_STRESS, IDIOSYNCRATIC, ... never trade H3
            if cl.channel == "POLICY_OPEC" and ctx.root not in ("CL", "RB", "HO"):
                continue
            if cl.channel == "WEATHER_CROP" and ctx.root not in (
                "NG", "ZC", "ZS", "ZW", "ZM", "ZL", "KE", "KC", "SB", "CC", "CT",
            ):
                continue
            if cl.channel in ("INFLATION_HAWKISH", "DEFLATION_DOVISH") and ctx.root not in ("GC", "SI"):
                continue
            if cl.channel == "DEMAND_SHOCK" and ctx.credit_stress_active:
                continue
            side_int = cl.price_direction.get(ctx.root, 0)
            if side_int == 0:
                continue
            if not post_shock_hold(cl, ctx.root, ctx.bar.panama_close, ctx.atr_1h, ctx.bar.ts):
                continue
            sup = getattr(ctx, "suppressed", None)
            if getattr(ctx, "h3_require_relevance", False) and ctx.root not in getattr(cl, "relevant", ()):
                if sup is not None:
                    sup.append((self.id, cl.cluster_id, "no_explicit_commodity_relevance"))
                continue
            if getattr(ctx, "h3_require_tier1", False) and not getattr(cl, "tier1", False):
                if sup is not None:
                    sup.append((self.id, cl.cluster_id, "not_tier1_source"))
                continue
            if not getattr(cl, "tier1", False) and getattr(cl, "item_count", 1) < 2:
                if sup is not None:
                    sup.append((self.id, cl.cluster_id, "uncorroborated_secondary_wire"))
                continue  # secondary-wire clusters need corroboration (>= 2 distinct items)
            action = Action.LONG if side_int > 0 else Action.SHORT
            return Candidate(
                hypothesis=self.id,
                action=action,
                root=ctx.root,
                contract=ctx.features.held_contract,
                lock_key=f"{ctx.root}:cluster:{cl.cluster_id}",
                reason=f"Tier-1 {cl.channel} cluster ({cl.cluster_id}) + post_shock_hold",
                sleeve="tactical",
                stop_atr=ctx.atr_1h,
                k_stop=2.5,
                target_r=_BALANCED_DEFAULTS.tactical_target_r,
                horizon=timedelta(days=3),
                risk_frac=0.0025,
            )
        return None


@dataclass
class H2bStandaloneShort(Hypothesis):
    """§5 H2b: Research-only standalone short; disabled until OOS promotion."""

    def evaluate(self, ctx: SignalContext) -> Candidate | None:
        return None


def default_hypotheses() -> list[Hypothesis]:
    # Operator promotion path for H2b (spec §5: research-only until it beats the direction
    # book net of roll costs). MSA_ENABLE_H2B=1 lifts the research-only gate so the audited
    # POST /api/hypotheses/H2b toggle can enable it; the default stays research-only.
    h2b_promoted = os.environ.get("MSA_ENABLE_H2B", "").strip().lower() in {"1", "true", "yes", "on"}
    trim_pct = int(round(_BALANCED_DEFAULTS.trim_frac * 100))
    trim_cap = int(round(_BALANCED_DEFAULTS.trim_max_cum * 100))
    return [
        DirectionBookHypothesis(
            id="H5",
            name="Carry (Seasonally Adjusted Roll Yield)",
            action=Action.DIRECTION_BOOK,
            track="Track 1 — Core Direction Book",
            description="Seasonally adjusted F1-F3 annualised roll yield z-score (50% of D_c).",
        ),
        DirectionBookHypothesis(
            id="H6",
            name="Trend (1 / 3 / 12m TSMOM)",
            action=Action.DIRECTION_BOOK,
            track="Track 1 — Core Direction Book",
            description="Stitched held-contract 21/63/252d vol-scaled momentum (50% of D_c).",
        ),
        H1DemandMacroPanic(
            id="H1",
            name="Demand/Macro Panic Rebound (2nd Contract)",
            action=Action.LONG,
            track="Track 2 — Rare-regime pilot (r ≤ 0.15%)",
            description="DEMAND_COLLAPSE or MACRO_LIQUIDATION Panic + curve_not_breaking → LONG 2nd listed contract.",
        ),
        H2aCrowdedLongTrim(
            id="H2a",
            name=f"Euphoria Crowded-Long Trim ({trim_pct}%)",
            action=Action.REDUCE,
            track="Track 1 — Direction Overlay",
            description=f"EUPHORIA + price stretch ≥ 2.5 + G rollover → {trim_pct}% step cut ({trim_cap}% cap).",
        ),
        H2aSCrowdedShortTrim(
            id="H2a-S",
            name=f"Crowded-Short Contango Trim ({trim_pct}%)",
            action=Action.REDUCE,
            track="Track 1 — Direction Overlay",
            description=f"Symmetric mirror: crowded_short + stretch ≤ -2.5 + G bounce → {trim_pct}% step cut.",
        ),
        H4aSwingDivergenceTrim(
            id="H4a",
            name=f"Swing Greed-Divergence Trim ({trim_pct}%)",
            action=Action.REDUCE,
            track="Track 1 — Direction Overlay",
            description=f"Causal t+2 1h Panama fractal divergence vs G~ → {trim_pct}% step cut ({trim_cap}% cap).",
        ),
        H3CommodityPlaybook(
            id="H3",
            name="Commodity Narrative Playbook",
            action=Action.LONG,
            track="Track 1 — Phase 3 Tactical",
            description="Tier-1 supply/OPEC/weather/inventory cluster + post_shock_hold → tactical trade.",
        ),
        H2bStandaloneShort(
            id="H2b",
            name="Standalone Euphoria Tactical Short",
            action=Action.TACTICAL_SHORT,
            track="Operator-promoted (MSA_ENABLE_H2B=1)" if h2b_promoted else "Research only (disabled)",
            description="Standalone tactical short; gated until it beats direction book net of roll costs.",
            enabled=False,
            research_only=not h2b_promoted,
        ),
    ]


# ---- Episode Locks with reserve / consume / release (§4.4, §6.2) --------------------------


@dataclass
class EpisodeLocks:
    """At most one filled action per (hypothesis, commodity_episode_or_swing_key) + post-stop cooldown."""

    stop_cooldown: timedelta = timedelta(hours=12)
    _reserved: set[tuple[str, str]] = field(default_factory=set)
    _consumed: set[tuple[str, str]] = field(default_factory=set)
    _cooldown_until: dict[tuple[str, str], datetime] = field(default_factory=dict)

    def can_enter(self, hypothesis: str, key: str, now: datetime) -> tuple[bool, str]:
        pair = (hypothesis, key)
        if pair in self._consumed or pair in self._reserved:
            return False, f"episode lock ({key})"
        root = key.split(":", 1)[0]
        until = self._cooldown_until.get((hypothesis, root))
        if until is not None and now < until:
            return False, f"post-stop cooldown until {until.isoformat()}"
        return True, ""

    def reserve(self, hypothesis: str, key: str) -> None:
        self._reserved.add((hypothesis, key))

    def consume(self, hypothesis: str, key: str) -> None:
        self._reserved.discard((hypothesis, key))
        self._consumed.add((hypothesis, key))

    def release(self, hypothesis: str, key: str) -> None:
        self._reserved.discard((hypothesis, key))

    def start_cooldown(self, hypothesis: str, root: str, now: datetime) -> None:
        self._cooldown_until[(hypothesis, root)] = now + self.stop_cooldown

    def snapshot(self) -> dict[str, Any]:
        return {
            "consumed": sorted(list(p) for p in self._consumed),
            "cooldown_until": {f"{h}|{r}": dt.isoformat() for (h, r), dt in self._cooldown_until.items()},
        }

    @classmethod
    def from_snapshot(cls, snap: dict[str, Any]) -> EpisodeLocks:
        locks = cls()
        for h, k in snap.get("consumed", []):
            locks._consumed.add((h, k))
        for hr, iso in snap.get("cooldown_until", {}).items():
            h, r = hr.split("|", 1)
            locks._cooldown_until[(h, r)] = datetime.fromisoformat(iso)
        return locks

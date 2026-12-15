"""Per-commodity Fear (F), Greed (G), physical stress, and Carry/Trend (D_c) feature engine (spec v3.2 §3, §5.1).

All rolling statistics use data strictly before the current observation (t-1) to eliminate look-ahead.
Slow-channel statistics accumulate completed daily settlements only and score live intraday ticks;
fast-channel statistics operate on 5-minute Globex bars with phase-aware within-channel weight
renormalisation when live IV is out-of-hours or optional series are absent.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime

from macrosentiment.core.commodity import (
    ContractSpec,
    crack_321,
    implied_lease_rate,
    roll_yield,
    seasonal_norm,
)
from macrosentiment.core.sizing_c import vol_forecast


@dataclass(frozen=True)
class CommodityBar:
    ts: datetime  # bar close time (UTC)
    root: str  # canonical root: CL, NG, GC, SI, HG, ZC, ZS, ZW
    held_contract: str  # e.g. CLF27, GCG27
    second_contract: str  # e.g. CLG27, GCJ27
    third_contract: str  # e.g. CLH27, GCM27
    open: float
    high: float
    low: float
    close: float
    volume: float
    panama_open: float
    panama_high: float
    panama_low: float
    panama_close: float
    f1: float
    f2: float
    f3: float
    tau1: float  # years to expiry of F1
    tau2: float
    tau3: float
    front_month: int  # 1..12 delivery month of F1
    held_ret_1d: float | None = None  # held-contract return on session_close (NaN/None if <= 0)
    pnl_pts_1d: float | None = None
    iv30_pct: float | None = None  # e.g. OVX=51.7, GVZ=25.9, or ETF option IV30 in %
    iv_term_ratio: float | None = None  # IV1m / IV3m
    rr25: float | None = None  # IV(25d call) - IV(25d put) in vol points
    iv_live: bool = False  # True during US RTH when live IV updates intraday
    cot_mm_net_pct_oi: float | None = None  # (MM_long - MM_short) / OI, PIT-gated via pit.asof()
    open_interest: float | None = None
    etf_flow_20d: float | None = None  # 20d net flow proxy for USO/GLD/SLV/UNG
    inventory_z: float | None = None  # PIT seasonal z of EIA/USDA stocks
    rb_price: float | None = None  # NYMEX RBOB USD/gal (for CL 3-2-1 crack)
    ho_price: float | None = None  # NYMEX Heating Oil USD/gal (for CL 3-2-1 crack)
    r_usd: float = 0.0425  # USD T-bill rate (for GC/SI implied lease rate)
    vix: float | None = None  # Cboe VIX cross-asset macro overlay
    dxy_change_20d: float | None = None
    tips_change_20d: float | None = None
    news_impulse: float = 0.0  # commodity-specific fear_pressure impulse >= 0
    news_channel: str | None = None
    bar_of_day: int = 0
    session_close: bool = False
    active_session: bool = True
    rolled_today: bool = False
    limit_locked: bool = False
    # Source freshness (pre-trade sentiment gate). None ⇒ "as of the bar itself" (synthetic / tests).
    iv_asof: datetime | None = None  # when the IV30 value was observed (Cboe index / ETF surface / daily close)
    options_asof: datetime | None = None  # ETF option-surface snapshot time (term ratio, RR25, flow)
    cot_asof: datetime | None = None  # CFTC COT report as-of (event) date
    # Exact same-delivery-month +12m contract close & time-to-expiry (for pre-registered B1 carry sleeve).
    f12m: float | None = None
    tau12m: float | None = None


def validate_commodity_bar(bar: CommodityBar) -> list[str]:
    """Return data-quality faults; an empty list means the bar is usable.

    Note: ``close <= 0`` (e.g. WTI 2020-04-20 at -$37.63) is NOT a corrupt-bar fault — it is
    handled explicitly by the negative-price guard (NaN % return, point P&L preserved, 0 sizing).
    """
    problems: list[str] = []
    for name in (
        "open",
        "high",
        "low",
        "close",
        "panama_open",
        "panama_high",
        "panama_low",
        "panama_close",
        "f1",
        "f2",
        "f3",
        "tau1",
        "tau2",
        "tau3",
        "volume",
        "news_impulse",
    ):
        v = getattr(bar, name)
        if not math.isfinite(v):
            problems.append(f"{name}={v!r}")
    if bar.volume < 0.0:
        problems.append(f"negative volume={bar.volume!r}")
    if not (1 <= bar.front_month <= 12):
        problems.append(f"invalid front_month={bar.front_month!r}")
    if not problems:
        if not (bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high):
            problems.append("inconsistent OHLC")
        if not (bar.tau3 > bar.tau1 >= 0.0):
            problems.append("non-increasing curve tenors")
    if bar.f12m is not None and not math.isfinite(bar.f12m):
        problems.append(f"f12m={bar.f12m!r}")
    if bar.tau12m is not None and (not math.isfinite(bar.tau12m) or bar.tau12m <= bar.tau1):
        problems.append(f"tau12m={bar.tau12m!r}")
    return problems


# ---- statistical primitives (strictly causal t-1) -----------------------------------------


class RollingZ:
    """Rolling winsorised z-score against a trailing window excluding the current observation."""

    def __init__(self, window: int, min_periods: int, sigma_min: float = 1e-6, clip: float | None = 6.0) -> None:
        if window < 2 or not 2 <= min_periods <= window:
            raise ValueError("require window >= 2 and 2 <= min_periods <= window")
        self._buf: deque[float] = deque()
        self._window = window
        self._min = min_periods
        self._sigma_min = sigma_min
        self._clip = clip
        self._sum = 0.0
        self._sumsq = 0.0
        self._since_recompute = 0

    @property
    def ready(self) -> bool:
        return len(self._buf) >= self._min

    def __len__(self) -> int:
        return len(self._buf)

    def std(self) -> float:
        n = len(self._buf)
        if n < 2:
            return 0.0
        mean = self._sum / n
        var = max(self._sumsq / n - mean * mean, 0.0) * n / (n - 1)
        return math.sqrt(var)

    def quantile(self, q: float) -> float | None:
        if not self.ready:
            return None
        return _quantile(sorted(self._buf), q)

    def percentile_rank(self, x: float) -> float | None:
        if not self.ready or not math.isfinite(x):
            return None
        less = sum(1 for v in self._buf if v < x)
        equal = sum(1 for v in self._buf if v == x)
        return (less + 0.5 * equal) / len(self._buf)

    def score(self, x: float) -> float:
        if not self.ready or not math.isfinite(x):
            return 0.0
        n = len(self._buf)
        mean = self._sum / n
        var = max(self._sumsq / n - mean * mean, 0.0) * n / (n - 1)
        z = (x - mean) / max(math.sqrt(var), self._sigma_min)
        if self._clip is not None:
            z = max(-self._clip, min(self._clip, z))
        return z

    def push(self, x: float) -> None:
        if not math.isfinite(x):
            return
        self._buf.append(x)
        self._sum += x
        self._sumsq += x * x
        if len(self._buf) > self._window:
            old = self._buf.popleft()
            self._sum -= old
            self._sumsq -= old * old
        self._since_recompute += 1
        if self._since_recompute >= self._window:
            self._sum = math.fsum(self._buf)
            self._sumsq = math.fsum(v * v for v in self._buf)
            self._since_recompute = 0

    def update(self, x: float) -> float:
        z = self.score(x)
        self.push(x)
        return z


class RollingOLSResidual:
    """Causal rolling univariate OLS residual y - (a + b*x) fitted on strictly prior pairs (§3.2)."""

    def __init__(self, window: int = 504, min_periods: int = 30) -> None:
        self._x: deque[float] = deque(maxlen=window)
        self._y: deque[float] = deque(maxlen=window)
        self._min = min_periods

    @property
    def ready(self) -> bool:
        return len(self._x) >= self._min

    def residual(self, x: float, y: float) -> float:
        if not (math.isfinite(x) and math.isfinite(y)):
            return 0.0
        n = len(self._x)
        if n < self._min:
            return y
        mx = sum(self._x) / n
        my = sum(self._y) / n
        vx = sum((xi - mx) ** 2 for xi in self._x)
        if vx <= 1e-12:
            return y - my
        cov = sum((xi - mx) * (yi - my) for xi, yi in zip(self._x, self._y, strict=False))
        beta = cov / vx
        alpha = my - beta * mx
        return y - (alpha + beta * x)

    def push(self, x: float, y: float) -> None:
        if math.isfinite(x) and math.isfinite(y):
            self._x.append(x)
            self._y.append(y)


class Ewma:
    def __init__(self, halflife: float) -> None:
        if halflife <= 0:
            raise ValueError("halflife must be > 0")
        self.alpha = 1.0 - 0.5 ** (1.0 / halflife)
        self.value: float | None = None

    def update(self, x: float) -> float:
        if not math.isfinite(x):
            return self.value if self.value is not None else 0.0
        self.value = x if self.value is None else self.value + self.alpha * (x - self.value)
        return self.value


class Ema:
    def __init__(self, period: int) -> None:
        self.alpha = 2.0 / (period + 1.0)
        self.period = period
        self.count = 0
        self.value: float | None = None

    @property
    def ready(self) -> bool:
        return self.count >= self.period

    def update(self, x: float) -> float:
        if not math.isfinite(x):
            return self.value if self.value is not None else 0.0
        self.count += 1
        self.value = x if self.value is None else self.value + self.alpha * (x - self.value)
        return self.value


class WilderAtr:
    def __init__(self, period: int) -> None:
        self.period = period
        self._prev_close: float | None = None
        self._seed: list[float] = []
        self.value: float | None = None

    @property
    def ready(self) -> bool:
        return self.value is not None

    def update(self, high: float, low: float, close: float) -> float | None:
        if not all(math.isfinite(v) for v in (high, low, close)):
            return self.value
        if self._prev_close is None:
            tr = max(0.0, high - low)
        else:
            tr = max(high - low, abs(high - self._prev_close), abs(low - self._prev_close))
        self._prev_close = close
        if self.value is None:
            self._seed.append(tr)
            if len(self._seed) >= self.period:
                self.value = sum(self._seed) / len(self._seed)
        else:
            self.value = (self.value * (self.period - 1) + tr) / self.period
        return self.value


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        raise ValueError("empty")
    q = max(0.0, min(1.0, q))
    pos = q * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _clamped_probit(p: float, eps: float = 0.01) -> float:
    """Inverse standard normal CDF on p clamped to [eps, 1 - eps] (Acklam rational approx)."""
    u = max(eps, min(1.0 - eps, p))
    # Rational approximation accurate to ~4.5e-4 (sufficient for COT crowding z)
    t = math.sqrt(-2.0 * math.log(min(u, 1.0 - u)))
    z = t - (2.515517 + 0.802853 * t + 0.010328 * t * t) / (
        1.0 + 1.432788 * t + 0.189269 * t * t + 0.001308 * t * t * t
    )
    return z if u >= 0.5 else -z


class ImpulseScaler:
    """Discrete news-impulse scaling BEFORE EWMA decay (spec v3.2 §3.1)."""

    def __init__(
        self,
        window: int = 500,
        min_active: int = 15,
        q_min: float = 0.05,
        cap: float = 5.0,
        bucket_bars: int = 6,
    ) -> None:
        self._global: deque[float] = deque(maxlen=window)
        self._buckets: dict[int, deque[float]] = {}
        self._window = window
        self._min_active = min_active
        self._q_min = q_min
        self._cap = cap
        self._bucket_bars = bucket_bars

    def update(self, impulse: float, bar_of_day: int) -> float:
        if not math.isfinite(impulse) or impulse <= 0.0:
            return 0.0
        li = math.log1p(impulse)
        bucket = self._buckets.setdefault(bar_of_day // self._bucket_bars, deque(maxlen=self._window))
        ref = bucket if len(bucket) >= self._min_active else self._global
        if len(ref) >= self._min_active:
            q = _quantile(sorted(ref), 0.75)
            z = min(self._cap, li / max(q, self._q_min))
        else:
            z = min(self._cap, impulse * 1.5)
        bucket.append(li)
        self._global.append(li)
        return z


# ---- Commodity Feature Engine -------------------------------------------------------------


@dataclass(frozen=True)
class CommodityFeatureParams:
    bars_per_day: int = 78
    daily_window: int = 504
    daily_min: int = 30
    # Minimum observations before a *5-year* distribution (window 1260d) is allowed to produce a percentile.
    # 30 sessions — the old shared default — let a "5y 90th percentile" be computed from ~6 weeks of data, which
    # pinned ``structural_stress`` on for 54.7% of bars (review §6). Requiring 3 years (756 sessions) makes the
    # claim in the name approximately true; below that the scorer returns None and the reason is simply not raised.
    daily_min_5y: int = 756
    intraday_window_days: int = 60
    intraday_min_days: int = 10
    ewma_halflife_bars: float = 3.0  # 15 min on 5m bars
    news_halflife_bars: float = 6.0  # 30 min
    rv_ewma_halflife_days: float = 20.0
    alpha: float = 0.55
    # Slow fear weights (§3.2)
    w_slow_log_iv: float = 0.40
    w_slow_term: float = 0.35
    w_slow_rr25: float = 0.25
    # Fast fear weights (§3.2)
    w_fast_div: float = 0.15
    w_fast_rv_burst: float = 0.10
    w_fast_impulse: float = 0.10
    w_fast_news: float = 0.45
    news_enabled: bool = True
    # Greed weights (§3.4)
    w_g_cot: float = 0.30
    w_g_curve: float = 0.20
    w_g_etf: float = 0.15
    w_g_oi_dir: float = 0.10
    w_g_stretch: float = 0.25
    # Stress & vol parameters
    stress_vix: float = 28.0
    w_iv_vol_forecast: float = 0.50


@dataclass(frozen=True)
class CommodityFeatures:
    ts: datetime
    root: str
    held_contract: str
    second_contract: str
    third_contract: str
    close: float
    panama_close: float
    f1: float
    f2: float
    f3: float
    roll_yield_ann: float
    roll_yield_sa: float
    z_carry: float
    carry_comp: float
    trend_comp: float
    direction: float  # D_c in [-1, 1] from H5 carry + H6 trend (ZERO F input)
    iv30_pct: float
    iv30_standin: bool
    iv_term_ratio: float | None
    rr25: float | None
    signed_rr25_z: float
    cot_mm_net_pct_oi: float | None
    cot_pct_rank: float | None
    crack_321_usd: float | None
    implied_lease: float | None
    f_slow: float
    f_fast: float
    f: float  # unsmoothed composite F (used for 0m Panic shock)
    f_tilde: float  # 15m EWMA smoothed F~
    f_vel: float  # z-units per hour
    g: float
    g_tilde: float
    news_shock: float
    stretch: float
    atr_1d: float | None
    rv_ewma_ann: float
    vol_fc_ann: float
    d_ry_5d_z: float
    ret_5d_z: float
    curve_not_breaking: bool
    structural_stress: bool
    stress_reasons: tuple[str, ...]
    weight_mode: str
    iv_var_share: float
    non_positive_price: bool
    warm: bool
    conflict_f: float = 0.0  # ΔF from the conflict channel already included in f / f_tilde (0 when off)
    c1_trend_raw: float = 0.0  # pre-registered C1 medium-speed (42, 63, 126) trend in [-1, 1]


class CommodityFeatureEngine:
    """Per-commodity stateful feature engine implementing MacroSentiment Alpha v3.2 §3 & §5.1."""

    def __init__(self, spec: ContractSpec, params: CommodityFeatureParams | None = None) -> None:
        self.spec = spec
        p = self.p = params or CommodityFeatureParams()
        self._daily_mode = p.bars_per_day == 1  # one settlement bar per session (stitched historical replay)
        if self._daily_mode:
            # One bar per session: the "intraday" composites standardise over the daily window, not 60 bars.
            intraday_w = p.daily_window
            intraday_min = p.daily_min
        else:
            # >= 60 trading days of bars even on 23h Globex (276 x 5m bars/day), where the legacy 78-bar-day
            # constant spanned only ~17 sessions and re-centred sustained crises back to F ~ 0.
            intraday_w = max(4680, p.intraday_window_days * p.bars_per_day)
            intraday_min = max(24, p.intraday_min_days * p.bars_per_day // 4)

        # Slow channel z-scorers (daily settlement window = 504d)
        self._z_log_iv = RollingZ(p.daily_window, p.daily_min)
        self._ols_term = RollingOLSResidual(p.daily_window, p.daily_min)
        self._z_term = RollingZ(p.daily_window, p.daily_min)
        self._ols_rr25 = RollingOLSResidual(p.daily_window, p.daily_min)
        self._z_rr25 = RollingZ(p.daily_window, p.daily_min)
        self._z_slow_raw = RollingZ(p.daily_window, p.daily_min)

        # Greed channel z-scorers (§3.4)
        self._cot_window = RollingZ(156, 20, clip=None)  # 156 weekly reports
        self._last_cot_val: float | None = None
        self._z_ry_sa = RollingZ(p.daily_window, p.daily_min)
        self._z_f1_f2 = RollingZ(p.daily_window, p.daily_min)
        self._z_etf_flow = RollingZ(p.daily_window, p.daily_min)
        self._z_oi_dir = RollingZ(p.daily_window, p.daily_min)
        self._z_stretch = RollingZ(p.daily_window, p.daily_min)
        self._z_gslow_raw = RollingZ(p.daily_window, p.daily_min)

        # Physical & macro stress trailing 5y (~1260d) distributions (§3.5).
        # These four must NOT use ``daily_min``: their window is 1260 sessions, so a 30-session minimum would
        # label a 6-week sample a "5-year percentile". ``daily_min_5y`` gates them on ~3 years of history.
        self._iv_5y = RollingZ(1260, p.daily_min_5y, clip=None)
        self._term_5y = RollingZ(1260, p.daily_min_5y, clip=None)
        self._z_crack = RollingZ(p.daily_window, p.daily_min)
        self._z_lease = RollingZ(p.daily_window, p.daily_min)
        self._macro_dxy_5y = RollingZ(1260, p.daily_min_5y, clip=None)
        self._macro_tips_5y = RollingZ(1260, p.daily_min_5y, clip=None)

        # PIT seasonal norm histories: (obs_date, avail_date, month_key, value)
        self._iv_seasonal_hist: list[tuple[date, date, int, float]] = []
        self._ry_seasonal_hist: list[tuple[date, date, int, float]] = []

        # Fast channel z-scorers (5m bars)
        self._z_dlog_iv = RollingZ(intraday_w, intraday_min)
        self._z_rv_burst = RollingZ(intraday_w, intraday_min)
        self._z_impulse = RollingZ(intraday_w, intraday_min)
        self._z_fast_raw = RollingZ(intraday_w, intraday_min)
        self._impulse_scaler = ImpulseScaler()
        self._news_ewma = Ewma(p.news_halflife_bars)

        # Composites & velocities
        self._z_f = RollingZ(intraday_w, intraday_min)
        self._z_g = RollingZ(intraday_w, intraday_min)
        self._ewma_f = Ewma(p.ewma_halflife_bars)
        self._ewma_g = Ewma(p.ewma_halflife_bars)
        self._ewma_fast = Ewma(p.ewma_halflife_bars)
        self._fast_hist: deque[float] = deque(maxlen=4)

        # Intraday return / RV burst state
        self._prev_bar_close: float | None = None
        self._prev_bar_contract: str | None = None
        self._ret_5m_window: deque[float] = deque(maxlen=12)  # 1h = 12 x 5m bars
        self._rv1h_tod_buckets: dict[int, deque[float]] = {}
        self._r1h_daily_std = RollingZ(20 * 24, 24, clip=None)
        self._prev_iv: float | None = None

        # Daily Panama & stitched held-return history for EMA50, ATR20, Carry, Trend, Vol
        self._ema50 = Ema(50)
        self._atr20 = WilderAtr(20)
        self._panama_day_high = -math.inf
        self._panama_day_low = math.inf
        self._held_log_rets: deque[float] = deque(maxlen=260)  # up to 252d TSMOM
        self._rv_var_ewma = Ewma(p.rv_ewma_halflife_days)
        self._ry_sa_3y = RollingZ(756, 20, clip=None)
        self._ry_sa_recent: deque[float] = deque(maxlen=5)
        self._z_dry_5d = RollingZ(p.daily_window, max(15, p.daily_min // 2))
        self._oi_hist: deque[float] = deque(maxlen=20)
        self._episode_min_spread: float = math.inf

        # Variance-contribution audit counters (§3.2: IV family <= 0.65)
        self._iv_contrib_sq = 0.0
        self._total_contrib_sq = 0.0

        # Sample buffers for mechanical quantile threshold re-mapping (§3.2)
        self.f_tilde_history: deque[float] = deque(maxlen=8000)
        self.f_raw_history: deque[float] = deque(maxlen=8000)
        self.f_vel_history: deque[float] = deque(maxlen=8000)
        self.g_tilde_history: deque[float] = deque(maxlen=8000)
        # Parallel validity flags (world-risk hardening 2026-12-12): True only when the composite z-scorers that
        # produce F / G were ready for that bar. Unready warm-up bars emit F = 0 (+ the conflict offset) and must
        # never enter the quantile remap sample, or the thresholds collapse (anx_enter = 0, panic_exit = 0).
        self.remap_valid: deque[bool] = deque(maxlen=8000)

    @staticmethod
    def _wsum(pairs: list[tuple[float, float]]) -> float:
        total_w = sum(w for w, _ in pairs)
        return sum(w * v for w, v in pairs) / total_w if total_w > 0.0 else 0.0

    def reset_panic_episode_spread(self) -> None:
        self._episode_min_spread = math.inf

    def _cum_held_return(self, lookback: int) -> float | None:
        if len(self._held_log_rets) < lookback:
            return None
        sub = list(self._held_log_rets)[-lookback:]
        return math.exp(math.fsum(sub)) - 1.0

    def remap_samples(self) -> tuple[list[float], list[float], list[float], list[float], int]:
        """Valid-only remap samples (f_tilde, f_raw, f_vel, g_tilde, n_total); unready warm-up bars dropped."""
        flags = list(self.remap_valid)
        n = len(self.f_tilde_history)
        if len(flags) < n:  # defensive: rows without a flag are treated as invalid
            flags = [False] * (n - len(flags)) + flags
        elif len(flags) > n:
            flags = flags[-n:]
        keep = [i for i, ok in enumerate(flags) if ok]
        ft, fr = list(self.f_tilde_history), list(self.f_raw_history)
        fv, gt = list(self.f_vel_history), list(self.g_tilde_history)
        return [ft[i] for i in keep], [fr[i] for i in keep], [fv[i] for i in keep], [gt[i] for i in keep], n

    def update(
        self,
        bar: CommodityBar,
        conflict_f: float = 0.0,
        *,
        news_impulse_override: float | None = None,
    ) -> CommodityFeatures:
        """Advance one bar. ``conflict_f`` is the conflict channel's capped, point-in-time ΔF (≥ 0); it is added
        to the composite F after standardisation so it shifts F, F̃ and everything downstream by a bounded amount.
        0.0 (the default / channel off) leaves every output bit-identical to the pre-channel engine."""
        p = self.p
        spec = self.spec
        as_of = bar.ts.date()
        non_pos = bar.close <= 0.0 or bar.f1 <= 0.0 or bar.f2 <= 0.0 or bar.f3 <= 0.0
        # A curve is 'observed' only when F2/F3 differ from F1; free continuous feeds set F2 = F3 = F1 (flat), which
        # must not be pushed into the carry / curve-stress scorers as if it were a real zero roll yield.
        curve_observed = (not non_pos) and (abs(bar.f3 - bar.f1) > 1e-9 or abs(bar.f2 - bar.f1) > 1e-9)

        if bar.bar_of_day == 0:
            self._panama_day_high, self._panama_day_low = -math.inf, math.inf
        self._panama_day_high = max(self._panama_day_high, bar.panama_high)
        self._panama_day_low = min(self._panama_day_low, bar.panama_low)

        # ---- 1. Intraday 5m held-contract return (roll-safe) ----
        if (
            self._prev_bar_close is not None
            and self._prev_bar_close > 0.0
            and bar.close > 0.0
            and self._prev_bar_contract == bar.held_contract
            and not bar.rolled_today
        ):
            r_5m = math.log(bar.close / self._prev_bar_close)
        else:
            r_5m = 0.0
        self._prev_bar_close = bar.close
        self._prev_bar_contract = bar.held_contract
        self._ret_5m_window.append(r_5m)

        if self._daily_mode:
            hr = bar.held_ret_1d
            r_1h = math.log1p(hr) if (hr is not None and math.isfinite(hr) and hr > -1.0) else 0.0
            rv_1h = abs(r_1h)
            tod_bucket = 0
        else:
            r_1h = math.fsum(self._ret_5m_window)
            rv_1h = math.sqrt(math.fsum(x * x for x in self._ret_5m_window))
            tod_bucket = bar.bar_of_day // 12
        tod_hist = self._rv1h_tod_buckets.setdefault(tod_bucket, deque(maxlen=20))
        if len(tod_hist) >= 5 and rv_1h > 0.0:
            med = _quantile(sorted(tod_hist), 0.5)
            rv_burst_raw = math.log(max(rv_1h, 1e-6) / max(med, 1e-6))
        else:
            rv_burst_raw = 0.0

        # Score against the trailing normaliser BEFORE this bar's return enters it (strict t-1 causality).
        sigma_1h = max(self._r1h_daily_std.std(), 0.004)
        imp_raw = (spec.impulse_up * max(r_1h, 0.0) + spec.impulse_dn * max(-r_1h, 0.0)) / sigma_1h
        if rv_1h > 0.0 and (self._daily_mode or (bar.bar_of_day + 1) % 12 == 0):
            tod_hist.append(rv_1h)
            self._r1h_daily_std.push(r_1h)

        # ---- 2. Realised & Forecast Volatility ----
        rv_var = self._rv_var_ewma.value if self._rv_var_ewma.value is not None else (0.015**2)
        rv_ewma_ann = max(0.05, min(2.50, math.sqrt(252.0 * max(rv_var, 1e-8))))

        if bar.iv30_pct is not None and math.isfinite(bar.iv30_pct) and bar.iv30_pct > 0.0:
            iv30_pct = bar.iv30_pct
            iv_standin = False
            iv30_for_fc: float | None = iv30_pct / 100.0
        else:
            iv30_pct = rv_ewma_ann * 100.0
            iv_standin = True
            iv30_for_fc = None

        vol_fc_ann = vol_forecast(rv_ewma_ann, iv30_for_fc, w_iv=p.w_iv_vol_forecast)

        # ---- 3. Slow Fear Channel (§3.1-§3.3) ----
        log_iv = math.log(max(iv30_pct, 0.5))
        if spec.asset_class == "commodity" and spec.seasonal_iv:
            sn_iv = seasonal_norm(self._iv_seasonal_hist, as_of, as_of.month)
            log_iv_adj = log_iv - sn_iv[0] if sn_iv is not None else log_iv
        else:
            log_iv_adj = log_iv

        z_liv = self._z_log_iv.score(log_iv_adj)
        slow_pairs: list[tuple[float, float]] = [(p.w_slow_log_iv, z_liv)]
        weight_parts = ["iv_rv_standin" if iv_standin else "iv30"]

        if (
            bar.iv_term_ratio is not None
            and math.isfinite(bar.iv_term_ratio)
            and bar.iv_term_ratio > 0
            and self._ols_term.ready
        ):
            term_res = self._ols_term.residual(log_iv, bar.iv_term_ratio)
            z_tm = self._z_term.score(term_res)
            slow_pairs.append((p.w_slow_term, z_tm))
            weight_parts.append("term")

        signed_rr25_z = 0.0
        if bar.rr25 is not None and math.isfinite(bar.rr25) and self._ols_rr25.ready:
            rr_res = self._ols_rr25.residual(log_iv, bar.rr25)
            signed_rr25_z = float(spec.skew_sign) * self._z_rr25.score(rr_res)
            slow_pairs.append((p.w_slow_rr25, signed_rr25_z))
            weight_parts.append("rr25")

        slow_raw = self._wsum(slow_pairs)
        f_slow = self._z_slow_raw.score(slow_raw)

        # ---- 4. Fast Fear Channel (§3.1-§3.2) ----
        fast_pairs: list[tuple[float, float]] = []
        z_div = 0.0
        if bar.iv_live and not iv_standin and self._prev_iv is not None and self._prev_iv > 0:
            dlv = math.log(max(iv30_pct, 0.5)) - math.log(self._prev_iv)
            z_div = self._z_dlog_iv.update(dlv)
            fast_pairs.append((p.w_fast_div, z_div))
            weight_parts.append("d_iv")
        if not iv_standin:
            self._prev_iv = iv30_pct

        z_rvb = self._z_rv_burst.update(rv_burst_raw)
        z_imp = self._z_impulse.update(imp_raw)
        fast_pairs.append((p.w_fast_rv_burst, z_rvb))
        fast_pairs.append((p.w_fast_impulse, z_imp))
        weight_parts.extend(["rv_burst", "impulse"])

        news_in = bar.news_impulse if news_impulse_override is None else news_impulse_override
        news_shock = self._news_ewma.update(self._impulse_scaler.update(news_in, bar.bar_of_day))
        if p.news_enabled:
            fast_pairs.append((p.w_fast_news, news_shock))
            weight_parts.append("news")

        fast_raw = self._wsum(fast_pairs)
        f_fast = self._z_fast_raw.update(fast_raw)

        # Audit IV family variance share (§3.2 cap <= 0.65)
        iv_part = p.alpha * f_slow + (1.0 - p.alpha) * (z_div * 0.2 if bar.iv_live else 0.0)
        tot_part = p.alpha * f_slow + (1.0 - p.alpha) * f_fast
        self._iv_contrib_sq = 0.995 * self._iv_contrib_sq + iv_part * iv_part
        self._total_contrib_sq = 0.995 * self._total_contrib_sq + tot_part * tot_part + 1e-9
        iv_var_share = min(1.0, self._iv_contrib_sq / self._total_contrib_sq)

        # Composite Fear
        remap_ok = self._z_f.ready and self._z_g.ready and self._z_slow_raw.ready
        f = self._z_f.update(tot_part)
        if conflict_f:
            f = f + conflict_f
        f_tilde = self._ewma_f.update(f)
        self._fast_hist.append(self._ewma_fast.update(f_fast))
        if self._daily_mode:
            f_vel = (self._fast_hist[-1] - self._fast_hist[-2]) if len(self._fast_hist) >= 2 else 0.0
        else:
            f_vel = 4.0 * (self._fast_hist[-1] - self._fast_hist[0]) if len(self._fast_hist) == 4 else 0.0

        # ---- 5. Curve, Carry, and Greed / Positioning Channel (§3.4) ----
        is_carry_trend = spec.signal_mode == "carry_trend"
        ry_raw = roll_yield(bar.f1, bar.f3, bar.tau1, bar.tau3) if is_carry_trend else 0.0
        if is_carry_trend and math.isfinite(ry_raw) and curve_observed:
            sn_ry = seasonal_norm(self._ry_seasonal_hist, as_of, bar.front_month)
            ry_sa = ry_raw - sn_ry[0] if sn_ry is not None else ry_raw
        else:
            ry_sa = 0.0

        stretch = 0.0
        if self._ema50.ready and self._atr20.ready and self._atr20.value and self._atr20.value > 0:
            stretch = (bar.panama_close - (self._ema50.value or bar.panama_close)) / self._atr20.value

        g_pairs: list[tuple[float, float]] = []
        cot_pct_rank: float | None = None
        if bar.cot_mm_net_pct_oi is not None and math.isfinite(bar.cot_mm_net_pct_oi):
            if self._last_cot_val is None or abs(bar.cot_mm_net_pct_oi - self._last_cot_val) > 1e-9:
                if self._last_cot_val is not None:
                    self._cot_window.push(self._last_cot_val)
                self._last_cot_val = bar.cot_mm_net_pct_oi
            cot_pct_rank = self._cot_window.percentile_rank(bar.cot_mm_net_pct_oi)
            if cot_pct_rank is not None:
                g_pairs.append((p.w_g_cot, _clamped_probit(cot_pct_rank)))

        z_ry = self._z_ry_sa.score(ry_sa) if (is_carry_trend and curve_observed) else 0.0
        if is_carry_trend:
            g_pairs.append((p.w_g_curve, z_ry))

        if spec.etf_proxy is not None and bar.etf_flow_20d is not None and math.isfinite(bar.etf_flow_20d):
            g_pairs.append((p.w_g_etf, self._z_etf_flow.score(bar.etf_flow_20d)))

        r20 = self._cum_held_return(20)
        if bar.open_interest is not None and bar.open_interest > 0 and len(self._oi_hist) >= 20 and r20 is not None:
            d_log_oi = math.log(bar.open_interest / max(self._oi_hist[0], 1.0))
            sgn_r20 = 1.0 if r20 > 0 else (-1.0 if r20 < 0 else 0.0)
            g_pairs.append((p.w_g_oi_dir, self._z_oi_dir.score(d_log_oi * sgn_r20)))

        g_pairs.append((p.w_g_stretch, self._z_stretch.score(stretch)))
        g_slow_raw = self._wsum(g_pairs)
        g_slow = self._z_gslow_raw.score(g_slow_raw)
        g = self._z_g.update(g_slow)
        g_tilde = self._ewma_g.update(g)

        # ---- 6. Physical & Macro Structural Stress (§3.5) ----
        reasons: list[str] = []
        iv_q90 = self._iv_5y.quantile(0.90)
        if iv_q90 is not None and log_iv_adj >= iv_q90:
            reasons.append("iv30_p90")
        if bar.iv_term_ratio is not None and math.isfinite(bar.iv_term_ratio):
            tm_q95 = self._term_5y.quantile(0.95)
            if tm_q95 is not None and bar.iv_term_ratio >= tm_q95:
                reasons.append("iv_term_p95")

        spread_1_2 = bar.f1 - bar.f2
        z_spread = self._z_f1_f2.score(spread_1_2) if (is_carry_trend and curve_observed) else 0.0
        if is_carry_trend and (abs(z_ry) >= 2.0 or abs(z_spread) >= 2.0):
            reasons.append("curve_2sigma")

        if spec.asset_class == "commodity" and bar.inventory_z is not None and math.isfinite(bar.inventory_z):
            tight_ok = bar.inventory_z <= -1.5 and ry_sa > 0.0
            glut_ok = bar.inventory_z >= 1.5 and ry_sa < 0.0
            if tight_ok or glut_ok:
                reasons.append("inventory_seasonal")

        crack_val: float | None = None
        if spec.asset_class == "commodity" and spec.root == "CL" and bar.rb_price and bar.ho_price and bar.f1 > 0:
            crack_val = crack_321(bar.f1, bar.rb_price, bar.ho_price)
            if self._z_crack.score(crack_val) >= 2.0:
                reasons.append("crack_321_2sigma")

        lease_val: float | None = None
        if spec.root in ("GC", "SI") and bar.f1 > 0 and bar.f3 > 0:
            lease_val = implied_lease_rate(bar.r_usd, bar.f1, bar.f3, bar.tau1, bar.tau3)
            if math.isfinite(lease_val) and self._z_lease.score(lease_val) >= 2.0:
                reasons.append("lease_rate_2sigma")

        if (
            (spec.root in ("CL", "HG", "SI") or spec.asset_class == "equities")
            and bar.vix is not None
            and bar.vix >= p.stress_vix
        ):
            reasons.append("macro_vix_28")

        if spec.root in ("GC", "SI") or spec.asset_class in ("fx", "rates"):
            if bar.dxy_change_20d is not None and math.isfinite(bar.dxy_change_20d):
                q95_dxy = self._macro_dxy_5y.quantile(0.95)
                if q95_dxy is not None and abs(bar.dxy_change_20d) >= q95_dxy:
                    reasons.append("macro_dxy_p95")
            if bar.tips_change_20d is not None and math.isfinite(bar.tips_change_20d):
                q95_tips = self._macro_tips_5y.quantile(0.95)
                if q95_tips is not None and abs(bar.tips_change_20d) >= q95_tips:
                    reasons.append("macro_tips_p95")

        structural_stress = len(reasons) > 0

        # ---- 7. Direction Book Score D_c (H5 Carry + H6 Trend, or Trend-Only for financials, §5.1) ----
        if is_carry_trend:
            ry_std_3y = max(self._ry_sa_3y.std(), 0.03)
            z_carry = ry_sa / ry_std_3y if (curve_observed and len(self._ry_sa_3y) >= 15) else 0.0
            carry_comp = math.tanh(z_carry / 2.0)
        else:
            z_carry = 0.0
            carry_comp = 0.0

        trend_terms: list[float] = []
        for lb in (21, 63, 252):
            r_lb = self._cum_held_return(lb)
            if r_lb is not None:
                denom = max(vol_fc_ann * math.sqrt(lb / 252.0), 1e-4)
                trend_terms.append(math.tanh(r_lb / denom))
        trend_comp = sum(trend_terms) / len(trend_terms) if trend_terms else 0.0
        if non_pos:
            direction = 0.0
        elif is_carry_trend:
            direction = max(-1.0, min(1.0, 0.5 * carry_comp + 0.5 * trend_comp))
        else:
            # trend_only financials (equities/FX/rates): 100% weight on trend, never diluted to 0.5
            direction = max(-1.0, min(1.0, trend_comp))

        # Pre-registered C1 medium-speed trend: equal-weight (42, 63, 126) sessions; missing legs = 0 (never reweighted)
        c1_sum = 0.0
        for lb in (42, 63, 126):
            r_lb = self._cum_held_return(lb)
            if r_lb is not None:
                denom = max(vol_fc_ann * math.sqrt(lb / 252.0), 1e-4)
                c1_sum += math.tanh(r_lb / denom)
        c1_trend_raw = 0.0 if non_pos else max(-1.0, min(1.0, c1_sum / 3.0))

        # ---- 8. PanicKind & H1 Curve Predicates (§4.2, §6.1) ----
        if len(self._ry_sa_recent) >= 5:
            d_ry_5d = ry_sa - self._ry_sa_recent[0]
            d_ry_5d_z = self._z_dry_5d.score(d_ry_5d)
            ry_above_5d_min = ry_sa > min(self._ry_sa_recent) + 1e-6
        else:
            d_ry_5d_z = 0.0
            ry_above_5d_min = False

        r_5d = self._cum_held_return(5)
        if bar.held_ret_1d is not None and math.isfinite(bar.held_ret_1d) and bar.held_ret_1d > -0.99:
            # Align with d_ry_5d (which includes today's curve): add today's held return to the prior 4 sessions.
            r_4d = self._cum_held_return(4)
            if r_4d is not None:
                r_5d = (1.0 + r_4d) * (1.0 + bar.held_ret_1d) - 1.0
        ret_5d_z = r_5d / max(rv_ewma_ann * math.sqrt(5.0 / 252.0), 1e-4) if r_5d is not None else 0.0

        prev_ep_min = self._episode_min_spread
        self._episode_min_spread = min(self._episode_min_spread, spread_1_2)
        spread_not_at_low = math.isfinite(prev_ep_min) and spread_1_2 > prev_ep_min + 1e-6
        curve_not_breaking = ry_above_5d_min and spread_not_at_low

        warm = self._z_slow_raw.ready and self._z_gslow_raw.ready and self._z_fast_raw.ready and self._atr20.ready

        feats = CommodityFeatures(
            ts=bar.ts,
            root=spec.root,
            held_contract=bar.held_contract,
            second_contract=bar.second_contract,
            third_contract=bar.third_contract,
            close=bar.close,
            panama_close=bar.panama_close,
            f1=bar.f1,
            f2=bar.f2,
            f3=bar.f3,
            roll_yield_ann=ry_raw if math.isfinite(ry_raw) else 0.0,
            roll_yield_sa=ry_sa,
            z_carry=z_carry,
            carry_comp=carry_comp,
            trend_comp=trend_comp,
            direction=direction,
            iv30_pct=iv30_pct,
            iv30_standin=iv_standin,
            iv_term_ratio=bar.iv_term_ratio,
            rr25=bar.rr25,
            signed_rr25_z=signed_rr25_z,
            cot_mm_net_pct_oi=bar.cot_mm_net_pct_oi,
            cot_pct_rank=cot_pct_rank,
            crack_321_usd=crack_val,
            implied_lease=lease_val,
            f_slow=f_slow,
            f_fast=f_fast,
            f=f,
            f_tilde=f_tilde,
            f_vel=f_vel,
            g=g,
            g_tilde=g_tilde,
            news_shock=news_shock,
            stretch=stretch,
            atr_1d=self._atr20.value,
            rv_ewma_ann=rv_ewma_ann,
            vol_fc_ann=vol_fc_ann,
            d_ry_5d_z=d_ry_5d_z,
            ret_5d_z=ret_5d_z,
            curve_not_breaking=curve_not_breaking,
            structural_stress=structural_stress,
            stress_reasons=tuple(reasons),
            weight_mode="+".join(weight_parts),
            iv_var_share=round(iv_var_share, 4),
            non_positive_price=non_pos,
            warm=warm,
            conflict_f=conflict_f,
            c1_trend_raw=c1_trend_raw,
        )

        if bar.active_session:
            self.f_tilde_history.append(f_tilde)
            self.f_raw_history.append(f)
            self.f_vel_history.append(f_vel)
            self.g_tilde_history.append(g_tilde)
            self.remap_valid.append(remap_ok)

        # ---- 9. Session Close: Push Completed Settlement Stats (strictly for t+1) ----
        if bar.session_close:
            self._z_log_iv.push(log_iv_adj)
            self._iv_5y.push(log_iv_adj)
            self._iv_seasonal_hist.append((as_of, as_of, as_of.month, log_iv))
            if bar.iv_term_ratio is not None and math.isfinite(bar.iv_term_ratio) and bar.iv_term_ratio > 0:
                if self._ols_term.ready:
                    self._z_term.push(self._ols_term.residual(log_iv, bar.iv_term_ratio))
                self._ols_term.push(log_iv, bar.iv_term_ratio)
                self._term_5y.push(bar.iv_term_ratio)
            if bar.rr25 is not None and math.isfinite(bar.rr25):
                if self._ols_rr25.ready:
                    self._z_rr25.push(self._ols_rr25.residual(log_iv, bar.rr25))
                self._ols_rr25.push(log_iv, bar.rr25)
            self._z_slow_raw.push(slow_raw)

            if curve_observed:
                if math.isfinite(ry_raw):
                    self._ry_seasonal_hist.append((as_of, as_of, bar.front_month, ry_raw))
                self._z_ry_sa.push(ry_sa)
                self._ry_sa_3y.push(ry_sa)
                if len(self._ry_sa_recent) >= 5:
                    self._z_dry_5d.push(ry_sa - self._ry_sa_recent[0])
                self._ry_sa_recent.append(ry_sa)
                self._z_f1_f2.push(spread_1_2)
            if spec.etf_proxy is not None and bar.etf_flow_20d is not None:
                self._z_etf_flow.push(bar.etf_flow_20d)
            if bar.open_interest is not None and bar.open_interest > 0:
                if len(self._oi_hist) >= 20 and r20 is not None:
                    d_log_oi = math.log(bar.open_interest / max(self._oi_hist[0], 1.0))
                    sgn_r20 = 1.0 if r20 > 0 else (-1.0 if r20 < 0 else 0.0)
                    self._z_oi_dir.push(d_log_oi * sgn_r20)
                self._oi_hist.append(bar.open_interest)

            self._z_stretch.push(stretch)
            self._z_gslow_raw.push(g_slow_raw)

            if crack_val is not None:
                self._z_crack.push(crack_val)
            if lease_val is not None and math.isfinite(lease_val):
                self._z_lease.push(lease_val)
            if bar.dxy_change_20d is not None and math.isfinite(bar.dxy_change_20d):
                self._macro_dxy_5y.push(abs(bar.dxy_change_20d))
            if bar.tips_change_20d is not None and math.isfinite(bar.tips_change_20d):
                self._macro_tips_5y.push(abs(bar.tips_change_20d))

            self._ema50.update(bar.panama_close)
            self._atr20.update(self._panama_day_high, self._panama_day_low, bar.panama_close)
            self._panama_day_high, self._panama_day_low = -math.inf, math.inf

            if bar.held_ret_1d is not None and math.isfinite(bar.held_ret_1d) and bar.held_ret_1d > -0.99:
                lr = math.log1p(bar.held_ret_1d)
                self._held_log_rets.append(lr)
                self._rv_var_ewma.update(lr * lr)

        return feats

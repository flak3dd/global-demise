"""④ Analyst — pure, deterministic functions (no I/O). Same inputs ⇒ same outputs.

Lenses: Brier/BSS calibration of the ForecastLog, two-sided tabular CUSUM drift, per-book
effectiveness vs the ``tbill_cash`` hurdle, regime/conflict/feed attribution, plus the statistics
the Reviewer needs (PSR, deflated Sharpe ratio after Bailey & López de Prado 2014, BH FDR).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from statistics import NormalDist
from typing import Any

_N = NormalDist()
EULER_GAMMA = 0.5772156649015329
PERIODS_PER_YEAR = 252


# ---- calibration -------------------------------------------------------------------------------
def brier(probs: Sequence[float], outcomes: Sequence[int]) -> float:
    if len(probs) != len(outcomes) or not probs:
        raise ValueError("brier needs equal, non-empty sequences")
    return sum((p - o) ** 2 for p, o in zip(probs, outcomes, strict=True)) / len(probs)


def brier_skill(probs: Sequence[float], outcomes: Sequence[int], ref: float | None = None) -> float | None:
    """BSS = 1 − BS/BS_ref. ``ref`` None ⇒ climatology (sample base rate); a float ⇒ constant forecast."""
    base = sum(outcomes) / len(outcomes) if ref is None else ref
    bs_ref = sum((base - o) ** 2 for o in outcomes) / len(outcomes)
    if bs_ref <= 0:
        return None
    return 1.0 - brier(probs, outcomes) / bs_ref


def brier_decomposition(probs: Sequence[float], outcomes: Sequence[int], bins: int = 10) -> dict[str, float]:
    """Murphy decomposition BS ≈ reliability − resolution + uncertainty (binned)."""
    n = len(probs)
    obar = sum(outcomes) / n
    groups: dict[int, list[int]] = {}
    pbar: dict[int, list[float]] = {}
    for p, o in zip(probs, outcomes, strict=True):
        b = min(bins - 1, int(p * bins))
        groups.setdefault(b, []).append(o)
        pbar.setdefault(b, []).append(p)
    rel = sum(len(g) * (sum(pbar[b]) / len(g) - sum(g) / len(g)) ** 2 for b, g in groups.items()) / n
    res = sum(len(g) * (sum(g) / len(g) - obar) ** 2 for g in groups.values()) / n
    return {"reliability": rel, "resolution": res, "uncertainty": obar * (1 - obar)}


@dataclass(frozen=True)
class ForecastRow:
    root: str
    horizon: str
    p_up: float
    mu: float
    sd: float
    ret: float
    created_ts: str
    regime: str | None = None


def calibration_report(rows: Sequence[ForecastRow]) -> dict[str, Any]:
    """Brier on P(up) vs realised sign; ret == 0 rows are excluded (no direction to score)."""
    usable = [r for r in rows if r.ret != 0]
    if not usable:
        return {"n": 0}
    p = [r.p_up for r in usable]
    o = [int(r.ret > 0) for r in usable]
    out: dict[str, Any] = {
        "n": len(usable),
        "brier": brier(p, o),
        "brier_coin": 0.25,
        "bss_vs_coin": brier_skill(p, o, ref=0.5),
        "bss_vs_climatology": brier_skill(p, o),
        "base_rate_up": sum(o) / len(o),
        "dir_hit": sum(int((pp > 0.5) == bool(oo)) for pp, oo in zip(p, o, strict=True) if pp != 0.5)
        / max(1, sum(1 for pp in p if pp != 0.5)),
    }
    out.update(brier_decomposition(p, o))
    return out


# ---- drift -------------------------------------------------------------------------------------
@dataclass(frozen=True)
class CusumResult:
    n: int
    k: float
    h: float
    s_pos: float
    s_neg: float
    alarm: bool
    alarm_index: int | None
    mean: float
    sd: float


def cusum(
    xs: Sequence[float], *, k: float = 0.5, h: float = 5.0, mean: float | None = None, sd: float | None = None
) -> CusumResult:
    """Two-sided tabular CUSUM on standardized x: S⁺=max(0,S⁺+z−k), S⁻=max(0,S⁻−z−k); alarm when either > h.

    ``mean``/``sd`` are the in-control parameters (default 0/1 for already-standardized series).
    """
    m = 0.0 if mean is None else mean
    s = 1.0 if sd is None else sd
    if s <= 0:
        s = 1.0
    sp = sn = 0.0
    alarm_at = None
    for i, x in enumerate(xs):
        z = (x - m) / s
        sp = max(0.0, sp + z - k)
        sn = max(0.0, sn - z - k)
        if alarm_at is None and (sp > h or sn > h):
            alarm_at = i
    return CusumResult(len(xs), k, h, sp, sn, alarm_at is not None, alarm_at, m, s)


def standardized_errors(rows: Iterable[ForecastRow]) -> list[float]:
    """(ret − μ)/σ — N(0,1) if the outlook's range model is calibrated."""
    return [(r.ret - r.mu) / r.sd for r in rows if r.sd > 0]


# ---- performance -------------------------------------------------------------------------------
def returns_from_equity(eq: Sequence[float]) -> list[float]:
    return [b / a - 1.0 for a, b in zip(eq[:-1], eq[1:], strict=True) if a > 0]


def max_drawdown(eq: Sequence[float]) -> float:
    peak, mdd = -math.inf, 0.0
    for v in eq:
        peak = max(peak, v)
        if peak > 0:
            mdd = max(mdd, 1.0 - v / peak)
    return mdd


def _mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs)


def _sd(xs: Sequence[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def sharpe(rets: Sequence[float], periods: int = PERIODS_PER_YEAR) -> float | None:
    s = _sd(rets)
    return None if s <= 1e-15 else _mean(rets) / s * math.sqrt(periods)


def sortino(rets: Sequence[float], periods: int = PERIODS_PER_YEAR) -> float | None:
    if len(rets) < 2:
        return None
    dn = math.sqrt(sum(min(0.0, r) ** 2 for r in rets) / len(rets))
    return None if dn <= 1e-15 else _mean(rets) / dn * math.sqrt(periods)


def skew_kurt(xs: Sequence[float]) -> tuple[float, float]:
    """Sample skewness and (non-excess) kurtosis; (0, 3) when degenerate."""
    n = len(xs)
    if n < 3:
        return 0.0, 3.0
    m = _mean(xs)
    m2 = sum((x - m) ** 2 for x in xs) / n
    if m2 <= 0:
        return 0.0, 3.0
    m3 = sum((x - m) ** 3 for x in xs) / n
    m4 = sum((x - m) ** 4 for x in xs) / n
    return m3 / m2**1.5, m4 / m2**2


@dataclass(frozen=True)
class Effectiveness:
    book: str
    n_obs: int
    total_return: float | None
    sharpe: float | None
    sortino: float | None
    calmar: float | None
    max_dd: float | None
    hit_rate: float | None
    excess_vs_tbill: float | None
    beats_tbill: bool | None
    sharpe_excess: float | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def effectiveness(
    book: str, eq: Sequence[float], tbill: Sequence[float] | None, periods: int = PERIODS_PER_YEAR
) -> Effectiveness:
    """Book performance; excess is measured against the tbill_cash ledger over the same marks."""
    n = len(eq)
    if n < 2:
        return Effectiveness(book, n, None, None, None, None, None, None, None, None, None)
    r = returns_from_equity(eq)
    tot = eq[-1] / eq[0] - 1.0
    mdd = max_drawdown(eq)
    years = max(len(r) / periods, 1e-9)
    cagr = (eq[-1] / eq[0]) ** (1 / years) - 1.0 if eq[0] > 0 and eq[-1] > 0 else None
    calmar = None if cagr is None or mdd <= 1e-12 else cagr / mdd
    nz = [x for x in r if abs(x) > 1e-12]
    hit = sum(1 for x in nz if x > 0) / len(nz) if nz else None
    excess = beats = sh_x = None
    if tbill is not None and len(tbill) == n and tbill[0] > 0:
        tb_tot = tbill[-1] / tbill[0] - 1.0
        excess = tot - tb_tot
        beats = excess > 1e-9
        rt = returns_from_equity(tbill)
        sh_x = sharpe([a - b for a, b in zip(r, rt, strict=True)], periods)
    return Effectiveness(book, n, tot, sharpe(r, periods), sortino(r, periods), calmar, mdd, hit, excess, beats, sh_x)


# ---- statistics for the Reviewer --------------------------------------------------------------
def psr(sr: float, n: int, skew: float = 0.0, kurt: float = 3.0, sr_bench: float = 0.0) -> float:
    """Probabilistic Sharpe ratio (per-period SR, non-annualised)."""
    if n < 3:
        return 0.0
    denom = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if denom <= 0:
        return 0.0
    return _N.cdf((sr - sr_bench) * math.sqrt(n - 1) / math.sqrt(denom))


def expected_max_sharpe(n_trials: int, var_sr: float) -> float:
    """SR₀ = √V·((1−γ)Φ⁻¹(1−1/N) + γΦ⁻¹(1−1/(N·e))) — expected max of N unskilled trials."""
    if n_trials <= 1:
        return 0.0
    v = math.sqrt(max(var_sr, 0.0))
    return v * (
        (1 - EULER_GAMMA) * _N.inv_cdf(1 - 1 / n_trials) + EULER_GAMMA * _N.inv_cdf(1 - 1 / (n_trials * math.e))
    )


def deflated_sharpe(returns: Sequence[float], n_trials: int, var_sr: float | None = None) -> dict[str, float]:
    """Bailey & López de Prado (2014). ``var_sr`` defaults to 1/(T−1), the variance of the SR estimator
    under the null, when the cross-trial SR variance is unknown. Returns per-period SR, SR₀ and DSR."""
    t = len(returns)
    s = _sd(returns)
    if t < 3 or s <= 1e-15:
        return {"sr": 0.0, "sr0": 0.0, "dsr": 0.0, "n": float(t), "trials": float(n_trials)}
    sr = _mean(returns) / s
    v = 1.0 / (t - 1) if var_sr is None else var_sr
    sr0 = expected_max_sharpe(n_trials, v)
    sk, ku = skew_kurt(returns)
    return {"sr": sr, "sr0": sr0, "dsr": psr(sr, t, sk, ku, sr0), "n": float(t), "trials": float(n_trials)}


def bh_fdr(pvals: Mapping[str, float], q: float = 0.10) -> dict[str, bool]:
    """Benjamini–Hochberg: True for hypotheses rejected (discoveries) at FDR q."""
    items = sorted(pvals.items(), key=lambda kv: kv[1])
    m = len(items)
    cutoff = 0
    for i, (_, p) in enumerate(items, start=1):
        if p <= q * i / m:
            cutoff = i
    return {k: i < cutoff for i, (k, _) in enumerate(items)}


def walk_forward_passes(diffs: Sequence[float], windows: int = 4) -> int:
    """Number of contiguous sub-windows whose mean paired difference is > 0."""
    n = len(diffs)
    if n < windows:
        return 0
    size = n // windows
    out = 0
    for w in range(windows):
        seg = diffs[w * size : (w + 1) * size if w < windows - 1 else n]
        if seg and _mean(seg) > 0:
            out += 1
    return out


# ---- attribution -------------------------------------------------------------------------------
def regime_attribution(bars: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, float]]:
    """Signal hit-rate of sign(direction) vs next-bar panama return, grouped by regime."""
    out: dict[str, dict[str, float]] = {}
    by_root: dict[str, list[Mapping[str, Any]]] = {}
    for b in bars:
        by_root.setdefault(str(b.get("root")), []).append(b)
    acc: dict[str, list[float]] = {}
    for seq in by_root.values():
        seq = sorted(seq, key=lambda b: b["event_ts"])
        for a, b in zip(seq[:-1], seq[1:], strict=True):
            pa, pb, d = (
                a.get("panama_close") or a.get("close"),
                b.get("panama_close") or b.get("close"),
                a.get("direction"),
            )
            if not pa or not pb or d is None or abs(d) < 1e-9 or pb == pa:
                continue
            acc.setdefault(str(a.get("regime") or "unknown"), []).append(float((pb > pa) == (d > 0)))
    for reg, hits in acc.items():
        out[reg] = {"n": float(len(hits)), "hit_rate": _mean(hits)}
    return out


def conflict_attribution(
    channel_roots: Mapping[str, Mapping[str, Any]], forecasts: Sequence[ForecastRow]
) -> dict[str, dict[str, float]]:
    """Direction accuracy of outlook calls split by the conflict-channel delta_f bucket of their root."""

    def bucket(df: float | None) -> str:
        if df is None:
            return "none"
        return "high" if abs(df) >= 0.10 else ("mid" if abs(df) >= 0.03 else "low")

    acc: dict[str, list[float]] = {}
    for r in forecasts:
        if r.ret == 0 or r.p_up == 0.5:
            continue
        df = (channel_roots.get(r.root) or {}).get("delta_f")
        acc.setdefault(bucket(df), []).append(float((r.p_up > 0.5) == (r.ret > 0)))
    return {k: {"n": float(len(v)), "dir_hit": _mean(v)} for k, v in acc.items()}


def feed_attribution(statuses: Sequence[tuple[str, str]]) -> dict[str, dict[str, float]]:
    """Fraction of observations each source was not 'ok' (closed sessions excluded)."""
    acc: dict[str, list[int]] = {}
    for src, st in statuses:
        if st == "closed":
            continue
        acc.setdefault(src, []).append(int(st != "ok"))
    return {k: {"n": float(len(v)), "bad_frac": _mean(v)} for k, v in acc.items()}

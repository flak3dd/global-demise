"""Vol-targeted direction book with fear sizing, timing gate, and account checks (spec v3.2 §7)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from macrosentiment.config import DEFAULT_FEAR_FLOOR, DEFAULT_FEAR_KAPPA
from macrosentiment.core.commodity import ContractSpec
from macrosentiment.core.regime import Regime
from macrosentiment.core.risk import REGIME_MULTIPLIER, floor_to_step, position_size

FearMode = Literal["base", "no_fear", "decoupled_sym", "adverse_only"]


def m_fear(f_smooth: float, kappa: float = DEFAULT_FEAR_KAPPA, floor: float = DEFAULT_FEAR_FLOOR) -> float:
    """Fear sizing multiplier on smoothed F~; scales SIZE, never sign (spec v3.2 §7.1)."""
    if not math.isfinite(f_smooth):
        return floor
    return min(1.0, max(floor, 1.0 / (1.0 + kappa * max(f_smooth, 0.0))))


def is_fear_adverse(direction: float, ret_5d_z: float) -> bool:
    """Return True when 5-session price stress opposes target signal sign (frozen Program F1 §2).

    Keys strictly off target signal sign ``sign(direction)``; non-finite inputs or flat signal fail safe
    to ``True`` (adverse).
    """
    if not math.isfinite(ret_5d_z) or not math.isfinite(direction) or direction == 0.0:
        return True
    sgn = 1.0 if direction > 0.0 else -1.0
    return (sgn * ret_5d_z) <= 0.0


def resolve_direction_fear_controls(
    *,
    fear_mode: FearMode,
    direction: float,
    f_smooth: float,
    ret_5d_z: float,
    base_fear_rising: bool,
    base_m_regime: float,
    kappa: float = DEFAULT_FEAR_KAPPA,
    floor: float = DEFAULT_FEAR_FLOOR,
) -> tuple[float, float, bool]:
    """Resolve ``(m_fear_eff, m_regime_eff, fear_rising_eff)`` for the direction book under ``fear_mode``."""
    if fear_mode == "base":
        return m_fear(f_smooth, kappa=kappa, floor=floor), base_m_regime, bool(base_fear_rising)
    if fear_mode == "no_fear":
        return 1.0, 1.0, False
    if fear_mode == "decoupled_sym":
        return m_fear(f_smooth, kappa=kappa, floor=floor), 1.0, bool(base_fear_rising)
    if fear_mode == "adverse_only":
        if is_fear_adverse(direction, ret_5d_z):
            return m_fear(f_smooth, kappa=kappa, floor=floor), 1.0, bool(base_fear_rising)
        return 1.0, 1.0, False
    raise ValueError(f"Unknown fear_mode: {fear_mode!r}")


def vol_forecast(rv_ewma_ann: float, iv30_ann: float | None, w_iv: float = 0.5) -> float:
    """Blend realised (EWMA) and 30d implied vol; falls back to realised alone when IV absent."""
    if iv30_ann is None or not math.isfinite(iv30_ann) or iv30_ann <= 0.0:
        return rv_ewma_ann
    return (1.0 - w_iv) * rv_ewma_ann + w_iv * iv30_ann


def target_contracts(
    equity: float,
    direction: float,
    sigma_target_ann: float,
    sigma_fc_ann: float,
    price: float,
    point_value: float,
    n_eff: float,
    stop_atr: float,
    k_stop: float,
    daily_atr: float,
    risk_frac: float,
    margin_per_contract: float,
    margin_available: float,
    m_fear_c: float = 1.0,
    m_regime: float = 1.0,
    m_cb: float = 1.0,
    m_corr: float = 1.0,
    m_event: float = 1.0,
    max_gap_loss_frac: float = 0.02,
    gap_sigma: float = 3.0,
) -> int:
    """Signed whole contracts = sign(D) * min(vol-target, stop/gap cap, margin cap)."""
    vals = (
        equity,
        sigma_target_ann,
        sigma_fc_ann,
        price,
        point_value,
        n_eff,
        margin_per_contract,
    )
    mults = (m_fear_c, m_regime, m_cb, m_corr, m_event)
    if not math.isfinite(direction) or abs(direction) > 1.0 or direction == 0.0:
        return 0
    if any(not math.isfinite(x) or x <= 0.0 for x in vals):
        return 0  # includes price <= 0 (negative-price guard)
    if any(not math.isfinite(x) or x <= 0.0 or x > 1.0 for x in mults):
        return 0
    if not math.isfinite(margin_available) or margin_available <= 0.0:
        return 0
    scale = m_fear_c * m_regime * m_cb * m_corr * m_event
    notional = equity * abs(direction) * (sigma_target_ann / sigma_fc_ann) / n_eff * scale
    vt_units = math.floor(notional / (price * point_value))
    cap_units = position_size(
        equity,
        risk_frac,
        stop_atr,
        k_stop,
        point_value,
        daily_atr,
        m_regime,
        m_cb,
        m_corr,
        m_event,
        max_gap_loss_frac,
        gap_sigma,
    )
    margin_units = math.floor(margin_available / margin_per_contract)
    units = max(0, min(vt_units, cap_units, margin_units))
    return units if direction > 0 else -units


def target_contracts_detailed(
    *,
    equity: float,
    direction: float,
    sigma_target_ann: float,
    sigma_fc_ann: float,
    price: float,
    point_value: float,
    n_eff: float,
    stop_atr: float,
    k_stop: float,
    daily_atr: float,
    risk_frac: float,
    margin_per_contract: float,
    margin_available: float,
    m_fear_c: float = 1.0,
    m_regime: float = 1.0,
    m_cb: float = 1.0,
    m_corr: float = 1.0,
    m_event: float = 1.0,
    max_gap_loss_frac: float = 0.02,
    gap_sigma: float = 3.0,
    min_lot_frac: float | None = None,
    hold_qty: float = 0,
    hold_frac: float | None = None,
    lot_step: float | None = None,
    raw_vt_override: float | None = None,
) -> tuple[float, float, str]:
    """Returns ``(whole_contracts, raw_fractional_contracts, binding_constraint)``.

    ``lot_step`` (fractional-contract mode): the first value is the capped fractional target rounded toward 0 to
    a multiple of ``lot_step`` instead of whole lots. Every cap (vol target, stop, gap, margin) still applies;
    the whole-lot helpers ``min_lot_frac`` and ``hold_frac`` are ignored (no lot rounding to work around).

    ``min_lot_frac`` (strategy profile, default None = off): when lot rounding floors the target to 0 but the
    capped fractional target is ≥ ``min_lot_frac`` AND the stop, gap and margin caps each allow ≥ 1 whole lot,
    hold 1 lot (binding ``min_one_lot_rule``). It never lifts size past a hard cap.

    ``hold_frac`` (strategy profile exit hysteresis, default None = off): an existing same-direction position
    ``hold_qty`` is kept while the vol-target size stays within ``hold_frac`` lots of it, capped by the stop, gap
    and margin whole-lot caps (binding ``hold_band``) — slower exits, never above a hard cap."""
    if raw_vt_override is not None:
        if not math.isfinite(raw_vt_override) or abs(raw_vt_override) <= 1e-12:
            return 0, 0.0, "flat_signal"
        direction = 1.0 if raw_vt_override > 0.0 else -1.0
    elif not math.isfinite(direction) or abs(direction) > 1.0 or direction == 0.0:
        return 0, 0.0, "flat_signal"
    vals = (equity, sigma_target_ann, sigma_fc_ann, price, point_value, n_eff, margin_per_contract)
    mults = (m_fear_c, m_regime, m_cb, m_corr, m_event)
    if price <= 0.0 or not math.isfinite(price):
        return 0, 0.0, "non_positive_price"
    if any(not math.isfinite(x) or x <= 0.0 for x in vals):
        return 0, 0.0, "invalid_inputs"
    if any(not math.isfinite(x) or x <= 0.0 or x > 1.0 for x in mults):
        return 0, 0.0, "breaker_halted"
    if not math.isfinite(margin_available) or margin_available <= 0.0:
        return 0, 0.0, "margin_exhausted"

    scale = m_fear_c * m_regime * m_cb * m_corr * m_event
    if raw_vt_override is not None:
        raw_vt = abs(raw_vt_override)
    else:
        notional = equity * abs(direction) * (sigma_target_ann / sigma_fc_ann) / n_eff * scale
        raw_vt = notional / (price * point_value)
    raw_stop = (equity * risk_frac * m_cb * m_regime * m_corr * m_event) / (k_stop * stop_atr * point_value)
    raw_gap = (equity * max_gap_loss_frac * m_cb * m_corr * m_event) / (gap_sigma * daily_atr * point_value)
    raw_margin = margin_available / margin_per_contract

    if lot_step:
        raw_capped_f = max(0.0, min(raw_vt, raw_stop, raw_gap, raw_margin))
        _, binding_f = min(
            [(raw_vt, "vol_target"), (raw_stop, "stop_cap"), (raw_gap, "gap_cap"), (raw_margin, "margin_cap")],
            key=lambda kv: kv[0],
        )
        sgn = 1.0 if direction > 0 else -1.0
        q = floor_to_step(raw_capped_f, lot_step)
        if q == 0.0 and raw_capped_f > 0.0:
            binding_f = f"lot_step ({binding_f})"
        return sgn * q if q else 0.0, sgn * raw_capped_f, binding_f

    vt_units = math.floor(raw_vt)
    stop_units = math.floor(raw_stop)
    gap_units = math.floor(raw_gap)
    margin_units = math.floor(raw_margin)

    candidates = [
        (vt_units, "vol_target"),
        (stop_units, "stop_cap"),
        (gap_units, "gap_cap"),
        (margin_units, "margin_cap"),
    ]
    min_u, binding = min(candidates, key=lambda kv: kv[0])
    whole = max(0, min_u)
    signed_whole = whole if direction > 0 else -whole
    raw_capped = min(raw_vt, raw_stop, raw_gap, raw_margin)
    signed_frac = max(0.0, raw_capped) * (1.0 if direction > 0 else -1.0)
    if whole == 0 and raw_capped > 0:
        _, raw_binding = min(
            [(raw_vt, "vol_target"), (raw_stop, "stop_cap"), (raw_gap, "gap_cap"), (raw_margin, "margin_cap")],
            key=lambda kv: kv[0],
        )
        binding = f"lot_rounding ({raw_binding})"
        if min_lot_frac is not None and raw_capped >= min_lot_frac and min(raw_stop, raw_gap, raw_margin) >= 1.0:
            signed_whole = 1 if direction > 0 else -1
            binding = "min_one_lot_rule"
    if hold_frac is not None and hold_qty != 0 and (hold_qty > 0) == (direction > 0):
        keep = min(abs(hold_qty), stop_units, gap_units, margin_units, math.floor(raw_vt + hold_frac))
        if keep > abs(signed_whole):
            signed_whole = keep if direction > 0 else -keep
            binding = "hold_band"
    return signed_whole, signed_frac, binding


def min_equity_for_one_lot(equity: float, fractional: float, binding: str = "") -> float | None:
    """Equity at which today's caps would size >= 1 exec lot.

    The vol-target, stop and gap caps are all linear in equity, so 1 lot needs ``equity / |frac|``.
    Returns None when there is no signal or the margin cap (not linear in equity) binds.
    """
    f = abs(fractional)
    if not math.isfinite(f) or f <= 1e-9 or not math.isfinite(equity) or equity <= 0 or "margin" in binding:
        return None
    return round(equity / f, 0)


def apply_timing(
    current: float, target: float, fear_rising: bool, band: float = 0.25, min_change: float = 1.0
) -> float:
    """While fear is rising, only allow reductions toward 0; skip changes within symmetric no-trade band.

    The relative band uses ``band * max(|current|, |target|)`` (consistent with ``sentinel/challenger.py``)
    with an absolute floor of ``min_change`` contracts so small downward fluctuations do not trigger
    asymmetric micro-rebalance churn. Full exits to 0 always pass."""
    ref_size = max(abs(current), abs(target))
    if abs(target - current) < max(min_change, band * ref_size) and not (target == 0 and current != 0):
        return current
    if not fear_rising:
        return target
    if current == 0 or (target != 0 and (target > 0) != (current > 0)):
        return 0
    return target if abs(target) < abs(current) else current


def grain_gap_sigma(spec: ContractSpec, daily_atr: float, default_sigma: float = 3.0) -> float:
    """§7.1: For CBOT grains, gap budget assumes at least 2 consecutive limit moves."""
    if spec.daily_limit is None or daily_atr <= 0 or not math.isfinite(daily_atr):
        return default_sigma
    return max(default_sigma, (2.0 * spec.daily_limit) / daily_atr)


def effective_n(avg_pairwise_corr: float, n_markets: int) -> float:
    """§7.2: n_eff = N / (1 + (N - 1) * rho_bar), bounded to [1, N]."""
    if n_markets <= 1:
        return 1.0
    rho = max(0.0, min(0.95, avg_pairwise_corr if math.isfinite(avg_pairwise_corr) else 0.25))
    return max(1.0, min(float(n_markets), n_markets / (1.0 + (n_markets - 1) * rho)))


def causal_shrunk_effective_n(
    daily_rets_by_root: Mapping[str, Sequence[float]],
    active_roots: Sequence[str],
    *,
    window: int = 63,
    shrinkage: float = 0.25,
    min_obs: int = 20,
    prior_corr: float = 0.25,
) -> tuple[dict[str, float], float]:
    """Cross-asset per-root vol-target divisor ``n_eff(i)`` and portfolio independent-bet count.

    Uses a strictly causal trailing ``window``-session correlation matrix shrunk toward identity
    ``R_hat = (1 - shrinkage) * R_emp + shrinkage * I`` (clamped to ``[0, 0.95]`` off-diagonal so
    negative correlations never inflate leverage). Each market gets an inverse-cluster-crowding
    weight ``u_i = 1 / sum_j R_hat_pos[i, j]`` normalized by ``sqrt(u^T R_hat_pos u)``, yielding
    per-root vol-target divisor ``n_eff(i) = sqrt(u^T R_hat_pos u) / u_i``.

    Correlated clusters (e.g. ``ES/NQ/RTY/YM``, ``CL/RB/HO``, ``ZT/ZF/ZN/ZB``) share one risk slot
    rather than being double-counted, while orthogonal sectors receive full independent allocation.
    """
    roots = tuple(dict.fromkeys(active_roots))
    m = len(roots)
    if m == 0:
        return {}, 1.0
    if m == 1:
        return {roots[0]: 1.0}, 1.0

    shrink = max(0.0, min(1.0, float(shrinkage)))
    w = max(min_obs, int(window))
    tails: dict[str, list[float]] = {r: list(daily_rets_by_root.get(r, ()))[-w:] for r in roots}

    # Build symmetric shrunk non-negative correlation matrix R_pos
    r_mat: list[list[float]] = [[1.0 if i == j else 0.0 for j in range(m)] for i in range(m)]
    for i in range(m):
        ai = tails[roots[i]]
        for j in range(i + 1, m):
            bj = tails[roots[j]]
            n = min(len(ai), len(bj))
            rho = prior_corr
            if n >= min_obs:
                xa, xb = ai[-n:], bj[-n:]
                ma = math.fsum(xa) / n
                mb = math.fsum(xb) / n
                va = math.fsum((v - ma) ** 2 for v in xa)
                vb = math.fsum((v - mb) ** 2 for v in xb)
                if va > 1e-12 and vb > 1e-12:
                    cov = math.fsum((u - ma) * (v - mb) for u, v in zip(xa, xb, strict=True))
                    rho = cov / math.sqrt(va * vb)
            shrunk_pos = max(0.0, min(0.95, (1.0 - shrink) * max(0.0, rho)))
            r_mat[i][j] = shrunk_pos
            r_mat[j][i] = shrunk_pos

    u_vec = [1.0 / max(1.0, math.fsum(r_mat[i])) for i in range(m)]
    quad = 0.0
    for i in range(m):
        row_dot = math.fsum(r_mat[i][j] * u_vec[j] for j in range(m))
        quad += u_vec[i] * row_dot
    port_norm = math.sqrt(max(quad, 1e-12))

    divisors = {
        roots[i]: max(1.0, min(float(m), port_norm / max(u_vec[i], 1e-9)))
        for i in range(m)
    }
    portfolio_n_eff = max(1.0, min(float(m), math.fsum(u_vec)))
    return divisors, portfolio_n_eff


def sector_corr_multiplier(sector_regimes: list[Regime], self_regime: Regime) -> float:
    """§7.2: 1 in Calm; 1/sqrt(k) in Anxiety or 1/k in Panic for k co-stressed sector peers."""
    if self_regime in (Regime.CALM, Regime.EUPHORIA):
        return 1.0
    k = max(1, sum(1 for r in sector_regimes if r in (Regime.ANXIETY, Regime.PANIC)))
    return (1.0 / k) if self_regime is Regime.PANIC else (1.0 / math.sqrt(k))


@dataclass(frozen=True)
class TradeabilityCheck:
    book_min_equity: float
    h1_min_equity: float
    book_tradeable: bool
    h1_tradeable: bool


def check_min_account(
    *,
    equity: float,
    point_value: float,
    daily_atr: float,
    book_risk_frac: float = 0.006,
    book_k_stop: float = 4.0,  # aligned with balanced profile dir_k_stop=4.0
    h1_risk_frac: float = 0.0015,
    h1_k_stop: float = 2.0,
) -> TradeabilityCheck:
    """§7.2 Minimum-account check in Panic (M_regime = 0.35) so non-tradeable sleeves are explicit."""
    atr = max(daily_atr, 1e-6)
    panic_m = REGIME_MULTIPLIER[Regime.PANIC]
    book_min = (book_k_stop * atr * point_value) / (book_risk_frac * panic_m)
    h1_min = (h1_k_stop * atr * point_value) / (h1_risk_frac * panic_m)
    return TradeabilityCheck(
        book_min_equity=book_min,
        h1_min_equity=h1_min,
        book_tradeable=equity >= book_min * 0.35,  # tradeable in Calm/Anxiety even if Panic caps to 0
        h1_tradeable=equity >= h1_min,
    )

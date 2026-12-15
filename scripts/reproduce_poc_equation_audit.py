"""Timestamped, cost-inclusive raw-data reproduction & mathematical equation audit for PoC propositions.

Hard governance invariants enforced at runtime:
  1. Pre-holdout firewall: all raw contract CSV and GDELT reads discard dates > PRE_HOLDOUT_FIREWALL (2023-12-08),
     strictly inside both ``licensed_curve`` (holdout >= 2023-12-11) and ``licensed_cme31`` (holdout >= 2023-12-13).
  2. Zero holdout access: asserts ``data/holdout_consumed.jsonl`` does not exist before and after execution.
  3. Zero trial mutation: asserts ``data/trial_registry.jsonl`` SHA-256 digest is bit-identical before and after.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import random
import statistics
from collections import deque
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from statistics import NormalDist
from typing import Any

from macrosentiment.backtest.stitched_data import (
    parse_contract_symbol,
    stitch_multi_contract_series,
)
from macrosentiment.core.commodity import (
    COMMODITY_17_ROOTS,
    FINANCIAL_14_ROOTS,
    SPECS,
    cycle_contracts,
    holidays_for_range,
)
from macrosentiment.core.edge_cost import DEFAULT_DIRECTION_IR_ANN
from macrosentiment.core.escalation_shock import EscalationSnapshot, TheaterEscalationTracker
from macrosentiment.core.features import WilderAtr
from macrosentiment.data.gdelt_archive import load_gdelt_buckets

_REPO_ROOT = Path(__file__).resolve().parents[1]
_NORM = NormalDist()
EULER_GAMMA = 0.5772156649015329

PRE_HOLDOUT_FIREWALL = date(2023, 12, 8)
PRE_HOLDOUT_TS = datetime(2023, 12, 8, 23, 59, 59, tzinfo=UTC)
REAL_OHLC_COHORT_B_START = date(2018, 11, 23)

# Native CME full-size cost assumptions matching futures_paper.py ($2.25/side/leg) & Option D/E1 ICS ($4.50/side/2-leg)
CME_FEE_PER_SIDE_PER_LEG_USD = 2.25
DEFAULT_SLIPPAGE_TICKS_PER_SIDE = 1.0  # 1.0 tick/side (= 2.0 ticks round-turn; matches Option D/E1 calm ICS)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---- 1. Sharpe Boundary, Non-Normality, Autocorrelation & Traded-Density Audit ----------------


def gumbel_expected_max_z(m_trials: float) -> float:
    """Bailey & López de Prado (2014) asymptotic Gumbel approximation to E[max_{1..M} Z_m]."""
    if m_trials <= 1.0:
        return 0.0
    p1 = 1.0 - 1.0 / m_trials
    p2 = 1.0 - 1.0 / (m_trials * math.e)
    return (1.0 - EULER_GAMMA) * _NORM.inv_cdf(p1) + EULER_GAMMA * _NORM.inv_cdf(p2)


def exact_expected_max_z(m_trials: int, grid_points: int = 4001) -> float:
    """Exact numerical quadrature of E[max_{1..M} Z_m] = int_{-inf}^{inf} z * M * phi(z) * Phi(z)^{M-1} dz."""
    m = int(m_trials)
    if m <= 1:
        return 0.0
    lo, hi = -8.0, 8.0
    n = grid_points if grid_points % 2 == 1 else grid_points + 1
    h = (hi - lo) / (n - 1)
    total = 0.0
    for idx in range(n):
        z = lo + idx * h
        cdf_z = _NORM.cdf(z)
        if cdf_z <= 0.0:
            continue
        integrand = z * m * _NORM.pdf(z) * (cdf_z ** (m - 1))
        w = 1.0 if idx in (0, n - 1) else (4.0 if idx % 2 == 1 else 2.0)
        total += w * integrand
    return total * (h / 3.0)


def equicorrelated_expected_max_z(m_trials: int, rho: float) -> float:
    """Exact E[max_{1..M} X_m] for equicorrelated standard normals Corr(X_i, X_j) = rho in [0, 1].

    Decomposition X_m = sqrt(rho) Z_0 + sqrt(1 - rho) Z_m => E[max X_m] = sqrt(1 - rho) * E[max Z_m].
    Note: Z_0 contributes zero mean shift to E[max X_m], though Var(max X_m) retains rho + (1 - rho) Var(max Z_m).
    """
    rho_c = max(0.0, min(1.0, float(rho)))
    return math.sqrt(1.0 - rho_c) * exact_expected_max_z(m_trials)


def lo_ar1_annualization_factor(periods: int, rho1: float) -> float:
    """Lo (2002) q-period Sharpe aggregation factor under stationary AR(1) autocorrelation rho1."""
    q = max(1, int(periods))
    r = max(-0.99, min(0.99, float(rho1)))
    cov_sum = sum((q - k) * (r**k) for k in range(1, q))
    denom = max(1e-12, q + 2.0 * cov_sum)
    return q / math.sqrt(denom)


def solve_dsr_min_daily_sharpe(
    *,
    sr0_daily: float,
    t_eff: float,
    alpha: float = 0.05,
    skew: float = 0.0,
    pearson_kurt: float = 3.0,
    use_buggy_kurt_minus_3: bool = False,
) -> float:
    """Solve exact Mertens (2002) / Bailey-López de Prado DSR >= 1 - alpha boundary for daily SR.

    Correct variance term uses ``(pearson_kurt - 1) / 4`` (= 1/2 for Gaussian pearson_kurt = 3).
    Setting ``use_buggy_kurt_minus_3=True`` quantifies the error from writing ``(pearson_kurt - 3) / 4``.
    """
    z_req = _NORM.inv_cdf(1.0 - alpha)
    kurt_coeff = ((pearson_kurt - 3.0) / 4.0) if use_buggy_kurt_minus_3 else ((pearson_kurt - 1.0) / 4.0)
    c = (z_req**2) / max(1.0, t_eff - 1.0)

    # Monotone bisection on sr_d >= sr0_daily solving (sr_d - sr0) / sqrt((1 - skew*sr_d + kurt_coeff*sr_d^2)/(T-1)) = z
    lo = sr0_daily
    hi = sr0_daily + 5.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        var_factor = max(1e-9, 1.0 - skew * mid + kurt_coeff * (mid**2))
        lhs = (mid - sr0_daily) / math.sqrt(var_factor / max(1.0, t_eff - 1.0))
        if lhs < z_req:
            lo = mid
        else:
            hi = mid
    _ = c
    return 0.5 * (lo + hi)


def audit_sharpe_boundary(repo_root: Path = _REPO_ROOT) -> dict[str, Any]:
    reg_path = repo_root / "data" / "trial_registry.jsonl"
    rows = [json.loads(line) for line in reg_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    m_count = len(rows)

    # Extract observed daily SRs implied by registered trials to compare cross-trial Var(SR_d) vs 1/(T-1)
    implied_daily_srs: list[float] = []
    t_traded_list: list[int] = []
    for r in rows:
        meta = r.get("meta") or {}
        sr_rep = meta.get("pooled_excess_sharpe")
        t_tr = int(meta.get("traded_oos_days") or 2200)
        t_tot = int(meta.get("total_oos_days") or t_tr)
        if sr_rep is not None and t_tr > 0 and t_tot > 0:
            # Note: registered pooled_excess_sharpe used runner density = 252 * t_tot / t_tr
            dens = 252.0 * max(t_tot, 1) / max(t_tr, 1)
            implied_daily_srs.append(float(sr_rep) / math.sqrt(dens))
            t_traded_list.append(t_tr)

    t_ref = 2200.0
    emax_gumbel_29 = gumbel_expected_max_z(m_count)
    emax_exact_29 = exact_expected_max_z(m_count)
    sr0_d_iid = emax_exact_29 / math.sqrt(t_ref - 1.0)
    sr0_d_gumbel = emax_gumbel_29 / math.sqrt(t_ref - 1.0)

    # Heuristic M_eff = 13.6 (at rho=0.55) vs exact equicorrelated Gaussian max
    rho_assumed = 0.55
    m_eff_heur = 1.0 + (m_count - 1) * (1.0 - rho_assumed)
    sr0_d_meff_heur = gumbel_expected_max_z(m_eff_heur) / math.sqrt(t_ref - 1.0)
    sr0_d_equicorr = equicorrelated_expected_max_z(m_count, rho_assumed) / math.sqrt(t_ref - 1.0)

    # Compare Gaussian vs fat-tailed negative-skew DSR boundaries & kurtosis-3 typo impact
    sr_min_gauss_correct = solve_dsr_min_daily_sharpe(sr0_daily=sr0_d_iid, t_eff=t_ref, skew=0.0, pearson_kurt=3.0)
    sr_min_gauss_buggy = solve_dsr_min_daily_sharpe(
        sr0_daily=sr0_d_iid, t_eff=t_ref, skew=0.0, pearson_kurt=3.0, use_buggy_kurt_minus_3=True
    )
    sr_min_fat_tail_correct = solve_dsr_min_daily_sharpe(
        sr0_daily=sr0_d_iid, t_eff=t_ref, skew=-0.75, pearson_kurt=12.0
    )
    sr_min_fat_tail_buggy = solve_dsr_min_daily_sharpe(
        sr0_daily=sr0_d_iid, t_eff=t_ref, skew=-0.75, pearson_kurt=12.0, use_buggy_kurt_minus_3=True
    )

    # Verify codebase traded-day density inversion (252/p vs 252*p) across saved canonical artifacts
    density_cases: list[dict[str, Any]] = []
    sig_path = repo_root / "data" / "signal_lomo_validation_licensed_250k_cme.json"
    if sig_path.is_file():
        sig = json.loads(sig_path.read_text(encoding="utf-8"))
        wf = sig["signal_validation_suite"]["arms"]["H5+H6"]["walk_forward"]
        density_cases.append(_inspect_density_case("core8_18y_H5+H6", wf))

    a2_path = repo_root / "data" / "option_a2_cme31_sleeves_preholdout.json"
    if a2_path.is_file():
        a2 = json.loads(a2_path.read_text(encoding="utf-8"))
        wf_1m = a2["tiers"]["inst_1m_whole"]["A2_fin14_C1"]["walk_forward"]
        density_cases.append(_inspect_density_case("A2_fin14_C1_inst_1m_whole", wf_1m))

    e1_path = repo_root / "data" / "prereg_e1_roll_basis_mom.json"
    if e1_path.is_file():
        e1 = json.loads(e1_path.read_text(encoding="utf-8"))
        for arm_k in ("E1a", "E1b"):
            wf_e1 = e1["tiers"]["primary_250k_whole"][arm_k]
            density_cases.append(_inspect_density_case(f"E1_{arm_k}_primary_250k_whole", wf_e1))

    obs_var_sr_d = statistics.variance(implied_daily_srs) if len(implied_daily_srs) >= 2 else 0.0
    null_var_sr_d = 1.0 / (t_ref - 1.0)

    return {
        "observed_trial_registry_M": m_count,
        "observed_cross_trial_var_sr_daily": round(obs_var_sr_d, 7),
        "theoretical_iid_null_var_sr_daily_at_T2200": round(null_var_sr_d, 7),
        "cross_to_null_var_ratio": round(obs_var_sr_d / null_var_sr_d, 3),
        "expected_max_z_at_M29": {
            "exact_quadrature_iid": round(emax_exact_29, 5),
            "gumbel_approx_iid": round(emax_gumbel_29, 5),
            "equicorrelated_exact_rho_0.55": round(equicorrelated_expected_max_z(m_count, rho_assumed), 5),
            "heuristic_Meff_13.6_gumbel": round(gumbel_expected_max_z(m_eff_heur), 5),
        },
        "annualized_sr0_hurdle_T2200": {
            "iid_exact_M29": round(sr0_d_iid * math.sqrt(252.0), 4),
            "iid_gumbel_M29": round(sr0_d_gumbel * math.sqrt(252.0), 4),
            "equicorrelated_rho_0.55": round(sr0_d_equicorr * math.sqrt(252.0), 4),
            "heuristic_Meff_13.6": round(sr0_d_meff_heur * math.sqrt(252.0), 4),
            "using_observed_cross_trial_var": round(
                exact_expected_max_z(m_count) * math.sqrt(obs_var_sr_d * 252.0), 4
            ),
        },
        "annualized_dsr_95_min_sharpe_T2200": {
            "gaussian_correct_kurt_minus_1": round(sr_min_gauss_correct * math.sqrt(252.0), 4),
            "gaussian_buggy_kurt_minus_3": round(sr_min_gauss_buggy * math.sqrt(252.0), 4),
            "fat_tail_skew_neg0.75_kurt12_correct": round(sr_min_fat_tail_correct * math.sqrt(252.0), 4),
            "fat_tail_skew_neg0.75_kurt12_buggy": round(sr_min_fat_tail_buggy * math.sqrt(252.0), 4),
        },
        "lo_2002_ar1_annualization_factor_q252": {
            "rho1_0.00": round(lo_ar1_annualization_factor(252, 0.0), 4),
            "rho1_pos0.10": round(lo_ar1_annualization_factor(252, 0.10), 4),
            "rho1_neg0.10": round(lo_ar1_annualization_factor(252, -0.10), 4),
        },
        "codebase_traded_density_inversion_audit": density_cases,
    }


def _inspect_density_case(label: str, wf: dict[str, Any]) -> dict[str, Any]:
    trd_days = int(wf.get("traded_oos_days") or 0)
    tot_days = int(wf.get("total_oos_days") or 0)
    rep_sr = float(wf.get("pooled_excess_sharpe") or 0.0)
    cal_sr = float(wf.get("calendar_pooled_excess_sharpe") or 0.0)
    p = (trd_days / tot_days) if tot_days > 0 else 1.0
    sr_daily_trd = float(wf.get("pooled_dsr_sr") or (rep_sr / math.sqrt(252.0 / p) if p > 0 else 0.0))
    # True annualized Sharpe from traded subset scales by sqrt(252 * p), NOT sqrt(252 / p)
    true_traded_ann_sr = sr_daily_trd * math.sqrt(252.0 * p) if p > 0 else 0.0
    return {
        "case": label,
        "traded_days": trd_days,
        "calendar_days": tot_days,
        "active_fraction_p": round(p, 4),
        "runner_reported_pooled_exsh_sqrt_252_over_p": round(rep_sr, 4),
        "calendar_pooled_exsh_sqrt_252": round(cal_sr, 4),
        "true_exposure_scaled_exsh_sqrt_252_times_p": round(true_traded_ann_sr, 4),
        "inflation_factor_1_over_p": round((1.0 / p) if p > 0 else 1.0, 4),
    }


# ---- 2. Raw-CSV Microstructure FVR, Cross-Leg Correlation & Transformation Spreads -----------


@dataclass(frozen=True)
class ContractDayQuote:
    open: float
    high: float
    low: float
    close: float
    volume: float


def load_raw_contracts_preholdout(
    csv_dir: Path,
    root: str,
    *,
    firewall: date = PRE_HOLDOUT_FIREWALL,
) -> dict[tuple[int, int], dict[date, ContractDayQuote]]:
    """Load raw per-contract OHLC strictly up to ``firewall`` (hard-drops all holdout rows)."""
    out: dict[tuple[int, int], dict[date, ContractDayQuote]] = {}
    path = csv_dir / f"{root}_contracts.csv"
    with path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            d = date.fromisoformat(row["date"][:10])
            if d > firewall:
                continue
            sym = row.get("contract") or row.get("symbol") or ""
            parsed = parse_contract_symbol(sym)
            if parsed is None or parsed[0] != root:
                continue
            o, h, lo, c = float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])
            vol = max(0.0, float(row.get("volume") or 0.0))
            if c <= 0.0 or not (lo <= min(o, c) <= max(o, c) <= h):
                continue
            out.setdefault((parsed[1], parsed[2]), {})[d] = ContractDayQuote(o, h, lo, c, vol)
    return out


def compute_fvr_sharpe_drag(
    *,
    round_turns_per_year_l2: float,
    round_turn_cost_usd: float,
    daily_dollar_std: float,
) -> float:
    """Dimensionless annualised Sharpe drag = (tau_L2 * c_rt) / (sqrt(252) * sigma_$_daily)."""
    if daily_dollar_std <= 1e-12:
        return math.inf
    return (round_turns_per_year_l2 * round_turn_cost_usd) / (math.sqrt(252.0) * daily_dollar_std)


def audit_calendar_spreads_fvr(
    csv_dir: Path,
    *,
    firewall: date = PRE_HOLDOUT_FIREWALL,
    start_date: date = REAL_OHLC_COHORT_B_START,
    e1_json_path: Path | None = None,
) -> dict[str, Any]:
    """Compute exact outgoing-pair (c1, c2) spread volatility, leg correlation & FVR from raw CSVs."""
    hol = holidays_for_range(2008, firewall.year + 2)
    e1_obs: dict[str, Any] = {}
    if e1_json_path is not None and e1_json_path.is_file():
        e1_data = json.loads(e1_json_path.read_text(encoding="utf-8"))
        e1_obs = e1_data.get("tiers", {}).get("primary_250k_whole", {}).get("E1b", {}).get("by_root", {})

    rows_out: dict[str, Any] = {}
    for root in COMMODITY_17_ROOTS:
        spec = SPECS[root]
        pv = spec.point_value
        tick_usd = spec.tick * pv
        contracts = load_raw_contracts_preholdout(csv_dir, root, firewall=firewall)
        all_dates = sorted({d for dm in contracts.values() for d in dm if d >= start_date})

        d_leg1: list[float] = []
        d_leg2: list[float] = []
        d_spr: list[float] = []
        atr14 = WilderAtr(14)
        atr_hist: deque[float] = deque(maxlen=60)
        stressed_days = 0
        roll_seams = 0
        prev_pair: tuple[tuple[int, int], tuple[int, int]] | None = None
        prev_d: date | None = None

        for d in all_dates:
            cyc = cycle_contracts(spec, d, count=2, buffer_bdays=5, hol=hol)
            if len(cyc) < 2:
                continue
            cur_pair = (cyc[0], cyc[1])
            if prev_pair is not None and prev_d is not None:
                if cur_pair != prev_pair:
                    roll_seams += 1
                c1_out, c2_out = prev_pair
                q1_now = contracts.get(c1_out, {}).get(d)
                q1_prv = contracts.get(c1_out, {}).get(prev_d)
                q2_now = contracts.get(c2_out, {}).get(d)
                q2_prv = contracts.get(c2_out, {}).get(prev_d)
                if q1_now and q1_prv and q2_now and q2_prv:
                    dv1 = (q1_now.close - q1_prv.close) * pv
                    dv2 = (q2_now.close - q2_prv.close) * pv
                    ds = dv1 - dv2
                    d_leg1.append(dv1)
                    d_leg2.append(dv2)
                    d_spr.append(ds)
                    # Spread high/low range proxy for stress-slippage incidence
                    s_now = (q1_now.close - q2_now.close) * pv
                    s_prv = (q1_prv.close - q2_prv.close) * pv
                    hi_s = max(s_now, s_prv) + 0.5 * abs(ds)
                    lo_s = min(s_now, s_prv) - 0.5 * abs(ds)
                    av = atr14.update(hi_s, lo_s, s_now)
                    if av is not None:
                        if len(atr_hist) >= 20:
                            med60 = statistics.median(atr_hist)
                            if av > 1.5 * med60:
                                stressed_days += 1
                        atr_hist.append(av)
            prev_pair = cur_pair
            prev_d = d

        n_obs = len(d_spr)
        if n_obs < 30:
            continue
        sd1 = statistics.stdev(d_leg1)
        sd2 = statistics.stdev(d_leg2)
        sd_spr = statistics.stdev(d_spr)
        mu_l1 = statistics.fmean(d_leg1)
        mu_l2 = statistics.fmean(d_leg2)
        cov12 = sum((a - mu_l1) * (b - mu_l2) for a, b in zip(d_leg1, d_leg2, strict=True)) / (n_obs - 1)
        rho12 = cov12 / max(1e-12, sd1 * sd2)
        # Verify exact general variance identity: sd_spr^2 == (sd1 - sd2)^2 + 2*sd1*sd2*(1 - rho12)
        exact_var_rhs = ((sd1 - sd2) ** 2) + 2.0 * sd1 * sd2 * (1.0 - rho12)
        identity_err = abs((sd_spr**2) - exact_var_rhs) / max(1.0, sd_spr**2)

        stress_frac = stressed_days / max(1, n_obs)
        eff_slip_mult = 1.0 + stress_frac  # 1x calm, 2x stressed
        comm_rt = 2.0 * 2.0 * CME_FEE_PER_SIDE_PER_LEG_USD  # 2 legs * 2 sides * $2.25 = $9.00
        slip_rt_calm = 2.0 * DEFAULT_SLIPPAGE_TICKS_PER_SIDE * tick_usd
        c_rt_calm = comm_rt + slip_rt_calm
        c_rt_eff = comm_rt + slip_rt_calm * eff_slip_mult

        years = max(n_obs / 252.0, 1e-6)
        rolls_per_yr = roll_seams / years
        # Monthly rebalance (~50% flip prob => ~3 signal RTs/yr) + mandatory active-month rolls (~0.5 * rolls_per_yr)
        obs_e1 = e1_obs.get(root, {})
        obs_trades = int(obs_e1.get("trades", 0))
        obs_rt_per_yr = (obs_trades / years) if obs_trades > 0 else (3.0 + 0.5 * rolls_per_yr)
        fvr_6rt = compute_fvr_sharpe_drag(
            round_turns_per_year_l2=6.0, round_turn_cost_usd=c_rt_calm, daily_dollar_std=sd_spr
        )
        fvr_obs = compute_fvr_sharpe_drag(
            round_turns_per_year_l2=obs_rt_per_yr, round_turn_cost_usd=c_rt_eff, daily_dollar_std=sd_spr
        )

        rows_out[root] = {
            "sector": spec.sector,
            "n_sessions": n_obs,
            "leg1_daily_std_usd": round(sd1, 2),
            "leg2_daily_std_usd": round(sd2, 2),
            "cross_leg_corr_rho12": round(rho12, 5),
            "spread_daily_std_usd": round(sd_spr, 2),
            "variance_identity_rel_err": round(identity_err, 12),
            "tick_usd": round(tick_usd, 2),
            "spread_std_in_ticks": round(sd_spr / tick_usd, 2),
            "calm_rt_cost_usd": round(c_rt_calm, 2),
            "stressed_day_frac": round(stress_frac, 3),
            "effective_rt_cost_usd": round(c_rt_eff, 2),
            "rolls_per_year": round(rolls_per_yr, 2),
            "fvr_at_6rt_per_yr_calm": round(fvr_6rt, 4),
            "fvr_at_observed_e1b_turnover": round(fvr_obs, 4),
            "observed_e1b_250k": {
                "trades": obs_trades,
                "gross_pnl_usd": obs_e1.get("gross_pnl_usd"),
                "cost_usd": obs_e1.get("cost_usd"),
                "net_pnl_usd": obs_e1.get("net_pnl_usd"),
            } if obs_e1 else None,
        }
    return rows_out


def audit_transformation_spreads_fvr(
    csv_dir: Path,
    *,
    firewall: date = PRE_HOLDOUT_FIREWALL,
    start_date: date = REAL_OHLC_COHORT_B_START,
) -> dict[str, Any]:
    """Audit stoichiometry, units, cross-side correlation & cost-inclusive FVR of E2 transformation spreads."""
    hol = holidays_for_range(2008, firewall.year + 2)
    chains: dict[str, list[tuple[str, int, int]]] = {
        # (root, signed_contracts, cycle_index_0based)
        "crack_321_exact": [("RB", +2, 0), ("HO", +1, 0), ("CL", -3, 0)],
        "soy_crush_board_10_11_9": [("ZM", +11, 0), ("ZL", +9, 0), ("ZS", -10, 0)],
        "soy_crush_mini_1_1_1": [("ZM", +1, 0), ("ZL", +1, 0), ("ZS", -1, 0)],
        "wheat_protein_KE_minus_ZW": [("KE", +1, 0), ("ZW", -1, 0)],
        # Cattle crush: deferred LE (3rd listed contract ~+4-5m finishing lag) vs prompt GF + ZC
        "cattle_crush_2_1_1_deferred_LE": [("LE", +2, 2), ("GF", -1, 0), ("ZC", -1, 0)],
        "cattle_crush_4_2_1_deferred_LE": [("LE", +4, 2), ("GF", -2, 0), ("ZC", -1, 0)],
    }
    needed_roots = sorted({r for legs in chains.values() for r, _, _ in legs})
    raw_by_root = {r: load_raw_contracts_preholdout(csv_dir, r, firewall=firewall) for r in needed_roots}

    out: dict[str, Any] = {}
    for cname, legs in chains.items():
        leg_date_sets = [
            {d for dm in raw_by_root[r].values() for d in dm if d >= start_date}
            for r, _, _ in legs
        ]
        common_dates = sorted(set.intersection(*leg_date_sets))
        d_out_side: list[float] = []
        d_in_side: list[float] = []
        d_margin: list[float] = []
        sample_levels_usd: list[float] = []
        sample_gross_notional: list[float] = []
        prev_contracts: dict[str, tuple[int, int]] | None = None
        prev_d: date | None = None
        seam_count = 0

        for d in common_dates:
            cur_c: dict[str, tuple[int, int]] = {}
            ok = True
            for r, _, c_idx in legs:
                cyc = cycle_contracts(SPECS[r], d, count=c_idx + 1, buffer_bdays=5, hol=hol)
                if len(cyc) <= c_idx:
                    ok = False
                    break
                cur_c[r] = cyc[c_idx]
            if not ok:
                continue

            if prev_contracts is not None and prev_d is not None:
                if cur_c != prev_contracts:
                    seam_count += 1
                # Compute strictly on outgoing contract bundle held from prev_d -> d
                dv_out = 0.0
                dv_in = 0.0
                lvl = 0.0
                g_notional = 0.0
                quotes_ok = True
                for r, qty, _ in legs:
                    c_ym = prev_contracts[r]
                    q_now = raw_by_root[r].get(c_ym, {}).get(d)
                    q_prv = raw_by_root[r].get(c_ym, {}).get(prev_d)
                    if q_now is None or q_prv is None:
                        quotes_ok = False
                        break
                    pv = SPECS[r].point_value
                    dv = abs(qty) * (q_now.close - q_prv.close) * pv
                    notional = abs(qty) * q_now.close * pv
                    g_notional += notional
                    if qty > 0:
                        dv_out += dv
                        lvl += notional
                    else:
                        dv_in += dv
                        lvl -= notional
                if quotes_ok:
                    d_out_side.append(dv_out)
                    d_in_side.append(dv_in)
                    d_margin.append(dv_out - dv_in)
                    sample_levels_usd.append(lvl)
                    sample_gross_notional.append(g_notional)
            prev_contracts = cur_c
            prev_d = d

        n_obs = len(d_margin)
        if n_obs < 30:
            continue
        sd_out = statistics.stdev(d_out_side)
        sd_in = statistics.stdev(d_in_side)
        sd_m = statistics.stdev(d_margin)
        mu_out = statistics.fmean(d_out_side)
        mu_in = statistics.fmean(d_in_side)
        cov_io = sum((a - mu_out) * (b - mu_in) for a, b in zip(d_out_side, d_in_side, strict=True)) / (n_obs - 1)
        rho_io = cov_io / max(1e-12, sd_out * sd_in)

        total_contracts = sum(abs(q) for _, q, _ in legs)
        comm_rt = total_contracts * 2.0 * CME_FEE_PER_SIDE_PER_LEG_USD
        # Leg-by-leg execution pays 1 tick/side on each leg; native CME ICS crack/crush reduces slippage by ~40-50%
        slip_rt_legged = sum(
            abs(q) * 2.0 * DEFAULT_SLIPPAGE_TICKS_PER_SIDE * (SPECS[r].tick * SPECS[r].point_value)
            for r, q, _ in legs
        )
        c_rt_legged = comm_rt + slip_rt_legged
        c_rt_ics = comm_rt + 0.5 * slip_rt_legged
        fvr_4_leg = compute_fvr_sharpe_drag(
            round_turns_per_year_l2=4.0, round_turn_cost_usd=c_rt_legged, daily_dollar_std=sd_m
        )
        fvr_6_leg = compute_fvr_sharpe_drag(
            round_turns_per_year_l2=6.0, round_turn_cost_usd=c_rt_legged, daily_dollar_std=sd_m
        )
        fvr_6_ics = compute_fvr_sharpe_drag(
            round_turns_per_year_l2=6.0, round_turn_cost_usd=c_rt_ics, daily_dollar_std=sd_m
        )

        out[cname] = {
            "legs": [{"root": r, "qty": q, "cycle_idx": ci} for r, q, ci in legs],
            "total_leg_contracts": total_contracts,
            "n_sessions": n_obs,
            "median_bundle_gross_leg_notional_usd": round(statistics.median(sample_gross_notional), 2),
            "median_margin_value_usd": round(statistics.median(sample_levels_usd), 2),
            "output_side_daily_std_usd": round(sd_out, 2),
            "input_side_daily_std_usd": round(sd_in, 2),
            "input_output_corr_rho": round(rho_io, 4),
            "margin_daily_std_usd": round(sd_m, 2),
            "round_turn_cost_legged_usd": round(c_rt_legged, 2),
            "round_turn_cost_native_ics_usd": round(c_rt_ics, 2),
            "bundle_seams_per_year": round(seam_count / (n_obs / 252.0), 2),
            "fvr_4rt_yr_legged": round(fvr_4_leg, 4),
            "fvr_6rt_yr_legged": round(fvr_6_leg, 4),
            "fvr_6rt_yr_native_ics": round(fvr_6_ics, 4),
        }
    return out


# ---- 3. Multi-Horizon Z-Score Variance, Diffusivity & Dimensional Hysteresis Audit -----------


def analytical_multi_horizon_z_moments(lookbacks: tuple[int, ...] = (42, 63, 126)) -> dict[str, float]:
    """Exact random-walk variance & increment variance of sum_{L in lookbacks} r^{(L)} / (sigma * sqrt(L))."""
    k = len(lookbacks)
    cov_sum = sum(math.sqrt(min(l1, l2) / max(l1, l2)) for l1 in lookbacks for l2 in lookbacks)
    rho_bar = cov_sum / (k * k)
    correct_norm_denom = math.sqrt(cov_sum)  # == k * sqrt(rho_bar)
    buggy_norm_denom = math.sqrt(k * rho_bar)  # missed factor of sqrt(k) -> Var(Z) = k!

    # Increment variance Var(sum_L (eps_t - eps_{t-L}) / sqrt(L)) = (sum L^{-1/2})^2 + sum L^{-1}
    inv_sqrt_sum = sum(1.0 / math.sqrt(lb) for lb in lookbacks)
    inv_sum = sum(1.0 / lb for lb in lookbacks)
    raw_inc_var = (inv_sqrt_sum**2) + inv_sum
    dz_correct = raw_inc_var / cov_sum

    # 10-day half-life EWMA attenuation factor: alpha / (2 - alpha) for white noise, higher for persistent Z_t
    alpha_10d = 1.0 - (0.5 ** (1.0 / 10.0))
    return {
        "n_horizons_k": float(k),
        "mean_pairwise_corr_rho_bar": round(rho_bar, 6),
        "sum_variance_k2_rho_bar": round(cov_sum, 6),
        "correct_denominator_k_sqrt_rho_bar": round(correct_norm_denom, 6),
        "buggy_denominator_sqrt_k_rho_bar": round(buggy_norm_denom, 6),
        "variance_under_buggy_denominator": round(cov_sum / (buggy_norm_denom**2), 6),
        "exact_dz_daily_increment_var": round(dz_correct, 6),
        "ewma_10d_alpha": round(alpha_10d, 6),
    }


def dimensionally_consistent_no_trade_halfwidth(
    *,
    c_rt_usd: float,
    daily_dollar_std: float,
    dz_per_day: float,
    theta_in: float = 0.67448975,
    sr_prior_ann: float = DEFAULT_DIRECTION_IR_ANN,
    days_per_year: float = 252.0,
) -> float:
    """Dimensionless Janeček–Shreve optimal weight no-trade half-width delta_w*.

    delta_w* = [ (3 * sqrt(days_per_year) * c_rt * sech^4(theta_in) * D_Z) / (4 * sigma_$_day * SR_prior_ann) ]^(1/3).
    """
    if daily_dollar_std <= 1e-12 or sr_prior_ann <= 1e-12:
        return 0.0
    sech2 = 1.0 / (math.cosh(theta_in) ** 2)
    num = 3.0 * math.sqrt(days_per_year) * c_rt_usd * (sech2**2) * dz_per_day
    den = 4.0 * daily_dollar_std * sr_prior_ann
    return (num / den) ** (1.0 / 3.0)


def audit_zscore_and_hysteresis(
    csv_dir: Path,
    *,
    firewall: date = PRE_HOLDOUT_FIREWALL,
    lookbacks: tuple[int, ...] = (42, 63, 126),
) -> dict[str, Any]:
    moments = analytical_multi_horizon_z_moments(lookbacks)
    denom = moments["correct_denominator_k_sqrt_rho_bar"]
    theta_in = _NORM.inv_cdf(0.75)

    # Monte Carlo check of analytical Var(Z) == 1.0 and Var(dZ) == exact_dz_daily_increment_var
    rng = random.Random(20261216)
    n_mc = 60_000
    eps = [rng.gauss(0.0, 1.0) for _ in range(n_mc)]
    prefix = [0.0]
    for e in eps:
        prefix.append(prefix[-1] + e)
    mc_z: list[float] = []
    max_lb = max(lookbacks)
    for t in range(max_lb, n_mc):
        s_u = sum((prefix[t] - prefix[t - lb]) / math.sqrt(lb) for lb in lookbacks)
        mc_z.append(s_u / denom)
    mc_dz = [mc_z[i] - mc_z[i - 1] for i in range(1, len(mc_z))]

    # Empirical pre-holdout financial futures Z variance & cost-derived hysteresis widths
    alpha_rv = 1.0 - (0.5 ** (1.0 / 20.0))
    fin_emp: dict[str, Any] = {}
    for root in FINANCIAL_14_ROOTS:
        contracts = load_raw_contracts_preholdout(csv_dir, root, firewall=firewall)
        if not contracts:
            continue
        raw_tuples = {
            ym: {d: (q.open, q.high, q.low, q.close, q.volume) for d, q in dm.items()}
            for ym, dm in contracts.items()
        }
        bars = stitch_multi_contract_series(SPECS[root], raw_tuples)
        # Held-contract daily log returns & dollar changes
        log_rets: list[float] = []
        dollar_changes: list[float] = []
        rv_var: float | None = None
        z_vals: list[float] = []
        for idx in range(1, len(bars)):
            b = bars[idx]
            if b.held_ret_1d is None or not math.isfinite(b.held_ret_1d) or b.held_ret_1d <= -0.99:
                continue
            lr = math.log1p(b.held_ret_1d)
            if b.pnl_pts_1d is not None and math.isfinite(b.pnl_pts_1d):
                dollar_changes.append(b.pnl_pts_1d * SPECS[root].point_value)
            # Score using t-1 causal EWMA variance BEFORE pushing today's return
            if rv_var is not None and len(log_rets) >= max_lb:
                sig_d = math.sqrt(max(rv_var, 1e-10))
                s_u = sum(sum(log_rets[-lb:]) / (sig_d * math.sqrt(lb)) for lb in lookbacks)
                z_vals.append(s_u / denom)
            rv_var = (lr * lr) if rv_var is None else ((1.0 - alpha_rv) * rv_var + alpha_rv * (lr * lr))
            log_rets.append(lr)

        if len(z_vals) < 100 or len(dollar_changes) < 100:
            continue
        dz_emp = [z_vals[i] - z_vals[i - 1] for i in range(1, len(z_vals))]
        sd_dollar = statistics.stdev(dollar_changes)
        tick_usd = SPECS[root].tick * SPECS[root].point_value
        c_rt = 2.0 * CME_FEE_PER_SIDE_PER_LEG_USD + 2.0 * DEFAULT_SLIPPAGE_TICKS_PER_SIDE * tick_usd
        dw_star = dimensionally_consistent_no_trade_halfwidth(
            c_rt_usd=c_rt,
            daily_dollar_std=sd_dollar,
            dz_per_day=statistics.variance(dz_emp),
            theta_in=theta_in,
        )
        fin_emp[root] = {
            "n_obs": len(z_vals),
            "empirical_var_Z": round(statistics.variance(z_vals), 4),
            "empirical_var_dZ": round(statistics.variance(dz_emp), 5),
            "full_contract_daily_std_usd": round(sd_dollar, 2),
            "full_contract_rt_cost_usd": round(c_rt, 2),
            "optimal_weight_halfwidth_delta_w": round(dw_star, 4),
        }

    return {
        "analytical": moments,
        "monte_carlo_validation_60k": {
            "mc_var_Z_expected_1.0": round(statistics.variance(mc_z), 5),
            "mc_var_dZ_expected_0.025708": round(statistics.variance(mc_dz), 6),
        },
        "parameter_free_theta_in_norm_q75": round(theta_in, 6),
        "mapped_tanh_theta_in": round(math.tanh(theta_in), 6),
        "preholdout_financials_empirical": fin_emp,
    }


# ---- 4. Proposition 5 Identification & Cost-Inclusive GDELT x CL Curve Audit -----------------


def prop5_loading_matrix(tau1: float, tau2: float, kappa_chi_q: float, kappa_pi_q: float) -> list[list[float]]:
    """2x3 risk-neutral loading matrix mapping (d_xi, d_chi, d_pi) -> (d_ln_F1, d_B12 = d_ln_F1 - d_ln_F2)."""
    l_chi_1 = math.exp(-kappa_chi_q * tau1)
    l_chi_2 = math.exp(-kappa_chi_q * tau2)
    l_pi_1 = math.exp(-kappa_pi_q * tau1)
    l_pi_2 = math.exp(-kappa_pi_q * tau2)
    return [
        [1.0, l_chi_1, l_pi_1],
        [0.0, l_chi_1 - l_chi_2, l_pi_1 - l_pi_2],
    ]


def audit_prop5_gdelt_and_curve(
    *,
    csv_dir: Path,
    licensed_curve_dir: Path,
    gdelt_db: Path,
    firewall: date = PRE_HOLDOUT_FIREWALL,
) -> dict[str, Any]:
    """Reproduce GDELT CL 5-day drift net of CME costs & quantify curve-identification R^2 on raw CSVs."""
    hol = holidays_for_range(2008, firewall.year + 2)
    # 1. Exact same-pair (c1, c2) daily log returns on CL real-OHLC pre-holdout window
    cl_raw = load_raw_contracts_preholdout(csv_dir, "CL", firewall=firewall)
    cl_dates = sorted({d for dm in cl_raw.values() for d in dm if d >= REAL_OHLC_COHORT_B_START})
    spec_cl = SPECS["CL"]

    d_ln_f1: list[float] = []
    d_b12: list[float] = []
    same_pair_by_date: dict[date, tuple[float, float]] = {}
    prev_pair: tuple[tuple[int, int], tuple[int, int]] | None = None
    prev_d: date | None = None
    for d in cl_dates:
        cyc = cycle_contracts(spec_cl, d, count=2, buffer_bdays=5, hol=hol)
        if len(cyc) < 2:
            continue
        cur_pair = (cyc[0], cyc[1])
        if prev_pair is not None and prev_d is not None:
            c1, c2 = prev_pair
            q1_now = cl_raw.get(c1, {}).get(d)
            q1_prv = cl_raw.get(c1, {}).get(prev_d)
            q2_now = cl_raw.get(c2, {}).get(d)
            q2_prv = cl_raw.get(c2, {}).get(prev_d)
            if q1_now and q1_prv and q2_now and q2_prv:
                r1 = math.log(q1_now.close / q1_prv.close)
                r2 = math.log(q2_now.close / q2_prv.close)
                b12 = r1 - r2
                d_ln_f1.append(r1)
                d_b12.append(b12)
                same_pair_by_date[d] = (r1, b12)
        prev_pair = cur_pair
        prev_d = d

    n_reg = len(d_ln_f1)
    mu1 = statistics.fmean(d_ln_f1)
    mub = statistics.fmean(d_b12)
    var1 = statistics.variance(d_ln_f1)
    varb = statistics.variance(d_b12)
    cov1b = sum((a - mu1) * (b - mub) for a, b in zip(d_ln_f1, d_b12, strict=True)) / (n_reg - 1)
    beta_ols = cov1b / max(1e-12, varb)
    r_squared = (cov1b**2) / max(1e-18, var1 * varb)

    # 2. Exact reproduction of GDELT GULF_RED_SEA -> CL esc_ge_3.0_worsen with explicit CME transaction costs
    gdelt_out: dict[str, Any] = {}
    if gdelt_db.is_file() and (licensed_curve_dir / "CL_contracts.csv").is_file():
        buckets = load_gdelt_buckets(gdelt_db, theater="GULF_RED_SEA", end_ts=PRE_HOLDOUT_TS)
        cl_curve_raw = load_raw_contracts_preholdout(licensed_curve_dir, "CL", firewall=firewall)
        bars = stitch_multi_contract_series(
            spec_cl,
            {
                ym: {d: (q.open, q.high, q.low, q.close, q.volume) for d, q in dm.items()}
                for ym, dm in cl_curve_raw.items()
            },
        )
        cal_bars = [b for b in bars if b.ts.date() >= date(2015, 2, 18)]
        tracker = TheaterEscalationTracker("GULF_RED_SEA", baseline_days=60, min_baseline=20)
        b_idx = 0
        snaps: list[EscalationSnapshot] = []
        for bar in cal_bars:
            while b_idx < len(buckets) and buckets[b_idx].available_ts <= bar.ts:
                tracker.ingest(buckets[b_idx])
                b_idx += 1
            snaps.append(tracker.evaluate(bar.ts, record_baseline=True))

        # Decluster esc_ge_3.0_worsen with 5-calendar-day cooldown (exact match to scripts/audit_gdelt_shocks.py)
        shock_idxs: list[int] = []
        last_d: date | None = None
        for idx, s in enumerate(snaps):
            if not s.coverage_ok or s.baseline_obs < 20:
                continue
            if not (s.escalation_score >= 3.0 and s.d_sup_goldstein < -1.0 and s.d_sup_tone < -0.5):
                continue
            d_cur = s.ts.date()
            if last_d is not None and (d_cur - last_d).days < 5:
                continue
            shock_idxs.append(idx)
            last_d = d_cur

        bar_idx_by_d = {b.ts.date(): i for i, b in enumerate(bars)}
        atr14 = WilderAtr(14)
        atr_by_i = [atr14.update(b.panama_high, b.panama_low, b.panama_close) for b in bars]

        # Explicit full-size CL CME round-turn cost: $4.50 comm + 2.0 ticks ($20) calm or 3.0 ticks ($30) anxious
        cl_pv = spec_cl.point_value  # $1000/pt
        rt_cost_calm_usd = 2.0 * CME_FEE_PER_SIDE_PER_LEG_USD + 2.0 * 1.0 * (spec_cl.tick * cl_pv)  # $24.50
        rt_cost_anx_usd = 2.0 * CME_FEE_PER_SIDE_PER_LEG_USD + 2.0 * 1.5 * (spec_cl.tick * cl_pv)  # $34.50

        gross_atr_all: list[float] = []
        gross_atr_18_23: list[float] = []
        net_long_atr_18_23: list[float] = []
        net_short_fade_atr_18_23: list[float] = []
        net_short_fade_usd_18_23: list[float] = []

        # Partition 2018-11-23..2023-12-08 shocks by Day-0 flat-price spike & prompt-spread confirmation
        sd_r1 = math.sqrt(var1)
        sd_b12 = math.sqrt(varb)
        unconfirmed_spike_fade_net_atr: list[float] = []
        confirmed_spike_vetoed_count = 0

        for si in shock_idxs:
            sd = snaps[si].ts.date()
            bi = bar_idx_by_d.get(sd)
            if bi is None or bi < 1 or bi + 5 >= len(bars) or atr_by_i[bi] is None:
                continue
            a_pts = float(atr_by_i[bi])
            if a_pts <= 1e-9:
                continue
            gross_pts = bars[bi + 5].panama_close - bars[bi + 1].panama_open
            g_atr = gross_pts / a_pts
            gross_atr_all.append(g_atr)

            if sd >= date(2018, 1, 1):
                gross_atr_18_23.append(g_atr)
                rolls_in_window = sum(1 for k in range(1, 6) if bars[bi + k].rolled_today)
                trade_cost_usd = rt_cost_anx_usd + rolls_in_window * rt_cost_calm_usd
                cost_in_atr = (trade_cost_usd / cl_pv) / a_pts
                net_long_atr_18_23.append(g_atr - cost_in_atr)
                net_short_fade_atr_18_23.append(-g_atr - cost_in_atr)
                net_short_fade_usd_18_23.append((-gross_pts * cl_pv) - trade_cost_usd)

                if sd in same_pair_by_date:
                    r1_d0, b12_d0 = same_pair_by_date[sd]
                    if (r1_d0 / sd_r1) >= 2.0:
                        if (b12_d0 / sd_b12) < 1.0:
                            unconfirmed_spike_fade_net_atr.append(-g_atr - cost_in_atr)
                        else:
                            confirmed_spike_vetoed_count += 1

        gdelt_out = {
            "cost_assumptions_per_cl_contract": {
                "anxious_entry_exit_rt_usd": rt_cost_anx_usd,
                "roll_seam_rt_usd": rt_cost_calm_usd,
            },
            "esc_ge_3.0_worsen_reproduction": {
                "n_all": len(gross_atr_all),
                "n_2018_2023": len(gross_atr_18_23),
                "gross_5d_mean_atr_all": round(statistics.fmean(gross_atr_all), 4),
                "gross_5d_mean_atr_2018_2023": round(statistics.fmean(gross_atr_18_23), 4),
                "net_long_5d_mean_atr_2018_2023": round(statistics.fmean(net_long_atr_18_23), 4),
                "net_short_unconditional_fade_5d_mean_atr_2018_2023": round(
                    statistics.fmean(net_short_fade_atr_18_23), 4
                ),
                "net_short_unconditional_fade_total_usd_1lot_2018_2023": round(sum(net_short_fade_usd_18_23), 2),
            },
            "prop5_conditioned_sample_power_check_2018_2023": {
                "n_unconfirmed_day0_2sigma_shocks": len(unconfirmed_spike_fade_net_atr),
                "n_confirmed_physical_vetoed": confirmed_spike_vetoed_count,
                "unconfirmed_fade_net_mean_atr": (
                    round(statistics.fmean(unconfirmed_spike_fade_net_atr), 4)
                    if unconfirmed_spike_fade_net_atr
                    else None
                ),
            },
        }

    # Quantify Q-decay leakage when kappa_pi_Q > 0 vs kappa_pi_Q == 0
    mat_q0 = prop5_loading_matrix(1.0 / 12.0, 2.0 / 12.0, kappa_chi_q=1.5, kappa_pi_q=0.0)
    mat_q40 = prop5_loading_matrix(1.0 / 12.0, 2.0 / 12.0, kappa_chi_q=1.5, kappa_pi_q=40.0)

    return {
        "identification_rank_analysis": {
            "n_structural_shocks": 3,
            "n_front_observables": 2,
            "matrix_rank": 2,
            "loading_matrix_kappa_pi_Q_0": [[round(x, 5) for x in row] for row in mat_q0],
            "loading_matrix_kappa_pi_Q_40": [[round(x, 5) for x in row] for row in mat_q40],
            "unidentified_residual_under_Q0": "d_xi_t0 + d_pi_t0 (requires conditioning instrument E_t0)",
        },
        "cl_same_pair_curve_regression_2018_2023": {
            "n_sessions": n_reg,
            "ols_beta_dlnF1_on_dB12": round(beta_ols, 4),
            "r_squared_dB12_share_of_F1_var": round(r_squared, 4),
            "unexplained_xi_plus_pi_var_share_1_minus_R2": round(1.0 - r_squared, 4),
        },
        "gdelt_cl_cost_inclusive_audit": gdelt_out,
    }


# ---- 5. Exposure-Confound & Tier-Artifact Reproduction ----------------------------------------


def audit_preserved_artifact_claims(repo_root: Path = _REPO_ROOT) -> dict[str, Any]:
    out: dict[str, Any] = {}
    a2_p = repo_root / "data" / "option_a2_cme31_sleeves_preholdout.json"
    if a2_p.is_file():
        a2 = json.loads(a2_p.read_text(encoding="utf-8"))
        fin_tiers: dict[str, Any] = {}
        for tname in ("primary_250k_whole", "diag_250k_frac", "inst_1m_whole"):
            arm = a2["tiers"][tname]["A2_fin14_C1"]
            wf = arm["walk_forward"]
            eq = 1_000_000.0 if "1m" in tname else 250_000.0
            gross = sum(s["gross_pnl_usd"] for s in arm["by_sector"].values())
            cost = sum(s["cost_usd"] for s in arm["by_sector"].values())
            net = sum(s["net_pnl_usd"] for s in arm["by_sector"].values())
            fear_abl_sum = sum(float(f.get("fear_ablation_pct") or 0.0) for f in wf["folds"])
            fin_tiers[tname] = {
                "equity_usd": eq,
                "gross_pct_eq": round(gross / eq * 100.0, 2),
                "cost_pct_eq": round(cost / eq * 100.0, 2),
                "net_pct_eq": round(net / eq * 100.0, 2),
                "fills": wf["total_fills"],
                "reported_pooled_exsh": wf["pooled_excess_sharpe"],
                "calendar_pooled_exsh": wf["calendar_pooled_excess_sharpe"],
                "sum_fold_raw_fear_ablation_pct": round(fear_abl_sum, 2),
            }
        comm_frac = a2["tiers"]["diag_250k_frac"]["A2_comm17_H6"]["walk_forward"]["folds"]
        out["A2_fin14_C1_tiers"] = fin_tiers
        out["A2_comm17_H6_frac_fold_fear_ablation_pct"] = [round(f["fear_ablation_pct"], 2) for f in comm_frac]
        out["A2_comm17_H6_frac_fear_ablation_sum_pct"] = round(sum(f["fear_ablation_pct"] for f in comm_frac), 2)
    return out


def run_full_poc_audit(repo_root: Path = _REPO_ROOT) -> dict[str, Any]:
    holdout_path = repo_root / "data" / "holdout_consumed.jsonl"
    reg_path = repo_root / "data" / "trial_registry.jsonl"
    if holdout_path.exists():
        raise RuntimeError("Aborting: data/holdout_consumed.jsonl already exists")
    reg_sha_before = sha256_file(reg_path)

    csv_cme31 = repo_root / "data" / "licensed_cme31"
    csv_curve = repo_root / "data" / "licensed_curve"
    gdelt_db = repo_root / "data" / "historical_cache" / "gdelt_events.sqlite3"
    e1_json = repo_root / "data" / "prereg_e1_roll_basis_mom.json"

    payload = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "pre_holdout_firewall_date": PRE_HOLDOUT_FIREWALL.isoformat(),
        "governance_checks": {
            "holdout_consumed_exists_before": False,
            "trial_registry_sha256_before": reg_sha_before,
        },
        "section_1_sharpe_boundary_and_density_audit": audit_sharpe_boundary(repo_root),
        "section_2_calendar_spreads_raw_fvr": audit_calendar_spreads_fvr(
            csv_cme31, firewall=PRE_HOLDOUT_FIREWALL, e1_json_path=e1_json
        ),
        "section_3_transformation_spreads_raw_fvr": audit_transformation_spreads_fvr(
            csv_cme31, firewall=PRE_HOLDOUT_FIREWALL
        ),
        "section_4_zscore_variance_and_hysteresis": audit_zscore_and_hysteresis(
            csv_cme31, firewall=PRE_HOLDOUT_FIREWALL
        ),
        "section_5_prop5_identification_and_gdelt_cost_audit": audit_prop5_gdelt_and_curve(
            csv_dir=csv_cme31,
            licensed_curve_dir=csv_curve,
            gdelt_db=gdelt_db,
            firewall=PRE_HOLDOUT_FIREWALL,
        ),
        "section_6_preserved_artifact_reproduction": audit_preserved_artifact_claims(repo_root),
    }

    reg_sha_after = sha256_file(reg_path)
    if holdout_path.exists():
        raise RuntimeError("Firewall breach: holdout_consumed.jsonl was created during audit!")
    if reg_sha_after != reg_sha_before:
        raise RuntimeError("Registry mutation breach: trial_registry.jsonl changed during audit!")
    payload["governance_checks"]["holdout_consumed_exists_after"] = False
    payload["governance_checks"]["trial_registry_sha256_after"] = reg_sha_after
    payload["governance_checks"]["trial_registry_unchanged"] = True
    return payload


def main() -> int:
    ap = argparse.ArgumentParser(description="Run cost-inclusive raw-data PoC equation audit")
    ap.add_argument(
        "--out",
        type=Path,
        default=_REPO_ROOT / "docs" / "study" / "poc_equation_audit_2026-12-16.json",
        help="Timestamped JSON audit output path",
    )
    args = ap.parse_args()
    result = run_full_poc_audit(_REPO_ROOT)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote PoC equation audit -> {args.out} (generated_at={result['generated_at_utc']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

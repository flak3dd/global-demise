"""Code-level unit tests for PoC mathematical equation audit, dimensional invariance, and raw-file firewall."""

from __future__ import annotations

import importlib.util
import math
import statistics
import sys
from datetime import date
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_audit_mod():
    script_path = _REPO_ROOT / "scripts" / "reproduce_poc_equation_audit.py"
    spec = importlib.util.spec_from_file_location("reproduce_poc_equation_audit", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_sharpe_boundary_quadrature_kurtosis_and_ar1() -> None:
    mod = _load_audit_mod()
    # Exact analytical identity: E[max(Z_1, Z_2)] = 1 / sqrt(pi)
    assert mod.exact_expected_max_z(2) == pytest.approx(1.0 / math.sqrt(math.pi), rel=1e-5)

    # Equicorrelated normals: E[max X_m] = sqrt(1 - rho) * E[max Z_m]; vanishes at rho = 1
    e29 = mod.exact_expected_max_z(29)
    assert mod.equicorrelated_expected_max_z(29, 0.55) == pytest.approx(math.sqrt(0.45) * e29, rel=1e-9)
    assert mod.equicorrelated_expected_max_z(29, 1.0) == pytest.approx(0.0, abs=1e-12)

    # Mertens kurtosis audit: (kurt - 1)/4 > (kurt - 3)/4 for sr_d > 0, and widens sharply under fat tails
    sr0_d = e29 / math.sqrt(2199.0)
    s_gauss_ok = mod.solve_dsr_min_daily_sharpe(sr0_daily=sr0_d, t_eff=2200.0, skew=0.0, pearson_kurt=3.0)
    s_gauss_bug = mod.solve_dsr_min_daily_sharpe(
        sr0_daily=sr0_d, t_eff=2200.0, skew=0.0, pearson_kurt=3.0, use_buggy_kurt_minus_3=True
    )
    assert s_gauss_ok > s_gauss_bug

    s_fat_ok = mod.solve_dsr_min_daily_sharpe(sr0_daily=sr0_d, t_eff=2200.0, skew=-0.75, pearson_kurt=12.0)
    s_fat_bug = mod.solve_dsr_min_daily_sharpe(
        sr0_daily=sr0_d, t_eff=2200.0, skew=-0.75, pearson_kurt=12.0, use_buggy_kurt_minus_3=True
    )
    assert s_fat_ok > s_fat_bug
    # At monthly sampling (T = 105 months, sr_m ~ 0.36), sr_period^2 is 21x larger so kurtosis shift exceeds 0.02 ann SR
    sr0_m = e29 / math.sqrt(104.0)
    sm_ok = mod.solve_dsr_min_daily_sharpe(sr0_daily=sr0_m, t_eff=105.0, skew=-0.75, pearson_kurt=12.0)
    sm_bug = mod.solve_dsr_min_daily_sharpe(
        sr0_daily=sr0_m, t_eff=105.0, skew=-0.75, pearson_kurt=12.0, use_buggy_kurt_minus_3=True
    )
    assert (sm_ok - sm_bug) * math.sqrt(12.0) > 0.02

    # Lo (2002) closed-form check at q = 2: 2 / sqrt(2 + 2*rho1) = sqrt(2 / (1 + rho1))
    assert mod.lo_ar1_annualization_factor(2, 0.25) == pytest.approx(math.sqrt(2.0 / 1.25), rel=1e-9)
    assert mod.lo_ar1_annualization_factor(252, 0.0) == pytest.approx(math.sqrt(252.0), rel=1e-9)
    assert mod.lo_ar1_annualization_factor(252, 0.15) < math.sqrt(252.0)
    assert mod.lo_ar1_annualization_factor(252, -0.15) > math.sqrt(252.0)


def test_traded_day_density_inversion_identity() -> None:
    # Construct 252 calendar days where only 63 days (p = 0.25) carry active exposure
    active_rets = [0.012 if i % 2 == 0 else -0.010 for i in range(63)]
    cal_rets = active_rets + [0.0] * (252 - 63)
    p = len(active_rets) / len(cal_rets)

    cal_sr = (statistics.fmean(cal_rets) / statistics.stdev(cal_rets)) * math.sqrt(252.0)
    sr_trd_daily = statistics.fmean(active_rets) / statistics.stdev(active_rets)

    # True exposure-scaled annualisation uses sqrt(252 * p); inverted runner density uses sqrt(252 / p)
    true_scaled_sr = sr_trd_daily * math.sqrt(252.0 * p)
    inverted_runner_sr = sr_trd_daily * math.sqrt(252.0 / p)

    assert true_scaled_sr == pytest.approx(cal_sr, rel=0.02)
    assert inverted_runner_sr == pytest.approx(true_scaled_sr / p, rel=1e-9)
    assert abs(inverted_runner_sr) > 3.9 * abs(cal_sr)


def test_turnover_l1_vs_l2_and_heterogeneous_spread_variance() -> None:
    mod = _load_audit_mod()
    # Strategy active p = 0.25 of 252 days (63 days: 3 blocks of 21 days at +2 lots, flat otherwise => 3 RTs/yr)
    q_series = ([2.0] * 21 + [0.0] * 63) * 3  # 252 days, active 63 days, 3 opens + 3 closes
    dq = [abs(q_series[0])] + [abs(q_series[t] - q_series[t - 1]) for t in range(1, len(q_series))]
    total_rt_lots = 0.5 * sum(dq)  # 3 * (2 + 2) / 2 = 6 lot-round-turns
    assert total_rt_lots == pytest.approx(6.0)

    c_rt = 25.0
    sigma_dollar = 200.0
    actual_ann_cost = total_rt_lots * c_rt
    actual_ann_vol = math.sqrt(sum((q * sigma_dollar) ** 2 for q in q_series))
    true_sr_drag = actual_ann_cost / actual_ann_vol

    l1_mean_q = statistics.fmean(abs(q) for q in q_series)
    l2_rms_q = math.sqrt(statistics.fmean(q * q for q in q_series))
    tau_l1 = (252.0 / 2.0) * (statistics.fmean(dq) / l1_mean_q)
    tau_l2 = (252.0 / 2.0) * (statistics.fmean(dq) / l2_rms_q)

    assert mod.compute_fvr_sharpe_drag(
        round_turns_per_year_l2=tau_l2, round_turn_cost_usd=c_rt, daily_dollar_std=sigma_dollar
    ) == pytest.approx(true_sr_drag, rel=1e-9)
    # L1 turnover overstates Sharpe cost drag by 1 / sqrt(p) = 2.0x on p = 0.25 active strategies
    l1_drag = mod.compute_fvr_sharpe_drag(
        round_turns_per_year_l2=tau_l1, round_turn_cost_usd=c_rt, daily_dollar_std=sigma_dollar
    )
    assert l1_drag == pytest.approx(2.0 * true_sr_drag, rel=1e-9)

    # Heterogeneous leg volatilities remain strictly positive even at rho_12 = 1.0
    sd1, sd2, rho = 900.0, 650.0, 1.0
    var_spr = (sd1 - sd2) ** 2 + 2.0 * sd1 * sd2 * (1.0 - rho)
    assert math.sqrt(var_spr) == pytest.approx(250.0)


def test_multi_horizon_zscore_moments_and_time_unit_invariance() -> None:
    mod = _load_audit_mod()
    m = mod.analytical_multi_horizon_z_moments((42, 63, 126))
    expected_cov_sum = 3.0 + 2.0 * math.sqrt(2.0 / 3.0) + 2.0 * math.sqrt(1.0 / 3.0) + 2.0 * math.sqrt(0.5)
    expected_inc_num = ((42.0**-0.5) + (63.0**-0.5) + (126.0**-0.5)) ** 2 + (1.0 / 42.0 + 1.0 / 63.0 + 1.0 / 126.0)
    assert m["variance_under_buggy_denominator"] == pytest.approx(3.0, rel=1e-6)
    assert m["mean_pairwise_corr_rho_bar"] == pytest.approx(expected_cov_sum / 9.0, rel=1e-5)
    assert m["correct_denominator_k_sqrt_rho_bar"] == pytest.approx(math.sqrt(expected_cov_sum), rel=1e-5)
    assert m["exact_dz_daily_increment_var"] == pytest.approx(expected_inc_num / expected_cov_sum, rel=1e-5)

    # Dimensional invariance: switching from daily units (252/yr) to hourly units (252*24/yr) must not alter delta_w*
    dw_daily = mod.dimensionally_consistent_no_trade_halfwidth(
        c_rt_usd=30.0,
        daily_dollar_std=1200.0,
        dz_per_day=0.025708,
        days_per_year=252.0,
    )
    dw_hourly = mod.dimensionally_consistent_no_trade_halfwidth(
        c_rt_usd=30.0,
        daily_dollar_std=1200.0 / math.sqrt(24.0),
        dz_per_day=0.025708 / 24.0,
        days_per_year=252.0 * 24.0,
    )
    assert dw_daily == pytest.approx(dw_hourly, rel=1e-12)


def test_prop5_rank_deficiency_and_preholdout_csv_firewall(tmp_path: Path) -> None:
    mod = _load_audit_mod()
    # At kappa_pi_Q == 0, d_B12 loading on d_pi is identically 0, leaving d_xi + d_pi unseparated (rank 2 < 3)
    mat_q0 = mod.prop5_loading_matrix(1.0 / 12.0, 2.0 / 12.0, kappa_chi_q=1.5, kappa_pi_q=0.0)
    assert mat_q0[1][2] == pytest.approx(0.0, abs=1e-15)
    det_first_two = mat_q0[0][0] * mat_q0[1][1] - mat_q0[0][1] * mat_q0[1][0]
    assert det_first_two > 0.0

    # At kappa_pi_Q > 0, d_pi leaks directly into prompt spread d_B12
    mat_q40 = mod.prop5_loading_matrix(1.0 / 12.0, 2.0 / 12.0, kappa_chi_q=1.5, kappa_pi_q=40.0)
    assert mat_q40[1][2] > 0.01

    # Verify load_raw_contracts_preholdout strictly discards rows past PRE_HOLDOUT_FIREWALL
    csv_file = tmp_path / "CL_contracts.csv"
    csv_file.write_text(
        "date,contract,open,high,low,close,volume\n"
        "2023-12-08,CLF2024,70.0,71.5,69.5,71.2,100000\n"
        "2023-12-11,CLF2024,71.2,72.0,70.8,71.6,100000\n"
        "2024-06-15,CLQ2024,78.0,79.0,77.5,78.5,100000\n",
        encoding="utf-8",
    )
    loaded = mod.load_raw_contracts_preholdout(tmp_path, "CL", firewall=date(2023, 12, 8))
    all_dates = {d for dm in loaded.values() for d in dm}
    assert all_dates == {date(2023, 12, 8)}


def test_reproduced_json_artifact_governance_and_identities() -> None:
    import json

    artifact = _REPO_ROOT / "docs" / "study" / "poc_equation_audit_2026-12-16.json"
    if not artifact.is_file():
        pytest.skip("Audit JSON artifact not yet generated")
    data = json.loads(artifact.read_text(encoding="utf-8"))
    gov = data["governance_checks"]
    assert gov["holdout_consumed_exists_before"] is False
    assert gov["holdout_consumed_exists_after"] is False
    assert gov["trial_registry_unchanged"] is True
    assert gov["trial_registry_sha256_before"] == gov["trial_registry_sha256_after"]
    assert data["pre_holdout_firewall_date"] == "2023-12-08"

    for root_metrics in data["section_2_calendar_spreads_raw_fvr"].values():
        assert root_metrics["variance_identity_rel_err"] < 1e-9


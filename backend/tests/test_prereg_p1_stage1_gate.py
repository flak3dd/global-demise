"""Tests for Program P1 Stage 1 LOMO & Ex-2022 hard pre-holdout gate."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "run_prereg_p1_stage1.py"


def _load_stage1_module() -> Any:
    spec = importlib.util.spec_from_file_location("run_prereg_p1_stage1", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sample_inputs() -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    baseline_wf = {
        "calendar_pooled_excess_sharpe": 0.664,
        "calendar_pooled_psr_gt_zero": 0.979,
        "positive_folds": 5,
        "n_folds": 5,
        "attribution": {
            "by_root": {
                "ZB": {"net_pnl_usd": 56000.0},
                "YM": {"net_pnl_usd": 30000.0},
                "6E": {"net_pnl_usd": 24000.0},
                "NQ": {"net_pnl_usd": 23000.0},
                "ES": {"net_pnl_usd": 18000.0},
                "ZN": {"net_pnl_usd": 11000.0},
                "6S": {"net_pnl_usd": -19000.0},
            },
            "ex_2022": {
                "net_trading_pnl_usd": 120000.0,
                "year_2022_net_trading_pnl_usd": 27000.0,
                "calendar_excess_sharpe": 0.610,
                "calendar_psr_gt_zero": 0.960,
                "ex_2022_sessions": 2090,
            },
        },
    }
    by_sector = {
        "equities": {"net_pnl_usd": 67000.0},
        "rates": {"net_pnl_usd": 70000.0},
        "fx": {"net_pnl_usd": 9000.0},
    }
    lomo = {
        "ZB": {"calendar_pooled_excess_sharpe": 0.420},
        "YM": {"calendar_pooled_excess_sharpe": 0.520},
        "6E": {"calendar_pooled_excess_sharpe": 0.560},
        "NQ": {"calendar_pooled_excess_sharpe": 0.570},
        "ES": {"calendar_pooled_excess_sharpe": 0.600},
        "ZN": {"calendar_pooled_excess_sharpe": 0.630},
        "6S": {"calendar_pooled_excess_sharpe": 0.740},
    }
    return baseline_wf, by_sector, lomo


def test_stage1_script_has_zero_holdout_consumption_imports() -> None:
    """Firewall: Stage 1 script must be physically incapable of opening the confirmation holdout."""
    src = _SCRIPT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {"run_holdout_evaluation", "HoldoutLock"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                assert alias.name not in forbidden, f"Forbidden import {alias.name} in Stage 1 script"
        elif isinstance(node, ast.Name):
            assert node.id not in forbidden, f"Forbidden symbol {node.id} in Stage 1 script"
        elif isinstance(node, ast.Attribute):
            assert node.attr not in {"consume", "run_holdout_evaluation"}, (
                f"Forbidden attribute .{node.attr} in Stage 1 script"
            )


def test_stage1_registers_single_trial_m35_before_any_walk_forward_run() -> None:
    """Freeze Amendment A1 §7.1: Stage 1 = one trial (M=35) registered before execution."""
    mod = _load_stage1_module()
    assert mod.STAGE1_EXPECTED_PRIOR_M == 34
    assert mod.STAGE1_TRIAL_KIND == "p1_stage1_lomo_ex2022"
    src = _SCRIPT_PATH.read_text(encoding="utf-8")
    main_src = src[src.index("def main()") :]
    reg_idx = main_src.index("reg.register(")
    first_wf_idx = main_src.index("run_walk_forward_backtest(")
    assert reg_idx < first_wf_idx, "Stage 1 trial must be registered before the first walk-forward run"
    assert "observed=None" in main_src[reg_idx:first_wf_idx]
    # Underlying 15 walk-forward runs must not each register (they are one trial).
    assert main_src.count("register_trial=False") == 2
    assert "register_trial=True" not in main_src


def test_stage1_gate_passes_only_when_all_five_criteria_clear() -> None:
    mod = _load_stage1_module()
    base, sec, lomo = _sample_inputs()
    res = mod.evaluate_p1_stage1_gate(base, sec, lomo, holdout_consumed_exists=False)
    assert res["stage1_passed"] is True
    assert res["eligible_for_stage2_holdout"] is True
    assert res["holdout_opened"] is False
    assert res["holdout_untouched"] is True
    assert res["verdict"] == "STAGE1_PASS_ELIGIBLE_FOR_STAGE2_AUTHORIZATION"
    assert res["blockers"] == []
    assert all(res["checks"].values())


@pytest.mark.parametrize(
    ("mutator_name", "mutate"),
    [
        ("lomo_zb_below_0_25", lambda b, s, lm: lm["ZB"].update({"calendar_pooled_excess_sharpe": 0.249})),
        ("ex_2022_zero", lambda b, s, lm: b["attribution"]["ex_2022"].update({"net_trading_pnl_usd": 0.0})),
        ("ex_2022_negative", lambda b, s, lm: b["attribution"]["ex_2022"].update({"net_trading_pnl_usd": -500.0})),
        ("cal_exsh_below_0_50", lambda b, s, lm: b.update({"calendar_pooled_excess_sharpe": 0.499})),
        ("cal_psr_below_0_95", lambda b, s, lm: b.update({"calendar_pooled_psr_gt_zero": 0.949})),
        ("folds_below_3", lambda b, s, lm: b.update({"positive_folds": 2})),
        (
            "only_1_positive_sector",
            lambda b, s, lm: (
                s["equities"].update({"net_pnl_usd": -100.0}),
                s["fx"].update({"net_pnl_usd": -100.0}),
            ),
        ),
        (
            "top1_over_55pct",
            lambda b, s, lm: b["attribution"]["by_root"]["ZB"].update({"net_pnl_usd": 200000.0}),
        ),
    ],
)
def test_stage1_gate_blocks_and_keeps_holdout_locked_on_any_failure(mutator_name: str, mutate: Any) -> None:
    mod = _load_stage1_module()
    base, sec, lomo = _sample_inputs()
    mutate(base, sec, lomo)
    res = mod.evaluate_p1_stage1_gate(base, sec, lomo, holdout_consumed_exists=False)
    assert res["stage1_passed"] is False, f"{mutator_name} should fail Stage 1 gate"
    assert res["eligible_for_stage2_holdout"] is False
    assert res["holdout_opened"] is False
    assert res["verdict"] == "STAGE1_FAIL_STOP_HOLDOUT_LOCKED"
    assert len(res["blockers"]) >= 1

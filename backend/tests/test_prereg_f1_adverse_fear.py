"""Unit tests for Program F1 (Adverse-Only Fear & Schmitt-Trigger Decoupling) controls and live guards."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from macrosentiment.config import Settings
from macrosentiment.core.sizing_c import (
    is_fear_adverse,
    m_fear,
    resolve_direction_fear_controls,
)
from macrosentiment.engine import Engine, EngineError, Hub
from macrosentiment.store import Store


def test_is_fear_adverse_signal_sign_semantics_and_edge_cases() -> None:
    # Long signal in falling market -> adverse; long in rising market -> favorable
    assert is_fear_adverse(+0.40, -1.2) is True
    assert is_fear_adverse(+0.40, +1.2) is False
    # Short signal in rising market -> adverse; short in falling market -> favorable
    assert is_fear_adverse(-0.40, +1.5) is True
    assert is_fear_adverse(-0.40, -1.5) is False
    # Flat / zero / NaN fail safe to adverse
    assert is_fear_adverse(0.0, +2.0) is True
    assert is_fear_adverse(+0.2, 0.0) is True
    assert is_fear_adverse(+0.2, float("nan")) is True


def test_resolve_direction_fear_controls_all_four_factorial_modes() -> None:
    expected_mf = m_fear(2.0, kappa=0.50, floor=0.35)
    assert math.isclose(expected_mf, 0.50, rel_tol=1e-9)

    # 1. base: coupled m_fear * m_regime + symmetric fear_rising
    mf, mr, fr = resolve_direction_fear_controls(
        fear_mode="base", direction=-0.5, f_smooth=2.0, ret_5d_z=-2.0, base_fear_rising=True, base_m_regime=0.35
    )
    assert mf == expected_mf and mr == 0.35 and fr is True

    # 2. no_fear: pure vol target (m_fear=1.0, m_regime=1.0, fear_rising=False)
    mf, mr, fr = resolve_direction_fear_controls(
        fear_mode="no_fear", direction=+0.5, f_smooth=2.0, ret_5d_z=-2.0, base_fear_rising=True, base_m_regime=0.35
    )
    assert mf == 1.0 and mr == 1.0 and fr is False

    # 3. decoupled_sym: continuous symmetric m_fear + fear_rising, Schmitt decoupled (m_regime=1.0)
    mf, mr, fr = resolve_direction_fear_controls(
        fear_mode="decoupled_sym", direction=-0.5, f_smooth=2.0, ret_5d_z=-2.0, base_fear_rising=True, base_m_regime=0.35
    )
    assert mf == expected_mf and mr == 1.0 and fr is True

    # 4a. adverse_only when favorable (short in crash: sign(-0.5)*(-2.0) > 0) -> no fear shrink, no timing gate
    mf, mr, fr = resolve_direction_fear_controls(
        fear_mode="adverse_only", direction=-0.5, f_smooth=2.0, ret_5d_z=-2.0, base_fear_rising=True, base_m_regime=0.35
    )
    assert mf == 1.0 and mr == 1.0 and fr is False

    # 4b. adverse_only when adverse (long in crash: sign(+0.5)*(-2.0) <= 0) -> full m_fear + timing gate, Schmitt 1.0
    mf, mr, fr = resolve_direction_fear_controls(
        fear_mode="adverse_only", direction=+0.5, f_smooth=2.0, ret_5d_z=-2.0, base_fear_rising=True, base_m_regime=0.35
    )
    assert mf == expected_mf and mr == 1.0 and fr is True


@pytest.mark.parametrize("mode", ["no_fear", "decoupled_sym", "adverse_only"])
def test_non_base_fear_mode_blocked_on_live_feed_and_adapter(tmp_path: Path, mode: str) -> None:
    s_live = Settings(
        db_path=tmp_path / f"{mode}_live.sqlite3",
        world_db_path=tmp_path / f"{mode}_world.sqlite3",
        feed="live",
        execution_adapter="paper",
        fear_mode=mode,  # type: ignore[arg-type]
        autostart=False,
    )
    st = Store(s_live.db_path)
    try:
        with pytest.raises(EngineError, match="Program F1"):
            Engine(s_live, st, hub=Hub())
    finally:
        st.close()

    s_syn = Settings(
        db_path=tmp_path / f"{mode}_syn.sqlite3",
        world_db_path=tmp_path / f"{mode}_syn_world.sqlite3",
        feed="synthetic",
        execution_adapter="paper",
        fear_mode=mode,  # type: ignore[arg-type]
        autostart=False,
    )
    st2 = Store(s_syn.db_path)
    try:
        eng = Engine(s_syn, st2, hub=Hub())
        gs = eng.oos_gate_status()
        assert gs["live_trading_allowed"] is False
        assert any("fear_mode" in b for b in gs["blockers"])
    finally:
        st2.close()

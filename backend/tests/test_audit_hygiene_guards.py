"""Regression tests for audit hygiene guards:
1. Killed direction_variant sleeves (B1/C1/B1+C1) blocked on live feeds & broker adapters.
2. redesign_controller.on_settlement_day() only fires on daily_settlement_rebalance with session_close=True.
3. GDELT BigQuery ingestion fails closed without an explicit project_id or MSA_BQ_PROJECT.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from macrosentiment.config import Settings
from macrosentiment.core.features import CommodityBar
from macrosentiment.data.gdelt_archive import (
    DEFAULT_BQ_PROJECT,
    fetch_gdelt_bigquery_archive,
    resolve_bq_project,
    run_bq_window,
)
from macrosentiment.engine import Engine, EngineError, Hub
from macrosentiment.store import Store


@pytest.mark.parametrize("variant", ["B1", "C1", "B1+C1"])
def test_killed_direction_variant_blocked_on_live_feed(tmp_path: Path, variant: str) -> None:
    settings = Settings(
        db_path=tmp_path / "live_feed.sqlite3",
        world_db_path=tmp_path / "live_world.sqlite3",
        feed="live",
        execution_adapter="paper",
        direction_variant=variant,  # type: ignore[arg-type]
        autostart=False,
    )
    store = Store(settings.db_path)
    try:
        with pytest.raises(EngineError, match="research-only"):
            Engine(settings, store, hub=Hub())
    finally:
        store.close()


@pytest.mark.parametrize("variant", ["B1", "C1", "B1+C1"])
def test_killed_direction_variant_blocked_on_live_adapter(tmp_path: Path, variant: str) -> None:
    settings = Settings(
        db_path=tmp_path / "ibkr.sqlite3",
        world_db_path=tmp_path / "ibkr_world.sqlite3",
        feed="synthetic",
        execution_adapter="ibkr",
        broker_account_id="DU1234567",
        direction_variant=variant,  # type: ignore[arg-type]
        require_oos_gate_for_live=False,
        autostart=False,
    )
    store = Store(settings.db_path)
    try:
        with pytest.raises(EngineError, match="research-only"):
            Engine(settings, store, hub=Hub())
    finally:
        store.close()


def test_killed_direction_variant_allowed_in_synthetic_research_and_flagged_in_gate_status(
    tmp_path: Path,
) -> None:
    settings = Settings(
        db_path=tmp_path / "syn_c1.sqlite3",
        world_db_path=tmp_path / "syn_world.sqlite3",
        feed="synthetic",
        execution_adapter="paper",
        direction_variant="C1",
        autostart=False,
    )
    store = Store(settings.db_path)
    try:
        eng = Engine(settings, store, hub=Hub())
        assert eng.redesign_controller is not None
        status = eng.oos_gate_status()
        assert status["live_trading_allowed"] is False
        assert any("direction_variant" in b for b in status["blockers"])
    finally:
        store.close()


def test_redesign_controller_skips_partial_intraday_rebalance_and_updates_on_settlement(
    tmp_path: Path,
) -> None:
    settings = Settings(
        db_path=tmp_path / "pit_c1.sqlite3",
        world_db_path=tmp_path / "pit_world.sqlite3",
        feed="synthetic",
        execution_adapter="paper",
        direction_variant="C1",
        autostart=False,
    )
    store = Store(settings.db_path)
    try:
        eng = Engine(settings, store, hub=Hub())
        assert eng.redesign_controller is not None
        ts = datetime(2023, 5, 10, 18, 30, tzinfo=UTC)

        # Feed an intraday non-settlement bar into CL slot
        bar_intraday = CommodityBar(
            ts=ts,
            root="CL",
            held_contract="CLM2023",
            second_contract="CLN2023",
            third_contract="CLQ2023",
            open=72.0,
            high=73.0,
            low=71.5,
            close=72.5,
            volume=10_000.0,
            panama_open=72.0,
            panama_high=73.0,
            panama_low=71.5,
            panama_close=72.5,
            f1=72.5,
            f2=72.2,
            f3=71.9,
            tau1=0.08,
            tau2=0.16,
            tau3=0.25,
            front_month=6,
            bar_of_day=30,
            session_close=False,
        )
        slot = eng.slots["CL"]
        slot.last_bar = bar_intraday
        slot.last_feats = slot.features.update(bar_intraday, 0.0)

        # 1. Non-settlement reason must NOT advance redesign_controller day state
        eng._rebalance_universe(ts, reason="activate_CL")
        assert eng.redesign_controller._last_day is None

        # 2. Daily settlement rebalance with session_close=False must STILL NOT freeze state
        eng._rebalance_universe(ts, reason="daily_settlement_rebalance")
        assert eng.redesign_controller._last_day is None

        # 3. True settlement close bar advances redesign_controller cleanly
        bar_settle = CommodityBar(
            ts=ts,
            root="CL",
            held_contract="CLM2023",
            second_contract="CLN2023",
            third_contract="CLQ2023",
            open=72.0,
            high=73.2,
            low=71.5,
            close=72.8,
            volume=150_000.0,
            panama_open=72.0,
            panama_high=73.2,
            panama_low=71.5,
            panama_close=72.8,
            f1=72.8,
            f2=72.4,
            f3=72.0,
            tau1=0.08,
            tau2=0.16,
            tau3=0.25,
            front_month=6,
            bar_of_day=77,
            session_close=True,
        )
        slot.last_bar = bar_settle
        slot.last_feats = slot.features.update(bar_settle, 0.0)
        eng._rebalance_universe(ts, reason="daily_settlement_rebalance")
        assert eng.redesign_controller._last_day == ts.date()
    finally:
        store.close()


def test_gdelt_bq_project_fails_closed_when_unset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("MSA_BQ_PROJECT", raising=False)
    assert DEFAULT_BQ_PROJECT == ""
    with pytest.raises(ValueError, match="MSA_BQ_PROJECT"):
        resolve_bq_project()
    with pytest.raises(ValueError, match="MSA_BQ_PROJECT"):
        run_bq_window(datetime(2020, 1, 1, tzinfo=UTC).date(), datetime(2020, 1, 2, tzinfo=UTC).date())
    with pytest.raises(ValueError, match="MSA_BQ_PROJECT"):
        fetch_gdelt_bigquery_archive(tmp_path / "gdelt.sqlite3")

    monkeypatch.setenv("MSA_BQ_PROJECT", "example-billing-proj")
    assert resolve_bq_project() == "example-billing-proj"
    assert resolve_bq_project("override-proj") == "override-proj"

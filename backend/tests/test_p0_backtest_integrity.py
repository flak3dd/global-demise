"""Regression tests for P0 backtest integrity, COT pagination, cost reconciliation, and trial deflation."""

from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from macrosentiment.backtest import runner as bt_runner
from macrosentiment.backtest.runner import (
    DEFAULT_MIN_TRIALS_FLOOR,
    BacktestConfig,
    ValidationCriteria,
    _walk_forward_trial_spec,
    run_multi_asset_validation,
    run_prereg_bc_comparison,
    run_signal_validation_suite,
    run_stitched_backtest,
)
from macrosentiment.backtest.stitched_data import fetch_pit_cot_history
from macrosentiment.config import Settings
from macrosentiment.core.commodity import ALL_35_ROOTS, CORE_8_ROOTS, SPECS
from macrosentiment.data.commodities_feed import (
    CommodityBar,
    SyntheticCommodityFeed,
    UniverseWarmupBundle,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _synthetic_daily_bundle(days: int = 240, *, roots: tuple[str, ...] = ("CL", "GC")) -> UniverseWarmupBundle:
    feed = SyntheticCommodityFeed(seed=17)
    raw = feed.warmup_universe(warmup_days=days)
    daily_only = {
        r: [b for b in raw.bars_by_root[r] if b.session_close]
        for r in roots
        if r in raw.bars_by_root
    }
    return UniverseWarmupBundle(
        bars_by_root=daily_only,
        pit_records=[],
        news_items=[],
        provider_health={"source": "unit_test_p0_integrity"},
        option_surfaces={},
        ticks_by_root={},
    )


def test_makefile_defaults_are_opt_in_core8(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("MSA_UNIVERSE", "MSA_DB_PATH", "MSA_PILOT_CONCENTRATED", "MSA_ACTIVE_ROOTS"):
        monkeypatch.delenv(var, raising=False)

    s = Settings.from_env()
    assert s.active_roots == CORE_8_ROOTS
    assert s.db_path.name == "macrosentiment_v32.sqlite3"

    makefile = (_REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    for target in ("backend", "dev", "live"):
        m = re.search(rf"^{target}:[^\n]*\n((?:\t.*\n)+)", makefile, flags=re.MULTILINE)
        assert m is not None, f"missing target {target}"
        block = m.group(1)
        assert "MSA_UNIVERSE" not in block, f"{target} must not force MSA_UNIVERSE"
        assert "all35" not in block, f"{target} must not default to all35"
        assert "MSA_DB_PATH" not in block, f"{target} must not force custom DB path"
        assert "MSA_SIGMA_TARGET:-0.10" in block
        assert "MSA_BOOK_RISK_FRAC:-0.006" in block

    monkeypatch.setenv("MSA_UNIVERSE", "all35")
    assert Settings.from_env().active_roots == ALL_35_ROOTS


def test_fetch_pit_cot_history_default_paginates_past_12000(monkeypatch: pytest.MonkeyPatch) -> None:
    codes = sorted({spec.cftc_code for spec in SPECS.values() if spec.cftc_code})[:20]
    total_rows = 14_000
    all_rows: list[dict[str, str]] = []
    start = date(2026, 12, 8)
    for i in range(total_rows):
        wk = start - timedelta(days=7 * (i // len(codes)))
        code = codes[i % len(codes)]
        all_rows.append(
            {
                "cftc_contract_market_code": code,
                "report_date_as_yyyy_mm_dd": f"{wk.isoformat()}T00:00:00.000",
                "open_interest_all": "100000",
                "m_money_positions_long_all": "30000",
                "m_money_positions_short_all": "10000",
            }
        )

    def fake_http_get_bytes(url: str, timeout: float = 15.0) -> bytes:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        offset = int(qs["$offset"][0])
        limit = int(qs["$limit"][0])
        return json.dumps(all_rows[offset : offset + limit]).encode("utf-8")

    monkeypatch.setattr("macrosentiment.backtest.stitched_data.http_get_bytes", fake_http_get_bytes)

    # Each CFTC row expands into 2 PITRecord series (cot_mm_net_<root> and cot_oi_<root>).
    full_pits = fetch_pit_cot_history(years=20, page_size=2000)
    assert len(full_pits) == 2 * total_rows

    capped_pits = fetch_pit_cot_history(years=20, page_size=2000, max_rows=4000)
    assert len(capped_pits) == 2 * 4000


def test_prefer_micro_false_and_roll_cost_reconcile(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_micro = BacktestConfig(label="micro", active_roots=("CL", "GC"), prefer_micro=True)
    cfg_full = BacktestConfig(
        label="full",
        preset="balanced",
        starting_equity=1_000_000.0,
        fractional=False,
        prefer_micro=False,
        active_roots=("CL", "GC"),
        cal_days=60,
        roll_cost_mult=2.0,
    )
    assert "prefer_micro" not in _walk_forward_trial_spec(
        cfg_micro, n_folds=5, purge_days=5, dataset_label="synth", holdout_days=0
    )
    assert _walk_forward_trial_spec(
        cfg_full, n_folds=5, purge_days=5, dataset_label="synth", holdout_days=0
    )["prefer_micro"] is False

    seen_prefer_micro: list[bool] = []
    seen_roll_costs: list[float] = []
    orig_engine = bt_runner.Engine

    class SpyEngine(orig_engine):  # type: ignore[misc]
        def __init__(self, settings, store, hub=None, **kwargs):
            seen_prefer_micro.append(settings.prefer_micro)
            super().__init__(settings, store, hub=hub, **kwargs)

        def close(self) -> None:
            seen_roll_costs.append(sum(rr.roll_cost_usd for rr in self.broker.rolls))
            super().close()

    monkeypatch.setattr(bt_runner, "Engine", SpyEngine)

    bundle = _synthetic_daily_bundle(days=320, roots=("CL", "GC"))
    res = run_stitched_backtest(bundle, cfg_full, dataset_label="synth_roll_reconcile")

    assert seen_prefer_micro and all(p is False for p in seen_prefer_micro)
    assert seen_roll_costs and res.roll_costs == pytest.approx(seen_roll_costs[0], abs=0.02)
    assert sum(res.cost_by_root.values()) == pytest.approx(res.total_cost_usd, abs=0.05)
    for root in ("CL", "GC"):
        assert res.gross_pnl_by_root[root] - res.cost_by_root[root] == pytest.approx(
            res.pnl_by_root[root], abs=0.02
        )


def test_next_open_fills_exempts_intrabar_stops_and_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = _synthetic_daily_bundle(days=180, roots=("CL",))
    orig_bars = list(bundle.bars_by_root["CL"])

    # Keep natural SyntheticCommodityFeed price dynamics, only aligning open[t] = close[t-1]
    # so overnight gaps are 0 everywhere except after our injected intrabar stop bar.
    zero_gap_bars: list[CommodityBar] = []
    for idx, b in enumerate(orig_bars):
        if idx > 0:
            op = orig_bars[idx - 1].close
            zero_gap_bars.append(
                replace(
                    b,
                    open=op,
                    high=max(b.high, op, b.close),
                    low=min(b.low, op, b.close),
                    panama_open=op,
                    panama_high=max(b.panama_high, op, b.panama_close),
                    panama_low=min(b.panama_low, op, b.panama_close),
                )
            )
        else:
            zero_gap_bars.append(b)

    cfg_base = BacktestConfig(
        label="stop_test",
        preset="balanced",
        active_roots=("CL",),
        starting_equity=100_000.0,
        fractional=True,
        cal_days=60,
        disable_hyps=("H1", "H3", "H2b"),
        edge_cost_gate_enabled=False,
        tbill_rate=0.0,
        next_open_fills=False,
    )

    # First locate a bar well after warmup where an active position is carried into the bar.
    open_bar_indices: list[int] = []
    date_to_idx = {b.ts.date(): i for i, b in enumerate(zero_gap_bars)}
    orig_class = bt_runner.Engine

    class PositionLocatorEngine(orig_class):  # type: ignore[misc]
        def step_bars(self, bars_by_root, **kwargs):  # type: ignore[override]
            d = bars_by_root["CL"][0].ts.date()
            idx = date_to_idx[d]
            if idx >= 80 and "direction:CL" in self.broker.positions:
                open_bar_indices.append(idx)
            return super().step_bars(bars_by_root, **kwargs)

    monkeypatch.setattr(bt_runner, "Engine", PositionLocatorEngine)
    probe_bundle = UniverseWarmupBundle(
        bars_by_root={"CL": zero_gap_bars},
        pit_records=[],
        news_items=[],
        provider_health={"source": "unit_test_stop_probe"},
        option_surfaces={},
        ticks_by_root={},
    )
    run_stitched_backtest(probe_bundle, cfg_base, dataset_label="stop_probe")
    assert open_bar_indices, "expected at least one carried position post-warmup"
    stop_idx = open_bar_indices[min(5, len(open_bar_indices) - 1)]
    assert stop_idx + 1 < len(zero_gap_bars)

    # Inject an intrabar wick straddling both long/short disaster stops, then a +45% next-session open gap
    # on a flat-intraday final bar so post-stop sizing drift over dozens of future bars cannot confound the delta.
    sb = zero_gap_bars[stop_idx]
    nb = zero_gap_bars[stop_idx + 1]
    gap_open = sb.close * 1.45
    shock_bars = [
        *zero_gap_bars[:stop_idx],
        replace(
            sb,
            high=sb.close * 1.65,
            low=sb.close * 0.35,
            panama_high=sb.panama_close * 1.65,
            panama_low=sb.panama_close * 0.35,
        ),
        replace(
            nb,
            open=gap_open,
            high=gap_open,
            low=gap_open,
            close=gap_open,
            panama_open=gap_open,
            panama_high=gap_open,
            panama_low=gap_open,
            panama_close=gap_open,
            f1=gap_open,
            f2=gap_open + 0.3,
            f3=gap_open + 0.6,
        ),
    ]

    stop_bundle = UniverseWarmupBundle(
        bars_by_root={"CL": shock_bars},
        pit_records=[],
        news_items=[],
        provider_health={"source": "unit_test_stop_exemption"},
        option_surfaces={},
        ticks_by_root={},
    )

    fills_on_stop_bar: list[tuple[str, float, str]] = []
    target_day = sb.ts.date()

    class StopSpyEngine(orig_class):  # type: ignore[misc]
        def step_bars(self, bars_by_root, **kwargs):  # type: ignore[override]
            before = len(self.broker.fills)
            out = super().step_bars(bars_by_root, **kwargs)
            if bars_by_root["CL"][0].ts.date() == target_day:
                for fl in self.broker.fills[before:]:
                    fills_on_stop_bar.append((fl.hypothesis, fl.qty, fl.reason))
            return out

    monkeypatch.setattr(bt_runner, "Engine", StopSpyEngine)

    res_close = run_stitched_backtest(stop_bundle, cfg_base, dataset_label="stop_exemption")
    res_next = run_stitched_backtest(
        stop_bundle, replace(cfg_base, next_open_fills=True), dataset_label="stop_exemption"
    )

    assert any(r in ("disaster_stop", "stop_loss") for _, _, r in fills_on_stop_bar), "expected intrabar stop fill"
    # Verify exact gap delta came ONLY from non-stop fills on stop_idx (0 contribution from disaster_stop).
    gap = shock_bars[stop_idx + 1].open - shock_bars[stop_idx].close
    pv = SPECS["CL"].exec_point_value(True)
    first_run_fills = fills_on_stop_bar[: len(fills_on_stop_bar) // 2]
    stop_gap_if_buggy = sum(
        -qty * gap * pv
        for hyp, qty, reason in first_run_fills
        if hyp != "ROLL" and reason in ("disaster_stop", "stop_loss", "profit_target_2R")
    )
    expected_non_stop_gap = sum(
        -qty * gap * pv
        for hyp, qty, reason in first_run_fills
        if hyp != "ROLL" and reason not in ("disaster_stop", "stop_loss", "profit_target_2R")
    )
    observed_delta = res_next.final_equity - res_close.final_equity
    assert abs(stop_gap_if_buggy) > 200.0
    assert observed_delta == pytest.approx(expected_non_stop_gap, abs=5.0)


def test_campaign_runners_and_cli_enforce_m_ge_20_floor() -> None:
    assert DEFAULT_MIN_TRIALS_FLOOR == 20
    bundle = _synthetic_daily_bundle(days=200, roots=("CL", "GC", "ZC", "ES"))
    cfg = BacktestConfig(
        label="m_floor_test",
        preset="balanced",
        active_roots=("CL", "GC"),
        starting_equity=50_000.0,
        cal_days=60,
    )
    sig = run_signal_validation_suite(
        bundle,
        cfg,
        n_folds=2,
        purge_days=5,
        criteria=ValidationCriteria(min_oos_days=20),
        dataset_label="m_floor",
        n_trials=5,
    )
    for arm in sig.arms.values():
        assert arm.walk_forward.n_trials == 20

    ma = run_multi_asset_validation(
        bundle,
        cfg,
        n_folds=2,
        purge_days=5,
        holdout_days=20,
        min_active_roots_for_oos=1,
        dataset_label="m_floor",
        n_trials=None,
    )
    for arm_info in ma["arms"].values():
        if not arm_info.get("skipped"):
            assert arm_info["walk_forward"]["n_trials"] == 20

    bc = run_prereg_bc_comparison(
        bundle,
        replace(cfg, active_roots=("CL", "GC", "ZC")),
        n_folds=2,
        purge_days=5,
        holdout_days=20,
        min_active_roots_for_oos=1,
        dataset_label="m_floor",
        n_trials=8,
    )
    for arm_info in bc["arms"].values():
        assert arm_info["walk_forward"]["n_trials"] == 20

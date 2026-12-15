"""Tests for pre-holdout 15m GDELT onset extraction, holdout firewall, and intraday Globex probe."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from macrosentiment.backtest.gdelt_intraday_probe import (
    PRE_HOLDOUT_TS,
    IntradayBarCache,
    Shock15mOnset,
    evaluate_intraday_event_window,
    extract_15m_preholdout_shocks,
    fetch_window_with_barchart,
    summarize_intraday_probe,
)
from macrosentiment.data.barchart import BarchartClient
from macrosentiment.data.gdelt_archive import GdeltBucket, open_gdelt_archive, upsert_buckets


def test_holdout_firewall_blocks_post_2023_12_08_cache_access(tmp_path: Path) -> None:
    cache = IntradayBarCache(tmp_path / "cache.sqlite3")
    after_holdout = PRE_HOLDOUT_TS + timedelta(minutes=15)
    try:
        with pytest.raises(ValueError, match="Holdout firewall violation"):
            cache.upsert_bars(
                "CLF24",
                15,
                [(after_holdout, 70.0, 70.5, 69.8, 70.2, 100.0)],
                source="test",
            )
        with pytest.raises(ValueError, match="Holdout firewall violation"):
            cache.load_bars("CLF24", 15, PRE_HOLDOUT_TS - timedelta(hours=1), after_holdout)
    finally:
        cache.close()


def test_fetch_window_caches_and_clamps_to_pre_holdout(tmp_path: Path) -> None:
    class _FakeBarchartClient(BarchartClient):
        def __init__(self) -> None:
            super().__init__("dummy-key")
            self.calls = 0
            self.seen_end: datetime | None = None

        def fetch_intraday_bars(self, symbol: str, interval_min: int, start_dt: datetime, end_dt: datetime, timeout: float = 10.0):  # type: ignore[override]
            self.calls += 1
            self.seen_end = end_dt
            t0 = datetime(2023, 12, 4, 8, 0, tzinfo=UTC)
            return [
                (t0, 74.0, 74.3, 73.9, 74.2, 500.0),
                (t0 + timedelta(minutes=15), 74.2, 74.6, 74.1, 74.5, 600.0),
            ]

    cache = IntradayBarCache(tmp_path / "cache.sqlite3")
    client = _FakeBarchartClient()
    try:
        s_dt = datetime(2023, 12, 4, 6, 0, tzinfo=UTC)
        e_dt = datetime(2023, 12, 5, 19, 0, tzinfo=UTC)
        first = fetch_window_with_barchart(client, cache, "CLF24", 15, s_dt, e_dt)
        second = fetch_window_with_barchart(client, cache, "CLF24", 15, s_dt, e_dt)
        assert client.calls == 1
        assert client.seen_end == e_dt
        assert len(first) == 2 and first == second
    finally:
        cache.close()


def test_evaluate_intraday_event_window_uses_first_bar_after_trigger() -> None:
    trigger = datetime(2019, 6, 14, 6, 30, tzinfo=UTC)
    settle = datetime(2019, 6, 14, 18, 30, tzinfo=UTC)
    ev = Shock15mOnset(
        theater="GULF_RED_SEA",
        root="CL",
        trigger_ts=trigger.isoformat(),
        weekday="Fri",
        globex_open_at_trigger=True,
        next_settle_ts=settle.isoformat(),
        hours_to_settle=12.0,
        active_contract="CLN19",
        daily_atr_prior=2.0,
        trigger_esc_score=4.2,
        peak_esc_24h=9.1,
        d_sup_goldstein=-1.5,
        d_sup_tone=-0.8,
        z_sup_mat_conf=6.0,
        z_core_kinetic=5.0,
        day0_settle_atr=0.8,
        next_open_5d_atr=-0.4,
    )
    bars = [
        # Pre-trigger bar must never be picked as entry
        (trigger - timedelta(minutes=15), 51.0, 51.2, 50.9, 51.0, 100.0),
        (trigger, 52.0, 52.2, 51.8, 52.0, 200.0),  # entry at 52.0
        (trigger + timedelta(minutes=15), 52.0, 52.7, 52.0, 52.5, 300.0),  # +15m = +0.25 ATR
        (trigger + timedelta(minutes=60), 52.5, 53.2, 52.4, 53.0, 350.0),  # +60m = +0.50 ATR
        (settle, 53.0, 53.7, 52.9, 53.6, 400.0),  # pre_settle = +0.80 ATR
        (settle + timedelta(hours=24), 53.5, 53.6, 52.5, 52.6, 250.0),  # post_settle_24h = -0.50 ATR
    ]
    res = evaluate_intraday_event_window(ev, bars)
    assert res is not None
    assert res["entry_px"] == 52.0
    assert res["horizons_atr"]["15m"] == 0.25
    assert res["horizons_atr"]["60m"] == 0.5
    assert res["pre_settle_atr"] == 0.8
    assert res["post_settle_24h_atr"] == -0.5

    agg = summarize_intraday_probe([ev], {("CL", ev.trigger_ts): res})
    assert agg["by_root"]["CL"]["pre_settle"]["mean_atr"] == 0.8
    assert agg["by_root"]["CL"]["post_settle_24h"]["mean_atr"] == -0.5


def _make_bucket(
    ts: datetime,
    *,
    sup_mc: int,
    core_kin: int,
    sup_gs: float,
    sup_tn: float,
    sup_ev: int = 30,
    core_urls: int = 8,
) -> GdeltBucket:
    return GdeltBucket(
        theater="GULF_RED_SEA",
        bucket_utc=ts - timedelta(minutes=15),
        available_ts=ts,
        ev_cnt=400,
        url_cnt=250,
        dom_cnt=120,
        mentions=800,
        goldstein_sum=sup_gs * 400,
        goldstein_w_sum=sup_gs * 800,
        goldstein_min=-2.0,
        tone_sum=sup_tn * 400,
        tone_w_sum=sup_tn * 800,
        tone_min=-4.0,
        mat_conf_urls=sup_mc * 2,
        mat_conf_doms=sup_mc,
        mat_conf_mentions=sup_mc * 4,
        kinetic_urls=core_kin * 2,
        kinetic_doms=core_kin,
        kinetic_mentions=core_kin * 4,
        coerce_urls=2,
        verb_conf_urls=4,
        coop_urls=2,
        coop_doms=2,
        yield_coop_urls=2,
        yield_coop_doms=2,
        sup_ev_cnt=sup_ev,
        sup_url_cnt=max(sup_mc, 15),
        sup_dom_cnt=max(sup_mc, 10),
        sup_mentions=sup_ev * 2,
        sup_goldstein_sum=sup_gs * sup_ev,
        sup_goldstein_w_sum=sup_gs * sup_ev * 2,
        sup_tone_sum=sup_tn * sup_ev,
        sup_tone_w_sum=sup_tn * sup_ev * 2,
        sup_mat_conf_urls=sup_mc * 2,
        sup_mat_conf_doms=sup_mc,
        sup_kinetic_urls=core_kin * 2,
        sup_kinetic_doms=max(1, core_kin),
        sup_coerce_urls=1,
        sup_coop_urls=2,
        sup_yield_coop_urls=2,
        sup_yield_coop_doms=2,
        core_url_cnt=core_urls,
        core_dom_cnt=max(1, core_urls // 2),
        core_mentions=core_urls * 2,
        core_goldstein_sum=sup_gs * core_urls,
        core_tone_sum=sup_tn * core_urls,
        core_mat_conf_doms=max(1, sup_mc // 2),
        core_kinetic_doms=core_kin,
        core_yield_coop_doms=1,
    )


def test_extract_15m_preholdout_shocks_causal_onset(tmp_path: Path) -> None:
    # Build tiny synthetic GDELT SQLite + CL/NG/ZW/ZC CSV archive and verify 15m onset detection.
    gdelt_db = tmp_path / "gdelt.sqlite3"
    con = open_gdelt_archive(gdelt_db)

    t0 = datetime(2019, 1, 1, 12, 0, tzinfo=UTC)
    buckets = [_make_bucket(t0 + timedelta(days=d_i), sup_mc=2, core_kin=0, sup_gs=1.0, sup_tn=-1.5) for d_i in range(35)]
    # Day 36 (Tue Feb 5 2019): shock breaks out at 07:15 UTC (long before 18:30 UTC CL settle)
    shock_ts = t0 + timedelta(days=35) - timedelta(hours=5) + timedelta(minutes=15)
    buckets.append(_make_bucket(shock_ts, sup_mc=60, core_kin=30, sup_gs=-6.0, sup_tn=-7.0, sup_ev=200, core_urls=90))
    upsert_buckets(con, buckets)
    con.commit()
    con.close()

    csv_dir = tmp_path / "curve"
    csv_dir.mkdir()
    import csv as _csv

    specs_map = {"CL": "CLM19", "NG": "NGM19", "ZW": "ZWN19", "ZC": "ZCN19"}
    for root, contract in specs_map.items():
        with (csv_dir / f"{root}_contracts.csv").open("w", encoding="utf-8", newline="") as fh:
            w = _csv.writer(fh)
            w.writerow(["date", "contract", "open", "high", "low", "close", "volume"])
            for i in range(45):
                d = (t0 + timedelta(days=i)).date()
                if d.weekday() < 5:
                    w.writerow([d.isoformat(), contract, 50.0, 51.0, 49.0, 50.5, 1000])

    out = extract_15m_preholdout_shocks(gdelt_db, csv_dir)
    cl_events = [e for e in out["events"] if e["root"] == "CL"]
    assert len(cl_events) == 1
    assert cl_events[0]["trigger_ts"] == shock_ts.isoformat()
    assert cl_events[0]["active_contract"] == "CLM19"
    assert cl_events[0]["hours_to_settle"] > 10.0

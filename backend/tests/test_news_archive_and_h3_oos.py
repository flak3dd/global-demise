"""Tests for PIT historical commodity news-wire archive and causal H3 OOS backtest replay."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from macrosentiment.backtest.runner import BacktestConfig, run_stitched_backtest
from macrosentiment.core.commodity import UNIVERSE_ORDER
from macrosentiment.data.commodities_feed import SyntheticCommodityFeed
from macrosentiment.data.news_archive import (
    ArchivedNewsItem,
    _clean_google_title,
    _is_tier1_source,
    _make_item,
    _open_archive,
    _parse_fed_ts,
    _parse_rss_ts,
    _upsert_items,
    load_archived_news,
    summarize_archive,
)


def test_news_archive_parsing_dedup_and_chronological_load(tmp_path: Path):
    ts_fed = _parse_fed_ts("12/09/2026 2:00:00 PM")
    assert ts_fed == datetime(2026, 12, 9, 19, 0, tzinfo=UTC)
    assert _parse_rss_ts("Tue, 02 Jan 2024 08:00:00 GMT") == datetime(2024, 1, 2, 8, 0, tzinfo=UTC)
    assert _clean_google_title("OPEC cuts crude oil output - Reuters", "Reuters") == "OPEC cuts crude oil output"
    assert _is_tier1_source("Reuters") is True
    assert _is_tier1_source("Unknown Blog") is False

    it1 = _make_item(
        source="reuters",
        tier1=True,
        publish_ts=datetime(2024, 5, 10, 14, 0, tzinfo=UTC),
        available_ts=datetime(2024, 5, 10, 14, 0, tzinfo=UTC),
        headline="OPEC announces surprise crude oil production cut",
        url="https://example.com/1",
        origin="test",
    )
    it2 = _make_item(
        source="fed_press",
        tier1=True,
        publish_ts=datetime(2024, 5, 1, 18, 0, tzinfo=UTC),
        available_ts=datetime(2024, 5, 1, 18, 0, tzinfo=UTC),
        headline="Federal Reserve signals dovish rate cut as gold climbs",
        url="https://example.com/2",
        origin="test",
    )
    assert it1 is not None and it1.channel == "POLICY_OPEC" and "CL" in it1.commodities
    assert it2 is not None and it2.channel == "DEFLATION_DOVISH" and "GC" in it2.commodities

    db = tmp_path / "news.sqlite3"
    con = _open_archive(db)
    assert _upsert_items(con, [it1, it2, it1]) == 2  # duplicate ignored
    con.commit()
    con.close()

    loaded = load_archived_news(db)
    assert [x.item_id for x in loaded] == [it2.item_id, it1.item_id]  # sorted ascending by available_ts
    summary = summarize_archive(db)
    assert summary["total"] == 2 and summary["tier1"] == 2


def test_h3_executes_causally_in_oos_backtest_with_pit_news_and_blocks_future_news():
    feed = SyntheticCommodityFeed(seed=42)
    bundle = feed.warmup_universe(warmup_days=90)

    # Extract daily bars to locate OOS bar timestamps (after cal_days=40)
    cl_daily = [b for b in bundle.bars_by_root["CL"] if b.session_close]
    oos_bars = cl_daily[40:]
    assert len(oos_bars) >= 15

    # Build PIT items timed 3h before OOS bars (within H3 post_shock_hold 30..720m window)
    pit_items: list[ArchivedNewsItem] = []
    for i in range(0, min(len(oos_bars) - 4, 12), 4):
        b = oos_bars[i]
        pub = b.ts - timedelta(hours=3)
        it = _make_item(
            source="reuters",
            tier1=True,
            publish_ts=pub,
            available_ts=pub,
            headline=f"OPEC announces crude oil output cut #{i}",
            url=f"https://example.com/opec/{i}",
            origin="test",
        )
        assert it is not None
        pit_items.append(it)

    bundle.archived_news = pit_items
    cfg = BacktestConfig(
        label="h3_pit_test",
        preset="balanced",
        cal_days=40,
        active_roots=UNIVERSE_ORDER,
        edge_cost_gate_enabled=False,
        min_trade_notional=100.0,  # H3's 0.25% risk is sub-$300 notional at $10k; keep this test about PIT replay
    )
    res_with_news = run_stitched_backtest(bundle, cfg, dataset_label="syn_pit_news")
    assert res_with_news.h3_trades >= 1

    # Future-dated news (> last bar) must NEVER leak back into the OOS window
    future_ts = oos_bars[-1].ts + timedelta(days=5)
    future_it = _make_item(
        source="reuters",
        tier1=True,
        publish_ts=future_ts,
        available_ts=future_ts,
        headline="OPEC announces future crude oil output cut",
        url="https://example.com/opec/future",
        origin="test",
    )
    assert future_it is not None
    bundle.archived_news = [future_it]
    res_future_only = run_stitched_backtest(bundle, cfg, dataset_label="syn_future_news")
    assert res_future_only.h3_trades == 0

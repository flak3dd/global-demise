"""Tests for PIT GDELT v2 theater mapping, anti-retrospective guard, and archive round-trip."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from macrosentiment.data.gdelt_archive import (
    AVAIL_LAG,
    aggregate_gdelt_csv_rows,
    build_half_year_windows,
    classify_supply_flags,
    classify_theater,
    load_gdelt_buckets,
    open_gdelt_archive,
    summarize_gdelt_archive,
    upsert_buckets,
)


def _gdelt_row(
    *,
    sqldate: str,
    dateadded: str,
    geo_cc: str,
    geo_full: str = "",
    a1_name: str = "",
    a2_name: str = "",
    a1_t1: str = "",
    a2_t1: str = "",
    a1_kg: str = "",
    a2_kg: str = "",
    root_code: str = "19",
    quad: int = 4,
    goldstein: float = -10.0,
    mentions: int = 10,
    tone: float = -7.5,
    url: str = "https://www.reuters.com/world/oil-attack",
) -> list[str]:
    row = [""] * 61
    row[1] = sqldate
    row[6] = a1_name
    row[8] = a1_kg
    row[12] = a1_t1
    row[16] = a2_name
    row[18] = a2_kg
    row[22] = a2_t1
    row[28] = root_code
    row[29] = str(quad)
    row[30] = str(goldstein)
    row[31] = str(mentions)
    row[32] = "1"
    row[33] = str(mentions)
    row[34] = str(tone)
    row[52] = geo_full
    row[53] = geo_cc
    row[59] = dateadded
    row[60] = url
    return row


def test_theater_and_maritime_chokepoint_classification():
    assert classify_theater("SA", "Abqaiq, Saudi Arabia") == "GULF_RED_SEA"
    assert classify_theater("YM", "Hodeida, Yemen") == "GULF_RED_SEA"
    assert classify_theater("DJ", "Red Sea, Djibouti") == "GULF_RED_SEA"
    assert classify_theater("OS", "Persian Gulf, Oceans (general)") == "GULF_RED_SEA"
    assert classify_theater("OS", "Black Sea, Oceans (general)") == "BLACK_SEA"
    assert classify_theater("UP", "Odesa, Ukraine") == "BLACK_SEA"
    assert classify_theater("TU", "Bosphorus, Istanbul, Turkey") == "BLACK_SEA"
    assert classify_theater("IS", "Gaza, Israel") == "LEVANT"
    assert classify_theater("US", "Washington, DC") is None


def test_supply_word_boundary_rejects_turmoil_and_matches_chokepoints():
    sup_false, core_false = classify_supply_flags(
        "GULF_RED_SEA",
        a1_t1="",
        a2_t1="",
        a1_kg="",
        a2_kg="",
        blob="economic turmoil in cairo political protest",
    )
    assert sup_false is False and core_false is False

    sup_true, core_true = classify_supply_flags(
        "GULF_RED_SEA",
        a1_t1="REB",
        a2_t1="",
        a1_kg="",
        a2_kg="",
        blob="https://example.com/houthi-drone-strikes-oil-tanker-in-red-sea",
    )
    assert sup_true is True and core_true is True

    bs_sup, bs_core = classify_supply_flags(
        "BLACK_SEA",
        a1_t1="",
        a2_t1="",
        a1_kg="",
        a2_kg="",
        blob="https://example.com/russia-strikes-odesa-grain-silos-wheat-exports",
    )
    assert bs_sup is True and bs_core is True


def test_anti_retrospective_pit_guard_and_sqlite_roundtrip(tmp_path: Path):
    rows = [
        # Fresh event on 2019-09-14T12:00Z (same day SQLDATE)
        _gdelt_row(
            sqldate="20190914",
            dateadded="20190914120000",
            geo_cc="SA",
            geo_full="Abqaiq, Saudi Arabia",
            url="https://www.reuters.com/abqaiq-oil-attack",
        ),
        # Duplicate URL in same 15m batch (second actor pair extracted from same article)
        _gdelt_row(
            sqldate="20190914",
            dateadded="20190914120000",
            geo_cc="SA",
            geo_full="Khurais, Saudi Arabia",
            url="https://www.reuters.com/abqaiq-oil-attack",
        ),
        # Retrospective anniversary row (SQLDATE=20180914, DATEADDED=20190914) -> MUST be excluded!
        _gdelt_row(
            sqldate="20180914",
            dateadded="20190914120000",
            geo_cc="SA",
            geo_full="Abqaiq, Saudi Arabia",
            url="https://www.example.com/one-year-ago-retrospective",
        ),
        # Black Sea yield/cooperation event
        _gdelt_row(
            sqldate="20220722",
            dateadded="20220722130000",
            geo_cc="TU",
            geo_full="Istanbul, Turkey",
            root_code="08",
            quad=2,
            goldstein=6.0,
            tone=2.5,
            url="https://www.apnews.com/black-sea-grain-deal-signed",
        ),
    ]
    buckets = aggregate_gdelt_csv_rows(rows)
    assert len(buckets) == 2

    gulf = next(b for b in buckets if b.theater == "GULF_RED_SEA")
    assert gulf.bucket_utc == datetime(2019, 9, 14, 12, 0, tzinfo=UTC)
    assert gulf.available_ts == gulf.bucket_utc + AVAIL_LAG
    assert gulf.ev_cnt == 2  # retrospective excluded
    assert gulf.url_cnt == 1  # deduplicated distinct URL
    assert gulf.dom_cnt == 1
    assert gulf.sup_mat_conf_doms == 1
    assert gulf.core_kinetic_doms == 1

    bs = next(b for b in buckets if b.theater == "BLACK_SEA")
    assert bs.sup_yield_coop_doms == 1
    assert bs.core_yield_coop_doms == 1

    db = tmp_path / "gdelt.sqlite3"
    con = open_gdelt_archive(db)
    assert upsert_buckets(con, buckets) == 2
    con.commit()
    con.close()

    loaded = load_gdelt_buckets(db)
    assert len(loaded) == 2
    assert loaded[0].theater == "GULF_RED_SEA"
    assert loaded[1].theater == "BLACK_SEA"
    assert loaded[0].available_ts == datetime(2019, 9, 14, 12, 15, tzinfo=UTC)
    assert summarize_gdelt_archive(db)["by_theater"] == {"BLACK_SEA": 1, "GULF_RED_SEA": 1}

    # PIT boundary check
    before = load_gdelt_buckets(db, end_ts=datetime(2019, 9, 14, 12, 14, tzinfo=UTC))
    assert before == []
    exact = load_gdelt_buckets(db, end_ts=datetime(2019, 9, 14, 12, 15, tzinfo=UTC) + timedelta(seconds=0))
    assert len(exact) == 1


def test_half_year_windows_partition():
    wins = build_half_year_windows(date(2015, 2, 18), date(2016, 3, 1))
    assert wins == [
        (date(2015, 2, 18), date(2015, 7, 1)),
        (date(2015, 7, 1), date(2016, 1, 1)),
        (date(2016, 1, 1), date(2016, 3, 1)),
    ]

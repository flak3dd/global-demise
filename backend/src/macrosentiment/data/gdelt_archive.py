"""Point-in-time GDELT v2 historical & live 15-minute event archive (BigQuery + HTTP).

Ingests GDELT v2 15-minute Events (``gdelt-bq.gdeltv2.events_partitioned`` for historical
2015-02-18..present, and ``https://data.gdeltproject.org/gdeltv2/lastupdate.txt`` for live
15-minute polling) into a local SQLite store (``data/historical_cache/gdelt_events.sqlite3``).

Strict point-in-time (PIT) safeguards:
1. GDELT's BigQuery ``_PARTITIONTIME`` is partitioned by ``SQLDATE`` (extracted event date,
   which can lag ``DATEADDED`` by up to 365 days on anniversary/retrospective articles).
   We NEVER group or timestamp by ``SQLDATE``/``_PARTITIONTIME``; we group strictly by
   ``DATEADDED`` (the immutable 15-minute UTC export batch timestamp) and apply a causal
   freshness filter ``lag_days BETWEEN -1 AND 3`` so anniversary pieces never trigger fake shocks.
2. Conservative publication buffer: ``available_ts = dateadded_utc + 15 minutes`` so a batch
   timestamped ``18:15:00Z`` is only eligible for bars strictly after ``18:30:00Z``.
3. Maritime chokepoints (``Red Sea``, ``Black Sea``, ``Persian Gulf``, ``Gulf of Aden``) are
   explicitly mapped because GDELT assigns ``DJ`` (Djibouti) to Red Sea / Bab el-Mandeb and
   ``OS`` (Oceans) to Black Sea / Persian Gulf / Gulf of Aden.
"""

from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import subprocess
import urllib.request
import zipfile
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_BQ_PROJECT = ""  # Must be configured explicitly via MSA_BQ_PROJECT or --project
GDELT_LASTUPDATE_URL = "https://data.gdeltproject.org/gdeltv2/lastupdate.txt"
AVAIL_LAG = timedelta(minutes=15)

THEATERS: tuple[str, ...] = ("GULF_RED_SEA", "BLACK_SEA", "LEVANT")
THEATER_ROOTS: dict[str, tuple[str, ...]] = {
    "GULF_RED_SEA": ("CL", "NG"),
    "BLACK_SEA": ("ZW", "ZC"),
    "LEVANT": ("CL",),
}

# FIPS 10-4 ActionGeo_CountryCode sets verified against gdelt-bq.gdeltv2.events_partitioned.
GULF_RED_SEA_FIPS: frozenset[str] = frozenset(
    {"SA", "IR", "IZ", "YM", "AE", "QA", "KU", "MU", "BA", "EG", "DJ", "ER"}
)
BLACK_SEA_FIPS: frozenset[str] = frozenset({"RS", "UP", "TU", "RO", "BU", "MD", "GG"})
LEVANT_FIPS: frozenset[str] = frozenset({"IS", "LE", "SY", "JO", "WE", "GZ"})

_GULF_MARITIME_PAT = r"(?:persian gulf|gulf of oman|gulf of aden|red sea|hormuz|bab[- ]el)"
_BLACK_MARITIME_PAT = r"(?:black sea|sea of azov|kerch|bosphorus)"

_GULF_SUP_PAT = (
    r"(?:^|[^a-z])(?:oils?|oilfields?|crude|brent|wti|opec|aramco|abqaiq|khurais|"
    r"tanura|yanbu|fujairah|kharg|refiner[a-z]*|pipelines?|tankers?|shipping|"
    r"vessels?|maritime|blockades?|chokepoints?|hormuz|mandeb|red[-_ ]sea|suez|"
    r"lng|natural[-_ ]gas|gas[-_ ]fields?|straits?|terminals?)(?:[^a-z]|$)"
)
_GULF_CORE_PAT = (
    r"(?:^|[^a-z])(?:oils?|oilfields?|crude|brent|wti|opec|aramco|abqaiq|khurais|"
    r"tanura|hormuz|mandeb|red[-_ ]sea|suez|lng|natural[-_ ]gas|gas[-_ ]fields?|"
    r"tankers?|refiner[a-z]*|pipelines?)(?:[^a-z]|$)"
)
_BLACK_SUP_PAT = (
    r"(?:^|[^a-z])(?:wheat|grains?|corn|maize|barley|sunflower|crops?|harvests?|"
    r"fertiliz[a-z]*|potash|black[-_ ]sea|grain[-_ ]corridor|grain[-_ ]deal|"
    r"odesa|odessa|mykolaiv|chornomorsk|pivdennyi|novorossiysk|kerch|azov|"
    r"danube|bosphorus|cargoes?|cargo|vessels?|shipping|maritime|blockades?|"
    r"ports?|silos?|exports?|food[-_ ]security)(?:[^a-z]|$)"
)
_BLACK_CORE_PAT = (
    r"(?:^|[^a-z])(?:wheat|grains?|corn|maize|barley|sunflower|crops?|harvests?|"
    r"fertiliz[a-z]*|potash|grain[-_ ]corridor|grain[-_ ]deal|odesa|odessa|"
    r"silos?|food[-_ ]security)(?:[^a-z]|$)"
)

import re  # noqa: E402

_RE_GULF_MAR = re.compile(_GULF_MARITIME_PAT, re.IGNORECASE)
_RE_BLACK_MAR = re.compile(_BLACK_MARITIME_PAT, re.IGNORECASE)
_RE_GULF_SUP = re.compile(_GULF_SUP_PAT, re.IGNORECASE)
_RE_GULF_CORE = re.compile(_GULF_CORE_PAT, re.IGNORECASE)
_RE_BLACK_SUP = re.compile(_BLACK_SUP_PAT, re.IGNORECASE)
_RE_BLACK_CORE = re.compile(_BLACK_CORE_PAT, re.IGNORECASE)

# GDELT v2 Events CSV column indices (0-based, 61 columns)
_IDX_SQLDATE = 1
_IDX_A1_NAME = 6
_IDX_A1_KG = 8
_IDX_A1_T1 = 12
_IDX_A2_NAME = 16
_IDX_A2_KG = 18
_IDX_A2_T1 = 22
_IDX_EVENT_ROOT = 28
_IDX_QUAD = 29
_IDX_GOLDSTEIN = 30
_IDX_MENTIONS = 31
_IDX_SOURCES = 32
_IDX_ARTICLES = 33
_IDX_TONE = 34
_IDX_GEO_FULL = 52
_IDX_GEO_CC = 53
_IDX_DATEADDED = 59
_IDX_URL = 60

_SCHEMA = """
CREATE TABLE IF NOT EXISTS gdelt_15m_buckets (
    theater TEXT NOT NULL,
    bucket_utc TEXT NOT NULL,
    available_ts TEXT NOT NULL,
    ev_cnt INTEGER NOT NULL,
    url_cnt INTEGER NOT NULL,
    dom_cnt INTEGER NOT NULL,
    mentions INTEGER NOT NULL,
    goldstein_sum REAL NOT NULL,
    goldstein_w_sum REAL NOT NULL,
    goldstein_min REAL NOT NULL,
    tone_sum REAL NOT NULL,
    tone_w_sum REAL NOT NULL,
    tone_min REAL NOT NULL,
    mat_conf_urls INTEGER NOT NULL,
    mat_conf_doms INTEGER NOT NULL,
    mat_conf_mentions INTEGER NOT NULL,
    kinetic_urls INTEGER NOT NULL,
    kinetic_doms INTEGER NOT NULL,
    kinetic_mentions INTEGER NOT NULL,
    coerce_urls INTEGER NOT NULL,
    verb_conf_urls INTEGER NOT NULL,
    coop_urls INTEGER NOT NULL,
    coop_doms INTEGER NOT NULL,
    yield_coop_urls INTEGER NOT NULL,
    yield_coop_doms INTEGER NOT NULL,
    sup_ev_cnt INTEGER NOT NULL,
    sup_url_cnt INTEGER NOT NULL,
    sup_dom_cnt INTEGER NOT NULL,
    sup_mentions INTEGER NOT NULL,
    sup_goldstein_sum REAL NOT NULL,
    sup_goldstein_w_sum REAL NOT NULL,
    sup_tone_sum REAL NOT NULL,
    sup_tone_w_sum REAL NOT NULL,
    sup_mat_conf_urls INTEGER NOT NULL,
    sup_mat_conf_doms INTEGER NOT NULL,
    sup_kinetic_urls INTEGER NOT NULL,
    sup_kinetic_doms INTEGER NOT NULL,
    sup_coerce_urls INTEGER NOT NULL,
    sup_coop_urls INTEGER NOT NULL,
    sup_yield_coop_urls INTEGER NOT NULL,
    sup_yield_coop_doms INTEGER NOT NULL,
    core_url_cnt INTEGER NOT NULL,
    core_dom_cnt INTEGER NOT NULL,
    core_mentions INTEGER NOT NULL,
    core_goldstein_sum REAL NOT NULL,
    core_tone_sum REAL NOT NULL,
    core_mat_conf_doms INTEGER NOT NULL,
    core_kinetic_doms INTEGER NOT NULL,
    core_yield_coop_doms INTEGER NOT NULL,
    PRIMARY KEY (theater, bucket_utc)
);
CREATE INDEX IF NOT EXISTS idx_gdelt_avail ON gdelt_15m_buckets(theater, available_ts);

CREATE TABLE IF NOT EXISTS gdelt_fetch_windows (
    window_key TEXT PRIMARY KEY,
    fetched_ts TEXT NOT NULL,
    rows_upserted INTEGER NOT NULL,
    bytes_billed INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class GdeltBucket:
    theater: str
    bucket_utc: datetime
    available_ts: datetime
    ev_cnt: int
    url_cnt: int
    dom_cnt: int
    mentions: int
    goldstein_sum: float
    goldstein_w_sum: float
    goldstein_min: float
    tone_sum: float
    tone_w_sum: float
    tone_min: float
    mat_conf_urls: int
    mat_conf_doms: int
    mat_conf_mentions: int
    kinetic_urls: int
    kinetic_doms: int
    kinetic_mentions: int
    coerce_urls: int
    verb_conf_urls: int
    coop_urls: int
    coop_doms: int
    yield_coop_urls: int
    yield_coop_doms: int
    sup_ev_cnt: int
    sup_url_cnt: int
    sup_dom_cnt: int
    sup_mentions: int
    sup_goldstein_sum: float
    sup_goldstein_w_sum: float
    sup_tone_sum: float
    sup_tone_w_sum: float
    sup_mat_conf_urls: int
    sup_mat_conf_doms: int
    sup_kinetic_urls: int
    sup_kinetic_doms: int
    sup_coerce_urls: int
    sup_coop_urls: int
    sup_yield_coop_urls: int
    sup_yield_coop_doms: int
    core_url_cnt: int
    core_dom_cnt: int
    core_mentions: int
    core_goldstein_sum: float
    core_tone_sum: float
    core_mat_conf_doms: int
    core_kinetic_doms: int
    core_yield_coop_doms: int


_BUCKET_COLS: tuple[str, ...] = (
    "theater",
    "bucket_utc",
    "available_ts",
    "ev_cnt",
    "url_cnt",
    "dom_cnt",
    "mentions",
    "goldstein_sum",
    "goldstein_w_sum",
    "goldstein_min",
    "tone_sum",
    "tone_w_sum",
    "tone_min",
    "mat_conf_urls",
    "mat_conf_doms",
    "mat_conf_mentions",
    "kinetic_urls",
    "kinetic_doms",
    "kinetic_mentions",
    "coerce_urls",
    "verb_conf_urls",
    "coop_urls",
    "coop_doms",
    "yield_coop_urls",
    "yield_coop_doms",
    "sup_ev_cnt",
    "sup_url_cnt",
    "sup_dom_cnt",
    "sup_mentions",
    "sup_goldstein_sum",
    "sup_goldstein_w_sum",
    "sup_tone_sum",
    "sup_tone_w_sum",
    "sup_mat_conf_urls",
    "sup_mat_conf_doms",
    "sup_kinetic_urls",
    "sup_kinetic_doms",
    "sup_coerce_urls",
    "sup_coop_urls",
    "sup_yield_coop_urls",
    "sup_yield_coop_doms",
    "core_url_cnt",
    "core_dom_cnt",
    "core_mentions",
    "core_goldstein_sum",
    "core_tone_sum",
    "core_mat_conf_doms",
    "core_kinetic_doms",
    "core_yield_coop_doms",
)


def parse_gdelt_ts(raw_14: str | int) -> datetime:
    s = str(raw_14).strip()
    return datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=UTC)


def classify_theater(geo_cc: str | None, geo_full: str | None) -> str | None:
    cc = (geo_cc or "").strip().upper()
    if cc in GULF_RED_SEA_FIPS:
        return "GULF_RED_SEA"
    if cc in BLACK_SEA_FIPS:
        return "BLACK_SEA"
    if cc in LEVANT_FIPS:
        return "LEVANT"
    if cc == "OS":
        name = (geo_full or "").strip()
        if _RE_GULF_MAR.search(name):
            return "GULF_RED_SEA"
        if _RE_BLACK_MAR.search(name):
            return "BLACK_SEA"
    return None


def classify_supply_flags(
    theater: str,
    *,
    a1_t1: str | None,
    a2_t1: str | None,
    a1_kg: str | None,
    a2_kg: str | None,
    blob: str,
) -> tuple[bool, bool]:
    """Return ``(is_sup, is_core)`` matching the BigQuery extraction SQL identically."""
    kg1 = (a1_kg or "").strip().upper()
    kg2 = (a2_kg or "").strip().upper()
    t1 = (a1_t1 or "").strip().upper()
    t2 = (a2_t1 or "").strip().upper()
    low = blob.lower()

    if theater in ("GULF_RED_SEA", "LEVANT"):
        is_sup = kg1 in ("OPC", "GCC") or kg2 in ("OPC", "GCC") or bool(_RE_GULF_SUP.search(low))
        is_core = kg1 == "OPC" or kg2 == "OPC" or bool(_RE_GULF_CORE.search(low))
        return is_sup, is_core
    if theater == "BLACK_SEA":
        is_sup = (
            t1 == "AGR"
            or t2 == "AGR"
            or kg1 == "IGC"
            or kg2 == "IGC"
            or bool(_RE_BLACK_SUP.search(low))
        )
        is_core = (
            t1 == "AGR"
            or t2 == "AGR"
            or kg1 == "IGC"
            or kg2 == "IGC"
            or bool(_RE_BLACK_CORE.search(low))
        )
        return is_sup, is_core
    return False, False


def _reg_domain(url: str) -> str:
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        return ""
    parts = [p for p in host.lower().split(".") if p]
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host.lower()


def aggregate_gdelt_csv_rows(rows: Iterable[Sequence[str]]) -> list[GdeltBucket]:
    """Aggregate raw 61-column GDELT v2 Export CSV rows into PIT ``GdeltBucket`` objects."""
    acc: dict[tuple[str, datetime], dict[str, object]] = {}
    for row in rows:
        if len(row) <= _IDX_URL:
            continue
        raw_da = row[_IDX_DATEADDED].strip()
        raw_sd = row[_IDX_SQLDATE].strip()
        if len(raw_da) != 14 or len(raw_sd) != 8:
            continue
        try:
            da_ts = parse_gdelt_ts(raw_da)
            sd_date = datetime.strptime(raw_sd, "%Y%m%d").date()
        except ValueError:
            continue
        lag_days = (da_ts.date() - sd_date).days
        if not (-1 <= lag_days <= 3):
            continue

        theater = classify_theater(row[_IDX_GEO_CC], row[_IDX_GEO_FULL])
        if theater is None:
            continue

        try:
            qc = int(row[_IDX_QUAD])
            gs = float(row[_IDX_GOLDSTEIN])
            nm = max(1, int(row[_IDX_MENTIONS]))
            tone = float(row[_IDX_TONE])
        except ValueError:
            continue
        root_code = row[_IDX_EVENT_ROOT].strip()
        url = row[_IDX_URL].strip()
        dom = _reg_domain(url) if url else ""
        blob = " ".join((row[_IDX_A1_NAME], row[_IDX_A2_NAME], row[_IDX_GEO_FULL], url))
        is_sup, is_core = classify_supply_flags(
            theater,
            a1_t1=row[_IDX_A1_T1],
            a2_t1=row[_IDX_A2_T1],
            a1_kg=row[_IDX_A1_KG],
            a2_kg=row[_IDX_A2_KG],
            blob=blob,
        )

        key = (theater, da_ts)
        st = acc.get(key)
        if st is None:
            st = {
                "ev_cnt": 0,
                "urls": set(),
                "doms": set(),
                "mentions": 0,
                "goldstein_sum": 0.0,
                "goldstein_w_sum": 0.0,
                "goldstein_min": 99.0,
                "tone_sum": 0.0,
                "tone_w_sum": 0.0,
                "tone_min": 999.0,
                "mat_conf_urls": set(),
                "mat_conf_doms": set(),
                "mat_conf_mentions": 0,
                "kinetic_urls": set(),
                "kinetic_doms": set(),
                "kinetic_mentions": 0,
                "coerce_urls": set(),
                "verb_conf_urls": set(),
                "coop_urls": set(),
                "coop_doms": set(),
                "yield_coop_urls": set(),
                "yield_coop_doms": set(),
                "sup_ev_cnt": 0,
                "sup_urls": set(),
                "sup_doms": set(),
                "sup_mentions": 0,
                "sup_goldstein_sum": 0.0,
                "sup_goldstein_w_sum": 0.0,
                "sup_tone_sum": 0.0,
                "sup_tone_w_sum": 0.0,
                "sup_mat_conf_urls": set(),
                "sup_mat_conf_doms": set(),
                "sup_kinetic_urls": set(),
                "sup_kinetic_doms": set(),
                "sup_coerce_urls": set(),
                "sup_coop_urls": set(),
                "sup_yield_coop_urls": set(),
                "sup_yield_coop_doms": set(),
                "core_urls": set(),
                "core_doms": set(),
                "core_mentions": 0,
                "core_goldstein_sum": 0.0,
                "core_tone_sum": 0.0,
                "core_mat_conf_doms": set(),
                "core_kinetic_doms": set(),
                "core_yield_coop_doms": set(),
            }
            acc[key] = st

        st["ev_cnt"] = int(st["ev_cnt"]) + 1
        if url:
            st["urls"].add(url)  # type: ignore[union-attr]
        if dom:
            st["doms"].add(dom)  # type: ignore[union-attr]
        st["mentions"] = int(st["mentions"]) + nm
        st["goldstein_sum"] = float(st["goldstein_sum"]) + gs
        st["goldstein_w_sum"] = float(st["goldstein_w_sum"]) + gs * nm
        st["goldstein_min"] = min(float(st["goldstein_min"]), gs)
        st["tone_sum"] = float(st["tone_sum"]) + tone
        st["tone_w_sum"] = float(st["tone_w_sum"]) + tone * nm
        st["tone_min"] = min(float(st["tone_min"]), tone)

        is_mat_conf = qc == 4
        is_kinetic = root_code in ("18", "19", "20")
        is_coerce = root_code in ("16", "17")
        is_verb_conf = qc == 3
        is_coop = qc in (1, 2)
        is_yield_coop = qc == 2 or root_code in ("05", "06", "08")

        if is_mat_conf:
            if url:
                st["mat_conf_urls"].add(url)  # type: ignore[union-attr]
            if dom:
                st["mat_conf_doms"].add(dom)  # type: ignore[union-attr]
            st["mat_conf_mentions"] = int(st["mat_conf_mentions"]) + nm
        if is_kinetic:
            if url:
                st["kinetic_urls"].add(url)  # type: ignore[union-attr]
            if dom:
                st["kinetic_doms"].add(dom)  # type: ignore[union-attr]
            st["kinetic_mentions"] = int(st["kinetic_mentions"]) + nm
        if is_coerce and url:
            st["coerce_urls"].add(url)  # type: ignore[union-attr]
        if is_verb_conf and url:
            st["verb_conf_urls"].add(url)  # type: ignore[union-attr]
        if is_coop:
            if url:
                st["coop_urls"].add(url)  # type: ignore[union-attr]
            if dom:
                st["coop_doms"].add(dom)  # type: ignore[union-attr]
        if is_yield_coop:
            if url:
                st["yield_coop_urls"].add(url)  # type: ignore[union-attr]
            if dom:
                st["yield_coop_doms"].add(dom)  # type: ignore[union-attr]

        if is_sup:
            st["sup_ev_cnt"] = int(st["sup_ev_cnt"]) + 1
            if url:
                st["sup_urls"].add(url)  # type: ignore[union-attr]
            if dom:
                st["sup_doms"].add(dom)  # type: ignore[union-attr]
            st["sup_mentions"] = int(st["sup_mentions"]) + nm
            st["sup_goldstein_sum"] = float(st["sup_goldstein_sum"]) + gs
            st["sup_goldstein_w_sum"] = float(st["sup_goldstein_w_sum"]) + gs * nm
            st["sup_tone_sum"] = float(st["sup_tone_sum"]) + tone
            st["sup_tone_w_sum"] = float(st["sup_tone_w_sum"]) + tone * nm
            if is_mat_conf:
                if url:
                    st["sup_mat_conf_urls"].add(url)  # type: ignore[union-attr]
                if dom:
                    st["sup_mat_conf_doms"].add(dom)  # type: ignore[union-attr]
            if is_kinetic:
                if url:
                    st["sup_kinetic_urls"].add(url)  # type: ignore[union-attr]
                if dom:
                    st["sup_kinetic_doms"].add(dom)  # type: ignore[union-attr]
            if is_coerce and url:
                st["sup_coerce_urls"].add(url)  # type: ignore[union-attr]
            if is_coop and url:
                st["sup_coop_urls"].add(url)  # type: ignore[union-attr]
            if is_yield_coop:
                if url:
                    st["sup_yield_coop_urls"].add(url)  # type: ignore[union-attr]
                if dom:
                    st["sup_yield_coop_doms"].add(dom)  # type: ignore[union-attr]

        if is_core:
            if url:
                st["core_urls"].add(url)  # type: ignore[union-attr]
            if dom:
                st["core_doms"].add(dom)  # type: ignore[union-attr]
            st["core_mentions"] = int(st["core_mentions"]) + nm
            st["core_goldstein_sum"] = float(st["core_goldstein_sum"]) + gs
            st["core_tone_sum"] = float(st["core_tone_sum"]) + tone
            if is_mat_conf and dom:
                st["core_mat_conf_doms"].add(dom)  # type: ignore[union-attr]
            if is_kinetic and dom:
                st["core_kinetic_doms"].add(dom)  # type: ignore[union-attr]
            if is_yield_coop and dom:
                st["core_yield_coop_doms"].add(dom)  # type: ignore[union-attr]

    out: list[GdeltBucket] = []
    for (theater, bts), st in sorted(acc.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        out.append(
            GdeltBucket(
                theater=theater,
                bucket_utc=bts,
                available_ts=bts + AVAIL_LAG,
                ev_cnt=int(st["ev_cnt"]),
                url_cnt=len(st["urls"]),  # type: ignore[arg-type]
                dom_cnt=len(st["doms"]),  # type: ignore[arg-type]
                mentions=int(st["mentions"]),
                goldstein_sum=round(float(st["goldstein_sum"]), 4),
                goldstein_w_sum=round(float(st["goldstein_w_sum"]), 4),
                goldstein_min=float(st["goldstein_min"]) if float(st["goldstein_min"]) < 90.0 else 0.0,
                tone_sum=round(float(st["tone_sum"]), 4),
                tone_w_sum=round(float(st["tone_w_sum"]), 4),
                tone_min=round(float(st["tone_min"]), 4) if float(st["tone_min"]) < 900.0 else 0.0,
                mat_conf_urls=len(st["mat_conf_urls"]),  # type: ignore[arg-type]
                mat_conf_doms=len(st["mat_conf_doms"]),  # type: ignore[arg-type]
                mat_conf_mentions=int(st["mat_conf_mentions"]),
                kinetic_urls=len(st["kinetic_urls"]),  # type: ignore[arg-type]
                kinetic_doms=len(st["kinetic_doms"]),  # type: ignore[arg-type]
                kinetic_mentions=int(st["kinetic_mentions"]),
                coerce_urls=len(st["coerce_urls"]),  # type: ignore[arg-type]
                verb_conf_urls=len(st["verb_conf_urls"]),  # type: ignore[arg-type]
                coop_urls=len(st["coop_urls"]),  # type: ignore[arg-type]
                coop_doms=len(st["coop_doms"]),  # type: ignore[arg-type]
                yield_coop_urls=len(st["yield_coop_urls"]),  # type: ignore[arg-type]
                yield_coop_doms=len(st["yield_coop_doms"]),  # type: ignore[arg-type]
                sup_ev_cnt=int(st["sup_ev_cnt"]),
                sup_url_cnt=len(st["sup_urls"]),  # type: ignore[arg-type]
                sup_dom_cnt=len(st["sup_doms"]),  # type: ignore[arg-type]
                sup_mentions=int(st["sup_mentions"]),
                sup_goldstein_sum=round(float(st["sup_goldstein_sum"]), 4),
                sup_goldstein_w_sum=round(float(st["sup_goldstein_w_sum"]), 4),
                sup_tone_sum=round(float(st["sup_tone_sum"]), 4),
                sup_tone_w_sum=round(float(st["sup_tone_w_sum"]), 4),
                sup_mat_conf_urls=len(st["sup_mat_conf_urls"]),  # type: ignore[arg-type]
                sup_mat_conf_doms=len(st["sup_mat_conf_doms"]),  # type: ignore[arg-type]
                sup_kinetic_urls=len(st["sup_kinetic_urls"]),  # type: ignore[arg-type]
                sup_kinetic_doms=len(st["sup_kinetic_doms"]),  # type: ignore[arg-type]
                sup_coerce_urls=len(st["sup_coerce_urls"]),  # type: ignore[arg-type]
                sup_coop_urls=len(st["sup_coop_urls"]),  # type: ignore[arg-type]
                sup_yield_coop_urls=len(st["sup_yield_coop_urls"]),  # type: ignore[arg-type]
                sup_yield_coop_doms=len(st["sup_yield_coop_doms"]),  # type: ignore[arg-type]
                core_url_cnt=len(st["core_urls"]),  # type: ignore[arg-type]
                core_dom_cnt=len(st["core_doms"]),  # type: ignore[arg-type]
                core_mentions=int(st["core_mentions"]),
                core_goldstein_sum=round(float(st["core_goldstein_sum"]), 4),
                core_tone_sum=round(float(st["core_tone_sum"]), 4),
                core_mat_conf_doms=len(st["core_mat_conf_doms"]),  # type: ignore[arg-type]
                core_kinetic_doms=len(st["core_kinetic_doms"]),  # type: ignore[arg-type]
                core_yield_coop_doms=len(st["core_yield_coop_doms"]),  # type: ignore[arg-type]
            )
        )
    return out


def build_bq_window_sql(start_date: date, end_date: date) -> str:
    """Build deterministic BigQuery Standard SQL extracting 15-min PIT buckets in ``[start_date, end_date)``."""
    pt_lo = (start_date - timedelta(days=4)).isoformat()
    pt_hi = (end_date + timedelta(days=2)).isoformat()
    da_lo = int(start_date.strftime("%Y%m%d000000"))
    da_hi = int(end_date.strftime("%Y%m%d000000"))

    gulf_fips = ",".join(f'"{c}"' for c in sorted(GULF_RED_SEA_FIPS))
    black_fips = ",".join(f'"{c}"' for c in sorted(BLACK_SEA_FIPS))
    levant_fips = ",".join(f'"{c}"' for c in sorted(LEVANT_FIPS))

    return f"""
WITH raw_ev AS (
  SELECT
    DATEADDED,
    DATE_DIFF(
      SAFE.PARSE_DATE("%Y%m%d", SUBSTR(CAST(DATEADDED AS STRING), 1, 8)),
      DATE(_PARTITIONTIME),
      DAY
    ) AS lag_days,
    ActionGeo_CountryCode AS geo_cc,
    COALESCE(ActionGeo_FullName, "") AS geo_full,
    COALESCE(Actor1Type1Code, "") AS a1_t1,
    COALESCE(Actor2Type1Code, "") AS a2_t1,
    COALESCE(Actor1KnownGroupCode, "") AS a1_kg,
    COALESCE(Actor2KnownGroupCode, "") AS a2_kg,
    COALESCE(EventRootCode, "") AS EventRootCode,
    COALESCE(QuadClass, 0) AS QuadClass,
    COALESCE(GoldsteinScale, 0.0) AS GoldsteinScale,
    GREATEST(1, COALESCE(NumMentions, 1)) AS nm,
    COALESCE(AvgTone, 0.0) AS AvgTone,
    COALESCE(SOURCEURL, "") AS url,
    NET.REG_DOMAIN(COALESCE(SOURCEURL, "")) AS dom,
    LOWER(CONCAT(COALESCE(Actor1Name,""), " ", COALESCE(Actor2Name,""), " ", COALESCE(ActionGeo_FullName,""), " ", COALESCE(SOURCEURL,""))) AS blob
  FROM `gdelt-bq.gdeltv2.events_partitioned`
  WHERE _PARTITIONTIME >= "{pt_lo}" AND _PARTITIONTIME < "{pt_hi}"
    AND DATEADDED >= {da_lo} AND DATEADDED < {da_hi}
),
scoped AS (
  SELECT
    DATEADDED,
    CASE
      WHEN geo_cc IN ({gulf_fips}) THEN "GULF_RED_SEA"
      WHEN geo_cc IN ({black_fips}) THEN "BLACK_SEA"
      WHEN geo_cc IN ({levant_fips}) THEN "LEVANT"
      WHEN geo_cc = "OS" AND REGEXP_CONTAINS(LOWER(geo_full), r"{_GULF_MARITIME_PAT}") THEN "GULF_RED_SEA"
      WHEN geo_cc = "OS" AND REGEXP_CONTAINS(LOWER(geo_full), r"{_BLACK_MARITIME_PAT}") THEN "BLACK_SEA"
      ELSE NULL
    END AS theater,
    EventRootCode,
    QuadClass,
    GoldsteinScale,
    nm,
    AvgTone,
    NULLIF(url, "") AS u,
    NULLIF(dom, "") AS d,
    a1_t1, a2_t1, a1_kg, a2_kg, blob
  FROM raw_ev
  WHERE lag_days BETWEEN -1 AND 3
),
flagged AS (
  SELECT
    theater,
    DATEADDED,
    EventRootCode,
    QuadClass,
    GoldsteinScale,
    nm,
    AvgTone,
    u,
    d,
    CASE
      WHEN theater IN ("GULF_RED_SEA", "LEVANT") THEN (
        a1_kg IN ("OPC", "GCC") OR a2_kg IN ("OPC", "GCC")
        OR REGEXP_CONTAINS(blob, r"{_GULF_SUP_PAT}")
      )
      WHEN theater = "BLACK_SEA" THEN (
        a1_t1 = "AGR" OR a2_t1 = "AGR" OR a1_kg = "IGC" OR a2_kg = "IGC"
        OR REGEXP_CONTAINS(blob, r"{_BLACK_SUP_PAT}")
      )
      ELSE FALSE
    END AS is_sup,
    CASE
      WHEN theater IN ("GULF_RED_SEA", "LEVANT") THEN (
        a1_kg = "OPC" OR a2_kg = "OPC" OR REGEXP_CONTAINS(blob, r"{_GULF_CORE_PAT}")
      )
      WHEN theater = "BLACK_SEA" THEN (
        a1_t1 = "AGR" OR a2_t1 = "AGR" OR a1_kg = "IGC" OR a2_kg = "IGC"
        OR REGEXP_CONTAINS(blob, r"{_BLACK_CORE_PAT}")
      )
      ELSE FALSE
    END AS is_core
  FROM scoped
  WHERE theater IS NOT NULL
)
SELECT
  theater,
  CAST(DATEADDED AS STRING) AS bucket_utc,
  COUNT(*) AS ev_cnt,
  COUNT(DISTINCT u) AS url_cnt,
  COUNT(DISTINCT d) AS dom_cnt,
  SUM(nm) AS mentions,
  ROUND(SUM(GoldsteinScale), 4) AS goldstein_sum,
  ROUND(SUM(GoldsteinScale * nm), 4) AS goldstein_w_sum,
  MIN(GoldsteinScale) AS goldstein_min,
  ROUND(SUM(AvgTone), 4) AS tone_sum,
  ROUND(SUM(AvgTone * nm), 4) AS tone_w_sum,
  ROUND(MIN(AvgTone), 4) AS tone_min,
  COUNT(DISTINCT IF(QuadClass = 4, u, NULL)) AS mat_conf_urls,
  COUNT(DISTINCT IF(QuadClass = 4, d, NULL)) AS mat_conf_doms,
  SUM(IF(QuadClass = 4, nm, 0)) AS mat_conf_mentions,
  COUNT(DISTINCT IF(EventRootCode IN ("18","19","20"), u, NULL)) AS kinetic_urls,
  COUNT(DISTINCT IF(EventRootCode IN ("18","19","20"), d, NULL)) AS kinetic_doms,
  SUM(IF(EventRootCode IN ("18","19","20"), nm, 0)) AS kinetic_mentions,
  COUNT(DISTINCT IF(EventRootCode IN ("16","17"), u, NULL)) AS coerce_urls,
  COUNT(DISTINCT IF(QuadClass = 3, u, NULL)) AS verb_conf_urls,
  COUNT(DISTINCT IF(QuadClass IN (1, 2), u, NULL)) AS coop_urls,
  COUNT(DISTINCT IF(QuadClass IN (1, 2), d, NULL)) AS coop_doms,
  COUNT(DISTINCT IF(QuadClass = 2 OR EventRootCode IN ("05","06","08"), u, NULL)) AS yield_coop_urls,
  COUNT(DISTINCT IF(QuadClass = 2 OR EventRootCode IN ("05","06","08"), d, NULL)) AS yield_coop_doms,
  COUNTIF(is_sup) AS sup_ev_cnt,
  COUNT(DISTINCT IF(is_sup, u, NULL)) AS sup_url_cnt,
  COUNT(DISTINCT IF(is_sup, d, NULL)) AS sup_dom_cnt,
  SUM(IF(is_sup, nm, 0)) AS sup_mentions,
  ROUND(SUM(IF(is_sup, GoldsteinScale, 0.0)), 4) AS sup_goldstein_sum,
  ROUND(SUM(IF(is_sup, GoldsteinScale * nm, 0.0)), 4) AS sup_goldstein_w_sum,
  ROUND(SUM(IF(is_sup, AvgTone, 0.0)), 4) AS sup_tone_sum,
  ROUND(SUM(IF(is_sup, AvgTone * nm, 0.0)), 4) AS sup_tone_w_sum,
  COUNT(DISTINCT IF(is_sup AND QuadClass = 4, u, NULL)) AS sup_mat_conf_urls,
  COUNT(DISTINCT IF(is_sup AND QuadClass = 4, d, NULL)) AS sup_mat_conf_doms,
  COUNT(DISTINCT IF(is_sup AND EventRootCode IN ("18","19","20"), u, NULL)) AS sup_kinetic_urls,
  COUNT(DISTINCT IF(is_sup AND EventRootCode IN ("18","19","20"), d, NULL)) AS sup_kinetic_doms,
  COUNT(DISTINCT IF(is_sup AND EventRootCode IN ("16","17"), u, NULL)) AS sup_coerce_urls,
  COUNT(DISTINCT IF(is_sup AND QuadClass IN (1, 2), u, NULL)) AS sup_coop_urls,
  COUNT(DISTINCT IF(is_sup AND (QuadClass = 2 OR EventRootCode IN ("05","06","08")), u, NULL)) AS sup_yield_coop_urls,
  COUNT(DISTINCT IF(is_sup AND (QuadClass = 2 OR EventRootCode IN ("05","06","08")), d, NULL)) AS sup_yield_coop_doms,
  COUNT(DISTINCT IF(is_core, u, NULL)) AS core_url_cnt,
  COUNT(DISTINCT IF(is_core, d, NULL)) AS core_dom_cnt,
  SUM(IF(is_core, nm, 0)) AS core_mentions,
  ROUND(SUM(IF(is_core, GoldsteinScale, 0.0)), 4) AS core_goldstein_sum,
  ROUND(SUM(IF(is_core, AvgTone, 0.0)), 4) AS core_tone_sum,
  COUNT(DISTINCT IF(is_core AND QuadClass = 4, d, NULL)) AS core_mat_conf_doms,
  COUNT(DISTINCT IF(is_core AND EventRootCode IN ("18","19","20"), d, NULL)) AS core_kinetic_doms,
  COUNT(DISTINCT IF(is_core AND (QuadClass = 2 OR EventRootCode IN ("05","06","08")), d, NULL)) AS core_yield_coop_doms
FROM flagged
GROUP BY theater, bucket_utc
ORDER BY bucket_utc ASC, theater ASC
"""


def open_gdelt_archive(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.executescript(_SCHEMA)
    return con


def upsert_buckets(con: sqlite3.Connection, buckets: Iterable[GdeltBucket]) -> int:
    rows = []
    for b in buckets:
        rows.append(
            (
                b.theater,
                b.bucket_utc.astimezone(UTC).isoformat(),
                b.available_ts.astimezone(UTC).isoformat(),
                b.ev_cnt,
                b.url_cnt,
                b.dom_cnt,
                b.mentions,
                b.goldstein_sum,
                b.goldstein_w_sum,
                b.goldstein_min,
                b.tone_sum,
                b.tone_w_sum,
                b.tone_min,
                b.mat_conf_urls,
                b.mat_conf_doms,
                b.mat_conf_mentions,
                b.kinetic_urls,
                b.kinetic_doms,
                b.kinetic_mentions,
                b.coerce_urls,
                b.verb_conf_urls,
                b.coop_urls,
                b.coop_doms,
                b.yield_coop_urls,
                b.yield_coop_doms,
                b.sup_ev_cnt,
                b.sup_url_cnt,
                b.sup_dom_cnt,
                b.sup_mentions,
                b.sup_goldstein_sum,
                b.sup_goldstein_w_sum,
                b.sup_tone_sum,
                b.sup_tone_w_sum,
                b.sup_mat_conf_urls,
                b.sup_mat_conf_doms,
                b.sup_kinetic_urls,
                b.sup_kinetic_doms,
                b.sup_coerce_urls,
                b.sup_coop_urls,
                b.sup_yield_coop_urls,
                b.sup_yield_coop_doms,
                b.core_url_cnt,
                b.core_dom_cnt,
                b.core_mentions,
                b.core_goldstein_sum,
                b.core_tone_sum,
                b.core_mat_conf_doms,
                b.core_kinetic_doms,
                b.core_yield_coop_doms,
            )
        )
    if not rows:
        return 0
    placeholders = ",".join("?" for _ in _BUCKET_COLS)
    col_list = ",".join(_BUCKET_COLS)
    con.executemany(f"INSERT OR REPLACE INTO gdelt_15m_buckets ({col_list}) VALUES ({placeholders})", rows)
    return len(rows)


def _i(v: object) -> int:
    if v is None or v == "" or str(v).lower() == "null":
        return 0
    return int(float(str(v)))


def _f(v: object) -> float:
    if v is None or v == "" or str(v).lower() == "null":
        return 0.0
    return float(str(v))


def _bucket_from_bq_dict(d: dict[str, str]) -> GdeltBucket:
    bts = parse_gdelt_ts(d["bucket_utc"])
    return GdeltBucket(
        theater=d["theater"],
        bucket_utc=bts,
        available_ts=bts + AVAIL_LAG,
        ev_cnt=_i(d["ev_cnt"]),
        url_cnt=_i(d["url_cnt"]),
        dom_cnt=_i(d["dom_cnt"]),
        mentions=_i(d["mentions"]),
        goldstein_sum=_f(d["goldstein_sum"]),
        goldstein_w_sum=_f(d["goldstein_w_sum"]),
        goldstein_min=_f(d["goldstein_min"]),
        tone_sum=_f(d["tone_sum"]),
        tone_w_sum=_f(d["tone_w_sum"]),
        tone_min=_f(d["tone_min"]),
        mat_conf_urls=_i(d["mat_conf_urls"]),
        mat_conf_doms=_i(d["mat_conf_doms"]),
        mat_conf_mentions=_i(d["mat_conf_mentions"]),
        kinetic_urls=_i(d["kinetic_urls"]),
        kinetic_doms=_i(d["kinetic_doms"]),
        kinetic_mentions=_i(d["kinetic_mentions"]),
        coerce_urls=_i(d["coerce_urls"]),
        verb_conf_urls=_i(d["verb_conf_urls"]),
        coop_urls=_i(d["coop_urls"]),
        coop_doms=_i(d["coop_doms"]),
        yield_coop_urls=_i(d["yield_coop_urls"]),
        yield_coop_doms=_i(d["yield_coop_doms"]),
        sup_ev_cnt=_i(d["sup_ev_cnt"]),
        sup_url_cnt=_i(d["sup_url_cnt"]),
        sup_dom_cnt=_i(d["sup_dom_cnt"]),
        sup_mentions=_i(d["sup_mentions"]),
        sup_goldstein_sum=_f(d["sup_goldstein_sum"]),
        sup_goldstein_w_sum=_f(d["sup_goldstein_w_sum"]),
        sup_tone_sum=_f(d["sup_tone_sum"]),
        sup_tone_w_sum=_f(d["sup_tone_w_sum"]),
        sup_mat_conf_urls=_i(d["sup_mat_conf_urls"]),
        sup_mat_conf_doms=_i(d["sup_mat_conf_doms"]),
        sup_kinetic_urls=_i(d["sup_kinetic_urls"]),
        sup_kinetic_doms=_i(d["sup_kinetic_doms"]),
        sup_coerce_urls=_i(d["sup_coerce_urls"]),
        sup_coop_urls=_i(d["sup_coop_urls"]),
        sup_yield_coop_urls=_i(d["sup_yield_coop_urls"]),
        sup_yield_coop_doms=_i(d["sup_yield_coop_doms"]),
        core_url_cnt=_i(d["core_url_cnt"]),
        core_dom_cnt=_i(d["core_dom_cnt"]),
        core_mentions=_i(d["core_mentions"]),
        core_goldstein_sum=_f(d["core_goldstein_sum"]),
        core_tone_sum=_f(d["core_tone_sum"]),
        core_mat_conf_doms=_i(d["core_mat_conf_doms"]),
        core_kinetic_doms=_i(d["core_kinetic_doms"]),
        core_yield_coop_doms=_i(d["core_yield_coop_doms"]),
    )


def resolve_bq_project(project_id: str | None = None) -> str:
    """Resolve GCP BigQuery billing project from explicit arg or ``MSA_BQ_PROJECT`` env (fail closed)."""
    eff = (project_id or os.environ.get("MSA_BQ_PROJECT") or "").strip()
    if not eff:
        raise ValueError(
            "GCP BigQuery project_id is required; pass project_id/--project or set MSA_BQ_PROJECT."
        )
    return eff


def run_bq_window(
    start_date: date,
    end_date: date,
    *,
    project_id: str = DEFAULT_BQ_PROJECT,
    max_rows: int = 120_000,
) -> tuple[list[GdeltBucket], int]:
    """Execute one chunked BigQuery extraction for ``[start_date, end_date)``; returns ``(buckets, bytes_billed)``."""
    eff_project = resolve_bq_project(project_id)
    sql = build_bq_window_sql(start_date, end_date)
    # First inspect dry-run bytes billed cleanly, then execute CSV export.
    dry = subprocess.run(
        [
            "bq",
            f"--project_id={eff_project}",
            "query",
            "--use_legacy_sql=false",
            "--dry_run",
            "--format=json",
            sql,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    dry_info = json.loads(dry.stdout) if dry.stdout.strip().startswith("{") else {}
    est_bytes = int((dry_info.get("statistics") or {}).get("totalBytesProcessed") or 0)

    res = subprocess.run(
        [
            "bq",
            f"--project_id={eff_project}",
            "--quiet",
            "query",
            "--use_legacy_sql=false",
            "--format=csv",
            f"--max_rows={max_rows}",
            sql,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    raw_rows = list(csv.DictReader(io.StringIO(res.stdout)))
    if len(raw_rows) >= max_rows:
        raise RuntimeError(f"BigQuery output hit max_rows={max_rows}; shrink window size to prevent truncation")
    buckets = [_bucket_from_bq_dict(row) for row in raw_rows if row.get("theater") and row.get("bucket_utc")]
    return buckets, est_bytes


def build_half_year_windows(start_date: date, end_date: date) -> list[tuple[date, date]]:
    """Split ``[start_date, end_date)`` into <=6-month chunks (keeps each CSV ~<=55k rows)."""
    windows: list[tuple[date, date]] = []
    cur = start_date
    while cur < end_date:
        nxt_y = cur.year + (1 if cur.month > 6 else 0)
        nxt_m = 1 if cur.month > 6 else 7
        nxt = min(end_date, date(nxt_y, nxt_m, 1))
        windows.append((cur, nxt))
        cur = nxt
    return windows


def fetch_gdelt_bigquery_archive(
    db_path: Path,
    start_date: date = date(2015, 2, 18),
    end_date: date = date(2026, 12, 15),
    *,
    project_id: str = DEFAULT_BQ_PROJECT,
    refresh: bool = False,
    max_workers: int = 4,
) -> dict[str, object]:
    """Resumable BigQuery GDELT v2 ingestion into ``db_path``."""
    eff_project = resolve_bq_project(project_id)
    con = open_gdelt_archive(db_path)
    total_rows = 0
    total_bytes = 0
    windows_run = 0
    try:
        done = set()
        if not refresh:
            done = {r[0] for r in con.execute("SELECT window_key FROM gdelt_fetch_windows").fetchall()}
        pending = [
            (ws, we, f"bq_gdeltv2:{ws.isoformat()}:{we.isoformat()}")
            for ws, we in build_half_year_windows(start_date, end_date)
            if f"bq_gdeltv2:{ws.isoformat()}:{we.isoformat()}" not in done
        ]
        if pending:
            workers = max(1, min(int(max_workers), len(pending)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = {
                    pool.submit(run_bq_window, ws, we, project_id=eff_project): (ws, we, wkey)
                    for ws, we, wkey in pending
                }
                for fut in as_completed(futs):
                    _ws, _we, wkey = futs[fut]
                    buckets, billed = fut.result()
                    n = upsert_buckets(con, buckets)
                    con.execute(
                        "INSERT OR REPLACE INTO gdelt_fetch_windows "
                        "(window_key, fetched_ts, rows_upserted, bytes_billed) VALUES (?, ?, ?, ?)",
                        (wkey, datetime.now(UTC).isoformat(), n, billed),
                    )
                    con.commit()
                    total_rows += n
                    total_bytes += billed
                    windows_run += 1
        counts = dict(con.execute("SELECT theater, COUNT(*) FROM gdelt_15m_buckets GROUP BY theater").fetchall())
        span = con.execute("SELECT MIN(available_ts), MAX(available_ts) FROM gdelt_15m_buckets").fetchone()
    finally:
        con.close()
    return {
        "db_path": str(db_path),
        "windows_run": windows_run,
        "rows_upserted": total_rows,
        "bytes_processed": total_bytes,
        "counts_by_theater": counts,
        "span_available_ts": span,
    }


def load_gdelt_buckets(
    db_path: Path,
    *,
    theater: str | None = None,
    start_ts: datetime | None = None,
    end_ts: datetime | None = None,
) -> list[GdeltBucket]:
    """Load strictly PIT-ordered ``GdeltBucket`` rows (ordered ascending by ``available_ts``)."""
    if not db_path.is_file():
        return []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        clauses: list[str] = []
        params: list[str] = []
        if theater is not None:
            clauses.append("theater = ?")
            params.append(theater)
        if start_ts is not None:
            clauses.append("available_ts >= ?")
            params.append(start_ts.astimezone(UTC).isoformat())
        if end_ts is not None:
            clauses.append("available_ts <= ?")
            params.append(end_ts.astimezone(UTC).isoformat())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cols = ",".join(_BUCKET_COLS)
        rows = con.execute(
            f"SELECT {cols} FROM gdelt_15m_buckets {where} ORDER BY available_ts ASC, theater ASC",
            params,
        ).fetchall()
    finally:
        con.close()

    out: list[GdeltBucket] = []
    for r in rows:
        out.append(
            GdeltBucket(
                theater=str(r[0]),
                bucket_utc=datetime.fromisoformat(str(r[1])),
                available_ts=datetime.fromisoformat(str(r[2])),
                ev_cnt=int(r[3]),
                url_cnt=int(r[4]),
                dom_cnt=int(r[5]),
                mentions=int(r[6]),
                goldstein_sum=float(r[7]),
                goldstein_w_sum=float(r[8]),
                goldstein_min=float(r[9]),
                tone_sum=float(r[10]),
                tone_w_sum=float(r[11]),
                tone_min=float(r[12]),
                mat_conf_urls=int(r[13]),
                mat_conf_doms=int(r[14]),
                mat_conf_mentions=int(r[15]),
                kinetic_urls=int(r[16]),
                kinetic_doms=int(r[17]),
                kinetic_mentions=int(r[18]),
                coerce_urls=int(r[19]),
                verb_conf_urls=int(r[20]),
                coop_urls=int(r[21]),
                coop_doms=int(r[22]),
                yield_coop_urls=int(r[23]),
                yield_coop_doms=int(r[24]),
                sup_ev_cnt=int(r[25]),
                sup_url_cnt=int(r[26]),
                sup_dom_cnt=int(r[27]),
                sup_mentions=int(r[28]),
                sup_goldstein_sum=float(r[29]),
                sup_goldstein_w_sum=float(r[30]),
                sup_tone_sum=float(r[31]),
                sup_tone_w_sum=float(r[32]),
                sup_mat_conf_urls=int(r[33]),
                sup_mat_conf_doms=int(r[34]),
                sup_kinetic_urls=int(r[35]),
                sup_kinetic_doms=int(r[36]),
                sup_coerce_urls=int(r[37]),
                sup_coop_urls=int(r[38]),
                sup_yield_coop_urls=int(r[39]),
                sup_yield_coop_doms=int(r[40]),
                core_url_cnt=int(r[41]),
                core_dom_cnt=int(r[42]),
                core_mentions=int(r[43]),
                core_goldstein_sum=float(r[44]),
                core_tone_sum=float(r[45]),
                core_mat_conf_doms=int(r[46]),
                core_kinetic_doms=int(r[47]),
                core_yield_coop_doms=int(r[48]),
            )
        )
    return out


def fetch_latest_gdelt_15m(timeout: float = 10.0) -> list[GdeltBucket]:
    """Fetch & aggregate the latest 15-min GDELT v2 export CSV from ``lastupdate.txt`` (zero BigQuery needed)."""
    req = urllib.request.Request(GDELT_LASTUPDATE_URL, headers={"User-Agent": "MacroSentiment-GDELT/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        manifest = resp.read().decode("utf-8", errors="replace")
    export_url = ""
    for line in manifest.splitlines():
        parts = line.strip().split()
        if len(parts) >= 3 and parts[2].endswith(".export.CSV.zip"):
            export_url = parts[2]
            break
    if not export_url:
        return []
    req_zip = urllib.request.Request(export_url, headers={"User-Agent": "MacroSentiment-GDELT/1.0"})
    with urllib.request.urlopen(req_zip, timeout=timeout) as resp:
        zbytes = resp.read()
    with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
        names = zf.namelist()
        if not names:
            return []
        with zf.open(names[0]) as fh:
            txt = io.TextIOWrapper(fh, encoding="utf-8", errors="replace")
            reader = csv.reader(txt, delimiter="\t")
            return aggregate_gdelt_csv_rows(reader)


def summarize_gdelt_archive(db_path: Path) -> dict[str, object]:
    """Return PIT summary stats (counts and span) without computing return correlations."""
    if not db_path.is_file():
        return {"exists": False}
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        by_theater = dict(
            con.execute("SELECT theater, COUNT(*) FROM gdelt_15m_buckets GROUP BY theater").fetchall()
        )
        span = con.execute("SELECT MIN(available_ts), MAX(available_ts) FROM gdelt_15m_buckets").fetchone()
        windows = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(bytes_billed), 0) FROM gdelt_fetch_windows"
        ).fetchone()
    finally:
        con.close()
    return {
        "exists": True,
        "by_theater": by_theater,
        "min_available_ts": span[0] if span else None,
        "max_available_ts": span[1] if span else None,
        "windows_fetched": int(windows[0]) if windows else 0,
        "bytes_billed": int(windows[1]) if windows else 0,
    }

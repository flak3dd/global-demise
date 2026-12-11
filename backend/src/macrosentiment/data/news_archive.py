"""Point-in-time historical commodity news-wire archive for H3 OOS backtesting.

Collects and persists strictly timestamped historical news headlines from public official and
wire-indexed archives into a local SQLite store (``news_archive.sqlite3``):

1. **Federal Reserve Press Releases** (``federalreserve.gov/json/ne-press.json``, back to 2016):
   official Monetary Policy / FOMC / financial-stability releases with exact ET timestamps.
2. **Google News RSS historical date-range windows** (``after:YYYY-MM-DD before:YYYY-MM-DD``):
   commodity-channel wire headlines (OPEC, EIA inventories, supply disruptions, weather/WASDE
   crops, metals/macro rates, demand/credit shocks) with RFC-2822 UTC ``pubDate`` and publisher.
3. **EIA official RSS** (``press_rss.xml``, ``todayinenergy.xml``) and any captured live-run
   ``news_items`` rows from local SQLite databases.

Every item retains ``publish_ts`` and ``available_ts = max(publish_ts, available_ts)`` and is
replayed causally (``prev_ts < item.available_ts <= bar.ts``) through ``NarrativeClusterTracker``
so H3 sees zero future headlines.
"""

from __future__ import annotations

import email.utils
import hashlib
import json
import sqlite3
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET_XML
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from macrosentiment.data.sentiment_live import classify_commodity_item

ET = ZoneInfo("America/New_York")

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/xml,application/xml,*/*",
}

FED_PRESS_URL = "https://www.federalreserve.gov/json/ne-press.json"
EIA_PRESS_RSS_URL = "https://www.eia.gov/rss/press_rss.xml"
EIA_TIE_RSS_URL = "https://www.eia.gov/rss/todayinenergy.xml"

# Tier-1 primary/institutional publishers whose headlines carry institutional urgency weighting.
_TIER1_PUBLISHERS = (
    "reuters",
    "bloomberg",
    "wall street journal",
    "wsj",
    "financial times",
    "associated press",
    "ap news",
    "cnbc",
    "marketwatch",
    "dow jones",
    "barron",
    "federal reserve",
    "energy information administration",
    "u.s. energy information administration",
    "eia",
    "usda",
    "opec",
    "s&p global",
    "platts",
    "argus",
    "icis",
    "agweb",
    "farm progress",
    "dtn",
)

# Four channel-focused historical wire queries per window (keeps <100/query ceiling well-utilized).
_HISTORICAL_QUERIES: tuple[tuple[str, str], ...] = (
    (
        "energy",
        '(OPEC OR "crude oil" OR "WTI" OR "natural gas" OR "EIA" OR pipeline OR refinery) '
        "(cut OR hike OR outage OR draw OR build OR hurricane OR freeze OR disruption OR sanction)",
    ),
    (
        "metals_macro",
        "(gold OR silver OR copper) "
        '("Fed" OR "rate cut" OR "rate hike" OR inflation OR hawkish OR dovish OR China OR tariff OR strike '
        "OR shortage)",
    ),
    (
        "grains",
        '(corn OR soybeans OR wheat OR WASDE OR USDA) '
        '(drought OR frost OR freeze OR flood OR "export ban" OR "bumper" OR harvest OR "Black Sea")',
    ),
    (
        "macro_credit",
        '("Federal Reserve" OR FOMC OR "rate cut" OR "rate hike" OR recession OR "bank failure" OR "credit") '
        "(oil OR gold OR copper OR commodities OR inflation)",
    ),
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS archived_news (
    item_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    tier1 INTEGER NOT NULL,
    publish_ts TEXT NOT NULL,
    available_ts TEXT NOT NULL,
    headline TEXT NOT NULL,
    url TEXT NOT NULL,
    origin TEXT NOT NULL,
    channel TEXT NOT NULL,
    commodities_json TEXT NOT NULL,
    urgency REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_archived_news_avail ON archived_news(available_ts);

CREATE TABLE IF NOT EXISTS fetch_windows (
    window_key TEXT PRIMARY KEY,
    fetched_ts TEXT NOT NULL,
    items_added INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class ArchivedNewsItem:
    item_id: str
    source: str
    tier1: bool
    publish_ts: datetime
    available_ts: datetime
    headline: str
    url: str = ""
    origin: str = "archive"
    channel: str = "IDIOSYNCRATIC"
    commodities: tuple[str, ...] = ()
    urgency: float = 0.0


def _http_get(url: str, timeout: float = 12.0) -> bytes:
    req = urllib.request.Request(url, headers=_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _parse_iso(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _parse_rss_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    txt = raw.strip()
    try:
        dt = email.utils.parsedate_to_datetime(txt)
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        pass
    try:
        return _parse_iso(txt)
    except ValueError:
        return None


def _parse_fed_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y"):
        try:
            dt = datetime.strptime(raw.strip(), fmt).replace(tzinfo=ET)
            return dt.astimezone(UTC)
        except ValueError:
            continue
    return None


def _is_tier1_source(source_name: str) -> bool:
    low = source_name.strip().lower()
    return any(tok in low for tok in _TIER1_PUBLISHERS)


def _clean_google_title(raw_title: str, source_name: str) -> str:
    txt = raw_title.strip()
    if source_name:
        suffix = f" - {source_name.strip()}"
        if txt.endswith(suffix):
            txt = txt[: -len(suffix)].strip()
    elif " - " in txt:
        head, tail = txt.rsplit(" - ", 1)
        if 2 <= len(tail) <= 45:
            txt = head.strip()
    return txt


def _make_item(
    *,
    source: str,
    tier1: bool,
    publish_ts: datetime,
    available_ts: datetime,
    headline: str,
    url: str,
    origin: str,
) -> ArchivedNewsItem | None:
    scored = classify_commodity_item(headline, source, tier1)
    clean = str(scored["clean"]).strip()
    roots = tuple(scored["commodities"])
    channel = str(scored["channel"])
    urgency = float(scored["urgency"])
    if not clean or not roots or channel == "IDIOSYNCRATIC":
        return None
    # Deterministic item_id scoped by day + source + clean headline prefix so repeated wire pulls deduplicate cleanly.
    day_key = publish_ts.astimezone(UTC).strftime("%Y-%m-%d")
    item_id = hashlib.sha1(f"{day_key}:{source}:{clean[:120]}".encode()).hexdigest()[:16]
    return ArchivedNewsItem(
        item_id=item_id,
        source=source,
        tier1=tier1,
        publish_ts=publish_ts.astimezone(UTC),
        available_ts=max(publish_ts, available_ts).astimezone(UTC),
        headline=clean,
        url=url if url.startswith(("https://", "http://")) else "",
        origin=origin,
        channel=channel,
        commodities=roots,
        urgency=urgency,
    )


def fetch_fed_archive(start_date: date, end_date: date, timeout: float = 15.0) -> list[ArchivedNewsItem]:
    """Fetch Federal Reserve official press releases (back to 2016) in ``[start_date, end_date]``."""
    raw = _http_get(FED_PRESS_URL, timeout=timeout).decode("utf-8-sig", errors="replace")
    arr = json.loads(raw)
    out: list[ArchivedNewsItem] = []
    for row in arr:
        if not isinstance(row, dict):
            continue
        ts = _parse_fed_ts(row.get("d"))
        if ts is None:
            continue
        d = ts.astimezone(ET).date()
        if d < start_date or d > end_date:
            continue
        title = str(row.get("t") or "").strip()
        pt = str(row.get("pt") or "").strip()
        # Augment Fed Monetary Policy titles minimally if needed so FOMC/Fed rate announcements map cleanly.
        if "monetary" in pt.lower() and "fed" not in title.lower() and "fomc" not in title.lower():
            headline = f"Federal Reserve FOMC {title}"
        else:
            headline = title
        link = str(row.get("l") or "").strip()
        url = f"https://www.federalreserve.gov{link}" if link.startswith("/") else link
        item = _make_item(
            source="fed_press",
            tier1=True,
            publish_ts=ts,
            available_ts=ts,
            headline=headline,
            url=url,
            origin="fed_json",
        )
        if item is not None:
            out.append(item)
    return out


def fetch_eia_rss_archive(timeout: float = 12.0) -> list[ArchivedNewsItem]:
    """Fetch currently available EIA Press Releases & Today in Energy RSS items."""
    out: list[ArchivedNewsItem] = []
    for src, url in (("eia_press", EIA_PRESS_RSS_URL), ("eia_tie", EIA_TIE_RSS_URL)):
        try:
            xml_bytes = _http_get(url, timeout=timeout)
            root_el = ET_XML.fromstring(xml_bytes)
        except Exception:
            continue
        for entry in root_el.findall(".//item"):
            title = (entry.findtext("title") or "").strip()
            pub_ts = _parse_rss_ts(entry.findtext("pubDate"))
            link = (entry.findtext("link") or "").strip()
            if not title or pub_ts is None:
                continue
            item = _make_item(
                source=src,
                tier1=True,
                publish_ts=pub_ts,
                available_ts=pub_ts,
                headline=title,
                url=link,
                origin="eia_rss",
            )
            if item is not None:
                out.append(item)
    return out


def fetch_google_news_window(
    query_name: str,
    query: str,
    win_start: date,
    win_end: date,
    timeout: float = 12.0,
) -> list[ArchivedNewsItem]:
    """Fetch up to 100 timestamped articles for a historical ``[win_start, win_end)`` window."""
    full_q = f"{query} after:{win_start.isoformat()} before:{win_end.isoformat()}"
    qs = urllib.parse.urlencode({"q": full_q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    url = f"https://news.google.com/rss/search?{qs}"
    xml_bytes = _http_get(url, timeout=timeout)
    root_el = ET_XML.fromstring(xml_bytes)
    out: list[ArchivedNewsItem] = []
    for entry in root_el.findall(".//item"):
        raw_title = entry.findtext("title") or ""
        pub_ts = _parse_rss_ts(entry.findtext("pubDate"))
        if pub_ts is None:
            continue
        d = pub_ts.date()
        # Enforce strict window bounds (avoid undated/mis-indexed items leaking across dates).
        if d < win_start - timedelta(days=1) or d > win_end + timedelta(days=1):
            continue
        src_el = entry.find("source")
        pub_name = (src_el.text or "").strip() if src_el is not None and src_el.text else ""
        clean_title = _clean_google_title(raw_title, pub_name)
        link = (entry.findtext("link") or "").strip()
        tier1 = _is_tier1_source(pub_name)
        src_label = pub_name.lower().replace(" ", "_")[:32] if pub_name else f"google_{query_name}"
        item = _make_item(
            source=src_label,
            tier1=tier1,
            publish_ts=pub_ts,
            available_ts=pub_ts,
            headline=clean_title,
            url=link,
            origin=f"google_rss:{query_name}",
        )
        if item is not None:
            out.append(item)
    return out


def import_local_db_news(db_paths: Sequence[Path]) -> list[ArchivedNewsItem]:
    """Harvest previously captured live wire items from local engine SQLite ``news_items`` tables."""
    out: list[ArchivedNewsItem] = []
    for db_path in db_paths:
        if not db_path.is_file():
            continue
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            rows = con.execute(
                "SELECT source, publish_ts, available_ts, headline, data FROM news_items"
            ).fetchall()
            con.close()
        except sqlite3.Error:
            continue
        for source, pub_raw, avail_raw, headline, data_json in rows:
            try:
                pub_ts = _parse_iso(str(pub_raw))
                avail_ts = _parse_iso(str(avail_raw)) if avail_raw else pub_ts
                extra = json.loads(data_json) if data_json else {}
            except (ValueError, json.JSONDecodeError):
                continue
            tier1 = bool(extra.get("tier1", _is_tier1_source(str(source))))
            url = str(extra.get("url") or "")
            item = _make_item(
                source=str(source),
                tier1=tier1,
                publish_ts=pub_ts,
                available_ts=avail_ts,
                headline=str(headline),
                url=url,
                origin=f"local_db:{db_path.name}",
            )
            if item is not None:
                out.append(item)
    return out


def _open_archive(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.executescript(_SCHEMA)
    return con


def _upsert_items(con: sqlite3.Connection, items: Iterable[ArchivedNewsItem]) -> int:
    rows = [
        (
            it.item_id,
            it.source,
            1 if it.tier1 else 0,
            it.publish_ts.isoformat(),
            it.available_ts.isoformat(),
            it.headline,
            it.url,
            it.origin,
            it.channel,
            json.dumps(list(it.commodities)),
            float(it.urgency),
        )
        for it in items
    ]
    if not rows:
        return 0
    before = con.total_changes
    con.executemany(
        "INSERT OR IGNORE INTO archived_news "
        "(item_id, source, tier1, publish_ts, available_ts, headline, url, origin, channel, commodities_json, urgency) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    return con.total_changes - before


def load_archived_news(
    db_path: Path,
    *,
    start_ts: datetime | None = None,
    end_ts: datetime | None = None,
) -> list[ArchivedNewsItem]:
    """Load chronologically ordered PIT archived news items from ``db_path``."""
    if not db_path.is_file():
        return []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        clauses: list[str] = []
        params: list[str] = []
        if start_ts is not None:
            clauses.append("available_ts >= ?")
            params.append(start_ts.astimezone(UTC).isoformat())
        if end_ts is not None:
            clauses.append("available_ts <= ?")
            params.append(end_ts.astimezone(UTC).isoformat())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = con.execute(
            f"SELECT item_id, source, tier1, publish_ts, available_ts, headline, url, origin, channel, "
            f"commodities_json, urgency FROM archived_news {where} ORDER BY available_ts ASC, item_id ASC",
            params,
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()

    out: list[ArchivedNewsItem] = []
    for row in rows:
        try:
            comms = tuple(str(r) for r in json.loads(row[9]))
        except json.JSONDecodeError:
            comms = ()
        out.append(
            ArchivedNewsItem(
                item_id=str(row[0]),
                source=str(row[1]),
                tier1=bool(row[2]),
                publish_ts=_parse_iso(str(row[3])),
                available_ts=_parse_iso(str(row[4])),
                headline=str(row[5]),
                url=str(row[6]),
                origin=str(row[7]),
                channel=str(row[8]),
                commodities=comms,
                urgency=float(row[10]),
            )
        )
    return out


def _build_windows(start_date: date, end_date: date, step_days: int = 14) -> list[tuple[date, date]]:
    windows: list[tuple[date, date]] = []
    cur = start_date
    while cur < end_date:
        nxt = min(end_date, cur + timedelta(days=step_days))
        windows.append((cur, nxt))
        cur = nxt
    return windows


def fetch_historical_news_archive(
    db_path: Path,
    start_date: date,
    end_date: date,
    *,
    refresh: bool = False,
    local_dbs: Sequence[Path] = (),
    step_days: int = 14,
    max_workers: int = 6,
) -> list[ArchivedNewsItem]:
    """Populate/update ``db_path`` with PIT historical news across ``[start_date, end_date]`` and return items."""
    con = _open_archive(db_path)
    try:
        done_keys = set()
        if not refresh:
            done_keys = {r[0] for r in con.execute("SELECT window_key FROM fetch_windows").fetchall()}

        # 1. Local DB captured live wires
        if local_dbs:
            added = _upsert_items(con, import_local_db_news(local_dbs))
            con.commit()
            _ = added

        # 2. Federal Reserve JSON archive (single fast request covering 2016 -> present)
        fed_key = f"fed:{start_date.isoformat()}:{end_date.isoformat()}"
        if fed_key not in done_keys:
            try:
                fed_items = fetch_fed_archive(start_date, end_date)
                n_add = _upsert_items(con, fed_items)
                con.execute(
                    "INSERT OR REPLACE INTO fetch_windows (window_key, fetched_ts, items_added) VALUES (?, ?, ?)",
                    (fed_key, datetime.now(UTC).isoformat(), n_add),
                )
                con.commit()
            except Exception:
                pass

        # 3. EIA current RSS
        eia_key = f"eia:{date.today().isoformat()}"
        if eia_key not in done_keys:
            eia_items = fetch_eia_rss_archive()
            n_add = _upsert_items(con, eia_items)
            con.execute(
                "INSERT OR REPLACE INTO fetch_windows (window_key, fetched_ts, items_added) VALUES (?, ?, ?)",
                (eia_key, datetime.now(UTC).isoformat(), n_add),
            )
            con.commit()

        # 4. Google News RSS date-window crawl across commodity channels
        windows = _build_windows(start_date, end_date, step_days=step_days)
        pending: list[tuple[str, str, str, date, date]] = []
        for ws, we in windows:
            for qname, qtext in _HISTORICAL_QUERIES:
                wkey = f"gnews:{qname}:{ws.isoformat()}:{we.isoformat()}"
                if wkey not in done_keys:
                    pending.append((wkey, qname, qtext, ws, we))

        if pending:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = {
                    pool.submit(fetch_google_news_window, qname, qtext, ws, we): wkey
                    for wkey, qname, qtext, ws, we in pending
                }
                for fut in as_completed(futs):
                    wkey = futs[fut]
                    try:
                        items = fut.result()
                        n_add = _upsert_items(con, items)
                        con.execute(
                            "INSERT OR REPLACE INTO fetch_windows (window_key, fetched_ts, items_added) "
                            "VALUES (?, ?, ?)",
                            (wkey, datetime.now(UTC).isoformat(), n_add),
                        )
                        con.commit()
                    except Exception:
                        # Transient failure: pause briefly and leave window unmarked so a retry picks it up.
                        time.sleep(0.1)
    finally:
        con.close()

    return load_archived_news(
        db_path,
        start_ts=datetime.combine(start_date, datetime.min.time(), tzinfo=UTC),
        end_ts=datetime.combine(end_date + timedelta(days=1), datetime.max.time(), tzinfo=UTC),
    )


def summarize_archive(db_path: Path) -> dict[str, object]:
    """Return counts by channel, tier1, and date span for ``db_path``."""
    items = load_archived_news(db_path)
    if not items:
        return {"total": 0, "tier1": 0, "start": None, "end": None, "by_channel": {}, "by_root": {}}
    by_channel: dict[str, int] = {}
    by_root: dict[str, int] = {}
    for it in items:
        by_channel[it.channel] = by_channel.get(it.channel, 0) + 1
        for r in it.commodities:
            by_root[r] = by_root.get(r, 0) + 1
    return {
        "total": len(items),
        "tier1": sum(1 for it in items if it.tier1),
        "urgency_ge_60": sum(1 for it in items if it.urgency >= 0.60),
        "start": items[0].available_ts.isoformat(),
        "end": items[-1].available_ts.isoformat(),
        "by_channel": dict(sorted(by_channel.items(), key=lambda kv: -kv[1])),
        "by_root": dict(sorted(by_root.items(), key=lambda kv: -kv[1])),
    }

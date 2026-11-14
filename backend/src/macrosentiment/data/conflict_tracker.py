"""CFR Global Conflict Tracker ingestion + conflict→commodity analysis (GROK World, v1).

Source: https://www.cfr.org/global-conflict-tracker (robots.txt allows these paths). The content is
copyrighted: we keep structured fields, headlines, short bullet text and links only, and always link
back to the CFR page. Polling is polite: at most every ``POLL_INTERVAL_S`` (6h), one request per page,
``REQUEST_SPACING_S`` between requests, an identifying User-Agent, and ETag / If-Modified-Since.

Conflict data reaches trading only through ``core/conflict_channel.py`` (a capped, point-in-time
addition to fear F; switch: ``conflict_trading_enabled``). :meth:`ConflictTracker.channel_history`
supplies its observations with their ``available_ts``. The weights here are illustrative and have not
been validated out of sample (spec §8.4, §10).

Fail-safe: any fetch/parse failure keeps the last good data, marks it stale, and never raises into
the engine.
"""

from __future__ import annotations

import contextlib
import html as _html
import json
import logging
import math
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from macrosentiment.core.commodity import SPECS
from macrosentiment.data.sentiment_live import _NATION_ALIASES, _NATION_COMMODITY_EXPOSURE
from macrosentiment.sqlite_util import connect, retry_locked

log = logging.getLogger(__name__)

CONFLICT_MODEL_VERSION = "grok-world.v1"  # bump on any change to the tables / formulas below
BASE_URL = "https://www.cfr.org"
INDEX_URL = f"{BASE_URL}/global-conflict-tracker"
CONFLICT_URL = f"{BASE_URL}/global-conflict-tracker/conflict/{{slug}}"
USER_AGENT = (
    "MacroSentiment-ConflictTracker/1.0 (paper-trading research console; polls <= every 6h; "
    "+https://www.cfr.org/global-conflict-tracker attribution shown in UI)"
)
POLL_INTERVAL_S = 6 * 3600.0
REQUEST_SPACING_S = 2.0
HTTP_TIMEOUT_S = 12.0
MAX_BYTES = 4_000_000
MAX_NEWS_PER_CONFLICT = 6
MAX_BULLET_CHARS = 320

# ---- Static tables (ILLUSTRATIVE, versioned with CONFLICT_MODEL_VERSION) ----------------------

# Fallback centroids (lat, lon) if CFR's own location field is missing. CFR's value wins when present.
CENTROIDS: dict[str, tuple[float, float]] = {
    "violent-instability-northern-triangle": (14.6, -88.5),
    "instability-haiti": (18.9, -72.3),
    "power-struggle-sudan": (15.6, 30.2),
    "violent-extremism-sahel": (15.0, 0.5),
    "confrontation-over-taiwan": (23.7, 121.0),
    "conflict-ethiopia": (9.1, 40.5),
    "confrontation-between-united-states-and-iran": (32.4, 53.7),
    "instability-venezuela": (7.0, -66.6),
    "war-yemen": (15.9, 43.8),
    "conflict-between-india-and-pakistan": (33.5, 75.0),
    "civil-war-libya": (27.0, 17.2),
    "al-shabab-somalia": (5.2, 46.2),
    "israeli-palestinian-conflict": (31.7, 34.9),
    "criminal-violence-mexico": (23.6, -102.5),
    "conflict-between-turkey-and-armed-kurdish-groups": (37.5, 41.0),
    "political-instability-iraq": (33.2, 43.7),
    "nagorno-karabakh-conflict": (40.1, 46.9),
    "civil-war-south-sudan": (7.0, 30.0),
    "conflict-ukraine": (48.4, 33.0),
    "north-korea-crisis": (40.3, 127.5),
    "rohingya-crisis-myanmar": (21.9, 95.9),
    "territorial-disputes-south-china-sea": (12.0, 114.0),
    "violence-democratic-republic-congo": (-1.5, 28.5),
    "violence-central-african-republic": (6.6, 20.9),
    "political-instability-lebanon": (33.9, 35.8),
    "conflict-syria": (35.0, 38.5),
    "war-afghanistan": (33.9, 67.7),
}


@dataclass(frozen=True)
class ExposureRule:
    """Conflict → commodity exposure.

    ``nations`` reuse GROK G1's ``_NATION_COMMODITY_EXPOSURE`` (weights *and* supply/demand side) so the
    two layers never disagree; ``extra`` only adds roots G1 does not cover for that conflict (e.g. gold's
    haven leg, DRC copper). ``actors`` is the headline regex used to match live-wire items.
    """

    nations: tuple[str, ...] = ()
    extra: dict[str, float] = field(default_factory=dict)
    extra_side: int = 1  # +1 supply/haven (escalation → price up), -1 demand (escalation → price down)
    actors: str = ""


_HAVEN = {"GC": 0.3}
EXPOSURE_RULES: dict[str, ExposureRule] = {
    "war-yemen": ExposureRule(
        ("GULF_OPEC",), {"NG": 0.3}, 1, r"houthis?|yemen\w*|red\s+sea|sanaa|aden|bab\s?el[- ]mandeb"
    ),
    "confrontation-between-united-states-and-iran": ExposureRule(
        ("IR",), dict(_HAVEN), 1, r"iran\w*|tehran|khamenei|hormuz|irgc"
    ),
    "conflict-ukraine": ExposureRule(
        ("RU", "BLACK_SEA"), {}, 1, r"ukrain\w*|kyiv|kiev|zelensk\w*|russia\w*|kremlin|putin|black\s+sea|odesa|donbas"
    ),
    "confrontation-over-taiwan": ExposureRule(("TW",), {"ZS": 0.4}, -1, r"taiwan\w*|taipei|pla\b|cross-strait"),
    "territorial-disputes-south-china-sea": ExposureRule(
        (), {"HG": 0.5, "ZS": 0.3, "CL": 0.3}, -1, r"south\s+china\s+sea|spratly|scarborough|paracel|philippine\w*"
    ),
    "civil-war-libya": ExposureRule(("VE_NG_LY",), {}, 1, r"libya\w*|tripoli|benghazi|haftar"),
    "instability-venezuela": ExposureRule(("VE_NG_LY",), {}, 1, r"venezuela\w*|maduro|caracas|pdvsa"),
    "political-instability-iraq": ExposureRule(("GULF_OPEC",), {}, 1, r"iraq\w*|baghdad|kurdistan|basra"),
    "violence-democratic-republic-congo": ExposureRule(
        (), {"HG": 0.5, "GC": 0.3}, 1, r"congo\w*|drc\b|kinshasa|goma|m23"
    ),
    "power-struggle-sudan": ExposureRule((), {"GC": 0.3}, 1, r"sudan\w*|khartoum|darfur|rsf\b|el[- ]fasher"),
    "violent-extremism-sahel": ExposureRule((), {"GC": 0.3}, 1, r"sahel|mali\b|malian|burkina|niger\b|nigerien"),
    "israeli-palestinian-conflict": ExposureRule(
        (), {"CL": 0.4, "GC": 0.3}, 1, r"israel\w*|gaza|hamas|west\s+bank|netanyahu"
    ),
    "political-instability-lebanon": ExposureRule((), {"CL": 0.4, "GC": 0.3}, 1, r"lebanon|lebanese|hezbollah|beirut"),
    "conflict-syria": ExposureRule((), {"CL": 0.4, "GC": 0.3}, 1, r"syria\w*|damascus|aleppo"),
    "conflict-between-india-and-pakistan": ExposureRule(
        (), {"GC": 0.2, "ZW": 0.2}, 1, r"kashmir|india\b.*pakistan|pakistan\b.*india"
    ),
    "north-korea-crisis": ExposureRule((), {"GC": 0.2}, 1, r"north\s+korea\w*|pyongyang|kim\s+jong"),
    "nagorno-karabakh-conflict": ExposureRule((), {"CL": 0.15}, 1, r"armenia\w*|azerbaijan\w*|karabakh|baku"),
    "conflict-between-turkey-and-armed-kurdish-groups": ExposureRule((), {"CL": 0.15}, 1, r"pkk|kurdish|turkey.*kurd"),
    "conflict-ethiopia": ExposureRule((), {}, 1, r"ethiopia\w*|tigray|amhara|addis\s+ababa"),
    "al-shabab-somalia": ExposureRule((), {}, 1, r"somalia\w*|al[- ]shabaa?b|mogadishu"),
    "civil-war-south-sudan": ExposureRule((), {"CL": 0.1}, 1, r"south\s+sudan\w*|juba\b"),
    "rohingya-crisis-myanmar": ExposureRule((), {}, 1, r"myanmar|burma|rohingya|junta"),
    "violent-instability-northern-triangle": ExposureRule((), {}, 1, r"honduras|guatemala|el\s+salvador"),
    "instability-haiti": ExposureRule((), {}, 1, r"haiti\w*|port-au-prince"),
    "criminal-violence-mexico": ExposureRule((), {}, 1, r"cartel|sinaloa|mexic\w*\s+(?:violence|cartel)"),
    "violence-central-african-republic": ExposureRule((), {}, 1, r"central\s+african\s+republic|bangui"),
    "war-afghanistan": ExposureRule((), {}, 1, r"afghan\w*|taliban|kabul"),
}

STATUS_WEIGHT = {"worsening": 1.0, "developing": 0.75, "unchanging": 0.5, "improving": 0.25}
IMPACT_WEIGHT = {"critical": 1.0, "high": 1.0, "medium": 0.65, "low": 0.35}


def exposure_for(slug: str) -> tuple[dict[str, float], dict[str, int]]:
    """Per-root exposure weight in [0, 1] and side (+1 supply/haven, -1 demand) for a conflict."""
    rule = EXPOSURE_RULES.get(slug, ExposureRule())
    weights: dict[str, float] = {}
    side: dict[str, int] = {}
    for nation in rule.nations:
        if nation not in _NATION_COMMODITY_EXPOSURE:
            continue
        n_side, exp = _NATION_COMMODITY_EXPOSURE[nation]
        for root, w in exp.items():
            if root in SPECS and w > weights.get(root, 0.0):
                weights[root] = w
                side[root] = 1 if n_side == "supply" else -1
    for root, w in rule.extra.items():
        if root in SPECS and root not in weights:
            weights[root] = w
            side[root] = 1 if root == "GC" else rule.extra_side
    return weights, side


def actor_regex(slug: str) -> re.Pattern[str] | None:
    rule = EXPOSURE_RULES.get(slug)
    parts: list[str] = []
    if rule and rule.actors:
        parts.append(rule.actors)
    if rule:
        # Reuse G1 nation aliases for principal actors (broad regional groups are left to ``actors``).
        parts.extend(
            _NATION_ALIASES[n].pattern
            for n in rule.nations
            if n in _NATION_ALIASES and n not in ("GULF_OPEC", "VE_NG_LY")
        )
    if not parts:
        return None
    return re.compile(r"\b(?:" + "|".join(parts) + r")\b", re.IGNORECASE)


# ---- Data model ---------------------------------------------------------------------------------


@dataclass
class ConflictNews:
    date: str  # ISO-8601 UTC
    title: str
    bullets: list[str]
    source_names: list[str]
    source_urls: list[str]
    url: str  # CFR archive/alerts page for this conflict


@dataclass
class Conflict:
    slug: str
    name: str
    url: str
    region: str = ""
    types: list[str] = field(default_factory=list)
    us_impact: str = ""
    status: str = ""
    overview_snippet: str = ""
    date_modified: str | None = None
    lat: float | None = None
    lon: float | None = None
    latest_news: list[ConflictNews] = field(default_factory=list)
    fetched_ts: str | None = None
    stale: bool = False

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Conflict:
        news = [ConflictNews(**n) for n in d.get("latest_news", [])]
        base = {k: v for k, v in d.items() if k != "latest_news" and k in Conflict.__dataclass_fields__}
        return Conflict(**base, latest_news=news)


# ---- Parsing ------------------------------------------------------------------------------------

_LDJSON_RE = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S | re.I)
_NEXT_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', re.S)
_CONFLICT_OBJ_RE = re.compile(r'\{"id":\d+,"slug":"([a-z0-9-]+)","title":\{"rendered"')
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_SLUG_RE = re.compile(r"/global-conflict-tracker/conflict/([a-z0-9-]+)")


def _text(fragment: str, limit: int = 2000) -> str:
    t = _WS_RE.sub(" ", _html.unescape(_TAG_RE.sub(" ", fragment))).strip()
    t = re.sub(r"\s+([.,;:)])", r"\1", t).replace("( ", "(")
    return t[:limit]


def _ld_blocks(page: str) -> list[Any]:
    out: list[Any] = []
    for raw in _LDJSON_RE.findall(page):
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return out


def _rsc_text(page: str) -> str:
    chunks: list[str] = []
    for raw in _NEXT_PUSH_RE.findall(page):
        try:
            chunks.append(json.loads(f'"{raw}"'))
        except ValueError:
            continue
    return "".join(chunks)


def _snippet(text: str, n: int = 2) -> str:
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    return " ".join(sentences[:n])[:420]


def parse_index(page: str) -> list[dict[str, Any]]:
    """Index page → list of conflict dicts (slug, name, url, region, lat, lon, status, us_impact, types, overview)."""
    items: list[dict[str, Any]] = []
    for block in _ld_blocks(page):
        lst = block.get("mainEntity") if isinstance(block, dict) else None
        if isinstance(block, dict) and block.get("@type") == "ItemList":
            lst = block
        if isinstance(lst, dict) and lst.get("@type") == "ItemList":
            for el in lst.get("itemListElement", []):
                url = str(el.get("url", ""))
                m = _SLUG_RE.search(url)
                if m:
                    items.append({"slug": m.group(1), "name": _text(str(el.get("name", ""))), "url": url})
    if not items:
        raise ValueError("no ItemList of conflicts found in index page")

    # Rich per-conflict fields from the embedded RSC payload (best-effort).
    rich: dict[str, dict[str, Any]] = {}
    dec = json.JSONDecoder()
    for text in (_rsc_text(page), page):
        for m in _CONFLICT_OBJ_RE.finditer(text):
            slug = m.group(1)
            if slug in rich:
                continue
            try:
                obj, _ = dec.raw_decode(text, m.start())
            except ValueError:
                continue
            if isinstance(obj, dict) and "conflict_status" in obj:
                rich[slug] = obj
        if rich:
            break

    for it in items:
        o = rich.get(it["slug"], {})
        loc = o.get("location") or {}
        lat, lon = loc.get("lat"), loc.get("lng")
        if not isinstance(lat, int | float) or not isinstance(lon, int | float):
            lat, lon = CENTROIDS.get(it["slug"], (None, None))
        it.update(
            region=_text(str((o.get("region") or {}).get("name", ""))),
            lat=lat,
            lon=lon,
            status=_text(str((o.get("conflict_status") or {}).get("name", ""))),
            us_impact=_text(str((o.get("impact_on_us_interests") or {}).get("name", ""))),
            types=[_text(str(t.get("name", ""))) for t in (o.get("conflict_types") or []) if isinstance(t, dict)],
            overview_snippet=_snippet(_text(str(o.get("description", "")))),
        )
    return items


def _dl_value(page: str, label: str) -> list[str]:
    m = re.search(r"<dt[^>]*>\s*" + re.escape(label) + r"\s*</dt>\s*<dd[^>]*>(.*?)</dd>", page, re.S | re.I)
    if not m:
        return []
    inner = m.group(1)
    parts = re.findall(r"<(?:div|span|li)[^>]*>(.*?)</(?:div|span|li)>", inner, re.S)
    vals = [_text(p) for p in parts if _text(p)] or [_text(inner)]
    return [v for v in vals if v]


def parse_conflict_page(page: str, slug: str) -> dict[str, Any]:
    """Conflict page → dict(types, us_impact, status, overview_snippet, date_modified, name, latest_news)."""
    out: dict[str, Any] = {}
    for block in _ld_blocks(page):
        if isinstance(block, dict) and block.get("@type") == "NewsArticle":
            out["name"] = _text(str(block.get("headline", "")))
            out["overview_snippet"] = _snippet(_text(str(block.get("description", ""))))
            out["date_modified"] = block.get("dateModified")
    types = _dl_value(page, "TYPE")
    if types:
        out["types"] = types
    impact = _dl_value(page, "IMPACT ON U.S.")
    if impact:
        out["us_impact"] = impact[0]
    status = _dl_value(page, "STATUS")
    if status:
        out["status"] = status[0]

    news: list[ConflictNews] = []
    start = page.find('data-section="latest-news"')
    if start >= 0:
        end_candidates = [
            i for i in (page.find('id="chapter-background"', start), page.find("</section>", start)) if i > 0
        ]
        seg = page[start : min(end_candidates) if end_candidates else start + 200_000]
        alerts = f"{CONFLICT_URL.format(slug=slug)}/alerts"
        for art in re.findall(r"<article[^>]*>(.*?)</article>", seg, re.S):
            h3 = re.search(r"<h3[^>]*>(.*?)</h3>", art, re.S)
            tm = re.search(r'<time[^>]*dateTime="([^"]+)"', art, re.S | re.I)
            bullets: list[str] = []
            pairs: dict[str, str] = {}
            for li in re.findall(r"<li[^>]*>(.*?)</li>", art, re.S):
                links = re.findall(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', li, re.S)
                # Bullet text without the trailing "(Source)" anchor; the link is kept separately.
                txt = _text(re.sub(r"\(?\s*<a[^>]*>.*?</a>\s*\)?", " ", li, flags=re.S), MAX_BULLET_CHARS)
                if txt:
                    bullets.append(txt)
                for href, label in links:
                    lab = _text(label).strip("() ")
                    url = _html.unescape(href)
                    if url.startswith(("https://", "http://")) and lab and url not in pairs:
                        pairs[url] = lab
            urls, names = list(pairs), list(pairs.values())
            if not h3:
                continue
            news.append(
                ConflictNews(
                    date=tm.group(1) if tm else "",
                    title=_text(h3.group(1), 200),
                    bullets=bullets[:4],
                    source_names=names,  # aligned 1:1 with source_urls
                    source_urls=urls,
                    url=alerts,
                )
            )
            if len(news) >= MAX_NEWS_PER_CONFLICT:
                break
    out["latest_news"] = news
    if not (out.get("status") or news or out.get("overview_snippet")):
        raise ValueError(f"conflict page {slug}: no recognisable fields")
    return out


# ---- Scoring (illustrative) ---------------------------------------------------------------------


def _parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def severity(c: Conflict, now: datetime) -> dict[str, float]:
    """0–100 severity = 45% status + 30% U.S. impact + 25% news activity (7-day count & recency)."""
    s = STATUS_WEIGHT.get(c.status.lower(), 0.5)
    i = IMPACT_WEIGHT.get(c.us_impact.lower(), 0.5)
    dates = [d for d in (_parse_ts(n.date) for n in c.latest_news) if d]
    n7 = sum(1 for d in dates if now - d <= timedelta(days=7))
    latest_days = min(((now - d).total_seconds() / 86400 for d in dates), default=60.0)
    activity = 0.5 * min(1.0, n7 / 5.0) + 0.5 * math.exp(-max(0.0, latest_days) / 7.0)
    score = 100.0 * (0.45 * s + 0.30 * i + 0.25 * activity)
    return {"severity": round(score, 1), "status_w": s, "impact_w": i, "activity": round(activity, 3), "news_7d": n7}


def world_stability(severities: list[float]) -> float:
    """100 = calm world. Blend of the hottest five and the overall mean (illustrative)."""
    if not severities:
        return 100.0
    top = sorted(severities, reverse=True)[:5]
    inst = 0.6 * (sum(top) / len(top)) + 0.4 * (sum(severities) / len(severities))
    return round(max(0.0, 100.0 - inst), 1)


PRESSURE_FLOOR = 40.0  # severities at/below this (quiet, low-impact files) add no pressure
PRESSURE_GAIN = 0.5  # one maximal conflict at full exposure → 0.5 pressure; several compound towards 1


def pressure_strength(sev: float) -> float:
    """Severity (0–100) → 0–1 strength above the quiet floor."""
    return max(0.0, min(1.0, (sev - PRESSURE_FLOOR) / (100.0 - PRESSURE_FLOOR)))


def conflict_pressure(conflicts: list[tuple[float, dict[str, float]]]) -> dict[str, float]:
    """Per-root pressure in [0, 1]: 1 − Π(1 − gain · strength(severity) · exposure)."""
    acc: dict[str, float] = {}
    for sev, exp in conflicts:
        k = PRESSURE_GAIN * pressure_strength(sev)
        for root, w in exp.items():
            acc[root] = 1.0 - (1.0 - acc.get(root, 0.0)) * (1.0 - k * w)
    return {r: round(v, 3) for r, v in acc.items()}


# ---- HTTP + cache -------------------------------------------------------------------------------

Fetcher = Callable[[str, dict[str, str]], tuple[int, bytes, dict[str, str]]]


def http_fetch(url: str, extra_headers: dict[str, str]) -> tuple[int, bytes, dict[str, str]]:
    """Polite conditional GET → (status, body, headers). 304 returns an empty body."""
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml", **extra_headers}
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            body = resp.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise ValueError("response too large")
            return resp.status, body, {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return 304, b"", {k.lower(): v for k, v in (e.headers or {}).items()}
        raise


_SCHEMA = """
CREATE TABLE IF NOT EXISTS conflict_http_cache (
    url TEXT PRIMARY KEY, etag TEXT, last_modified TEXT, fetched_ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conflict_current (
    slug TEXT PRIMARY KEY, data TEXT NOT NULL, fetched_ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conflict_snapshots (
    snap_date TEXT NOT NULL, slug TEXT NOT NULL, available_ts TEXT NOT NULL,
    status TEXT NOT NULL, us_impact TEXT NOT NULL, severity REAL NOT NULL,
    model_version TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (snap_date, slug)
);
CREATE TABLE IF NOT EXISTS conflict_status_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, available_ts TEXT NOT NULL, slug TEXT NOT NULL,
    name TEXT NOT NULL, old_status TEXT NOT NULL, new_status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conflict_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class ConflictTracker:
    """Owns the CFR cache. ``refresh()`` is blocking (run it in a thread); readers are lock-protected."""

    def __init__(
        self,
        db_path: Path,
        fetcher: Fetcher | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        poll_interval_s: float = POLL_INTERVAL_S,
        spacing_s: float = REQUEST_SPACING_S,
    ) -> None:
        self._db = connect(db_path)
        retry_locked(lambda: self._db.executescript(_SCHEMA))
        self._stop = threading.Event()
        self._fetch = fetcher or http_fetch
        self._sleep = sleep
        self._clock = clock
        self.poll_interval_s = poll_interval_s
        self.spacing_s = spacing_s
        self._lock = threading.RLock()
        self.conflicts: dict[str, Conflict] = {}
        self.order: list[str] = []
        self.version = 0
        self.health = "not fetched yet"
        self.last_refresh: datetime | None = None
        self.last_success: datetime | None = None
        self._load()

    # -- persistence
    def _meta(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM conflict_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def _set_meta(self, key: str, value: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO conflict_meta (key, value) VALUES (?,?)", (key, value))

    def _load(self) -> None:
        try:
            rows = self._db.execute("SELECT slug, data FROM conflict_current").fetchall()
            for slug, data in rows:
                self.conflicts[slug] = Conflict.from_dict(json.loads(data))
            order = self._meta("order")
            self.order = [s for s in json.loads(order) if s in self.conflicts] if order else sorted(self.conflicts)
            ls = self._meta("last_success")
            self.last_success = _parse_ts(ls)
            self.last_refresh = self.last_success
            if self.conflicts:
                self.version = 1
                self.health = f"cached ({len(self.conflicts)})"
        except Exception:  # pragma: no cover - corrupt cache must never break the engine
            log.exception("conflict cache load failed")

    def _conditional(self, url: str) -> dict[str, str]:
        row = self._db.execute("SELECT etag, last_modified FROM conflict_http_cache WHERE url=?", (url,)).fetchone()
        h: dict[str, str] = {}
        if row and row[0]:
            h["If-None-Match"] = row[0]
        if row and row[1]:
            h["If-Modified-Since"] = row[1]
        return h

    def _remember(self, url: str, headers: dict[str, str], now: datetime) -> None:
        # Committed immediately: holding a write transaction across a ~1 minute polite crawl locked out
        # every other writer of this file (the outlook log, a second app process).
        def _w() -> None:
            with self._lock:
                self._db.execute(
                    "INSERT OR REPLACE INTO conflict_http_cache (url, etag, last_modified, fetched_ts) "
                    "VALUES (?,?,?,?)",
                    (url, headers.get("etag"), headers.get("last-modified"), now.isoformat()),
                )
                self._db.commit()

        retry_locked(_w)

    def _get(self, url: str, now: datetime, have_cached: bool) -> str | None:
        """Returns page text, or None when the server says 304 Not Modified (and we have a cached parse)."""
        cond = self._conditional(url) if have_cached else {}
        status, body, headers = self._fetch(url, cond)
        if status == 304:
            return None
        if status != 200:
            raise ValueError(f"HTTP {status}")
        self._remember(url, headers, now)
        return body.decode("utf-8", errors="replace")

    # -- refresh
    def due(self) -> bool:
        return self.last_refresh is None or (self._clock() - self.last_refresh).total_seconds() >= self.poll_interval_s

    def refresh(self, force: bool = False) -> bool:
        """Fetch index + each conflict page politely. Never raises. Returns True when data changed."""
        if not force and not self.due():
            return False
        now = self._clock()
        self.last_refresh = now
        try:
            return self._refresh(now)
        except _Aborted:
            return False
        except Exception as exc:
            log.warning("conflict tracker refresh failed: %s", exc)
            with self._lock:
                for c in self.conflicts.values():
                    c.stale = True
                self.health = f"degraded: {type(exc).__name__} (showing last good data)"
            return False

    def _refresh(self, now: datetime) -> bool:
        index_text = self._get(INDEX_URL, now, have_cached=bool(self.conflicts))
        if index_text is None:
            base_items = [
                {
                    k: getattr(self.conflicts[s], k)
                    for k in (
                        "slug",
                        "name",
                        "url",
                        "region",
                        "lat",
                        "lon",
                        "status",
                        "us_impact",
                        "types",
                        "overview_snippet",
                    )
                }
                for s in self.order
            ]
        else:
            base_items = parse_index(index_text)
        failures = 0
        updated: dict[str, Conflict] = {}
        for it in base_items:
            slug = it["slug"]
            prev = self.conflicts.get(slug)
            if self._stop.is_set():
                raise _Aborted("tracker closing")
            self._sleep(self.spacing_s)
            c = Conflict(
                **{
                    k: it.get(k)
                    for k in (
                        "slug",
                        "name",
                        "url",
                        "region",
                        "lat",
                        "lon",
                        "status",
                        "us_impact",
                        "types",
                        "overview_snippet",
                    )
                }
            )
            c.types = list(c.types or [])
            c.name = c.name or (prev.name if prev else slug)
            try:
                page = self._get(CONFLICT_URL.format(slug=slug), now, have_cached=prev is not None)
                if page is None and prev is not None:
                    c.latest_news, c.date_modified = prev.latest_news, prev.date_modified
                    c.status, c.us_impact = c.status or prev.status, c.us_impact or prev.us_impact
                    c.types = c.types or prev.types
                    c.fetched_ts = prev.fetched_ts
                elif page is not None:
                    d = parse_conflict_page(page, slug)
                    c.latest_news = d["latest_news"]
                    c.date_modified = d.get("date_modified")
                    c.status = d.get("status") or c.status
                    c.us_impact = d.get("us_impact") or c.us_impact
                    c.types = d.get("types") or c.types
                    c.overview_snippet = d.get("overview_snippet") or c.overview_snippet
                    c.fetched_ts = now.isoformat()
            except Exception as exc:
                failures += 1
                log.info("conflict page %s failed: %s", slug, exc)
                if prev is not None:
                    c.latest_news, c.date_modified, c.fetched_ts = prev.latest_news, prev.date_modified, prev.fetched_ts
                    c.status, c.us_impact = c.status or prev.status, c.us_impact or prev.us_impact
                c.stale = True
            updated[slug] = c

        if self._stop.is_set():
            return False
        retry_locked(lambda: self._persist(updated, now, failures))
        return True

    def _persist(self, updated: dict[str, Conflict], now: datetime, failures: int) -> None:
        with self._lock:
            try:
                self._write(updated, now)
            except Exception:
                self._db.rollback()
                raise
            self.conflicts = updated
            self.order = list(updated)
            self.last_success = now
            self.version += 1
            self.health = (
                f"ok ({len(updated)})" if failures == 0 else f"partial ({len(updated) - failures}/{len(updated)} pages)"
            )

    def _write(self, updated: dict[str, Conflict], now: datetime) -> None:
        for slug, c in updated.items():
            prev = self.conflicts.get(slug)
            if prev and prev.status and c.status and prev.status.lower() != c.status.lower():
                self._db.execute(
                    "INSERT INTO conflict_status_changes (available_ts, slug, name, old_status, new_status) "
                    "VALUES (?,?,?,?,?)",
                    (now.isoformat(), slug, c.name, prev.status, c.status),
                )
            self._db.execute(
                "INSERT OR REPLACE INTO conflict_current (slug, data, fetched_ts) VALUES (?,?,?)",
                (slug, json.dumps(asdict(c)), now.isoformat()),
            )
            sev = severity(c, now)["severity"]
            # Daily point-in-time snapshot: first observation of each UTC day wins (available_ts = fetch time).
            self._db.execute(
                "INSERT OR IGNORE INTO conflict_snapshots "
                "(snap_date, slug, available_ts, status, us_impact, severity, model_version, data) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    now.date().isoformat(),
                    slug,
                    now.isoformat(),
                    c.status,
                    c.us_impact,
                    sev,
                    CONFLICT_MODEL_VERSION,
                    json.dumps(asdict(c)),
                ),
            )
        self._set_meta("order", json.dumps(list(updated)))
        self._set_meta("last_success", now.isoformat())
        self._db.commit()

    # -- readers
    def snapshot(self) -> list[Conflict]:
        with self._lock:
            return [self.conflicts[s] for s in self.order if s in self.conflicts]

    def status_changes(self, limit: int = 50) -> list[dict[str, str]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT available_ts, slug, name, old_status, new_status FROM conflict_status_changes "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(zip(("available_ts", "slug", "name", "old_status", "new_status"), r, strict=True)) for r in rows]

    def channel_history(self) -> tuple[list[tuple[datetime, list[Conflict]]], list[dict[str, str]]]:
        """Point-in-time conflict history for the trading channel.

        Returns ``(observations, status_changes)``: each observation is ``(available_ts, conflicts)`` — one per
        persisted daily snapshot (``available_ts`` = the latest fetch time in that day's snapshot, so nothing
        is used before it existed) plus the current cache as of ``last_success``. Status changes carry their
        own ``available_ts``.
        """
        with self._lock:
            rows = self._db.execute(
                "SELECT snap_date, available_ts, data FROM conflict_snapshots ORDER BY snap_date"
            ).fetchall()
            ch = self._db.execute(
                "SELECT available_ts, slug, name, old_status, new_status FROM conflict_status_changes ORDER BY id"
            ).fetchall()
            current = [self.conflicts[s] for s in self.order if s in self.conflicts]
            last = self.last_success
        by_day: dict[str, tuple[datetime, list[Conflict]]] = {}
        for day, avail, data in rows:
            ts = _parse_ts(avail)
            if ts is None:
                continue
            try:
                c = Conflict.from_dict(json.loads(data))
            except (ValueError, TypeError):
                continue
            prev_ts, lst = by_day.get(day, (ts, []))
            lst.append(c)
            by_day[day] = (max(prev_ts, ts), lst)
        obs = [by_day[d] for d in sorted(by_day)]
        if current and last is not None:
            obs.append((last, current))
        changes = [dict(zip(("available_ts", "slug", "name", "old_status", "new_status"), r, strict=True)) for r in ch]
        return obs, changes

    def abort(self) -> None:
        """Ask an in-flight refresh to stop at the next page boundary (shutdown)."""
        self._stop.set()

    def close(self) -> None:
        """Abort an in-flight refresh at the next page boundary and release the DB handle."""
        self._stop.set()
        with self._lock:
            with contextlib.suppress(Exception):
                self._db.commit()
            self._db.close()


class _Aborted(Exception):
    pass

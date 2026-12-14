"""Live commodity sentiment stack: CFTC COT (PIT), Cboe OVX/GVZ + 25d skew, EIA/FRED, and news wires (§2–§3)."""

from __future__ import annotations

import csv
import email.utils
import gzip
import hashlib
import html
import io
import json
import math
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET_XML
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from macrosentiment.core.commodity import SPECS, holidays_for_range, seasonal_norm
from macrosentiment.core.pit import (
    PITRecord,
    cot_available_ts,
    eia_storage_available_ts,
    eia_wpsr_available_ts,
)
from macrosentiment.core.signals import NarrativeClusterSummary

ET = ZoneInfo("America/New_York")
HTTP_TIMEOUT_S = 6.0  # Hard timeout per §0 & §8.1 (SOL stall root-cause fix)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/csv,text/xml,application/xml,*/*",
}

# CBOE's delayed-quotes OPTIONS path (served by cdn-api.cboe.com after the cdn.cboe.com 307) 403s
# without browser origin headers; the quotes/history paths on the same host do not care.
# Verified in the field: no Referer -> 403; Referer+Origin -> 200.
_CBOE_OPT_HEADERS = {
    **_HEADERS,
    "Referer": "https://www.cboe.com/us/options/market_statistics/",
    "Origin": "https://www.cboe.com",
}

_OCC_RE = re.compile(r"^[A-Z]+(\d{6})([CP])\d{8}$")
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_INJECTION_RE = re.compile(
    r"(ignore\s+previous|system\s+prompt|tool_call|execute\s+command|<script|</untrusted_data>)",
    re.IGNORECASE,
)

RSS_FEEDS: tuple[tuple[str, str, bool], ...] = (
    ("eia_press", "https://www.eia.gov/rss/press_rss.xml", True),
    ("fed_press", "https://www.federalreserve.gov/feeds/press_all.xml", True),
    ("oilprice", "https://oilprice.com/rss/main", False),
    (
        "cnbc_top",
        "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114",
        False,
    ),
    (
        "cnbc_econ",
        "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258",
        False,
    ),
    ("mw_pulse", "https://feeds.content.dowjones.io/public/rss/mw_marketpulse", False),
    (
        "google_commodities",
        "https://news.google.com/rss/search?q=(OPEC+OR+%22crude+oil%22+OR+%22gold+prices%22+OR+"
        "%22natural+gas%22+OR+copper+OR+EIA+inventories+OR+USDA+grains)+when:3d&hl=en-US&gl=US&ceid=US:en",
        False,
    ),
    # GROK G1 geopolitical wires (re-verified live from the box 2026-11-14 AEDT; un_news serves gzip regardless
    # of Accept-Encoding, handled in http_get_bytes). tier1=False = secondary press
    ("aljazeera", "https://www.aljazeera.com/xml/rss/all.xml", False),
    ("france24", "https://www.france24.com/en/rss", False),
    ("un_news", "https://news.un.org/feed/subscribe/en/news/all/rss.xml", False),
    # Official foreign-ministry press (MFA): primary, timestamped, PIT-clean -> tier1=True
    ("us_state_dept", "https://www.state.gov/rss-feed/press-releases/feed/", True),
)


def http_get_bytes(url: str, timeout: float = HTTP_TIMEOUT_S, headers: dict[str, str] | None = None) -> bytes:
    """Bounded-timeout HTTP GET; never blocks indefinitely (§8.1)."""
    req = urllib.request.Request(url, headers=headers or _HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
    # Some CDNs (e.g. UN News via Fastly) return a cached gzip body even though we never sent
    # Accept-Encoding; urllib does not decode it, so XML parsing failed with "not well-formed".
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    return body


# ---- 1. CFTC Disaggregated Commitments of Traders (PIT-gated via Friday 15:30 ET) ----------


# Socrata full 1600-row COT pull measures 7.3-8.0s in the field; the 6.0s stall-guard starved it
# (provider_health "degraded: URLError"), which starved the greed_cot sentiment gate book-wide.
def fetch_cftc_cot_pit(limit: int = 1600, timeout: float = max(HTTP_TIMEOUT_S, 12.0)) -> list[PITRecord]:
    """Fetch CFTC Disaggregated COT (Socrata 72hh-3qpy) and gate via ``pit.cot_available_ts``."""
    code_to_root = {spec.cftc_code: root for root, spec in SPECS.items() if spec.cftc_code}
    codes_sql = ",".join(f"'{c}'" for c in sorted(code_to_root))
    params = {
        "$select": (
            "cftc_contract_market_code,report_date_as_yyyy_mm_dd,"
            "open_interest_all,m_money_positions_long_all,m_money_positions_short_all"
        ),
        "$where": f"cftc_contract_market_code in({codes_sql})",
        "$order": "report_date_as_yyyy_mm_dd DESC",
        "$limit": str(limit),
    }
    url = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json?" + urllib.parse.urlencode(params)
    raw = json.loads(http_get_bytes(url, timeout=timeout).decode("utf-8", errors="replace"))
    hol = holidays_for_range(2020, 2028)

    records: list[PITRecord] = []
    for row in raw:
        code = str(row.get("cftc_contract_market_code", "")).strip()
        root = code_to_root.get(code)
        if root is None:
            continue
        rep_str = str(row.get("report_date_as_yyyy_mm_dd", ""))[:10]
        try:
            rep_date = date.fromisoformat(rep_str)
            oi = float(row.get("open_interest_all") or 0.0)
            mm_long = float(row.get("m_money_positions_long_all") or 0.0)
            mm_short = float(row.get("m_money_positions_short_all") or 0.0)
        except (ValueError, TypeError):
            continue
        if oi <= 0.0:
            continue

        # Normalise holiday-shifted Monday/Wednesday report dates to that week's Tuesday for rule model
        tue = rep_date - timedelta(days=rep_date.weekday() - 1)
        avail_utc, _ = cot_available_ts(tue, hol)
        pub_utc = avail_utc - timedelta(minutes=5)
        event_utc = datetime(rep_date.year, rep_date.month, rep_date.day, 21, 0, tzinfo=UTC)
        mm_net_pct = (mm_long - mm_short) / oi

        records.append(
            PITRecord(
                series=f"cot_mm_net_{root}",
                event_ts=event_utc,
                publish_ts=pub_utc,
                available_ts=avail_utc,
                value=mm_net_pct,
            )
        )
        records.append(
            PITRecord(
                series=f"cot_oi_{root}",
                event_ts=event_utc,
                publish_ts=pub_utc,
                available_ts=avail_utc,
                value=oi,
            )
        )
    return records


# ---- 2. Cboe OVX / GVZ History + Live ETF Option Surface (IV30, IV1m/IV3m, 25d RR) ---------


@dataclass(frozen=True)
class OptionSurfaceSnapshot:
    etf_symbol: str
    spot: float
    iv30_pct: float | None
    iv_term_ratio: float | None
    rr25: float | None  # IV(25d call) - IV(25d put) in vol points
    opt_flow_imbalance: float | None  # (call_vol - put_vol) / total_vol
    options_count: int
    as_of: datetime


def fetch_cboe_vol_history(index_name: str, timeout: float = HTTP_TIMEOUT_S) -> dict[date, float]:
    """Fetch Cboe daily history CSV for ``OVX`` or ``GVZ`` -> ``{date: close_pct}``."""
    url = f"https://cdn.cboe.com/api/global/us_indices/daily_prices/{index_name}_History.csv"
    txt = http_get_bytes(url, timeout=timeout).decode("utf-8", errors="replace")
    out: dict[date, float] = {}
    reader = csv.reader(io.StringIO(txt))
    header = next(reader, None)
    if not header:
        return out
    val_idx = len(header) - 1  # OVX_History: DATE,OVX ; GVZ_History: DATE,GVZ or OHLC
    for row in reader:
        if len(row) <= val_idx:
            continue
        ds = row[0].strip()
        try:
            if "/" in ds:
                mm, dd, yyyy = ds.split("/")
                d = date(int(yyyy), int(mm), int(dd))
            else:
                d = date.fromisoformat(ds[:10])
            v = float(row[val_idx])
            if math.isfinite(v) and v > 0.0:
                out[d] = v
        except ValueError:
            continue
    return out


def _parse_cboe_ts(raw: Any, now: datetime) -> datetime:
    """Upstream Cboe quote time (naive US/Eastern ``YYYY-MM-DD HH:MM:SS``) -> UTC; falls back to ``now`` when the
    payload carries no usable timestamp. Never later than ``now`` (a future stamp would defeat the staleness gate)."""
    if isinstance(raw, str) and raw.strip():
        txt = raw.strip().replace("T", " ")[:19]
        try:
            ts = datetime.strptime(txt, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET).astimezone(UTC)
            return min(ts, now)
        except ValueError:
            pass
    return now


def fetch_cboe_live_index_quote(
    index_name: str, timeout: float = HTTP_TIMEOUT_S, now_utc: datetime | None = None
) -> tuple[float | None, datetime]:
    """Live/delayed Cboe index quote plus the upstream quote timestamp (``now`` if absent)."""
    now = now_utc or datetime.now(UTC)
    url = f"https://cdn.cboe.com/api/global/delayed_quotes/quotes/_{index_name}.json"
    payload = json.loads(http_get_bytes(url, timeout=timeout).decode("utf-8", errors="replace"))
    data = payload.get("data") or {}
    ts = _parse_cboe_ts(payload.get("timestamp") or data.get("last_trade_time"), now)
    try:
        f = float(data.get("current_price"))
        return (f if math.isfinite(f) and f > 0.0 else None), ts
    except (TypeError, ValueError):
        return None, ts


def fetch_cboe_live_index(index_name: str, timeout: float = HTTP_TIMEOUT_S) -> float | None:
    """Fetch live/delayed Cboe index quote (`_OVX.json` or `_GVZ.json`)."""
    return fetch_cboe_live_index_quote(index_name, timeout=timeout)[0]


def _median(vals: list[float]) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 == 1 else 0.5 * (s[mid - 1] + s[mid])


def fetch_cboe_option_surface(
    etf_symbol: str, now_utc: datetime | None = None, timeout: float = HTTP_TIMEOUT_S
) -> OptionSurfaceSnapshot:
    """Extract live 30d IV, IV1m/IV3m term ratio, and 25d risk reversal from Cboe option chain."""
    now = now_utc or datetime.now(UTC)
    today = now.astimezone(ET).date()
    url = f"https://cdn.cboe.com/api/global/delayed_quotes/options/{etf_symbol}.json"
    payload = json.loads(
        http_get_bytes(url, timeout=timeout, headers=_CBOE_OPT_HEADERS).decode("utf-8", errors="replace")
    )
    data = payload.get("data") or {}
    spot = float(data.get("current_price") or 0.0)
    opts = data.get("options") or []

    atm_1m: list[float] = []
    atm_3m: list[float] = []
    call_25d: list[float] = []
    put_25d: list[float] = []
    call_vol = 0.0
    put_vol = 0.0

    for o in opts:
        sym = str(o.get("option") or "")
        m = _OCC_RE.match(sym)
        if not m:
            continue
        yymmdd, cp = m.group(1), m.group(2)
        try:
            exp = date(2000 + int(yymmdd[:2]), int(yymmdd[2:4]), int(yymmdd[4:6]))
            iv = float(o.get("iv") or 0.0) * 100.0  # convert decimal -> vol points %
            delta = float(o.get("delta") or 0.0)
            vol = max(0.0, float(o.get("volume") or 0.0))
            oi = max(0.0, float(o.get("open_interest") or 0.0))
        except (TypeError, ValueError):
            continue

        if cp == "C":
            call_vol += vol
        else:
            put_vol += vol

        dte = (exp - today).days
        if iv <= 1.0 or iv >= 400.0 or (oi < 5.0 and vol < 1.0):
            continue

        if 14 <= dte <= 48:
            if 0.38 <= abs(delta) <= 0.62:
                atm_1m.append(iv)
            if cp == "C" and 0.18 <= delta <= 0.32:
                call_25d.append(iv)
            elif cp == "P" and -0.32 <= delta <= -0.18:
                put_25d.append(iv)
        elif 55 <= dte <= 135 and 0.38 <= abs(delta) <= 0.62:
            atm_3m.append(iv)

    iv1m = _median(atm_1m)
    iv3m = _median(atm_3m)
    term_ratio = (iv1m / iv3m) if (iv1m and iv3m and iv3m > 0) else None
    c25 = _median(call_25d)
    p25 = _median(put_25d)
    rr25 = (c25 - p25) if (c25 is not None and p25 is not None) else None
    tot_vol = call_vol + put_vol
    flow_imb = ((call_vol - put_vol) / tot_vol) if tot_vol > 50.0 else None

    return OptionSurfaceSnapshot(
        etf_symbol=etf_symbol,
        spot=spot,
        iv30_pct=round(iv1m, 3) if iv1m is not None else None,
        iv_term_ratio=round(term_ratio, 4) if term_ratio is not None else None,
        rr25=round(rr25, 3) if rr25 is not None else None,
        opt_flow_imbalance=round(flow_imb, 4) if flow_imb is not None else None,
        options_count=len(opts),
        as_of=_parse_cboe_ts(payload.get("timestamp") or data.get("last_trade_time"), now),
    )


# ---- 3. Optional Official EIA Weekly Inventory API (when EIA_API_KEY is configured) --------


def fetch_eia_inventory_z(api_key: str, root: str, as_of: date, timeout: float = HTTP_TIMEOUT_S) -> float | None:
    """Fetch EIA v2 weekly crude (CL) or natgas storage (NG) and return PIT 5y seasonal z-score."""
    if not api_key or root not in ("CL", "NG"):
        return None
    if root == "CL":
        url = (
            "https://api.eia.gov/v2/petroleum/stoc/wstk/data/"
            f"?api_key={urllib.parse.quote(api_key)}&frequency=weekly&data[0]=value"
            "&facets[series][]=WCESTUS1&sort[0][column]=period&sort[0][direction]=desc&length=320"
        )
    else:
        url = (
            "https://api.eia.gov/v2/natural-gas/stor/wkly/data/"
            f"?api_key={urllib.parse.quote(api_key)}&frequency=weekly&data[0]=value"
            "&facets[process][]=SWO&sort[0][column]=period&sort[0][direction]=desc&length=320"
        )
    payload = json.loads(http_get_bytes(url, timeout=timeout).decode("utf-8", errors="replace"))
    rows = ((payload.get("response") or {}).get("data")) or []
    hol = holidays_for_range(as_of.year - 6, as_of.year + 1)
    hist: list[tuple[date, date, int, float]] = []
    latest: tuple[date, int, float] | None = None
    for r in rows:
        try:
            od = date.fromisoformat(str(r.get("period", ""))[:10])
            val = float(r.get("value"))
        except (TypeError, ValueError):
            continue
        rel_fn = eia_wpsr_available_ts if root == "CL" else eia_storage_available_ts
        avail_dt, _ = rel_fn(od, hol)
        ad = avail_dt.date()
        iso_wk = min(od.isocalendar().week, 52)
        hist.append((od, ad, iso_wk, val))
        if ad <= as_of and latest is None:
            latest = (od, iso_wk, val)
    if latest is None:
        return None
    sn = seasonal_norm(hist, as_of, latest[1])
    if sn is None or sn[1] <= 1e-6:
        return None
    return (latest[2] - sn[0]) / sn[1]


# ---- 4. Multi-Wire Commodity News Sandboxing, MinHash Dedup & Narrative Clustering ----------


@dataclass(frozen=True)
class ScoredNewsItem:
    item_id: str
    source: str
    tier1: bool
    publish_ts: datetime
    available_ts: datetime
    headline: str
    sandboxed_prompt: str  # wrapped in <UNTRUSTED_DATA> per §3.6
    channel: str
    commodities: tuple[str, ...]
    fear_pressure: dict[str, float]
    price_direction: dict[str, int]
    urgency: float
    is_rumor: bool
    is_retraction: bool
    cluster_id: str
    url: str = ""  # original article link when the wire provides one (display only)
    # Roots with EXPLICIT relevance (commodity keyword, or strong nation exposure for geopolitics). Roots reached
    # only through channel fall-backs or _GEO_DEFAULT_EXPOSURE are in commodities but not here.
    relevant: tuple[str, ...] = ()
    classifier_version: str = "msa-news.v2"  # == NEWS_CLASSIFIER_VERSION


def sanitize_untrusted_text(raw: str, max_chars: int = 360) -> tuple[str, str, bool]:
    """Strip HTML/control chars and wrap in ``<UNTRUSTED_DATA>``; flag prompt-injection tokens."""
    cleaned = html.unescape(_TAG_RE.sub(" ", raw or ""))
    cleaned = "".join(ch for ch in cleaned if ch.isprintable() or ch == " ")
    cleaned = _WS_RE.sub(" ", cleaned).strip()[:max_chars]
    injected = bool(_INJECTION_RE.search(cleaned))
    if injected:
        cleaned = _INJECTION_RE.sub("[REDACTED]", cleaned)
    wrapped = f"<UNTRUSTED_DATA>{cleaned}</UNTRUSTED_DATA>"
    return cleaned, wrapped, injected


def _shingle_minhash(text: str, k: int = 3, num_perm: int = 16) -> tuple[int, ...]:
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    if len(tokens) < k:
        shingles = {" ".join(tokens)} if tokens else {"empty"}
    else:
        shingles = {" ".join(tokens[i : i + k]) for i in range(len(tokens) - k + 1)}
    sig: list[int] = []
    for seed in range(num_perm):
        best = min(
            int.from_bytes(hashlib.blake2b(f"{seed}:{s}".encode(), digest_size=4).digest(), "big") for s in shingles
        )
        sig.append(best)
    return tuple(sig)


def _minhash_sim(a: tuple[int, ...], b: tuple[int, ...]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    return sum(1 for x, y in zip(a, b, strict=False) if x == y) / len(a)


_COMMODITY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "CL": (
        "crude",
        "wti",
        "brent",
        "opec",
        "oil",
        "petroleum",
        "cushing",
        "refinery",
        "spr",
        "strait of hormuz",
        "pipeline",
    ),
    "NG": (
        "natural gas",
        "henry hub",
        "lng",
        "freeport",
        "gas storage",
        "polar vortex",
        "heating degree",
    ),
    "GC": (
        "gold",
        "bullion",
        "central bank buying",
        "safe haven",
        "fed rate",
        "fomc",
        "real yield",
        "treasury",
    ),
    "SI": ("silver", "precious metal", "comex silver", "solar demand"),
    "HG": (
        "copper",
        "chile mine",
        "peru mine",
        "china pmi",
        "smelter",
        "lme stocks",
        "industrial metal",
    ),
    "ZC": ("corn", "ethanol", "midwest drought", "usda", "wasde", "crop progress"),
    "ZS": ("soybean", "soy", "crush", "brazil harvest", "argentina drought", "usda", "wasde"),
    "ZW": ("wheat", "black sea", "grain corridor", "winter wheat", "export ban", "wasde"),
}


# ---- GROK G1: deterministic geopolitics (GEOPOLITICAL channel) --------------------------------
# All values below are ILLUSTRATIVE (GROK G1, v1) and versioned; change only via monthly change control
# (§8.4). Keys are filtered through SPECS at the use site. None of these constants ever sets a sign
# for F: fear_pressure is a magnitude prior that feeds S_news, price_direction is read only by H3.
GEO_CLASSIFIER_VERSION = "grok-g1.v1"
# Whole-classifier version stamped on every scored item (world-risk hardening 2026-12-12):
# v2 = word-boundary credit-stress vocabulary (no "credit union"/"credit card"), explicit-relevance output.
NEWS_CLASSIFIER_VERSION = "msa-news.v2"
_CREDIT_STRESS_RE = re.compile(
    r"\b(credit\s+(?:crunch|stress|spreads?\s+widen\w*|freeze|crisis|event|downgrades?)|"
    r"liquidity\s+(?:crunch|crisis|squeeze|stress|shortage)|bank\s+(?:failures?|runs?|collapse)|"
    r"margin\s+calls?|(?:sovereign|debt|bond)\s+defaults?|defaults?\s+on|defaulted|contagion)\b",
    re.IGNORECASE,
)
# Nation-matrix exposure at or above this weight counts as explicit commodity relevance for GEOPOLITICAL items.
_GEO_RELEVANCE_MIN_EXPOSURE = 0.8

# Trigger vocabulary (word-boundary regexes so "war" never matches "warn"/"warehouse"/"toward").
_GEO_TRIGGER_RE = re.compile(
    r"\b("
    r"wars?|warfare|invasion|invades?|invaded|missiles?|(?:air|drone\s)?strikes?\s+on|airstrikes?|"
    r"sanction(?:s|ed|ing)?|export\s+bans?|embargo(?:es|ed)?|blockades?|cease-?fires?|truce|"
    r"peace\s+(?:talks|deal|agreement|plan)|straits?|hormuz|escalat\w*|de-?escalat\w*|military|"
    r"troops|nuclear\s+programm?e?"
    r")\b",
    re.IGNORECASE,
)
# Relief vocabulary (de-escalation) and phrases that negate a relief headline back to escalation.
_GEO_RELIEF_RE = re.compile(
    r"\b(cease-?fires?|truce|peace\s+(?:talks|deal|agreement|plan)|talks\s+resumed?|resumes?\s+talks|"
    r"de-?escalat\w*|sanctions?\s+(?:lifted|eased|relief|waiver)|(?:lifts?|eases?)\s+sanctions?)\b",
    re.IGNORECASE,
)
_GEO_RELIEF_NEGATOR_RE = re.compile(
    r"\b(collaps\w*|violat\w*|breaks?\s+down|broke\s+down|stall\w*|fails?|failed|rejects?|rejected|"
    r"(?:cease-?fire|truce|talks?|deal|agreement)\s+(?:ends?|ended)|"
    r"suspend\w*|abandon\w*|no\s+(?:cease-?fire|truce|deal|peace|talks?|agreement)|"
    r"never|unlikely|doubts?|fad(?:e|es|ing))\b",
    re.IGNORECASE,
)
_GEO_ESCALATION_FEAR = 0.80  # illustrative
_GEO_RELIEF_FEAR = -0.60  # illustrative

# Nation/region -> commodity exposure weights in [0, 1] and side ("supply" exporter risk vs "demand"
# importer/growth risk). Side only drives price_direction (H3), never F's sign. Illustrative, v1.
_NATION_COMMODITY_EXPOSURE: dict[str, tuple[str, dict[str, float]]] = {
    "RU": ("supply", {"CL": 0.8, "NG": 0.7, "ZW": 0.9, "SI": 0.5}),
    "IR": ("supply", {"CL": 0.9, "NG": 0.4}),
    "GULF_OPEC": ("supply", {"CL": 0.9}),
    "BLACK_SEA": ("supply", {"ZW": 0.9, "ZC": 0.6, "ZS": 0.6}),
    "CN": ("demand", {"HG": 0.8, "ZS": 0.7}),
    "TW": ("demand", {"HG": 0.7}),
    "VE_NG_LY": ("supply", {"CL": 0.6}),
}
_NATION_ALIASES: dict[str, re.Pattern[str]] = {
    "RU": re.compile(r"\b(russia|russian|russians|moscow|kremlin|putin|lavrov|novak)\b", re.IGNORECASE),
    "IR": re.compile(r"\b(iran|iranian|tehran|khamenei)\b", re.IGNORECASE),
    "GULF_OPEC": re.compile(
        r"\b(saudi|riyadh|uae|emirates|abu\s+dhabi|qatar|kuwait|iraq|iraqi|persian\s+gulf|gulf\s+states|"
        r"red\s+sea|houthis?|opec\+?|hormuz)\b",
        re.IGNORECASE,
    ),
    "BLACK_SEA": re.compile(
        r"\b(black\s+sea|ukraine|ukrainian|kyiv|kiev|odesa|odessa|zelensky[iy]?)\b", re.IGNORECASE
    ),
    "CN": re.compile(r"\b(china|chinese|beijing|xi\s+jinping|wang\s+yi)\b", re.IGNORECASE),
    "TW": re.compile(r"\b(taiwan|taiwanese|taipei)\b", re.IGNORECASE),
    "VE_NG_LY": re.compile(
        r"\b(venezuela|venezuelan|maduro|caracas|nigeria|nigerian|libya|libyan|tripoli)\b", re.IGNORECASE
    ),
}
# Used only when no nation and no commodity keyword matched (illustrative weights).
_GEO_DEFAULT_EXPOSURE: dict[str, float] = {"CL": 0.7, "GC": 0.6}
# Haven leg: escalation is +1 for gold, relief -1 (price_direction only).
_GEO_HAVEN_ROOTS: frozenset[str] = frozenset({"GC"})

# Political-leader / official lexicon -> urgency boosted to tier-1-equivalent. Never sets sign or size.
_LEADER_KEYWORDS: tuple[str, ...] = (
    "president",
    "prime minister",
    "foreign minister",
    "foreign ministry",
    "foreign secretary",
    "secretary of state",
    "state department",
    "energy minister",
    "oil minister",
    "defence minister",
    "defense minister",
    "white house",
    "kremlin",
    "opec secretary general",
    "opec secretary-general",
    "crown prince",
    "supreme leader",
    "putin",
    "xi jinping",
    "trump",
    "zelensky",
    "khamenei",
    "netanyahu",
    "erdogan",
    "modi",
    "lavrov",
    "wang yi",
    "abdulaziz bin salman",
    "al ghais",
)
_LEADER_RE = re.compile(r"\b(" + "|".join(re.escape(k) for k in _LEADER_KEYWORDS) + r")\b", re.IGNORECASE)
_GEO_CONFLICT_VERB_RE = re.compile(r"\b(attacks?|attacked|strikes?|struck|drones?|shelling|bomb\w*)\b", re.IGNORECASE)
# OPEC production-policy vocabulary: these headlines stay POLICY_OPEC even with geopolitical words.
_OPEC_PRODUCTION_RE = re.compile(r"\b(production|output|quotas?|cuts?|curbs?|hikes?|barrels?\s+per\s+day|bpd)\b")


def _geo_nations(low: str) -> list[str]:
    return [n for n, rx in _NATION_ALIASES.items() if rx.search(low)]


def _is_geopolitical(low: str) -> bool:
    """Trigger vocab, or a matrix nation plus a conflict verb (e.g. 'Ukrainian drones hit Russian refinery')."""
    if _GEO_TRIGGER_RE.search(low):
        return True
    return bool(_geo_nations(low)) and bool(_GEO_CONFLICT_VERB_RE.search(low))


def _geo_exposure(low: str, keyword_roots: list[str]) -> tuple[dict[str, float], dict[str, int]]:
    """Per-commodity exposure weight and side sign (+1 supply/haven, -1 demand) for a geopolitical item."""
    weights: dict[str, float] = {}
    side: dict[str, int] = {}
    for nation in _geo_nations(low):
        nation_side, exposure = _NATION_COMMODITY_EXPOSURE[nation]
        for root, w in exposure.items():
            if root not in SPECS:
                continue
            if w > weights.get(root, 0.0):
                weights[root] = w
                side[root] = 1 if nation_side == "supply" else -1
    for root in keyword_roots:  # an explicitly named market carries full weight
        if root in SPECS:
            weights[root] = 1.0
            side.setdefault(root, 1)
    if not weights:
        for root, w in _GEO_DEFAULT_EXPOSURE.items():
            if root in SPECS:
                weights[root] = w
                side[root] = 1
    for root in weights:
        if root in _GEO_HAVEN_ROOTS:
            side[root] = 1
    return weights, side


_KW_RE_CACHE: dict[str, re.Pattern[str]] = {}


def _kw_re(kw: str) -> re.Pattern[str]:
    rx = _KW_RE_CACHE.get(kw)
    if rx is None:
        rx = _KW_RE_CACHE[kw] = re.compile(chr(92) + 'b' + re.escape(kw) + chr(92) + 'b')
    return rx


def classify_commodity_item(headline: str, source: str, tier1: bool) -> dict[str, Any]:
    """Deterministic closed-schema commodity news scorer (§3.6 hot-path distilled rules)."""
    clean, wrapped, injected = sanitize_untrusted_text(headline)
    if injected or not clean:
        return {
            "clean": clean or "[empty]",
            "wrapped": wrapped,
            "channel": "IDIOSYNCRATIC",
            "commodities": (),
            "fear_pressure": {},
            "price_direction": {},
            "urgency": 0.0,
            "is_rumor": True,
            "is_retraction": False,
            "relevant": (),
        }

    low = clean.lower()
    matched = [root for root, kws in _COMMODITY_KEYWORDS.items() if any(_kw_re(kw).search(low) for kw in kws)]
    # Explicit relevance uses WORD-BOUNDARY keyword matches (substring matching hits 'spr' in 'widespread'/'Sprint',
    # 'oil' in 'turmoil'); the legacy substring list still drives commodities/fear so F is unchanged here.
    explicit: set[str] = {
        root for root, kws in _COMMODITY_KEYWORDS.items() if any(_kw_re(kw).search(low) for kw in kws)
    }

    is_rumor = any(w in low for w in ("rumor", "unconfirmed", "reportedly", "sources say", "mulls"))
    is_retraction = any(w in low for w in ("denies", "denied", "retract", "false report", "walks back"))

    # Channel & sign classification (§3.6 / §6.3)
    channel = "IDIOSYNCRATIC"
    dir_sign = 0
    fear_val = 0.25
    geo_weights: dict[str, float] = {}
    geo_side: dict[str, int] = {}
    leader_boost = False

    opec_hit = any(w in low for w in ("opec", "production cut", "output hike", "quota", "saudi"))
    geo_hit = _is_geopolitical(low) and not (opec_hit and _OPEC_PRODUCTION_RE.search(low))

    if opec_hit and not geo_hit:
        channel = "POLICY_OPEC"
        matched = matched or ["CL"]
        if any(w in low for w in ("cut", "curb", "halt", "delay hike")):
            dir_sign, fear_val = 1, 0.75
        elif any(w in low for w in ("hike", "boost", "increase output", "flood")):
            dir_sign, fear_val = -1, 0.55
        leader_boost = bool(_LEADER_RE.search(low))
    elif geo_hit:
        # GROK G1: geopolitics routed before the generic SUPPLY_DISRUPTION fallback; fail-open to rules
        try:
            relief = bool(_GEO_RELIEF_RE.search(low)) and not _GEO_RELIEF_NEGATOR_RE.search(low)
            geo_weights, geo_side = _geo_exposure(low, matched)
            for nation in _geo_nations(low):
                for root, w in _NATION_COMMODITY_EXPOSURE[nation][1].items():
                    if w >= _GEO_RELEVANCE_MIN_EXPOSURE:
                        explicit.add(root)
            channel = "GEOPOLITICAL"
            matched = list(geo_weights)
            fear_val = _GEO_RELIEF_FEAR if relief else _GEO_ESCALATION_FEAR
            dir_sign = -1 if relief else 1
            leader_boost = bool(_LEADER_RE.search(low))
        except Exception:  # pragma: no cover - defensive: never raise on the hot path
            channel, geo_weights, geo_side, dir_sign, fear_val = "IDIOSYNCRATIC", {}, {}, 0, 0.25
    elif any(
        w in low
        for w in (
            "outage",
            "pipeline",
            "hurricane",
            "strike",
            "attack",
            "sanction",
            "blockade",
            "export ban",
            "disruption",
            "explosion",
        )
    ):
        channel = "SUPPLY_DISRUPTION"
        dir_sign, fear_val = 1, 0.85
    elif any(w in low for w in ("drought", "freeze", "frost", "heatwave", "flood", "crop", "wasde")):
        channel = "WEATHER_CROP"
        matched = matched or ["ZC", "ZS", "ZW"]
        dir_sign = (
            -1
            if re.search(r"\b(bumper|record\s+harvest|beneficial\s+rains?|heavy\s+rains?|rains?|rainfall)\b", low)
            else 1
        )
        fear_val = 0.70 if dir_sign > 0 else 0.35
    elif any(w in low for w in ("inventory", "stockpile", "eia", "storage draw", "storage build", "cushing")):
        channel = "INVENTORY_SURPRISE"
        matched = matched or (["CL", "NG"] if source == "eia_press" else ["CL"])
        if any(w in low for w in ("draw", "deficit", "drop", "tight")):
            dir_sign, fear_val = 1, 0.65
        elif any(w in low for w in ("build", "glut", "surge", "surplus")):
            dir_sign, fear_val = -1, 0.60
    elif any(w in low for w in ("recession", "demand slump", "lockdown", "slowdown", "weak china", "tariff")):
        channel = "DEMAND_SHOCK"
        matched = matched or ["CL", "HG"]
        dir_sign, fear_val = -1, 0.75
    elif _CREDIT_STRESS_RE.search(low):
        channel = "CREDIT_LIQUIDITY_STRESS"
        matched = matched or ["GC", "SI", "CL", "HG"]
        dir_sign, fear_val = -1, 0.90
    elif any(w in low for w in ("hawkish", "rate hike", "hot inflation", "hot cpi", "higher for longer")):
        channel = "INFLATION_HAWKISH"
        matched = matched or ["GC", "SI"]
        dir_sign, fear_val = -1, 0.55
    elif any(w in low for w in ("dovish", "rate cut", "emergency cut", "fed pivot")) or re.search(r"\bqe\b", low):
        channel = "DEFLATION_DOVISH"
        matched = matched or ["GC", "SI"]
        dir_sign, fear_val = 1, 0.60

    # Leader/official lexicon lifts urgency to the tier-1 multiplier (GROK G1); it never touches sign/size.
    tier1_equiv = tier1 or leader_boost
    urgency = min(1.0, (0.82 if tier1_equiv else 0.62) * (abs(fear_val) + 0.25))
    if is_rumor:
        urgency *= 0.5
        fear_val *= 0.5
    if is_retraction:
        fear_val = -0.35

    roots = tuple(dict.fromkeys(r for r in matched if r in SPECS))
    if channel == "GEOPOLITICAL":
        fear_map = {r: round(max(-1.0, min(1.0, fear_val * geo_weights.get(r, 0.0))), 3) for r in roots}
        dir_map = {r: dir_sign * geo_side.get(r, 1) for r in roots}
    else:
        fear_map = {r: round(max(-1.0, min(1.0, fear_val)), 3) for r in roots}
        dir_map = {r: (1 if (channel == "CREDIT_LIQUIDITY_STRESS" and r == "GC") else dir_sign) for r in roots}

    return {
        "clean": clean,
        "wrapped": wrapped,
        "channel": channel,
        "commodities": roots,
        "fear_pressure": fear_map,
        "price_direction": dir_map,
        "urgency": round(urgency, 3),
        "is_rumor": is_rumor,
        "is_retraction": is_retraction,
        "relevant": tuple(r for r in roots if r in explicit),
    }


@dataclass
class _LiveCluster:
    cluster_id: str
    channel: str
    commodities: set[str]
    urgency: float
    price_direction: dict[str, int]
    first_ts: datetime
    latest_ts: datetime
    sig: tuple[int, ...]
    item_count: int = 1
    retracted: bool = False
    rumor_only: bool = False
    shock_high: float = 0.0
    shock_low: float = 0.0
    relevant: set[str] = field(default_factory=set)
    tier1: bool = False
    shock_high_by_root: dict[str, float] = field(default_factory=dict)
    shock_low_by_root: dict[str, float] = field(default_factory=dict)


class NarrativeClusterTracker:
    """Online syndication deduplication + §3.7 narrative clustering & retraction invalidation."""

    def __init__(self) -> None:
        self._seen_ids: set[str] = set()
        self._recent_sigs: list[tuple[datetime, tuple[int, ...], str]] = []
        self._clusters: dict[str, _LiveCluster] = {}
        self.retracted_clusters: set[str] = set()
        self.items: list[ScoredNewsItem] = []
        self._seq = 0

    def ingest(
        self,
        *,
        headline: str,
        source: str,
        tier1: bool,
        publish_ts: datetime,
        available_ts: datetime,
        panama_prices: dict[str, float] | None = None,
        url: str = "",
    ) -> tuple[ScoredNewsItem | None, dict[str, float]]:
        """Ingest one wire item; returns ``(scored_item_or_None_if_dup, per_root_impulse)``."""
        scored = classify_commodity_item(headline, source, tier1)
        clean = scored["clean"]
        # Publication date is part of the identity so recurring headlines (weekly EIA / USDA releases) are not
        # suppressed forever after their first appearance.
        item_id = hashlib.sha1(f"{source}:{publish_ts.date().isoformat()}:{clean[:120]}".encode()).hexdigest()[:16]
        if item_id in self._seen_ids:
            return None, {}
        self._seen_ids.add(item_id)

        sig = _shingle_minhash(clean)
        # Drop near-duplicate wire syndications within 12h unless it is a retraction
        if not scored["is_retraction"]:
            for prev_ts, prev_sig, _ in self._recent_sigs[-150:]:
                if abs((available_ts - prev_ts).total_seconds()) <= 43_200 and _minhash_sim(sig, prev_sig) >= 0.55:
                    return None, {}

        # Match or create narrative cluster (§3.7)
        matched_cid: str | None = None
        for cid, cl in self._clusters.items():
            if (available_ts - cl.latest_ts) > timedelta(hours=24):
                continue
            overlap = bool(set(scored["commodities"]) & cl.commodities)
            if (cl.channel == scored["channel"] and overlap) or _minhash_sim(sig, cl.sig) >= 0.35:
                matched_cid = cid
                break

        if matched_cid is None:
            self._seq += 1
            matched_cid = f"nc-{self._seq:04d}"
            px0 = 0.0
            if panama_prices and scored["commodities"]:
                px0 = panama_prices.get(scored["commodities"][0], 0.0)
            self._clusters[matched_cid] = _LiveCluster(
                cluster_id=matched_cid,
                channel=scored["channel"],
                commodities=set(scored["commodities"]),
                urgency=scored["urgency"],
                price_direction=dict(scored["price_direction"]),
                first_ts=min(publish_ts, available_ts),
                latest_ts=available_ts,
                sig=sig,
                retracted=scored["is_retraction"],
                rumor_only=scored["is_rumor"],
                shock_high=px0,
                shock_low=px0,
                relevant=set(scored["relevant"]),
                tier1=tier1,
            )
            novelty = 1.0
        else:
            cl = self._clusters[matched_cid]
            cl.item_count += 1
            cl.latest_ts = max(cl.latest_ts, available_ts)
            cl.commodities.update(scored["commodities"])
            cl.urgency = max(cl.urgency, scored["urgency"])
            cl.price_direction.update(scored["price_direction"])
            cl.relevant.update(scored["relevant"])
            cl.tier1 = cl.tier1 or tier1
            if not scored["is_rumor"]:
                cl.rumor_only = False
            if scored["is_retraction"]:
                cl.retracted = True
                self.retracted_clusters.add(matched_cid)
            novelty = 1.0 / math.sqrt(cl.item_count)

        self._recent_sigs.append((available_ts, sig, matched_cid))
        item = ScoredNewsItem(
            item_id=item_id,
            source=source,
            tier1=tier1,
            publish_ts=publish_ts,
            available_ts=available_ts,
            headline=clean,
            sandboxed_prompt=scored["wrapped"],
            channel=scored["channel"],
            commodities=scored["commodities"],
            fear_pressure=scored["fear_pressure"],
            price_direction=scored["price_direction"],
            urgency=scored["urgency"],
            is_rumor=scored["is_rumor"],
            is_retraction=scored["is_retraction"],
            cluster_id=matched_cid,
            url=url if url.startswith(("https://", "http://")) else "",
            relevant=tuple(scored["relevant"]),
        )
        self.items.append(item)
        if len(self.items) > 300:
            self.items = self.items[-300:]

        # Compute positive impulse contribution per affected commodity (§3.1)
        impulses: dict[str, float] = {}
        for root, fp in item.fear_pressure.items():
            if fp > 0.0:
                impulses[root] = round(fp * item.urgency * novelty, 4)
        return item, impulses

    def update_shock_range(self, root: str, high: float, low: float, bar_ts: datetime) -> None:
        """Track the per-root price range of each cluster from its first appearance until the 12h post-shock-hold
        window closes, so ``post_shock_hold`` can confirm the move is actually holding (price vs range midpoint)."""
        if not (math.isfinite(high) and math.isfinite(low)) or high < low:
            return
        for cl in self._clusters.values():
            if root not in cl.commodities:
                continue
            age = (bar_ts - cl.first_ts).total_seconds()
            if age < 0:
                continue
            if age > 720.0 * 60.0:  # beyond the 12h post-shock-hold window nothing more is recorded
                continue
            cl.shock_high_by_root[root] = max(cl.shock_high_by_root.get(root, high), high)
            cl.shock_low_by_root[root] = min(cl.shock_low_by_root.get(root, low), low)

    def active_summaries(self, now: datetime) -> list[NarrativeClusterSummary]:
        out: list[NarrativeClusterSummary] = []
        for cl in self._clusters.values():
            if (now - cl.latest_ts) <= timedelta(hours=18) and cl.commodities:
                out.append(
                    NarrativeClusterSummary(
                        cluster_id=cl.cluster_id,
                        channel=cl.channel,
                        commodities=tuple(sorted(cl.commodities)),
                        urgency=cl.urgency,
                        price_direction=dict(cl.price_direction),
                        first_ts=cl.first_ts,
                        latest_ts=cl.latest_ts,
                        shock_high=cl.shock_high,
                        shock_low=cl.shock_low,
                        retracted=cl.retracted,
                        rumor_only=cl.rumor_only,
                        relevant=tuple(sorted(cl.relevant)),
                        tier1=cl.tier1,
                        item_count=cl.item_count,
                        shock_high_by_root=dict(cl.shock_high_by_root),
                        shock_low_by_root=dict(cl.shock_low_by_root),
                    )
                )
        return sorted(out, key=lambda c: c.latest_ts, reverse=True)


def _parse_rss_pubdate(raw_date: str | None, fallback: datetime) -> datetime:
    if not raw_date:
        return fallback
    txt = raw_date.strip()
    try:
        dt = email.utils.parsedate_to_datetime(txt)
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return fallback


def poll_live_commodity_wires(
    tracker: NarrativeClusterTracker,
    now_utc: datetime | None = None,
    panama_prices: dict[str, float] | None = None,
    timeout: float = HTTP_TIMEOUT_S,
) -> tuple[list[ScoredNewsItem], dict[str, float], dict[str, str]]:
    """Poll all primary & financial RSS feeds; returns ``(new_items, impulses_by_root, wire_health)``."""
    now = now_utc or datetime.now(UTC)
    new_items: list[ScoredNewsItem] = []
    agg_impulses: dict[str, float] = {}
    health: dict[str, str] = {}

    for source, url, tier1 in RSS_FEEDS:
        try:
            xml_bytes = http_get_bytes(url, timeout=timeout)
            root_el = ET_XML.fromstring(xml_bytes)
            entries = root_el.findall(".//item") or root_el.findall(".//{http://www.w3.org/2005/Atom}entry")
            health[source] = f"ok ({len(entries)})"
            for entry in entries[:18]:
                title = entry.findtext("title") or entry.findtext("{http://www.w3.org/2005/Atom}title") or ""
                pub_raw = (
                    entry.findtext("pubDate")
                    or entry.findtext("{http://purl.org/dc/elements/1.1/}date")
                    or entry.findtext("{http://www.w3.org/2005/Atom}updated")
                )
                pub_ts = _parse_rss_pubdate(pub_raw, now)
                link_el = entry.find("{http://www.w3.org/2005/Atom}link")
                link = (entry.findtext("link") or (link_el.get("href", "") if link_el is not None else "")).strip()
                # Ignore stale archive items older than 72 hours so startup doesn't false-shock
                if (now - pub_ts) > timedelta(hours=72):
                    continue
                avail_ts = max(pub_ts, now)
                item, imp = tracker.ingest(
                    headline=title,
                    source=source,
                    tier1=tier1,
                    publish_ts=pub_ts,
                    available_ts=avail_ts,
                    panama_prices=panama_prices,
                    url=link,
                )
                if item is not None and item.commodities:
                    new_items.append(item)
                    # Only items published within the last 30 minutes inject live fast-channel shock
                    if (now - pub_ts) <= timedelta(minutes=30):
                        for r_code, v in imp.items():
                            agg_impulses[r_code] = agg_impulses.get(r_code, 0.0) + v
        except Exception as exc:
            health[source] = f"degraded: {type(exc).__name__}"

    return new_items, agg_impulses, health

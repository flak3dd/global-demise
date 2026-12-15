"""Passive CME calendar-spread / ICS slippage & liquidity telemetry collector (zero trading, zero trials).

Empirically measures real market calendar-spread bid-ask width vs. mid and leg synchronization skew
across CME commodities and financials over weeks of market time, never fabricating bid/ask quotes:

* ``ibkr_l1``: IBKR Client Portal ``/iserver/marketdata/snapshot`` (true L1 F1/F2 bid/ask & native ICS combo).
* ``barchart_l1``: Barchart OnDemand ``getQuote`` with ``bid,ask,bidSize,askSize,lastPrice,volume`` (true L1).
* ``cnbc_last_only``: Public CNBC fallback explicitly flagged ``l1_bid_ask_available=0``; logs F1/F2 last,
  volume, timestamp skew (``|t_f1 - t_f2|``), and intraday 5-min spread jump ticks (``|Δ(F1 - F2)|``).
"""

from __future__ import annotations

import json
import math
import sqlite3
import urllib.parse
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from macrosentiment.core.commodity import (
    COMMODITY_17_ROOTS,
    ET,
    SPECS,
    cycle_contracts,
    globex_session_active,
    holidays_for_range,
)
from macrosentiment.data.barchart import (
    BarchartClient,
    barchart_contract_code,
    parse_barchart_price,
    parse_barchart_volume,
)
from macrosentiment.data.commodities_feed import http_get_bytes

TelemetrySource = Literal["ibkr_l1", "barchart_l1", "cnbc_last_only"]

DEFAULT_ICS_ROOTS: tuple[str, ...] = COMMODITY_17_ROOTS

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ics_spread_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    root TEXT NOT NULL,
    source TEXT NOT NULL,
    l1_bid_ask_available INTEGER NOT NULL,
    session_kind TEXT NOT NULL,
    f1_contract TEXT NOT NULL,
    f2_contract TEXT NOT NULL,
    f1_last REAL,
    f1_bid REAL,
    f1_ask REAL,
    f1_vol REAL,
    f2_last REAL,
    f2_bid REAL,
    f2_ask REAL,
    f2_vol REAL,
    spread_last REAL,
    spread_mid REAL,
    two_leg_half_spread_ticks REAL,
    two_leg_half_spread_usd REAL,
    native_ics_bid REAL,
    native_ics_ask REAL,
    native_ics_half_spread_ticks REAL,
    native_ics_half_spread_usd REAL,
    leg_ts_skew_s REAL,
    tick_size REAL NOT NULL,
    point_value REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ics_root_ts ON ics_spread_samples(root, ts_utc);
CREATE INDEX IF NOT EXISTS idx_ics_source ON ics_spread_samples(source, root);
"""


@dataclass(frozen=True)
class IcsSpreadSample:
    ts_utc: str
    root: str
    source: TelemetrySource
    l1_bid_ask_available: bool
    session_kind: str  # "rth" | "globex" | "closed"
    f1_contract: str
    f2_contract: str
    f1_last: float | None
    f1_bid: float | None
    f1_ask: float | None
    f1_vol: float | None
    f2_last: float | None
    f2_bid: float | None
    f2_ask: float | None
    f2_vol: float | None
    spread_last: float | None
    spread_mid: float | None
    two_leg_half_spread_ticks: float | None
    two_leg_half_spread_usd: float | None
    native_ics_bid: float | None
    native_ics_ask: float | None
    native_ics_half_spread_ticks: float | None
    native_ics_half_spread_usd: float | None
    leg_ts_skew_s: float | None
    tick_size: float
    point_value: float


def classify_session_kind(root: str, now_utc: datetime) -> str:
    """Classify current CME session as ``rth``, ``globex``, or ``closed``."""
    spec = SPECS[root]
    hol = holidays_for_range(now_utc.year - 1, now_utc.year + 1)
    if not globex_session_active(spec, now_utc, hol):
        return "closed"
    et = now_utc.astimezone(ET)
    mins = et.hour * 60 + et.minute
    if 9 * 60 <= mins <= 14 * 60 + 30:
        return "rth"
    return "globex"


def open_ics_telemetry_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), timeout=10.0)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(_SCHEMA)
    return con


def record_ics_samples(db_path: Path, samples: Sequence[IcsSpreadSample]) -> int:
    """Append passive telemetry snapshots to SQLite; returns rows inserted."""
    if not samples:
        return 0
    con = open_ics_telemetry_db(db_path)
    try:
        rows = [
            (
                s.ts_utc,
                s.root,
                s.source,
                1 if s.l1_bid_ask_available else 0,
                s.session_kind,
                s.f1_contract,
                s.f2_contract,
                s.f1_last,
                s.f1_bid,
                s.f1_ask,
                s.f1_vol,
                s.f2_last,
                s.f2_bid,
                s.f2_ask,
                s.f2_vol,
                s.spread_last,
                s.spread_mid,
                s.two_leg_half_spread_ticks,
                s.two_leg_half_spread_usd,
                s.native_ics_bid,
                s.native_ics_ask,
                s.native_ics_half_spread_ticks,
                s.native_ics_half_spread_usd,
                s.leg_ts_skew_s,
                s.tick_size,
                s.point_value,
            )
            for s in samples
        ]
        con.executemany(
            """
            INSERT INTO ics_spread_samples (
                ts_utc, root, source, l1_bid_ask_available, session_kind,
                f1_contract, f2_contract,
                f1_last, f1_bid, f1_ask, f1_vol,
                f2_last, f2_bid, f2_ask, f2_vol,
                spread_last, spread_mid,
                two_leg_half_spread_ticks, two_leg_half_spread_usd,
                native_ics_bid, native_ics_ask,
                native_ics_half_spread_ticks, native_ics_half_spread_usd,
                leg_ts_skew_s, tick_size, point_value
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows,
        )
        con.commit()
        return len(rows)
    finally:
        con.close()


def build_ics_sample(
    *,
    root: str,
    source: TelemetrySource,
    now_utc: datetime,
    f1_contract: str,
    f2_contract: str,
    f1_last: float | None = None,
    f1_bid: float | None = None,
    f1_ask: float | None = None,
    f1_vol: float | None = None,
    f2_last: float | None = None,
    f2_bid: float | None = None,
    f2_ask: float | None = None,
    f2_vol: float | None = None,
    native_ics_bid: float | None = None,
    native_ics_ask: float | None = None,
    leg_ts_skew_s: float | None = None,
) -> IcsSpreadSample:
    """Compute half-spread telemetry fields honestly without fabricating missing L1 quotes."""
    spec = SPECS[root]
    tick = float(spec.tick)
    pv = float(spec.point_value)

    valid_f1_l1 = (
        f1_bid is not None
        and f1_ask is not None
        and math.isfinite(f1_bid)
        and math.isfinite(f1_ask)
        and f1_ask >= f1_bid
    )
    valid_f2_l1 = (
        f2_bid is not None
        and f2_ask is not None
        and math.isfinite(f2_bid)
        and math.isfinite(f2_ask)
        and f2_ask >= f2_bid
    )
    valid_ics_l1 = (
        native_ics_bid is not None
        and native_ics_ask is not None
        and math.isfinite(native_ics_bid)
        and math.isfinite(native_ics_ask)
        and native_ics_ask >= native_ics_bid
    )
    has_l1 = bool((valid_f1_l1 and valid_f2_l1) or valid_ics_l1)

    spread_last = (
        round(f1_last - f2_last, 8)
        if (f1_last is not None and f2_last is not None and math.isfinite(f1_last) and math.isfinite(f2_last))
        else None
    )
    spread_mid: float | None = None
    two_leg_ticks: float | None = None
    two_leg_usd: float | None = None
    if valid_f1_l1 and valid_f2_l1:
        assert f1_bid is not None and f1_ask is not None and f2_bid is not None and f2_ask is not None
        f1_mid = 0.5 * (f1_bid + f1_ask)
        f2_mid = 0.5 * (f2_bid + f2_ask)
        spread_mid = round(f1_mid - f2_mid, 8)
        # Crossing both legs pays half-spread on F1 + half-spread on F2
        half_pts = 0.5 * ((f1_ask - f1_bid) + (f2_ask - f2_bid))
        two_leg_ticks = round(half_pts / tick, 4) if tick > 0.0 else None
        two_leg_usd = round(half_pts * pv, 4)

    ics_ticks: float | None = None
    ics_usd: float | None = None
    if valid_ics_l1:
        assert native_ics_bid is not None and native_ics_ask is not None
        if spread_mid is None:
            spread_mid = round(0.5 * (native_ics_bid + native_ics_ask), 8)
        ics_half_pts = 0.5 * (native_ics_ask - native_ics_bid)
        ics_ticks = round(ics_half_pts / tick, 4) if tick > 0.0 else None
        ics_usd = round(ics_half_pts * pv, 4)

    return IcsSpreadSample(
        ts_utc=now_utc.astimezone(UTC).isoformat(),
        root=root,
        source=source,
        l1_bid_ask_available=has_l1,
        session_kind=classify_session_kind(root, now_utc),
        f1_contract=f1_contract,
        f2_contract=f2_contract,
        f1_last=f1_last,
        f1_bid=f1_bid if valid_f1_l1 else None,
        f1_ask=f1_ask if valid_f1_l1 else None,
        f1_vol=f1_vol,
        f2_last=f2_last,
        f2_bid=f2_bid if valid_f2_l1 else None,
        f2_ask=f2_ask if valid_f2_l1 else None,
        f2_vol=f2_vol,
        spread_last=spread_last,
        spread_mid=spread_mid,
        two_leg_half_spread_ticks=two_leg_ticks,
        two_leg_half_spread_usd=two_leg_usd,
        native_ics_bid=native_ics_bid if valid_ics_l1 else None,
        native_ics_ask=native_ics_ask if valid_ics_l1 else None,
        native_ics_half_spread_ticks=ics_ticks,
        native_ics_half_spread_usd=ics_usd,
        leg_ts_skew_s=round(leg_ts_skew_s, 2) if (leg_ts_skew_s is not None and math.isfinite(leg_ts_skew_s)) else None,
        tick_size=tick,
        point_value=pv,
    )


def _parse_quote_num(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    s = str(raw).strip().replace(",", "")
    if not s or s in ("-", "--", "N/A", "null", "None"):
        return None
    try:
        val = float(s)
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def _parse_iso_ts(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if len(s) >= 5 and (s[-5] in "+-") and s[-3] != ":":
        s = s[:-2] + ":" + s[-2:]
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def sample_barchart_l1(
    client: BarchartClient,
    roots: Sequence[str] = DEFAULT_ICS_ROOTS,
    *,
    now_utc: datetime | None = None,
) -> list[IcsSpreadSample]:
    """Sample true L1 bid/ask for active F1 and F2 contracts via Barchart OnDemand ``getQuote``."""
    now = now_utc or datetime.now(UTC)
    today = now.astimezone(ET).date()
    hol = holidays_for_range(today.year - 1, today.year + 2)

    pairs: dict[str, tuple[str, str]] = {}
    syms: list[str] = []
    for r in roots:
        spec = SPECS[r]
        c1, c2 = cycle_contracts(spec, today, count=2, buffer_bdays=5, hol=hol)
        s1 = barchart_contract_code(r, c1[0], c1[1])
        s2 = barchart_contract_code(r, c2[0], c2[1])
        pairs[r] = (s1, s2)
        syms.extend([s1, s2])

    payload = client._get_json(
        "getQuote",
        {"symbols": ",".join(syms), "fields": "bid,ask,bidSize,askSize,lastPrice,volume,tradeTimestamp"},
        timeout=8.0,
    )
    by_sym = {str(row.get("symbol", "")).upper(): row for row in client._results(payload)}

    out: list[IcsSpreadSample] = []
    for r, (s1, s2) in pairs.items():
        q1 = by_sym.get(s1.upper())
        q2 = by_sym.get(s2.upper())
        if not q1 or not q2:
            continue
        t1 = _parse_iso_ts(q1.get("tradeTimestamp") or q1.get("serverTimestamp"))
        t2 = _parse_iso_ts(q2.get("tradeTimestamp") or q2.get("serverTimestamp"))
        skew = abs((t1 - t2).total_seconds()) if (t1 and t2) else None
        out.append(
            build_ics_sample(
                root=r,
                source="barchart_l1",
                now_utc=now,
                f1_contract=s1,
                f2_contract=s2,
                f1_last=parse_barchart_price(q1.get("lastPrice"), r),
                f1_bid=parse_barchart_price(q1.get("bid"), r),
                f1_ask=parse_barchart_price(q1.get("ask"), r),
                f1_vol=parse_barchart_volume(q1.get("volume")),
                f2_last=parse_barchart_price(q2.get("lastPrice"), r),
                f2_bid=parse_barchart_price(q2.get("bid"), r),
                f2_ask=parse_barchart_price(q2.get("ask"), r),
                f2_vol=parse_barchart_volume(q2.get("volume")),
                leg_ts_skew_s=skew,
            )
        )
    return out


def sample_cnbc_last_only(
    roots: Sequence[str] = DEFAULT_ICS_ROOTS,
    *,
    now_utc: datetime | None = None,
    timeout: float = 8.0,
) -> list[IcsSpreadSample]:
    """Public CNBC passive snapshot (explicitly ``l1_bid_ask_available=False``; never fabricates bid/ask)."""
    now = now_utc or datetime.now(UTC)
    sym_map: dict[str, tuple[str, str]] = {}
    syms: list[str] = []
    for r in roots:
        cr = SPECS[r].cnbc_root
        s1, s2 = f"@{cr}.1", f"@{cr}.2"
        sym_map[r] = (s1, s2)
        syms.extend([s1, s2])

    by_sym: dict[str, dict[str, Any]] = {}
    for i in range(0, len(syms), 24):
        chunk = "|".join(syms[i : i + 24])
        url = (
            "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol?"
            + urllib.parse.urlencode(
                {"symbols": chunk, "requestMethod": "itv", "noform": "1", "exthrs": "1", "output": "json"}
            )
        )
        raw = json.loads(http_get_bytes(url, timeout=timeout).decode("utf-8", errors="replace"))
        fq = (raw.get("FormattedQuoteResult") or {}).get("FormattedQuote") or []
        if isinstance(fq, dict):
            fq = [fq]
        for q in fq:
            sym = str(q.get("symbol") or "").upper()
            if sym:
                by_sym[sym] = q

    out: list[IcsSpreadSample] = []
    for r, (s1, s2) in sym_map.items():
        q1 = by_sym.get(s1.upper())
        q2 = by_sym.get(s2.upper())
        if not q1 or not q2:
            continue
        p1 = _parse_quote_num(q1.get("last"))
        p2 = _parse_quote_num(q2.get("last"))
        if p1 is None or p2 is None:
            continue
        t1 = _parse_iso_ts(q1.get("last_time"))
        t2 = _parse_iso_ts(q2.get("last_time"))
        skew = abs((t1 - t2).total_seconds()) if (t1 and t2) else None
        out.append(
            build_ics_sample(
                root=r,
                source="cnbc_last_only",
                now_utc=now,
                f1_contract=s1,
                f2_contract=s2,
                f1_last=p1,
                f1_vol=_parse_quote_num(q1.get("volume")),
                f2_last=p2,
                f2_vol=_parse_quote_num(q2.get("volume")),
                leg_ts_skew_s=skew,
            )
        )
    return out


def _quantile(vals: Sequence[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    pos = max(0.0, min(1.0, q)) * (len(s) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(s) - 1)
    return round(s[lo] + (s[hi] - s[lo]) * (pos - lo), 4)


def summarize_ics_telemetry(db_path: Path) -> dict[str, Any]:
    """Summarize empirical L1 half-spreads (ticks & USD), leg skew, and intraday spread jumps per root."""
    if not db_path.is_file():
        return {"exists": False, "total_samples": 0, "by_root": {}}
    con = open_ics_telemetry_db(db_path)
    try:
        rows = con.execute(
            """
            SELECT ts_utc, root, source, l1_bid_ask_available, session_kind,
                   spread_last, two_leg_half_spread_ticks, two_leg_half_spread_usd,
                   native_ics_half_spread_ticks, native_ics_half_spread_usd,
                   leg_ts_skew_s, tick_size
            FROM ics_spread_samples
            ORDER BY root, ts_utc
            """
        ).fetchall()
    finally:
        con.close()

    by_root_raw: dict[str, list[tuple[Any, ...]]] = {}
    sources_seen: dict[str, int] = {}
    for r in rows:
        by_root_raw.setdefault(str(r[1]), []).append(r)
        sources_seen[str(r[2])] = sources_seen.get(str(r[2]), 0) + 1

    by_root: dict[str, dict[str, Any]] = {}
    for root, rlist in sorted(by_root_raw.items()):
        l1_two_ticks = [float(x[6]) for x in rlist if x[6] is not None]
        l1_two_usd = [float(x[7]) for x in rlist if x[7] is not None]
        l1_ics_ticks = [float(x[8]) for x in rlist if x[8] is not None]
        l1_ics_usd = [float(x[9]) for x in rlist if x[9] is not None]
        skews = [float(x[10]) for x in rlist if x[10] is not None]
        # Consecutive intraday spread jumps (same session day, nonzero tick change)
        jumps_ticks: list[float] = []
        for i in range(1, len(rlist)):
            prev_sp, cur_sp = rlist[i - 1][5], rlist[i][5]
            tick = float(rlist[i][11])
            if (
                prev_sp is not None
                and cur_sp is not None
                and tick > 0.0
                and str(rlist[i - 1][0])[:10] == str(rlist[i][0])[:10]
            ):
                jumps_ticks.append(abs(float(cur_sp) - float(prev_sp)) / tick)

        by_root[root] = {
            "samples": len(rlist),
            "l1_samples": sum(1 for x in rlist if int(x[3]) == 1),
            "two_leg_half_spread_ticks": {
                "p50": _quantile(l1_two_ticks, 0.50),
                "p75": _quantile(l1_two_ticks, 0.75),
                "p90": _quantile(l1_two_ticks, 0.90),
            },
            "two_leg_half_spread_usd": {
                "p50": _quantile(l1_two_usd, 0.50),
                "p90": _quantile(l1_two_usd, 0.90),
            },
            "native_ics_half_spread_ticks": {
                "p50": _quantile(l1_ics_ticks, 0.50),
                "p90": _quantile(l1_ics_ticks, 0.90),
            },
            "native_ics_half_spread_usd": {
                "p50": _quantile(l1_ics_usd, 0.50),
                "p90": _quantile(l1_ics_usd, 0.90),
            },
            "leg_ts_skew_s_p50": _quantile(skews, 0.50),
            "intraday_step_jump_ticks_p50": _quantile(jumps_ticks, 0.50),
            "intraday_step_jump_ticks_p90": _quantile(jumps_ticks, 0.90),
            "rth_samples": sum(1 for x in rlist if x[4] == "rth"),
            "globex_samples": sum(1 for x in rlist if x[4] == "globex"),
        }

    return {
        "exists": True,
        "db_path": str(db_path),
        "total_samples": len(rows),
        "sources": sources_seen,
        "span_utc": [rows[0][0], rows[-1][0]] if rows else [],
        "by_root": by_root,
    }


def sample_as_dict(s: IcsSpreadSample) -> dict[str, Any]:
    return asdict(s)


__all__ = [
    "DEFAULT_ICS_ROOTS",
    "IcsSpreadSample",
    "TelemetrySource",
    "build_ics_sample",
    "classify_session_kind",
    "open_ics_telemetry_db",
    "record_ics_samples",
    "sample_as_dict",
    "sample_barchart_l1",
    "sample_cnbc_last_only",
    "summarize_ics_telemetry",
]

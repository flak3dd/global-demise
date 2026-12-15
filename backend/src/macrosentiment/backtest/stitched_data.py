"""Stitched roll-adjusted continuous CME futures + historical PIT IV/COT data pipeline.

Replaces both the upward-drifting synthetic feed and single-contract deferred lookback with:
1. True multi-contract roll-calendar stitching (``stitch_multi_contract_series``) using
   ``core.commodity.cycle_contracts`` and Panama additive back-adjustment so contract roll jumps
   never contaminate returns, ATR, EMAs, or TSMOM momentum.
2. Multi-year real CME archive fetcher (``fetch_historical_stitched_universe``) pulling up to 10
   years of continuous front-month futures + active curve contracts (F1/F2/F3), paginated 10-year
   PIT CFTC Disaggregated COT (Friday 15:30 ET release gating via ``pit.cot_available_ts``),
   PIT Cboe OVX/GVZ volatility histories, and macro drivers (.VIX, .DXY, RBOB, HO).
3. Local CSV/Databento individual-contract loader (``load_contracts_from_csv_dir``) so purchased
   multi-contract archives feed directly into exact ``stitch_multi_contract_series``.
"""

from __future__ import annotations

import csv
import gzip
import json
import math
import os
import pickle
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from macrosentiment.core.commodity import (
    ALL_35_ROOTS,
    CORE_8_ROOTS,
    ET,
    MONTH_CODES,
    SPECS,
    UNIVERSE_ORDER,
    ContractSpec,
    contract_code,
    cycle_contracts,
    holidays_for_range,
    provider_contract_code,
    settlement_utc,
    time_to_expiry_years,
)
from macrosentiment.core.features import CommodityBar
from macrosentiment.core.pit import PITRecord, asof, cot_available_ts
from macrosentiment.data.barchart import (
    BARCHART_MACRO_SYMBOLS,
    DEFAULT_BARCHART_BASE_URL,
    BarchartClient,
    barchart_continuous_symbol,
    barchart_contract_code,
)
from macrosentiment.data.commodities_feed import (
    UniverseWarmupBundle,
    _fetch_cnbc_bars,
    _parse_daily_map,
    _sanitize_cnbc_ohlc,
)
from macrosentiment.data.sentiment_live import (
    HTTP_TIMEOUT_S,
    fetch_cboe_vol_history,
    http_get_bytes,
)

OHLCV = tuple[float, float, float, float, float]

# CNBC continuous front-month symbols derived dynamically for all registered CME/CBOT/NYMEX/COMEX/ICE roots.
CONTINUOUS_CNBC_SYMBOL: dict[str, str] = {r: sp.provider_symbol for r, sp in SPECS.items()}

_CONTRACT_RE = re.compile(r"^([A-Z0-9]{1,4})([FGHJKMNQUVXZ])(\d{2}|\d{4})$")


@dataclass
class StitchedUniverseMetadata:
    source: str
    years_requested: int
    start_date: str | None = None
    end_date: str | None = None
    roots: dict[str, dict[str, object]] = field(default_factory=dict)
    cot_records: int = 0
    ovx_days: int = 0
    gvz_days: int = 0



def _prior_close(series: dict[date, float] | None, d: date, max_back_days: int = 10) -> float | None:
    """Latest value strictly BEFORE ``d`` (point-in-time safe for closes published after the commodity settlement).

    Cboe OVX/GVZ settle 16:00-16:15 ET, VIX 16:15 ET and DXY 17:00 ET - all later than the 13:30-14:30 ET commodity
    settlements, so the same-day value would be 1.5-3.5h of look-ahead. RBOB/HO settle with CL (14:30 ET) and stay
    same-day.
    """
    if not series:
        return None
    for k in range(1, max_back_days + 1):
        v = series.get(d - timedelta(days=k))
        if v is not None:
            return v
    return None


def parse_contract_symbol(symbol: str) -> tuple[str, int, int] | None:
    """Parse ``CLZ24``, ``@CLZ24``, ``MCLF2027``, ``CH26``, ``6EH26``, ``E6H26`` -> ``(root, year, month)``."""
    raw = symbol.strip().upper().lstrip("@").split(".")[0]
    m = _CONTRACT_RE.match(raw)
    if not m:
        return None
    prefix, mcode, yr_s = m.groups()
    month = MONTH_CODES.index(mcode) + 1
    year = int(yr_s) if len(yr_s) == 4 else (2000 + int(yr_s))

    # Map standard, micro, CNBC, and Barchart-alias prefixes back to canonical root.
    if prefix in SPECS:
        root = prefix
    else:
        root_match = next(
            (
                r
                for r, sp in SPECS.items()
                if sp.micro == prefix or sp.cnbc_root == prefix or (sp.barchart_root and sp.barchart_root == prefix)
            ),
            None,
        )
        if root_match is None:
            return None
        root = root_match
    return root, year, month


# ---- 1. Paginated Multi-Year PIT CFTC Disaggregated COT -------------------------------------


def fetch_pit_cot_history(
    *,
    years: int = 10,
    page_size: int = 2000,
    max_rows: int | None = None,
    timeout: float = max(HTTP_TIMEOUT_S, 15.0),
) -> list[PITRecord]:
    """Fetch multi-year CFTC Disaggregated COT (Socrata 72hh-3qpy) gated strictly via Friday 15:30 ET."""
    code_to_root = {spec.cftc_code: root for root, spec in SPECS.items() if spec.cftc_code}
    codes_sql = ",".join(f"'{c}'" for c in sorted(code_to_root))
    cutoff = (datetime.now(UTC) - timedelta(days=int(years * 366 + 90))).date().isoformat()
    hol = holidays_for_range(max(2006, datetime.now(UTC).year - years - 2), datetime.now(UTC).year + 3)
    eff_max_rows = (
        int(max_rows)
        if max_rows is not None
        else max(50_000, len(code_to_root) * max(1, int(years) + 1) * 60)
    )

    raw_rows: list[dict] = []
    offset = 0
    while offset < eff_max_rows:
        params = {
            "$select": (
                "cftc_contract_market_code,report_date_as_yyyy_mm_dd,"
                "open_interest_all,m_money_positions_long_all,m_money_positions_short_all"
            ),
            "$where": (
                f"cftc_contract_market_code in({codes_sql}) "
                f"AND report_date_as_yyyy_mm_dd >= '{cutoff}'"
            ),
            "$order": "report_date_as_yyyy_mm_dd DESC",
            "$limit": str(min(page_size, eff_max_rows - offset)),
            "$offset": str(offset),
        }
        url = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json?" + urllib.parse.urlencode(params)
        batch = json.loads(http_get_bytes(url, timeout=timeout).decode("utf-8", errors="replace"))
        if not batch:
            break
        raw_rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += len(batch)

    records: list[PITRecord] = []
    seen: set[tuple[str, date]] = set()
    for row in raw_rows:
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
        if oi <= 0.0 or (root, rep_date) in seen:
            continue
        seen.add((root, rep_date))

        # Holiday-shifted Monday/Wednesday report dates map to that week's Tuesday for release rules.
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
    records.sort(key=lambda r: r.available_ts)
    return records


# ---- 2. Exact Multi-Contract Roll-Adjusted Stitcher -----------------------------------------


def stitch_multi_contract_series(
    spec: ContractSpec,
    contracts: dict[tuple[int, int], dict[date, OHLCV]],
    *,
    pit_records: list[PITRecord] = (),
    iv_by_date: dict[date, float] | None = None,
    rr25_by_date: dict[date, float] | None = None,
    vix_by_date: dict[date, float] | None = None,
    dxy_chg20_by_date: dict[date, float] | None = None,
    rb_by_date: dict[date, float] | None = None,
    ho_by_date: dict[date, float] | None = None,
    tbill_rate: float = 0.0425,
    buffer_bdays: int = 5,
    hol: frozenset[date] | None = None,
) -> list[CommodityBar]:
    """Build exact roll-calendar stitched ``CommodityBar`` history from individual contract OHLCV.

    * On every trading day ``d``, selects active cycle contracts ``(c1, c2, c3)`` via
      ``cycle_contracts(spec, d, count=3)`` — strictly before notice/expiry.
    * Day-over-day ``held_ret_1d`` and ``pnl_pts_1d`` are ALWAYS computed on the SAME contract
      held from ``d_prev`` into ``d`` (zero splice contamination).
    * Additive Panama back-adjustment removes every roll jump so ``panama_open/high/low/close``
      equals a continuous, jump-free price series anchored to the final settlement close.
    """
    all_dates = sorted({d for cmap in contracts.values() for d in cmap})
    if not all_dates:
        return []
    hol_set = hol if hol is not None else holidays_for_range(all_dates[0].year - 1, all_dates[-1].year + 3)

    # First pass: determine active contract & roll jumps forward, then back-adjust Panama to final bar.
    staged: list[dict] = []
    prev_h: tuple[int, int] | None = None
    prev_close_on_prev_h: float | None = None
    cum_roll_adj = 0.0  # cumulative shift to keep Panama continuous moving forward

    for d in all_dates:
        c_list = cycle_contracts(spec, d, count=3, buffer_bdays=buffer_bdays, hol=hol_set)
        c1, c2, c3 = c_list[0], c_list[1], c_list[2]
        if c1 not in contracts or d not in contracts[c1]:
            # Fallback to nearest available listed contract strictly on/after c1 if a roll month is missing
            avail = sorted(k for k, cmap in contracts.items() if k >= c1 and d in cmap)
            if not avail:
                continue
            c1 = avail[0]
            if len(avail) >= 2:
                c2 = avail[1]
            if len(avail) >= 3:
                c3 = avail[2]

        o, h, lo, c, vol = contracts[c1][d]
        f2_px = contracts.get(c2, {}).get(d, (o, h, lo, c, vol))[3]
        f3_px = contracts.get(c3, {}).get(d, (o, h, lo, f2_px, vol))[3]
        c12 = (c1[0] + 1, c1[1])
        c12_row = contracts.get(c12, {}).get(d)
        f12m_px = c12_row[3] if (c12_row is not None and math.isfinite(c12_row[3]) and c12_row[3] > 0.0) else None

        rolled = prev_h is not None and prev_h != c1
        ret_1d: float | None = None
        pnl_1d = 0.0

        if prev_h is not None and prev_close_on_prev_h is not None:
            if not rolled:
                pnl_1d = c - prev_close_on_prev_h
                ret_1d = (c / prev_close_on_prev_h - 1.0) if prev_close_on_prev_h > 1e-6 else None
            else:
                # True held-contract return: close of outgoing contract on roll day vs prior close.
                outgoing_today = contracts.get(prev_h, {}).get(d)
                if outgoing_today is not None:
                    out_c = outgoing_today[3]
                    pnl_1d = out_c - prev_close_on_prev_h
                    ret_1d = (out_c / prev_close_on_prev_h - 1.0) if prev_close_on_prev_h > 1e-6 else None
                    roll_gap = c - out_c
                else:
                    # Outgoing contract missing on roll day: use intraday move of incoming contract
                    # so the inter-contract gap (open - prev_close) never contaminates return.
                    pnl_1d = c - o
                    ret_1d = (c / o - 1.0) if o > 1e-6 else None
                    roll_gap = o - prev_close_on_prev_h
                cum_roll_adj -= roll_gap

        staged.append(
            {
                "d": d,
                "c1": c1,
                "c2": c2,
                "c3": c3,
                "ohlcv": (o, h, lo, c, vol),
                "f2": f2_px,
                "f3": f3_px,
                "c12": c12,
                "f12m": f12m_px,
                "ret_1d": ret_1d,
                "pnl_1d": pnl_1d,
                "rolled": rolled,
                "cum_adj": cum_roll_adj,
            }
        )
        prev_h = c1
        prev_close_on_prev_h = c

    if not staged:
        return []

    # Back-adjust Panama so the latest bar satisfies panama_close == close (standard CME Panama convention).
    final_adj = staged[-1]["cum_adj"]
    bars: list[CommodityBar] = []
    for row in staged:
        d: date = row["d"]
        c1, c2, c3 = row["c1"], row["c2"], row["c3"]
        o, h, lo, c, vol = row["ohlcv"]
        poff = row["cum_adj"] - final_adj
        ts = settlement_utc(spec, d)

        iv_val = _prior_close(iv_by_date, d)
        rr_val = _prior_close(rr25_by_date, d)
        cot_rec = asof(pit_records, f"cot_mm_net_{spec.root}", ts) if pit_records else None
        oi_rec = asof(pit_records, f"cot_oi_{spec.root}", ts) if pit_records else None

        tau1_v = time_to_expiry_years(spec, *c1, d, hol_set)
        f12m_v: float | None = row["f12m"]
        tau12m_v: float | None = None
        if f12m_v is not None:
            t12 = time_to_expiry_years(spec, *row["c12"], d, hol_set)
            if math.isfinite(t12) and t12 > tau1_v:
                tau12m_v = t12
            else:
                f12m_v = None

        bars.append(
            CommodityBar(
                ts=ts,
                root=spec.root,
                held_contract=contract_code(spec, *c1),
                second_contract=contract_code(spec, *c2),
                third_contract=contract_code(spec, *c3),
                open=o,
                high=h,
                low=lo,
                close=c,
                volume=vol,
                panama_open=o + poff,
                panama_high=h + poff,
                panama_low=lo + poff,
                panama_close=c + poff,
                f1=c,
                f2=row["f2"],
                f3=row["f3"],
                tau1=tau1_v,
                tau2=time_to_expiry_years(spec, *c2, d, hol_set),
                tau3=time_to_expiry_years(spec, *c3, d, hol_set),
                front_month=c1[1],
                held_ret_1d=row["ret_1d"],
                pnl_pts_1d=row["pnl_1d"],
                iv30_pct=iv_val,
                rr25=rr_val,
                iv_live=iv_val is not None,
                cot_mm_net_pct_oi=cot_rec.value if cot_rec else None,
                open_interest=oi_rec.value if oi_rec else None,
                rb_price=rb_by_date.get(d) if (spec.root == "CL" and rb_by_date) else None,
                ho_price=ho_by_date.get(d) if (spec.root == "CL" and ho_by_date) else None,
                r_usd=tbill_rate,
                vix=_prior_close(vix_by_date, d),
                dxy_change_20d=_prior_close(dxy_chg20_by_date, d),
                bar_of_day=77,
                session_close=True,
                active_session=True,
                rolled_today=row["rolled"],
                iv_asof=ts if iv_val is not None else None,
                cot_asof=cot_rec.available_ts if cot_rec else None,
                f12m=f12m_v,
                tau12m=tau12m_v,
            )
        )
    return bars


# ---- 3. Continuous-Archive Roll-Adjusted Stitcher (for 5–10y CNBC + Active Curve) -----------


def stitch_continuous_roll_adjusted(
    spec: ContractSpec,
    continuous_front: dict[date, OHLCV],
    *,
    listed_contracts: dict[tuple[int, int], dict[date, OHLCV]] | None = None,
    pit_records: list[PITRecord] = (),
    iv_by_date: dict[date, float] | None = None,
    vix_by_date: dict[date, float] | None = None,
    dxy_chg20_by_date: dict[date, float] | None = None,
    rb_by_date: dict[date, float] | None = None,
    ho_by_date: dict[date, float] | None = None,
    tbill_rate: float = 0.0425,
    buffer_bdays: int = 5,
    hol: frozenset[date] | None = None,
) -> tuple[list[CommodityBar], dict[str, int]]:
    """Build roll-adjusted continuous ``CommodityBar`` history from a continuous front-month feed
    enhanced with any overlapping individual listed contracts (F1/F2/F3).

    * On every CME roll date (``cycle_contracts`` transition), any overnight splice jump
      (``open - prev_close``) is stripped out of ``held_ret_1d`` / ``pnl_pts_1d`` and accumulated
      into the Panama back-adjustment offset so roll gaps never distort ATR, EMA, or TSMOM.
    * Where overlapping listed contracts exist for ``(c1, c2, c3)``, exact observed curve prices
      ``(F1, F2, F3)`` and exact contract roll spreads are used.
    * Where historical expired back-months are unavailable from the free continuous feed, ``f2``
      and ``f3`` fall back to ``f1`` (so ``roll_yield`` is cleanly 0 rather than fabricated!).
    """
    listed = listed_contracts or {}
    days = sorted(continuous_front)
    if not days:
        return [], {"total_days": 0, "observed_curve_days": 0, "roll_events": 0}
    hol_set = hol if hol is not None else holidays_for_range(days[0].year - 1, days[-1].year + 3)

    staged: list[dict] = []
    prev_c1: tuple[int, int] | None = None
    prev_close: float | None = None
    cum_roll_adj = 0.0
    observed_curve_days = 0
    roll_events = 0

    for d in days:
        c1, c2, c3 = cycle_contracts(spec, d, count=3, buffer_bdays=buffer_bdays, hol=hol_set)
        # Prefer exact listed c1 bar when available, else continuous front-month bar.
        if c1 in listed and d in listed[c1]:
            o, h, lo, c, vol = listed[c1][d]
        else:
            o, h, lo, c, vol = continuous_front[d]

        has_f2 = c2 in listed and d in listed[c2]
        has_f3 = c3 in listed and d in listed[c3]
        f2_px = listed[c2][d][3] if has_f2 else c
        f3_px = listed[c3][d][3] if has_f3 else f2_px
        c12 = (c1[0] + 1, c1[1])
        c12_row = listed.get(c12, {}).get(d)
        f12m_px = c12_row[3] if (c12_row is not None and math.isfinite(c12_row[3]) and c12_row[3] > 0.0) else None
        if has_f2:
            observed_curve_days += 1

        rolled = prev_c1 is not None and prev_c1 != c1
        ret_1d: float | None = None
        pnl_1d = 0.0

        if prev_close is not None and prev_c1 is not None:
            if not rolled:
                pnl_1d = c - prev_close
                ret_1d = (c / prev_close - 1.0) if prev_close > 1e-6 else None
            else:
                roll_events += 1
                outgoing = listed.get(prev_c1, {}).get(d)
                if outgoing is not None:
                    out_c = outgoing[3]
                    pnl_1d = out_c - prev_close
                    ret_1d = (out_c / prev_close - 1.0) if prev_close > 1e-6 else None
                    roll_gap = c - out_c
                else:
                    # Continuous feed rolled across the session boundary: treat overnight gap
                    # (open - prev_close) as the splice jump so contract roll basis does not pollute
                    # return or Panama momentum.
                    pnl_1d = c - o
                    ret_1d = (c / o - 1.0) if o > 1e-6 else None
                    roll_gap = o - prev_close
                cum_roll_adj -= roll_gap

        staged.append(
            {
                "d": d,
                "c1": c1,
                "c2": c2,
                "c3": c3,
                "ohlcv": (o, h, lo, c, vol),
                "f2": f2_px,
                "f3": f3_px,
                "c12": c12,
                "f12m": f12m_px,
                "ret_1d": ret_1d,
                "pnl_1d": pnl_1d,
                "rolled": rolled,
                "cum_adj": cum_roll_adj,
            }
        )
        prev_c1 = c1
        prev_close = c

    final_adj = staged[-1]["cum_adj"]
    bars: list[CommodityBar] = []
    for row in staged:
        d: date = row["d"]
        c1, c2, c3 = row["c1"], row["c2"], row["c3"]
        o, h, lo, c, vol = row["ohlcv"]
        poff = row["cum_adj"] - final_adj
        ts = settlement_utc(spec, d)

        iv_val = _prior_close(iv_by_date, d)
        cot_rec = asof(pit_records, f"cot_mm_net_{spec.root}", ts) if pit_records else None
        oi_rec = asof(pit_records, f"cot_oi_{spec.root}", ts) if pit_records else None

        tau1_v = time_to_expiry_years(spec, *c1, d, hol_set)
        f12m_v: float | None = row["f12m"]
        tau12m_v: float | None = None
        if f12m_v is not None:
            t12 = time_to_expiry_years(spec, *row["c12"], d, hol_set)
            if math.isfinite(t12) and t12 > tau1_v:
                tau12m_v = t12
            else:
                f12m_v = None

        bars.append(
            CommodityBar(
                ts=ts,
                root=spec.root,
                held_contract=contract_code(spec, *c1),
                second_contract=contract_code(spec, *c2),
                third_contract=contract_code(spec, *c3),
                open=o,
                high=h,
                low=lo,
                close=c,
                volume=vol,
                panama_open=o + poff,
                panama_high=h + poff,
                panama_low=lo + poff,
                panama_close=c + poff,
                f1=c,
                f2=row["f2"],
                f3=row["f3"],
                tau1=tau1_v,
                tau2=time_to_expiry_years(spec, *c2, d, hol_set),
                tau3=time_to_expiry_years(spec, *c3, d, hol_set),
                front_month=c1[1],
                held_ret_1d=row["ret_1d"],
                pnl_pts_1d=row["pnl_1d"],
                iv30_pct=iv_val,
                iv_live=iv_val is not None,
                cot_mm_net_pct_oi=cot_rec.value if cot_rec else None,
                open_interest=oi_rec.value if oi_rec else None,
                rb_price=rb_by_date.get(d) if (spec.root == "CL" and rb_by_date) else None,
                ho_price=ho_by_date.get(d) if (spec.root == "CL" and ho_by_date) else None,
                r_usd=tbill_rate,
                vix=_prior_close(vix_by_date, d),
                dxy_change_20d=_prior_close(dxy_chg20_by_date, d),
                bar_of_day=77,
                session_close=True,
                active_session=True,
                rolled_today=row["rolled"],
                iv_asof=ts if iv_val is not None else None,
                cot_asof=cot_rec.available_ts if cot_rec else None,
                f12m=f12m_v,
                tau12m=tau12m_v,
            )
        )
    stats = {
        "total_days": len(bars),
        "observed_curve_days": observed_curve_days,
        "roll_events": roll_events,
    }
    return bars, stats


# ---- 4. Multi-Year Historical Universe Fetcher (with Local Cache) ---------------------------


def fetch_historical_stitched_universe(
    *,
    years: int = 5,
    roots: tuple[str, ...] = UNIVERSE_ORDER,
    cache_path: Path | None = None,
    refresh: bool = False,
    tbill_rate: float = 0.0425,
    news_archive_path: Path | None = None,
    barchart_api_key: str | None = None,
    barchart_base_url: str = DEFAULT_BARCHART_BASE_URL,
) -> tuple[UniverseWarmupBundle, StitchedUniverseMetadata]:
    """Fetch (or load from cache) a multi-year roll-adjusted CME universe + PIT COT/IV bundle."""
    if cache_path is not None and cache_path.exists() and not refresh:
        with gzip.open(cache_path, "rb") as fh:
            bundle, meta = pickle.load(fh)
        if news_archive_path is not None and news_archive_path.is_file():
            from macrosentiment.data.news_archive import load_archived_news

            bundle.archived_news = load_archived_news(news_archive_path)
        return bundle, meta

    now = datetime.now(UTC)
    today_et = now.astimezone(ET).date()
    start_dt = now - timedelta(days=int(years * 366 + 45))
    hol = holidays_for_range(start_dt.year - 1, today_et.year + 3)

    curve_specs = {r: cycle_contracts(SPECS[r], today_et, count=3, hol=hol) for r in roots}
    health: dict[str, str] = {}

    # Optional Barchart OnDemand primary provider (explicit key or BARCHART_API_KEY); CNBC is the per-symbol fallback.
    bc_key = (barchart_api_key if barchart_api_key is not None else os.environ.get("BARCHART_API_KEY", "")).strip()
    bc = BarchartClient(bc_key, base_url=barchart_base_url) if bc_key else None
    bc_cont_roots: set[str] = set()

    def _daily(bsyms: str | tuple[str, ...], cnbc_sym: str) -> tuple[dict[date, OHLCV], str]:
        if bc is not None:
            for bsym in (bsyms,) if isinstance(bsyms, str) else bsyms:
                try:
                    dm = bc.fetch_daily_bars(bsym, start_dt, now, 12.0)
                except Exception:
                    continue
                if dm:
                    return dm, "barchart"
        return _parse_daily_map(_fetch_cnbc_bars(cnbc_sym, "1D", start_dt, now, 12.0)), "cnbc"

    with ThreadPoolExecutor(max_workers=12) as pool:
        fut_cot = pool.submit(fetch_pit_cot_history, years=years)
        fut_ovx = pool.submit(fetch_cboe_vol_history, "OVX", 12.0)
        fut_gvz = pool.submit(fetch_cboe_vol_history, "GVZ", 12.0)

        macro_syms = {".VIX": ".VIX", ".DXY": ".DXY", "RB": "@RB.1", "HO": "@HO.1"}
        fut_macro = {k: pool.submit(_daily, BARCHART_MACRO_SYMBOLS[k], sym) for k, sym in macro_syms.items()}

        fut_cont = {
            r: pool.submit(_daily, barchart_continuous_symbol(r), CONTINUOUS_CNBC_SYMBOL[r]) for r in roots
        }
        fut_listed: dict[tuple[str, tuple[int, int]], object] = {}
        for r in roots:
            spec = SPECS[r]
            for cy, cm in curve_specs[r]:
                psym = provider_contract_code(spec, cy, cm)
                fut_listed[(r, (cy, cm))] = pool.submit(_daily, barchart_contract_code(spec, cy, cm), psym)

        try:
            pit_records = fut_cot.result()
            health["cftc_cot_pit"] = f"ok ({len(pit_records)} rows)"
        except Exception as exc:
            pit_records = []
            health["cftc_cot_pit"] = f"degraded: {type(exc).__name__}"

        ovx_hist: dict[date, float] = {}
        gvz_hist: dict[date, float] = {}
        for nm, fut, dst in (("OVX", fut_ovx, ovx_hist), ("GVZ", fut_gvz, gvz_hist)):
            try:
                dst.update(fut.result())
                health[f"cboe_{nm.lower()}"] = f"ok ({len(dst)}d)"
            except Exception as exc:
                health[f"cboe_{nm.lower()}"] = f"degraded: {type(exc).__name__}"

        macro_maps: dict[str, dict[date, OHLCV]] = {}
        for k, fut in fut_macro.items():
            try:
                macro_maps[k] = fut.result()[0]
            except Exception:
                macro_maps[k] = {}

        cont_maps: dict[str, dict[date, OHLCV]] = {}
        for r, fut in fut_cont.items():
            try:
                cont_maps[r], cont_src = fut.result()
                if cont_src == "barchart":
                    bc_cont_roots.add(r)
            except Exception:
                cont_maps[r] = {}

        listed_by_root: dict[str, dict[tuple[int, int], dict[date, OHLCV]]] = {r: {} for r in roots}
        for (r, ym), fut in fut_listed.items():
            try:
                dm = fut.result()[0]  # type: ignore[attr-defined]
                if dm:
                    listed_by_root[r][ym] = dm
            except Exception:
                pass

    vix_by_date = {d: v[3] for d, v in macro_maps.get(".VIX", {}).items()}
    rb_by_date = {d: v[3] for d, v in macro_maps.get("RB", {}).items()}
    ho_by_date = {d: v[3] for d, v in macro_maps.get("HO", {}).items()}
    dxy_map = macro_maps.get(".DXY", {})
    dxy_dates = sorted(dxy_map)
    dxy_chg20: dict[date, float] = {}
    for i, d in enumerate(dxy_dates):
        if i >= 20 and dxy_map[dxy_dates[i - 20]][3] > 0:
            dxy_chg20[d] = dxy_map[d][3] / dxy_map[dxy_dates[i - 20]][3] - 1.0

    bars_by_root: dict[str, list[CommodityBar]] = {}
    meta = StitchedUniverseMetadata(
        source=(
            "barchart_continuous_roll_adjusted+listed_curve+cftc_pit+cboe_iv"
            if bc_cont_roots
            else "cnbc_continuous_roll_adjusted+listed_curve+cftc_pit+cboe_iv"
        ),
        years_requested=years,
        cot_records=len(pit_records),
        ovx_days=len(ovx_hist),
        gvz_days=len(gvz_hist),
    )

    all_starts: list[date] = []
    all_ends: list[date] = []
    for r in roots:
        spec = SPECS[r]
        iv_map = ovx_hist if r == "CL" else (gvz_hist if r == "GC" else None)
        bars, stats = stitch_continuous_roll_adjusted(
            spec,
            cont_maps.get(r, {}),
            listed_contracts=listed_by_root.get(r, {}),
            pit_records=pit_records,
            iv_by_date=iv_map,
            vix_by_date=vix_by_date,
            dxy_chg20_by_date=dxy_chg20,
            rb_by_date=rb_by_date,
            ho_by_date=ho_by_date,
            tbill_rate=tbill_rate,
            hol=hol,
        )
        bars_by_root[r] = bars
        if bars:
            d0, d1 = bars[0].ts.date(), bars[-1].ts.date()
            all_starts.append(d0)
            all_ends.append(d1)
            cot_days = sum(1 for b in bars if b.cot_mm_net_pct_oi is not None)
            iv_days = sum(1 for b in bars if b.iv30_pct is not None)
            meta.roots[r] = {
                **stats,
                "start": d0.isoformat(),
                "end": d1.isoformat(),
                "cot_days": cot_days,
                "iv_days": iv_days,
            }
            health[f"stitched_{r}"] = (
                f"ok ({len(bars)}d, rolls={stats['roll_events']}, curve={stats['observed_curve_days']}d)"
            )
        else:
            health[f"stitched_{r}"] = "error: empty"

    if all_starts:
        meta.start_date = min(all_starts).isoformat()
    if all_ends:
        meta.end_date = max(all_ends).isoformat()

    bundle = UniverseWarmupBundle(
        bars_by_root=bars_by_root,
        pit_records=pit_records,
        news_items=[],
        provider_health=health,
    )
    if news_archive_path is not None and news_archive_path.is_file():
        from macrosentiment.data.news_archive import load_archived_news

        bundle.archived_news = load_archived_news(news_archive_path)
    if cache_path is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_p = cache_path.with_suffix(cache_path.suffix + ".tmp")
        with gzip.open(tmp_p, "wb") as fh:
            pickle.dump((bundle, meta), fh)
        tmp_p.replace(cache_path)
    return bundle, meta


# ---- 5. Local Individual-Contract CSV Loader (Databento / CSI / FirstRate) -----------------


def load_contracts_from_csv_dir(
    directory: Path,
    *,
    pit_records: list[PITRecord] | None = None,
    iv_by_root: dict[str, dict[date, float]] | None = None,
    rr25_by_root: dict[str, dict[date, float]] | None = None,
    vix_by_date: dict[date, float] | None = None,
    dxy_chg20_by_date: dict[date, float] | None = None,
    rb_by_date: dict[date, float] | None = None,
    ho_by_date: dict[date, float] | None = None,
    tbill_rate: float = 0.0425,
) -> tuple[UniverseWarmupBundle, StitchedUniverseMetadata]:
    """Load individual futures contracts from CSV files and run exact roll-calendar stitching.

    Accepted CSV columns (case-insensitive):
    * ``date`` or ``ts_event`` or ``timestamp`` (ISO date/datetime)
    * ``contract`` or ``symbol`` (e.g. ``CLZ24``, ``GCG25``; optional if filename starts with contract)
    * ``open``, ``high``, ``low``, ``close``, optional ``volume``, ``iv30_pct``, ``rr25``
    """
    by_root: dict[str, dict[tuple[int, int], dict[date, OHLCV]]] = {}
    iv_loaded: dict[str, dict[date, float]] = {k: dict(v) for k, v in (iv_by_root or {}).items()}
    rr_loaded: dict[str, dict[date, float]] = {k: dict(v) for k, v in (rr25_by_root or {}).items()}

    for csv_path in sorted(directory.glob("*.csv")):
        file_parsed = parse_contract_symbol(csv_path.stem.split("_")[0])
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                norm = {k.strip().lower(): (v.strip() if isinstance(v, str) else v) for k, v in row.items() if k}
                sym = norm.get("contract") or norm.get("symbol") or ""
                parsed = parse_contract_symbol(sym) if sym else file_parsed
                if parsed is None:
                    continue
                root, cy, cm = parsed
                raw_dt = norm.get("date") or norm.get("ts_event") or norm.get("timestamp") or ""
                if len(raw_dt) < 10:
                    continue
                try:
                    d = date.fromisoformat(raw_dt[:10])
                    o = float(norm["open"])
                    h = float(norm["high"])
                    lo = float(norm["low"])
                    c = float(norm["close"])
                    vol = max(0.0, float(norm.get("volume") or 0.0))
                except (KeyError, TypeError, ValueError):
                    continue
                cleaned = _sanitize_cnbc_ohlc(o, h, lo, c)
                if cleaned is None:
                    continue
                co, hi, low, cc = cleaned
                by_root.setdefault(root, {}).setdefault((cy, cm), {})[d] = (co, hi, low, cc, vol)
                if norm.get("iv30_pct"):
                    try:
                        iv_v = float(norm["iv30_pct"])
                        if math.isfinite(iv_v) and iv_v > 0:
                            iv_loaded.setdefault(root, {})[d] = iv_v
                    except ValueError:
                        pass
                if norm.get("rr25"):
                    try:
                        rr_v = float(norm["rr25"])
                        if math.isfinite(rr_v):
                            rr_loaded.setdefault(root, {})[d] = rr_v
                    except ValueError:
                        pass

    bars_by_root: dict[str, list[CommodityBar]] = {}
    meta = StitchedUniverseMetadata(source=f"csv_dir:{directory}", years_requested=0)
    pits = list(pit_records or ())
    starts: list[date] = []
    ends: list[date] = []
    load_order = tuple(r for r in ALL_35_ROOTS if (r in by_root or r in CORE_8_ROOTS))
    for root in load_order:
        contracts = by_root.get(root)
        if not contracts:
            bars_by_root[root] = []
            continue
        bars = stitch_multi_contract_series(
            SPECS[root],
            contracts,
            pit_records=pits,
            iv_by_date=iv_loaded.get(root),
            rr25_by_date=rr_loaded.get(root),
            vix_by_date=vix_by_date,
            dxy_chg20_by_date=dxy_chg20_by_date,
            rb_by_date=rb_by_date,
            ho_by_date=ho_by_date,
            tbill_rate=tbill_rate,
        )
        bars_by_root[root] = bars
        if bars:
            d0, d1 = bars[0].ts.date(), bars[-1].ts.date()
            starts.append(d0)
            ends.append(d1)
            meta.roots[root] = {
                "total_days": len(bars),
                "contracts": len(contracts),
                "roll_events": sum(1 for b in bars if b.rolled_today),
                "start": d0.isoformat(),
                "end": d1.isoformat(),
            }
    if starts:
        meta.start_date = min(starts).isoformat()
    if ends:
        meta.end_date = max(ends).isoformat()

    return UniverseWarmupBundle(
        bars_by_root=bars_by_root,
        pit_records=pits,
        news_items=[],
        provider_health={r: f"csv ({len(bars_by_root[r])}d)" for r in load_order if bars_by_root.get(r)},
    ), meta

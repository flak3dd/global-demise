"""Point-in-time 15-minute GDELT shock extraction & intraday Globex probe (pre-holdout <= 2023-12-08).

Hard firewall: never inspects or fetches market bars after ``PRE_HOLDOUT_TS = 2023-12-08T23:59:59+00:00``.
"""

from __future__ import annotations

import csv
import math
import sqlite3
import statistics
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from macrosentiment.backtest.stitched_data import (
    parse_contract_symbol,
    stitch_multi_contract_series,
)
from macrosentiment.core.commodity import (
    ET,
    SPECS,
    globex_session_active,
    holidays_for_range,
    settlement_utc,
)
from macrosentiment.core.escalation_shock import EscalationSnapshot, TheaterEscalationTracker
from macrosentiment.core.features import CommodityBar, WilderAtr
from macrosentiment.data.barchart import (
    BarchartClient,
    IntradayBar,
    barchart_contract_code,
    parse_barchart_price,
    parse_barchart_volume,
)
from macrosentiment.data.gdelt_archive import load_gdelt_buckets

PRE_HOLDOUT_END = date(2023, 12, 8)
PRE_HOLDOUT_TS = datetime(2023, 12, 8, 23, 59, 59, tzinfo=UTC)

THEATER_TARGET_ROOTS: dict[str, tuple[str, ...]] = {
    "GULF_RED_SEA": ("CL", "NG"),
    "BLACK_SEA": ("ZW", "ZC"),
}

INTRADAY_HORIZONS_MIN: tuple[int, ...] = (15, 30, 60, 120, 240, 1440)


def _assert_pre_holdout(ts: datetime) -> datetime:
    utc = ts.astimezone(UTC) if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    if utc > PRE_HOLDOUT_TS:
        raise ValueError(f"Holdout firewall violation: {utc.isoformat()} > {PRE_HOLDOUT_TS.isoformat()}")
    return utc


def load_pre_holdout_stitched_bars(licensed_dir: Path, root: str) -> list[CommodityBar]:
    """Load stitched daily bars strictly ``<= PRE_HOLDOUT_END`` for ``root``."""
    contracts: dict[tuple[int, int], dict[date, tuple[float, float, float, float, float]]] = {}
    csv_path = licensed_dir / f"{root}_contracts.csv"
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            d = date.fromisoformat(row["date"][:10])
            if d > PRE_HOLDOUT_END:
                continue
            parsed = parse_contract_symbol(row.get("contract") or row.get("symbol") or "")
            if parsed is None or parsed[0] != root:
                continue
            o, h, lo, c = float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])
            vol = max(0.0, float(row.get("volume") or 0.0))
            if not (lo <= min(o, c) <= max(o, c) <= h) or c <= 0.0:
                continue
            contracts.setdefault((parsed[1], parsed[2]), {})[d] = (o, h, lo, c, vol)
    return stitch_multi_contract_series(SPECS[root], contracts)


@dataclass(frozen=True)
class Shock15mOnset:
    theater: str
    root: str
    trigger_ts: str
    weekday: str
    globex_open_at_trigger: bool
    next_settle_ts: str
    hours_to_settle: float
    active_contract: str
    daily_atr_prior: float
    trigger_esc_score: float
    peak_esc_24h: float
    d_sup_goldstein: float
    d_sup_tone: float
    z_sup_mat_conf: float
    z_core_kinetic: float
    day0_settle_atr: float | None
    next_open_5d_atr: float | None


def _bisect_ge_ts(bars: list[CommodityBar], target_ts: datetime) -> int | None:
    lo, hi = 0, len(bars)
    while lo < hi:
        mid = (lo + hi) // 2
        if bars[mid].ts < target_ts:
            lo = mid + 1
        else:
            hi = mid
    return lo if lo < len(bars) else None


def extract_15m_preholdout_shocks(
    gdelt_db: Path,
    licensed_dir: Path,
    *,
    esc_threshold: float = 3.0,
    d_gs_max: float = -1.0,
    d_tn_max: float = -0.5,
    cooldown_days: int = 5,
    min_year: int = 2015,
) -> dict[str, Any]:
    """Scan every 15-minute GDELT bucket (<= 2023-12-08) for causal shock onset timestamps."""
    hol = holidays_for_range(2015, 2024)
    all_events: list[Shock15mOnset] = []
    by_theater_summary: dict[str, Any] = {}

    for theater, roots in THEATER_TARGET_ROOTS.items():
        buckets = load_gdelt_buckets(gdelt_db, theater=theater, end_ts=PRE_HOLDOUT_TS)
        if not buckets:
            continue

        bars_by_root = {r: load_pre_holdout_stitched_bars(licensed_dir, r) for r in roots}
        atr_by_root: dict[str, list[float | None]] = {}
        for r, r_bars in bars_by_root.items():
            atr = WilderAtr(14)
            atr_by_root[r] = [atr.update(b.panama_high, b.panama_low, b.panama_close) for b in r_bars]

        primary_root = "CL" if theater == "GULF_RED_SEA" else "ZC"
        cal_bars = [b for b in bars_by_root[primary_root] if b.ts.date() >= date(2015, 2, 18)]

        tr = TheaterEscalationTracker(theater, baseline_days=60, min_baseline=20)
        b_idx = 0
        raw_onsets: list[tuple[EscalationSnapshot, float]] = []
        last_trigger_d: date | None = None

        def _is_shock(s: EscalationSnapshot) -> bool:
            return (
                s.coverage_ok
                and s.baseline_obs >= 20
                and s.escalation_score >= esc_threshold
                and s.d_sup_goldstein < d_gs_max
                and s.d_sup_tone < d_tn_max
            )

        for bar in cal_bars:
            while b_idx < len(buckets) and buckets[b_idx].available_ts <= bar.ts:
                bkt = buckets[b_idx]
                tr.ingest(bkt)
                snap = tr.evaluate(bkt.available_ts, record_baseline=False)
                cur_d = bkt.available_ts.date()
                if raw_onsets and (bkt.available_ts - raw_onsets[-1][0].ts) <= timedelta(hours=24):
                    prev_snap, prev_peak = raw_onsets[-1]
                    if snap.escalation_score > prev_peak:
                        raw_onsets[-1] = (prev_snap, snap.escalation_score)
                if (
                    _is_shock(snap)
                    and cur_d.year >= min_year
                    and (last_trigger_d is None or (cur_d - last_trigger_d).days >= cooldown_days)
                ):
                    raw_onsets.append((snap, snap.escalation_score))
                    last_trigger_d = cur_d
                b_idx += 1
            tr.evaluate(bar.ts, record_baseline=True)

        theater_rows: list[Shock15mOnset] = []
        for snap, peak_24h in raw_onsets:
            ts_utc = snap.ts.astimezone(UTC)
            for r in roots:
                r_bars = bars_by_root[r]
                bi = _bisect_ge_ts(r_bars, ts_utc)
                if bi is None or bi < 1 or atr_by_root[r][bi - 1] is None:
                    continue
                prior_atr = float(atr_by_root[r][bi - 1] or 0.0)
                if prior_atr <= 1e-9:
                    continue
                settle_ts = settlement_utc(SPECS[r], r_bars[bi].ts.date())
                if settle_ts < ts_utc and bi + 1 < len(r_bars):
                    bi += 1
                    settle_ts = settlement_utc(SPECS[r], r_bars[bi].ts.date())
                hours_to_settle = round((settle_ts - ts_utc).total_seconds() / 3600.0, 2)
                day0_atr = round((r_bars[bi].panama_close - r_bars[bi - 1].panama_close) / prior_atr, 3)
                o5_atr: float | None = None
                if bi + 5 < len(r_bars):
                    o5_atr = round((r_bars[bi + 5].panama_close - r_bars[bi + 1].panama_open) / prior_atr, 3)
                row = Shock15mOnset(
                    theater=theater,
                    root=r,
                    trigger_ts=ts_utc.isoformat(),
                    weekday=ts_utc.astimezone(ET).strftime("%a"),
                    globex_open_at_trigger=globex_session_active(SPECS[r], ts_utc, hol),
                    next_settle_ts=settle_ts.isoformat(),
                    hours_to_settle=hours_to_settle,
                    active_contract=r_bars[bi].held_contract,
                    daily_atr_prior=round(prior_atr, 6),
                    trigger_esc_score=snap.escalation_score,
                    peak_esc_24h=round(peak_24h, 3),
                    d_sup_goldstein=snap.d_sup_goldstein,
                    d_sup_tone=snap.d_sup_tone,
                    z_sup_mat_conf=snap.z_sup_mat_conf,
                    z_core_kinetic=snap.z_core_kinetic,
                    day0_settle_atr=day0_atr,
                    next_open_5d_atr=o5_atr,
                )
                theater_rows.append(row)
                all_events.append(row)

        # Timing diagnostics per primary root in theater
        prim_rows = [e for e in theater_rows if e.root == primary_root]
        hrs = sorted(e.hours_to_settle for e in prim_rows)
        open_cnt = sum(1 for e in prim_rows if e.globex_open_at_trigger)
        rows_18_23 = [e for e in prim_rows if int(e.trigger_ts[:4]) >= 2018]
        by_theater_summary[theater] = {
            "primary_root": primary_root,
            "onsets_total": len(prim_rows),
            "onsets_2018_2023": len(rows_18_23),
            "globex_open_at_trigger_pct": round(open_cnt / max(1, len(prim_rows)) * 100.0, 1),
            "hours_to_settle_p25": round(hrs[int(0.25 * (len(hrs) - 1))], 2) if hrs else 0.0,
            "hours_to_settle_p50": round(statistics.median(hrs), 2) if hrs else 0.0,
            "hours_to_settle_p75": round(hrs[int(0.75 * (len(hrs) - 1))], 2) if hrs else 0.0,
            "unique_contracts_all": len({e.active_contract for e in theater_rows}),
            "unique_contracts_2018_2023": len({e.active_contract for e in theater_rows if int(e.trigger_ts[:4]) >= 2018}),
        }

    return {
        "pre_holdout_end": PRE_HOLDOUT_END.isoformat(),
        "esc_threshold": esc_threshold,
        "cooldown_days": cooldown_days,
        "summary_by_theater": by_theater_summary,
        "events": [asdict(e) for e in all_events],
    }


class IntradayBarCache:
    """SQLite cache for pre-holdout intraday futures bars (strictly <= 2023-12-08)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(str(self.db_path))
        self._con.execute(
            """
            CREATE TABLE IF NOT EXISTS intraday_bars (
                symbol TEXT NOT NULL,
                interval_min INTEGER NOT NULL,
                ts_utc TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                source TEXT NOT NULL,
                PRIMARY KEY (symbol, interval_min, ts_utc)
            )
            """
        )
        self._con.execute(
            """
            CREATE TABLE IF NOT EXISTS fetch_log (
                symbol TEXT NOT NULL,
                interval_min INTEGER NOT NULL,
                start_ts TEXT NOT NULL,
                end_ts TEXT NOT NULL,
                row_count INTEGER NOT NULL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (symbol, interval_min, start_ts, end_ts)
            )
            """
        )
        self._con.commit()

    def close(self) -> None:
        self._con.close()

    def upsert_bars(
        self,
        symbol: str,
        interval_min: int,
        bars: list[IntradayBar],
        *,
        source: str,
    ) -> int:
        rows = []
        for ts, o, h, lo, c, vol in bars:
            utc = _assert_pre_holdout(ts)
            if not math.isfinite(c) or c <= 0.0:
                continue
            rows.append((symbol, int(interval_min), utc.isoformat(), o, h, lo, c, max(0.0, vol), source))
        if rows:
            self._con.executemany(
                """
                INSERT OR REPLACE INTO intraday_bars
                    (symbol, interval_min, ts_utc, open, high, low, close, volume, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            self._con.commit()
        return len(rows)

    def was_fetched(self, symbol: str, interval_min: int, start_dt: datetime, end_dt: datetime) -> bool:
        s_utc = _assert_pre_holdout(start_dt)
        e_utc = _assert_pre_holdout(end_dt)
        row = self._con.execute(
            """
            SELECT 1 FROM fetch_log
            WHERE symbol = ? AND interval_min = ? AND start_ts <= ? AND end_ts >= ?
            LIMIT 1
            """,
            (symbol, int(interval_min), s_utc.isoformat(), e_utc.isoformat()),
        ).fetchone()
        return row is not None

    def mark_fetched(
        self, symbol: str, interval_min: int, start_dt: datetime, end_dt: datetime, row_count: int
    ) -> None:
        s_utc = _assert_pre_holdout(start_dt)
        e_utc = _assert_pre_holdout(end_dt)
        self._con.execute(
            """
            INSERT OR REPLACE INTO fetch_log (symbol, interval_min, start_ts, end_ts, row_count, fetched_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (symbol, int(interval_min), s_utc.isoformat(), e_utc.isoformat(), int(row_count), datetime.now(UTC).isoformat()),
        )
        self._con.commit()

    def load_bars(
        self, symbol: str, interval_min: int, start_dt: datetime, end_dt: datetime
    ) -> list[IntradayBar]:
        s_utc = _assert_pre_holdout(start_dt)
        e_utc = _assert_pre_holdout(end_dt)
        rows = self._con.execute(
            """
            SELECT ts_utc, open, high, low, close, volume
            FROM intraday_bars
            WHERE symbol = ? AND interval_min = ? AND ts_utc >= ? AND ts_utc <= ?
            ORDER BY ts_utc ASC
            """,
            (symbol, int(interval_min), s_utc.isoformat(), e_utc.isoformat()),
        ).fetchall()
        return [
            (datetime.fromisoformat(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
            for r in rows
        ]


def fetch_window_with_barchart(
    client: BarchartClient,
    cache: IntradayBarCache,
    symbol: str,
    interval_min: int,
    start_dt: datetime,
    end_dt: datetime,
) -> list[IntradayBar]:
    """Fetch pre-holdout intraday bars via ``BarchartClient.fetch_intraday_bars`` with local caching."""
    s_utc = _assert_pre_holdout(start_dt)
    e_utc = _assert_pre_holdout(min(end_dt, PRE_HOLDOUT_TS))
    if not cache.was_fetched(symbol, interval_min, s_utc, e_utc):
        bars = [b for b in client.fetch_intraday_bars(symbol, interval_min, s_utc, e_utc) if b[0] <= PRE_HOLDOUT_TS]
        n = cache.upsert_bars(symbol, interval_min, bars, source="barchart_ondemand")
        cache.mark_fetched(symbol, interval_min, s_utc, e_utc, n)
    return cache.load_bars(symbol, interval_min, s_utc, e_utc)


def ingest_intraday_csv_dir(cache: IntradayBarCache, directory: Path, *, interval_min: int = 15) -> int:
    """Import exported intraday contract CSVs (Barchart Premier / Databento) strictly ``<= PRE_HOLDOUT_TS``."""
    by_sym: dict[str, list[IntradayBar]] = {}
    for csv_path in sorted(directory.glob("*.csv")):
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                norm = {k.strip().lower(): (v.strip() if isinstance(v, str) else "") for k, v in row.items() if k}
                sym = (norm.get("contract") or norm.get("symbol") or csv_path.stem.split("_")[0]).upper()
                parsed = parse_contract_symbol(sym)
                if parsed is None:
                    continue
                root = parsed[0]
                raw_ts = norm.get("timestamp") or norm.get("ts_event") or norm.get("time") or ""
                if not raw_ts or len(raw_ts) <= 10:
                    continue
                txt = raw_ts.replace("Z", "+00:00")
                if " " in txt and "T" not in txt:
                    txt = txt.replace(" ", "T", 1)
                try:
                    dt = datetime.fromisoformat(txt)
                except ValueError:
                    continue
                dt_utc = (dt.replace(tzinfo=ET) if dt.tzinfo is None else dt).astimezone(UTC).replace(microsecond=0)
                if dt_utc > PRE_HOLDOUT_TS:
                    continue
                qfmt = SPECS[root].quote_format
                o = parse_barchart_price(norm.get("open"), quote_format=qfmt)
                h = parse_barchart_price(norm.get("high"), quote_format=qfmt)
                lo = parse_barchart_price(norm.get("low"), quote_format=qfmt)
                c = parse_barchart_price(norm.get("close") or norm.get("latest") or norm.get("last"), quote_format=qfmt)
                if o is None or h is None or lo is None or c is None or c <= 0.0:
                    continue
                vol = parse_barchart_volume(norm.get("volume"))
                by_sym.setdefault(sym, []).append((dt_utc, o, h, lo, c, vol))

    total = 0
    for sym, bars in by_sym.items():
        bars.sort(key=lambda b: b[0])
        total += cache.upsert_bars(sym, interval_min, bars, source="local_intraday_csv")
    return total


def evaluate_intraday_event_window(
    event: Shock15mOnset,
    bars: list[IntradayBar],
    *,
    horizons_min: tuple[int, ...] = INTRADAY_HORIZONS_MIN,
) -> dict[str, Any] | None:
    """Measure strictly causal intraday ATR drift from the first completed bar after ``trigger_ts``."""
    trigger_dt = _assert_pre_holdout(datetime.fromisoformat(event.trigger_ts))
    settle_dt = datetime.fromisoformat(event.next_settle_ts)
    if event.daily_atr_prior <= 1e-9:
        return None

    ordered = sorted((b for b in bars if b[0] <= PRE_HOLDOUT_TS), key=lambda b: b[0])
    # Conservative execution assumption: entry at close of first bar with ts >= trigger_ts.
    entry_idx = next((i for i, b in enumerate(ordered) if b[0] >= trigger_dt), None)
    if entry_idx is None:
        return None
    entry_ts, _, _, _, entry_px, _ = ordered[entry_idx]
    if (entry_ts - trigger_dt) > timedelta(hours=60):
        return None

    out: dict[str, Any] = {
        "entry_ts": entry_ts.isoformat(),
        "entry_px": entry_px,
        "entry_lag_min": round((entry_ts - trigger_dt).total_seconds() / 60.0, 1),
        "horizons_atr": {},
        "pre_settle_atr": None,
        "post_settle_24h_atr": None,
    }
    for mins in horizons_min:
        target = entry_ts + timedelta(minutes=mins)
        b_h = next((b for b in ordered[entry_idx:] if b[0] >= target and (b[0] - target) <= timedelta(hours=12)), None)
        if b_h is not None:
            out["horizons_atr"][f"{mins}m"] = round((b_h[4] - entry_px) / event.daily_atr_prior, 3)

    settle_bar = next((b for b in reversed(ordered) if entry_ts <= b[0] <= settle_dt), None)
    if settle_bar is not None:
        out["pre_settle_atr"] = round((settle_bar[4] - entry_px) / event.daily_atr_prior, 3)
        post_target = settle_dt + timedelta(hours=24)
        post_bar = next(
            (b for b in ordered if b[0] >= post_target and (b[0] - post_target) <= timedelta(hours=12)),
            None,
        )
        if post_bar is not None:
            out["post_settle_24h_atr"] = round((post_bar[4] - settle_bar[4]) / event.daily_atr_prior, 3)

    return out


def summarize_intraday_probe(
    events: list[Shock15mOnset],
    results_by_key: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Aggregate intraday ATR return stats by root across horizons and pre/post-settle splits."""

    def _stats(xs: list[float]) -> dict[str, float]:
        if not xs:
            return {"n": 0, "mean_atr": 0.0, "med_atr": 0.0, "t_stat": 0.0, "win_rate": 0.0}
        m = sum(xs) / len(xs)
        sd = math.sqrt(sum((x - m) ** 2 for x in xs) / max(1, len(xs) - 1)) if len(xs) > 1 else 0.0
        t_val = m / (sd / math.sqrt(len(xs))) if sd > 1e-9 else 0.0
        return {
            "n": len(xs),
            "mean_atr": round(m, 3),
            "med_atr": round(statistics.median(xs), 3),
            "t_stat": round(t_val, 2),
            "win_rate": round(sum(1 for x in xs if x > 0.0) / len(xs), 3),
        }

    by_root: dict[str, Any] = {}
    for root in sorted({e.root for e in events}):
        matched = [
            (e, results_by_key[(e.root, e.trigger_ts)])
            for e in events
            if e.root == root and (e.root, e.trigger_ts) in results_by_key
        ]
        horizons: dict[str, Any] = {}
        for mins in INTRADAY_HORIZONS_MIN:
            hk = f"{mins}m"
            vals = [res["horizons_atr"][hk] for _, res in matched if hk in res["horizons_atr"]]
            horizons[hk] = _stats(vals)
        pre_vals = [res["pre_settle_atr"] for _, res in matched if res["pre_settle_atr"] is not None]
        post_vals = [res["post_settle_24h_atr"] for _, res in matched if res["post_settle_24h_atr"] is not None]
        open_pre = [
            res["pre_settle_atr"]
            for e, res in matched
            if e.globex_open_at_trigger and res["pre_settle_atr"] is not None
        ]
        by_root[root] = {
            "matched_events": len(matched),
            "horizons": horizons,
            "pre_settle": _stats(pre_vals),
            "pre_settle_globex_open_only": _stats(open_pre),
            "post_settle_24h": _stats(post_vals),
        }
    return {
        "events_total": len(events),
        "events_evaluated": len(results_by_key),
        "by_root": by_root,
    }


def barchart_symbol_for_contract(contract_sym: str) -> str:
    """Resolve canonical contract symbol (e.g. ``CLM19``) into Barchart symbol."""
    parsed = parse_contract_symbol(contract_sym)
    if parsed is None:
        return contract_sym
    root, cy, cm = parsed
    return barchart_contract_code(SPECS[root], cy, cm)

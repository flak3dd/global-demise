"""Multi-commodity curve, PIT positioning, options skew, and 5m Globex bar feeds (spec v3.2 §2, §8)."""

from __future__ import annotations

import contextlib
import json
import math
import random
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from macrosentiment.core.commodity import (
    SPECS,
    UNIVERSE_ORDER,
    add_bdays,
    contract_code,
    cycle_contracts,
    globex_session_active,
    holidays_for_range,
    provider_contract_code,
    round_to_tick,
    settlement_utc,
    time_to_expiry_years,
)
from macrosentiment.core.features import CommodityBar
from macrosentiment.core.pit import PITRecord, asof
from macrosentiment.data.barchart import (
    BARCHART_MACRO_SYMBOLS,
    DEFAULT_BARCHART_BASE_URL,
    BarchartAPIError,
    BarchartClient,
    _parse_barchart_ts,
    barchart_continuous_symbol,
    barchart_contract_code,
)
from macrosentiment.data.sentiment_live import (
    HTTP_TIMEOUT_S,
    NarrativeClusterTracker,
    OptionSurfaceSnapshot,
    ScoredNewsItem,
    fetch_cboe_live_index,
    fetch_cboe_live_index_quote,
    fetch_cboe_option_surface,
    fetch_cboe_vol_history,
    fetch_cftc_cot_pit,
    fetch_eia_inventory_z,
    http_get_bytes,
    poll_live_commodity_wires,
)

ET = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class RawPriceTick:
    ts: datetime
    root: str
    contract: str
    price: float
    volume: float = 0.0


@dataclass
class UniverseWarmupBundle:
    bars_by_root: dict[str, list[CommodityBar]]
    pit_records: list[PITRecord]
    news_items: list[ScoredNewsItem]
    provider_health: dict[str, str]
    option_surfaces: dict[str, OptionSurfaceSnapshot] = field(default_factory=dict)
    ticks_by_root: dict[str, list[RawPriceTick]] = field(default_factory=dict)
    archived_news: list[Any] = field(default_factory=list)


# ---- CNBC Harmony Bar Parser --------------------------------------------------------------


def _fetch_cnbc_bars(
    symbol: str, interval: str, start_dt: datetime, end_dt: datetime, timeout: float = HTTP_TIMEOUT_S
) -> list[dict]:
    s_str = start_dt.astimezone(ET).strftime("%Y%m%d%H%M%S")
    e_str = end_dt.astimezone(ET).strftime("%Y%m%d%H%M%S")
    sym_enc = symbol.replace("@", "%40")
    url = f"https://ts-api.cnbc.com/harmony/app/bars/{sym_enc}/{interval}/{s_str}/{e_str}/adjusted/EST5EDT.json"
    raw = json.loads(http_get_bytes(url, timeout=timeout).decode("utf-8", errors="replace"))
    return (raw.get("barData") or {}).get("priceBars") or []


def _sanitize_cnbc_ohlc(
    o: float, h: float, lo: float, c: float
) -> tuple[float, float, float, float] | None:
    """Clean CNBC Harmony settlement-only sentinel OHLC values (e.g. -9999401.0000).

    Deferred CME/CBOT contract months often publish settlement ``close`` with ``-9999401`` on
    open/high/low prior to becoming front month. Legitimate negative WTI (e.g. -37.63) is preserved.
    """
    if not math.isfinite(c) or c <= -1000.0 or abs(c) >= 900_000.0:
        return None
    max_dev = max(4.0 * abs(c), 100.0)

    def _leg(val: float) -> float:
        if not math.isfinite(val) or val <= -1000.0 or abs(val) >= 900_000.0:
            return c
        if c > 0.0 and val <= 0.0:
            return c
        if abs(val - c) > max_dev:
            return c
        return val

    co = _leg(o)
    ch = _leg(h)
    clo = _leg(lo)
    return co, max(co, ch, clo, c), min(co, ch, clo, c), c


def _parse_daily_map(raw_bars: list[dict]) -> dict[date, tuple[float, float, float, float, float]]:
    out: dict[date, tuple[float, float, float, float, float]] = {}
    for b in raw_bars:
        tt = str(b.get("tradeTime") or "")
        if len(tt) < 8:
            continue
        try:
            d = date(int(tt[:4]), int(tt[4:6]), int(tt[6:8]))
            o = float(b["open"])
            h = float(b["high"])
            lo = float(b["low"])
            c = float(b["close"])
            v = max(0.0, float(b.get("volume") or 0.0))
        except (KeyError, TypeError, ValueError):
            continue
        cleaned = _sanitize_cnbc_ohlc(o, h, lo, c)
        if cleaned is not None:
            co, hi, low, cc = cleaned
            out[d] = (co, hi, low, cc, v)
    return out


def _parse_5m_list(raw_bars: list[dict]) -> list[tuple[datetime, float, float, float, float, float]]:
    out: list[tuple[datetime, float, float, float, float, float]] = []
    for b in raw_bars:
        try:
            ms = int(b["tradeTimeinMills"])
            ts = datetime.fromtimestamp(ms / 1000.0, tz=UTC)
            o = float(b["open"])
            h = float(b["high"])
            lo = float(b["low"])
            c = float(b["close"])
            v = max(0.0, float(b.get("volume") or 0.0))
        except (KeyError, TypeError, ValueError):
            continue
        cleaned = _sanitize_cnbc_ohlc(o, h, lo, c)
        if cleaned is not None:
            co, hi, low, cc = cleaned
            out.append((ts, co, hi, low, cc, v))
    out.sort(key=lambda r: r[0])
    return out


def _parse_cnbc_num(raw: object) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "").replace("%", "")
    if not s or s.upper() in {"UNCH", "N/A", "NA", "--", "NULL"}:
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    if not math.isfinite(val) or val <= -1000.0 or abs(val) >= 900_000.0:
        return None
    return val


def _parse_cnbc_quote_ts(raw_lt: object, now_utc: datetime) -> tuple[datetime, bool]:
    """Parse CNBC ``restQuote`` ``last_time`` into ``(ts_utc, has_intraday_time)``.

    During weekend/overnight pauses CNBC sometimes stamps ``last_time`` with today's ET date plus the
    prior session's trade clock (producing a timestamp hours ahead of ``now_utc``); roll back by whole
    ET days until ``<= now_utc + 2m`` so timestamps never jump into the future.
    """
    s = str(raw_lt or "").strip()
    if "T" in s:
        try:
            dt = datetime.fromisoformat(s).astimezone(UTC).replace(microsecond=0)
            while dt > now_utc + timedelta(minutes=2):
                dt = (dt.astimezone(ET) - timedelta(days=1)).astimezone(UTC)
            return dt, True
        except ValueError:
            pass
    if len(s) >= 10:
        with contextlib.suppress(ValueError):
            d_q = date.fromisoformat(s[:10])
            return datetime(d_q.year, d_q.month, d_q.day, 22, 0, tzinfo=UTC), False
    return now_utc.replace(microsecond=0), False


# ---- 1. Live Real-World Multi-Commodity Feed ----------------------------------------------


def pit_surface(surf, ts: datetime):
    """The option-surface snapshot only if it was observable at ``ts`` (``as_of <= ts``), else None.

    The ETF option surface is fetched once at start-up; attaching it to earlier replay bars is look-ahead."""
    if surf is None:
        return None
    as_of = getattr(surf, "as_of", None)
    return surf if (as_of is not None and as_of <= ts) else None


def prior_close_value(hist: dict[date, float], d: date) -> tuple[date, float] | None:
    """Latest (date, value) in a daily-close map strictly before ``d`` (what was known at the start of ``d``)."""
    keys = [k for k, v in hist.items() if k < d and v]
    if not keys:
        return None
    k = max(keys)
    return k, hist[k]


class LiveCommodityFeed:
    """Real-world 8-commodity curve, CFTC COT (PIT), Cboe OVX/GVZ + 25d skew, and multi-wire feed."""

    def __init__(
        self,
        *,
        tbill_rate: float = 0.0425,
        eia_api_key: str | None = None,
        news_tracker: NarrativeClusterTracker | None = None,
        barchart_api_key: str | None = None,
        barchart_base_url: str = DEFAULT_BARCHART_BASE_URL,
        barchart_options_enabled: bool = True,
        roots: tuple[str, ...] = UNIVERSE_ORDER,
    ) -> None:
        self.tbill_rate = tbill_rate
        self.eia_api_key = eia_api_key or ""
        self.news_tracker = news_tracker or NarrativeClusterTracker()
        self.roots: tuple[str, ...] = tuple(dict.fromkeys(r for r in roots if r in SPECS)) or UNIVERSE_ORDER
        self.hol = holidays_for_range(2024, 2028)
        # Optional Barchart OnDemand primary provider; every call falls back to the CNBC / Cboe stack.
        self.barchart: BarchartClient | None = (
            BarchartClient(barchart_api_key, base_url=barchart_base_url)
            if (barchart_api_key and barchart_api_key.strip())
            else None
        )
        self.barchart_options_enabled = barchart_options_enabled

        self.pit_records: list[PITRecord] = []
        self.option_surfaces: dict[str, OptionSurfaceSnapshot] = {}
        self.provider_health: dict[str, str] = {}
        self.live_ovx: float | None = None
        self.live_gvz: float | None = None
        self.latest_vix: float | None = None
        self.latest_rb: float | None = None
        self.latest_ho: float | None = None
        self.latest_dxy_chg20: float | None = None
        self.inventory_z: dict[str, float | None] = {"CL": None, "NG": None}

        self._last_5m_ts: dict[str, datetime] = {}
        self._last_tick_ts: dict[str, datetime] = {}
        self._last_tick_px: dict[str, float] = {}
        self._last_quote_sig: dict[str, tuple[str, float]] = {}
        self._last_curve_f: dict[str, tuple[float, float, float]] = {}
        self._last_options_refresh: datetime | None = None
        self._last_news_poll: datetime | None = None
        # Freshness bookkeeping for the pre-trade sentiment gate (wall-clock UTC of last SUCCESSFUL fetch).
        self.live_idx_at: dict[str, datetime] = {}
        self.last_news_ok: datetime | None = None
        self._last_cot_refresh: datetime | None = None
        # Live settlement bookkeeping: real held-contract returns, roll-safe Panama offsets, per-root settle dates.
        self._last_settle_close: dict[str, tuple[str, float]] = {}  # root -> (held contract code, settle close)
        self._last_bar_ref: dict[str, tuple[str, float]] = {}  # root -> (held contract code, last 5m close)
        self._panama_offset: dict[str, float] = {}
        self._settled_dates: dict[str, date] = {}
        self._rolled_dates: dict[str, date] = {}
        self._last_macro_refresh: datetime | None = None

    # ---- provider routing: Barchart primary, CNBC / Cboe fallback ---------------------------------

    def _fetch_daily_map(
        self,
        barchart_syms: str | tuple[str, ...],
        cnbc_sym: str,
        start_dt: datetime,
        end_dt: datetime,
        timeout: float = HTTP_TIMEOUT_S,
    ) -> tuple[dict[date, tuple[float, float, float, float, float]], str]:
        """Daily OHLCV map and its source tag (``barchart`` | ``cnbc``). Raises only if the CNBC fallback fails."""
        if self.barchart is not None:
            cands = (barchart_syms,) if isinstance(barchart_syms, str) else barchart_syms
            end_d = end_dt.date()
            for bsym in cands:
                try:
                    dm = self.barchart.fetch_daily_bars(bsym, start_dt, end_dt, timeout)
                except (BarchartAPIError, ValueError, OSError):
                    continue
                if dm and max(dm) >= end_d - timedelta(days=14):
                    return dm, "barchart"
        return _parse_daily_map(_fetch_cnbc_bars(cnbc_sym, "1D", start_dt, end_dt, timeout)), "cnbc"

    def _fetch_intraday_bars(
        self,
        barchart_sym: str,
        cnbc_sym: str,
        interval_min: int,
        start_dt: datetime,
        end_dt: datetime,
        timeout: float = HTTP_TIMEOUT_S,
    ) -> tuple[list[tuple[datetime, float, float, float, float, float]], str]:
        """Intraday bars and source tag; Barchart first, CNBC Harmony fallback."""
        if self.barchart is not None:
            try:
                bars = self.barchart.fetch_intraday_bars(barchart_sym, interval_min, start_dt, end_dt, timeout)
            except Exception:
                bars = []
            if bars:
                return bars, "barchart"
        raw = _fetch_cnbc_bars(cnbc_sym, f"{interval_min}M", start_dt, end_dt, timeout)
        return _parse_5m_list(raw), "cnbc"

    def _surface_for_root(self, root: str) -> OptionSurfaceSnapshot | None:
        """Barchart futures-option surface when available (any root), else the Cboe ETF-proxy surface."""
        surf = self.option_surfaces.get(root)
        if surf is not None:
            return surf
        etf = SPECS[root].etf_proxy
        return self.option_surfaces.get(etf) if etf else None

    def _refresh_barchart_surfaces(self, now: datetime, roots: tuple[str, ...] | None = None) -> None:
        if self.barchart is None or not self.barchart_options_enabled:
            return
        client = self.barchart
        target_roots = roots if roots is not None else self.roots
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = {r: pool.submit(client.fetch_futures_option_surface, r, now) for r in target_roots}
            for r, fut in futs.items():
                try:
                    snap = fut.result()
                except Exception as exc:
                    self.provider_health[f"barchart_opt_{r.lower()}"] = f"degraded: {type(exc).__name__}"
                    continue
                self.option_surfaces[r] = snap
                self.provider_health[f"barchart_opt_{r.lower()}"] = (
                    f"ok ({snap.options_count} opts, RR25={snap.rr25})"
                )

    def _settle_now(self, root: str, ts_5m: datetime) -> bool:
        """True exactly once per (root, ET date): the first completed bar at/after the root's official settlement
        (metals 13:30, grains 14:15, energy 14:30 ET) and before the 17:00 ET maintenance halt."""
        spec = SPECS[root]
        et = ts_5m.astimezone(ET)
        d = et.date()
        if d.weekday() >= 5 or d in self.hol or self._settled_dates.get(root) == d:
            return False
        st = settlement_utc(spec, d)
        if st <= ts_5m <= st + timedelta(minutes=150):
            self._settled_dates[root] = d
            return True
        return False

    def _refresh_macro(self, now: datetime) -> None:
        """Re-pull VIX / DXY(20d change) / RBOB / HO so live CL crack and macro-stress stop using startup values."""
        if self._last_macro_refresh is not None and (now - self._last_macro_refresh) < timedelta(minutes=15):
            return
        self._last_macro_refresh = now
        start = now - timedelta(days=45)
        syms = {"VIX": ".VIX", "DXY": ".DXY", "RB": "@RB.1", "HO": "@HO.1"}
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = {
                k: pool.submit(
                    self._fetch_daily_map,
                    BARCHART_MACRO_SYMBOLS["." + k if k in ("VIX", "DXY") else k],
                    sym,
                    start,
                    now,
                )
                for k, sym in syms.items()
            }
            for k, fut in futs.items():
                try:
                    dm, _src = fut.result()
                except Exception as exc:
                    self.provider_health[f"macro_{k.lower()}"] = f"degraded: {type(exc).__name__}"
                    continue
                if not dm:
                    continue
                days = sorted(dm)
                last = dm[days[-1]][3]
                if k == "VIX":
                    self.latest_vix = last
                elif k == "RB":
                    self.latest_rb = last
                elif k == "HO":
                    self.latest_ho = last
                elif len(days) > 20 and dm[days[-21]][3] > 0:
                    self.latest_dxy_chg20 = last / dm[days[-21]][3] - 1.0
                self.provider_health[f"macro_{k.lower()}"] = f"ok ({days[-1].isoformat()})"

    def _iv_asof(self, root: str, surf: OptionSurfaceSnapshot | None) -> datetime | None:
        """Observation time of the IV30 value the bars use (live OVX/GVZ first, ETF surface fallback)."""
        if root == "CL" and self.live_ovx is not None:
            return self.live_idx_at.get("OVX")
        if root == "GC" and self.live_gvz is not None:
            return self.live_idx_at.get("GVZ")
        return surf.as_of if surf is not None else None

    def _mark_news_ok(self, wire_h: dict[str, str], now: datetime) -> None:
        if any(str(v).startswith("ok") for v in wire_h.values()):
            self.last_news_ok = now

    def warmup_universe(self, warmup_days: int = 260) -> UniverseWarmupBundle:
        now = datetime.now(UTC)
        today_et = now.astimezone(ET).date()
        start_1d = now - timedelta(days=max(420, int(warmup_days * 1.6)))
        start_5m = now - timedelta(days=5)
        start_1m = now - timedelta(hours=72)

        # Determine active curve contracts F1, F2, F3 for each root in self.roots
        curve_specs: dict[str, list[tuple[int, int]]] = {
            root: cycle_contracts(SPECS[root], today_et, count=3, hol=self.hol) for root in self.roots
        }

        daily_maps: dict[str, dict[date, tuple[float, float, float, float, float]]] = {}
        intra_5m: dict[str, list[tuple[datetime, float, float, float, float, float]]] = {}
        intra_1m: dict[str, list[tuple[datetime, float, float, float, float, float]]] = {}
        ovx_hist: dict[date, float] = {}
        gvz_hist: dict[date, float] = {}
        cont_src: dict[str, str] = {}

        with ThreadPoolExecutor(max_workers=14) as pool:
            # 1. CFTC COT + Cboe Vol History + Option Surfaces + News Wires
            fut_cot = pool.submit(fetch_cftc_cot_pit)
            fut_ovx = pool.submit(fetch_cboe_vol_history, "OVX")
            fut_gvz = pool.submit(fetch_cboe_vol_history, "GVZ")
            fut_live_ovx = pool.submit(fetch_cboe_live_index, "OVX")
            fut_live_gvz = pool.submit(fetch_cboe_live_index, "GVZ")
            fut_opts = {etf: pool.submit(fetch_cboe_option_surface, etf, now) for etf in ("USO", "GLD", "SLV", "UNG")}
            fut_news = pool.submit(poll_live_commodity_wires, self.news_tracker, now)

            # 2. Macro & crack daily bars
            macro_syms = {".VIX": ".VIX", ".DXY": ".DXY", "RB": "@RB.1", "HO": "@HO.1"}
            fut_macro = {
                k: pool.submit(self._fetch_daily_map, BARCHART_MACRO_SYMBOLS[k], sym, start_1d, now)
                for k, sym in macro_syms.items()
            }

            # 3. Per-commodity continuous front-month + curve 1D bars (F1, F2, F3) + held 5M & 1M Globex bars
            fut_cont_1d: dict[str, object] = {}
            fut_curve_1d: dict[tuple[str, int], object] = {}
            fut_root_5m: dict[str, object] = {}
            fut_root_1m: dict[str, object] = {}
            for root in self.roots:
                spec = SPECS[root]
                fut_cont_1d[root] = pool.submit(
                    self._fetch_daily_map, barchart_continuous_symbol(root), spec.provider_symbol, start_1d, now
                )
                for idx, (cy, cm) in enumerate(curve_specs[root]):
                    psym = provider_contract_code(spec, cy, cm)
                    fut_curve_1d[(root, idx)] = pool.submit(
                        self._fetch_daily_map, barchart_contract_code(spec, cy, cm), psym, start_1d, now
                    )
                hy, hm = curve_specs[root][0]
                held_psym = provider_contract_code(spec, hy, hm)
                held_bsym = barchart_contract_code(spec, hy, hm)
                fut_root_5m[root] = pool.submit(self._fetch_intraday_bars, held_bsym, held_psym, 5, start_5m, now)
                fut_root_1m[root] = pool.submit(self._fetch_intraday_bars, held_bsym, held_psym, 1, start_1m, now)

            # Collect sentiment results safely
            try:
                self.pit_records = fut_cot.result()
                self.provider_health["cftc_cot"] = f"ok ({len(self.pit_records)} PIT rows)"
                self._last_cot_refresh = now
            except Exception as exc:
                self.provider_health["cftc_cot"] = f"degraded: {type(exc).__name__}"

            for name, fut_h, target in (("OVX", fut_ovx, ovx_hist), ("GVZ", fut_gvz, gvz_hist)):
                try:
                    target.update(fut_h.result())
                    self.provider_health[f"cboe_{name.lower()}"] = f"ok ({len(target)}d)"
                except Exception as exc:
                    self.provider_health[f"cboe_{name.lower()}"] = f"degraded: {type(exc).__name__}"

            try:
                self.live_ovx = fut_live_ovx.result()
            except Exception:
                self.live_ovx = None
            try:
                self.live_gvz = fut_live_gvz.result()
            except Exception:
                self.live_gvz = None
            for _nm, _v in (("OVX", self.live_ovx), ("GVZ", self.live_gvz)):
                if _v is not None:
                    self.live_idx_at[_nm] = now

            for etf, fut_o in fut_opts.items():
                try:
                    snap = fut_o.result()
                    self.option_surfaces[etf] = snap
                    self.provider_health[f"cboe_opt_{etf.lower()}"] = (
                        f"ok ({snap.options_count} opts, RR25={snap.rr25})"
                    )
                except Exception as exc:
                    self.provider_health[f"cboe_opt_{etf.lower()}"] = f"degraded: {type(exc).__name__}"

            new_news: list[ScoredNewsItem] = []
            try:
                new_news, _, wire_h = fut_news.result()
                self.provider_health.update({f"wire_{k}": v for k, v in wire_h.items()})
                self._mark_news_ok(wire_h, now)
            except Exception as exc:
                self.provider_health["wires"] = f"degraded: {type(exc).__name__}"

            for k, fut_m in fut_macro.items():
                try:
                    daily_maps[k] = fut_m.result()[0]
                except Exception:
                    daily_maps[k] = {}

            for root, fut_cont in fut_cont_1d.items():
                try:
                    daily_maps[f"{root}_cont"], cont_src[root] = fut_cont.result()  # type: ignore[attr-defined]
                except Exception:
                    daily_maps[f"{root}_cont"] = {}

            for (root, idx), fut_c in fut_curve_1d.items():
                try:
                    daily_maps[f"{root}_{idx}"] = fut_c.result()[0]  # type: ignore[attr-defined]
                except Exception:
                    daily_maps[f"{root}_{idx}"] = {}

            for root, fut_i in fut_root_5m.items():
                try:
                    intra_5m[root] = fut_i.result()[0]  # type: ignore[attr-defined]
                except Exception:
                    intra_5m[root] = []

            for root, fut_m1 in fut_root_1m.items():
                try:
                    intra_1m[root] = fut_m1.result()[0]  # type: ignore[attr-defined]
                except Exception:
                    intra_1m[root] = []

        # Barchart futures-option surfaces (all 8 roots, incl. HG/ZC/ZS/ZW that have no Cboe ETF proxy).
        self._refresh_barchart_surfaces(now)

        if self.eia_api_key:
            for r_eia in ("CL", "NG"):
                try:
                    self.inventory_z[r_eia] = fetch_eia_inventory_z(self.eia_api_key, r_eia, today_et)
                    self.provider_health[f"eia_{r_eia.lower()}"] = "ok"
                except Exception as exc:
                    self.provider_health[f"eia_{r_eia.lower()}"] = f"degraded: {type(exc).__name__}"

        self._last_options_refresh = now
        self._last_news_poll = now

        # Build warm-up daily settlement bars + recent 5m Globex bars per commodity
        vix_map = daily_maps.get(".VIX", {})
        dxy_map = daily_maps.get(".DXY", {})
        rb_map = daily_maps.get("RB", {})
        ho_map = daily_maps.get("HO", {})
        if vix_map:
            self.latest_vix = vix_map[max(vix_map)][3]
        if rb_map:
            self.latest_rb = rb_map[max(rb_map)][3]
        if ho_map:
            self.latest_ho = ho_map[max(ho_map)][3]

        dxy_dates = sorted(dxy_map)
        dxy_chg20_by_date: dict[date, float] = {}
        for i, d in enumerate(dxy_dates):
            if i >= 20 and dxy_map[dxy_dates[i - 20]][3] > 0:
                dxy_chg20_by_date[d] = dxy_map[d][3] / dxy_map[dxy_dates[i - 20]][3] - 1.0
        if dxy_dates and dxy_dates[-1] in dxy_chg20_by_date:
            self.latest_dxy_chg20 = dxy_chg20_by_date[dxy_dates[-1]]

        from macrosentiment.backtest.stitched_data import stitch_continuous_roll_adjusted

        vix_close_map = {d: v[3] for d, v in vix_map.items()}
        rb_close_map = {d: v[3] for d, v in rb_map.items()}
        ho_close_map = {d: v[3] for d, v in ho_map.items()}

        bars_by_root: dict[str, list[CommodityBar]] = {}
        ticks_by_root: dict[str, list[RawPriceTick]] = {}
        for root in self.roots:
            spec = SPECS[root]
            cont_map = daily_maps.get(f"{root}_cont", {})
            m0 = daily_maps.get(f"{root}_0", {})
            m1 = daily_maps.get(f"{root}_1", {})
            m2 = daily_maps.get(f"{root}_2", {})
            c1, c2, c3 = curve_specs[root]
            c1_code = contract_code(spec, *c1)
            c2_code = contract_code(spec, *c2)
            c3_code = contract_code(spec, *c3)

            common_days = sorted((cont_map or m0).keys())[-warmup_days:]
            if not common_days:
                self.provider_health[f"{cont_src.get(root, 'cnbc')}_{root}"] = "error: empty 1D bars"
                bars_by_root[root] = []
                continue
            self.provider_health[f"{cont_src.get(root, 'cnbc')}_{root}"] = (
                f"ok ({len(common_days)}d stitched + {len(intra_5m.get(root, []))}x5m, held={c1_code})"
                if cont_map
                else f"ok ({len(common_days)}d + {len(intra_5m.get(root, []))}x5m, held={c1_code})"
            )

            surf = self._surface_for_root(root)
            root_bars: list[CommodityBar] = []
            prev_close: float | None = None

            # Stage A: Roll-adjusted continuous daily settlement bars (replaces single-contract deferred lookback)
            if cont_map:
                listed: dict[tuple[int, int], dict[date, tuple[float, float, float, float, float]]] = {}
                if m0:
                    listed[c1] = m0
                if m1:
                    listed[c2] = m1
                if m2:
                    listed[c3] = m2
                stitched, _ = stitch_continuous_roll_adjusted(
                    spec,
                    cont_map,
                    listed_contracts=listed,
                    pit_records=self.pit_records,
                    iv_by_date=ovx_hist if root == "CL" else gvz_hist if root == "GC" else None,
                    vix_by_date=vix_close_map,
                    dxy_chg20_by_date=dxy_chg20_by_date,
                    rb_by_date=rb_close_map if root == "CL" else None,
                    ho_by_date=ho_close_map if root == "CL" else None,
                    tbill_rate=self.tbill_rate,
                    hol=self.hol,
                )
                for sb in stitched[-warmup_days:-1]:
                    surf_d = pit_surface(surf, sb.ts)
                    iv_d = sb.iv30_pct if sb.iv30_pct is not None else (surf_d.iv30_pct if surf_d else None)
                    iv_d_asof = sb.iv_asof if sb.iv30_pct is not None else (surf_d.as_of if surf_d else None)
                    root_bars.append(
                        CommodityBar(
                            ts=sb.ts,
                            root=sb.root,
                            held_contract=sb.held_contract,
                            second_contract=sb.second_contract,
                            third_contract=sb.third_contract,
                            open=sb.open,
                            high=sb.high,
                            low=sb.low,
                            close=sb.close,
                            volume=sb.volume,
                            panama_open=sb.panama_open,
                            panama_high=sb.panama_high,
                            panama_low=sb.panama_low,
                            panama_close=sb.panama_close,
                            f1=sb.f1,
                            f2=sb.f2,
                            f3=sb.f3,
                            tau1=sb.tau1,
                            tau2=sb.tau2,
                            tau3=sb.tau3,
                            front_month=sb.front_month,
                            held_ret_1d=sb.held_ret_1d,
                            pnl_pts_1d=sb.pnl_pts_1d,
                            iv30_pct=iv_d,
                            iv_term_ratio=surf_d.iv_term_ratio if surf_d else None,
                            rr25=surf_d.rr25 if surf_d else None,
                            iv_live=False,
                            cot_mm_net_pct_oi=sb.cot_mm_net_pct_oi,
                            open_interest=sb.open_interest,
                            etf_flow_20d=surf_d.opt_flow_imbalance if surf_d else None,
                            inventory_z=None,
                            rb_price=sb.rb_price,
                            ho_price=sb.ho_price,
                            r_usd=sb.r_usd,
                            vix=sb.vix if sb.vix is not None else self.latest_vix,
                            dxy_change_20d=sb.dxy_change_20d,
                            iv_asof=iv_d_asof,
                            options_asof=surf_d.as_of if surf_d is not None else None,
                            cot_asof=sb.cot_asof,
                            bar_of_day=77,
                            session_close=True,
                            active_session=True,
                            rolled_today=sb.rolled_today,
                        )
                    )
                if root_bars:
                    prev_close = root_bars[-1].close
            else:
                for d in common_days[:-1]:
                    o, h, lo, c, vol = m0[d]
                    f2_px = m1.get(d, (o, h, lo, c, vol))[3]
                    f3_px = m2.get(d, (o, h, lo, f2_px, vol))[3]
                    ret_1d = (c / prev_close - 1.0) if (prev_close and prev_close > 0) else None
                    pnl_1d = (c - prev_close) if prev_close is not None else 0.0
                    prev_close = c

                    ts_settle = datetime(d.year, d.month, d.day, 19, 30, tzinfo=UTC)
                    # Point-in-time: today's option surface / inventory z must not be attached to bars that precede it.
                    surf_d = pit_surface(surf, ts_settle)
                    iv_d: float | None = None
                    iv_d_asof: datetime | None = surf_d.as_of if surf_d is not None else None
                    if root == "CL":
                        iv_d = ovx_hist.get(d) or (surf_d.iv30_pct if surf_d else None)
                        if ovx_hist.get(d):
                            iv_d_asof = ts_settle
                    elif root == "GC":
                        iv_d = gvz_hist.get(d) or (surf_d.iv30_pct if surf_d else None)
                        if gvz_hist.get(d):
                            iv_d_asof = ts_settle
                    elif surf_d is not None:
                        iv_d = surf_d.iv30_pct

                    cot_rec = asof(self.pit_records, f"cot_mm_net_{root}", ts_settle)
                    oi_rec = asof(self.pit_records, f"cot_oi_{root}", ts_settle)

                    root_bars.append(
                        CommodityBar(
                            ts=ts_settle,
                            root=root,
                            held_contract=c1_code,
                            second_contract=c2_code,
                            third_contract=c3_code,
                            open=o,
                            high=h,
                            low=lo,
                            close=c,
                            volume=vol,
                            panama_open=o,
                            panama_high=h,
                            panama_low=lo,
                            panama_close=c,
                            f1=c,
                            f2=f2_px,
                            f3=f3_px,
                            tau1=time_to_expiry_years(spec, *c1, d, self.hol),
                            tau2=time_to_expiry_years(spec, *c2, d, self.hol),
                            tau3=time_to_expiry_years(spec, *c3, d, self.hol),
                            front_month=c1[1],
                            held_ret_1d=ret_1d,
                            pnl_pts_1d=pnl_1d,
                            iv30_pct=iv_d,
                            iv_term_ratio=surf_d.iv_term_ratio if surf_d else None,
                            rr25=surf_d.rr25 if surf_d else None,
                            iv_live=False,
                            cot_mm_net_pct_oi=cot_rec.value if cot_rec else None,
                            open_interest=oi_rec.value if oi_rec else None,
                            etf_flow_20d=surf_d.opt_flow_imbalance if surf_d else None,
                            inventory_z=None,  # today's inventory z is not point-in-time for a past settlement
                            rb_price=rb_map[d][3] if (root == "CL" and d in rb_map) else None,
                            ho_price=ho_map[d][3] if (root == "CL" and d in ho_map) else None,
                            r_usd=self.tbill_rate,
                            vix=vix_map[d][3] if d in vix_map else self.latest_vix,
                            dxy_change_20d=dxy_chg20_by_date.get(d),
                            iv_asof=iv_d_asof,
                            options_asof=surf_d.as_of if surf_d is not None else None,
                            cot_asof=cot_rec.event_ts if cot_rec else None,
                            bar_of_day=77,
                            session_close=True,
                            active_session=True,
                        )
                    )

            # Latest curve snapshot ratios for intraday scaling of F2, F3 relative to F1
            last_d = common_days[-1]
            last_f1_bar = m0.get(last_d) or cont_map.get(last_d) or m0[max(m0)]
            last_f1 = last_f1_bar[3]
            last_f2 = m1.get(last_d, last_f1_bar)[3]
            last_f3 = m2.get(last_d, (0, 0, 0, last_f2, 0))[3]
            spread2 = last_f2 - last_f1
            spread3 = last_f3 - last_f1
            self._last_curve_f[root] = (last_f1, last_f2, last_f3)

            # Stage B: Replay recent 5-minute Globex bars (last ~180 bars) up to right now
            recent_5m = intra_5m.get(root, [])[-180:]
            for idx_b, (ts_5m, o, h, lo, c, vol) in enumerate(recent_5m):
                d_5m = ts_5m.astimezone(ET).date()
                is_last = idx_b == len(recent_5m) - 1
                et_5m = ts_5m.astimezone(ET)
                rth = 9 * 60 + 30 <= (et_5m.hour * 60 + et_5m.minute) <= 16 * 60
                surf_b = pit_surface(surf, ts_5m)
                # Live OVX/GVZ belong to the newest bar only; earlier replayed bars use the last daily close dated
                # before their own date (point-in-time), then the PIT-gated ETF surface.
                hist = ovx_hist if root == "CL" else gvz_hist if root == "GC" else None
                live_v = self.live_ovx if root == "CL" else self.live_gvz if root == "GC" else None
                prior = prior_close_value(hist, d_5m) if hist else None
                if is_last and live_v:
                    iv_now, iv_asof_b = live_v, self._iv_asof(root, surf_b)
                elif prior is not None:
                    iv_now = prior[1]
                    iv_asof_b = datetime(prior[0].year, prior[0].month, prior[0].day, 19, 30, tzinfo=UTC)
                else:
                    iv_now = surf_b.iv30_pct if surf_b else None
                    iv_asof_b = surf_b.as_of if surf_b else None
                cot_rec = asof(self.pit_records, f"cot_mm_net_{root}", ts_5m)
                oi_rec = asof(self.pit_records, f"cot_oi_{root}", ts_5m)
                bod = ((et_5m.hour * 60 + et_5m.minute - 18 * 60) % 1440) // 5
                is_settle = self._settle_now(root, ts_5m)
                ret_1d = (c / prev_close - 1.0) if ((is_settle or is_last) and prev_close and prev_close > 0) else None
                if is_settle and c > 0:
                    prev_close = c

                root_bars.append(
                    CommodityBar(
                        ts=ts_5m,
                        root=root,
                        held_contract=c1_code,
                        second_contract=c2_code,
                        third_contract=c3_code,
                        open=o,
                        high=h,
                        low=lo,
                        close=c,
                        volume=vol,
                        panama_open=o,
                        panama_high=h,
                        panama_low=lo,
                        panama_close=c,
                        f1=c,
                        f2=c + spread2,
                        f3=c + spread3,
                        tau1=time_to_expiry_years(spec, *c1, d_5m, self.hol),
                        tau2=time_to_expiry_years(spec, *c2, d_5m, self.hol),
                        tau3=time_to_expiry_years(spec, *c3, d_5m, self.hol),
                        front_month=c1[1],
                        held_ret_1d=ret_1d,
                        iv30_pct=iv_now,
                        iv_term_ratio=surf_b.iv_term_ratio if surf_b else None,
                        rr25=surf_b.rr25 if surf_b else None,
                        iv_live=rth,
                        cot_mm_net_pct_oi=cot_rec.value if cot_rec else None,
                        open_interest=oi_rec.value if oi_rec else None,
                        etf_flow_20d=surf_b.opt_flow_imbalance if surf_b else None,
                        inventory_z=self.inventory_z.get(root) if is_last else None,
                        rb_price=self.latest_rb if root == "CL" else None,
                        ho_price=self.latest_ho if root == "CL" else None,
                        r_usd=self.tbill_rate,
                        vix=self.latest_vix,
                        dxy_change_20d=self.latest_dxy_chg20,
                        iv_asof=iv_asof_b,
                        options_asof=surf_b.as_of if surf_b is not None else None,
                        cot_asof=cot_rec.event_ts if cot_rec else None,
                        bar_of_day=bod,
                        session_close=is_settle,
                        active_session=globex_session_active(spec, ts_5m, self.hol),
                    )
                )
                self._last_5m_ts[root] = ts_5m

            bars_by_root[root] = root_bars
            if prev_close is not None and prev_close > 0:
                self._last_settle_close[root] = (c1_code, prev_close)
            if recent_5m:
                self._last_bar_ref[root] = (c1_code, recent_5m[-1][4])
            elif root_bars:
                self._last_bar_ref[root] = (c1_code, root_bars[-1].close)

            raw_1m = intra_1m.get(root, [])[-1200:] or recent_5m
            root_ticks: list[RawPriceTick] = []
            for ts_t, _, _, _, c_t, vol_t in raw_1m:
                if root_ticks and ts_t <= root_ticks[-1].ts:
                    continue
                root_ticks.append(RawPriceTick(ts=ts_t, root=root, contract=c1_code, price=c_t, volume=vol_t))
            if root_ticks:
                self._last_tick_ts[root] = root_ticks[-1].ts
                self._last_tick_px[root] = root_ticks[-1].price
            ticks_by_root[root] = root_ticks

        with contextlib.suppress(Exception):
            latest_quotes = self.poll_live_ticks(now=now)
            for r_q, qt in latest_quotes.items():
                r_list = ticks_by_root.setdefault(r_q, [])
                if not r_list or qt.ts > r_list[-1].ts:
                    r_list.append(qt)

        return UniverseWarmupBundle(
            bars_by_root=bars_by_root,
            pit_records=list(self.pit_records),
            news_items=new_news,
            provider_health=dict(self.provider_health),
            option_surfaces=dict(self.option_surfaces),
            ticks_by_root=ticks_by_root,
        )

    def _ingest_quote(
        self,
        root: str,
        c1_code: str,
        px: float,
        vol: float,
        raw_ts: str,
        dt_q: datetime,
        has_time: bool,
        now_utc: datetime,
    ) -> RawPriceTick | None:
        """Shared quote -> tick de-dup / monotonic-timestamp logic (identical for Barchart and CNBC quotes)."""
        sig = (raw_ts, px)
        if self._last_quote_sig.get(root) == sig:
            return None
        last_ts = self._last_tick_ts.get(root)
        last_px = self._last_tick_px.get(root)

        emit_ts: datetime | None = None
        if has_time:
            if last_ts is None or dt_q > last_ts:
                emit_ts = dt_q
            elif px != last_px and (now_utc - dt_q) <= timedelta(minutes=10):
                # Sub-second / same-second live print during active session: advance 1s for chart monotonicity
                bumped = last_ts + timedelta(seconds=1)
                if bumped <= now_utc + timedelta(seconds=5):
                    emit_ts = bumped
        elif last_ts is None:
            emit_ts = dt_q

        self._last_quote_sig[root] = sig
        if emit_ts is None:
            return None
        self._last_tick_ts[root] = emit_ts
        self._last_tick_px[root] = px
        return RawPriceTick(ts=emit_ts, root=root, contract=c1_code, price=px, volume=vol)

    def _poll_barchart_ticks(self, now_utc: datetime, today_et: date) -> dict[str, RawPriceTick] | None:
        """Barchart ``getQuote`` batch; ``None`` signals failure so the caller falls back to CNBC."""
        if self.barchart is None:
            return None
        sym_to_root: dict[str, tuple[str, str]] = {}
        for root in self.roots:
            spec = SPECS[root]
            c1 = cycle_contracts(spec, today_et, count=1, hol=self.hol)[0]
            code = barchart_contract_code(spec, *c1)
            sym_to_root[code.upper()] = (root, contract_code(spec, *c1))
        try:
            quotes = self.barchart.fetch_quotes(list(sym_to_root.keys()))
        except Exception as exc:
            self.provider_health["barchart_quotes"] = f"degraded: {type(exc).__name__}"
            return None
        if not quotes:
            self.provider_health["barchart_quotes"] = "degraded: empty"
            return None

        out: dict[str, RawPriceTick] = {}
        for q in quotes:
            mapped = sym_to_root.get(str(q.get("symbol") or "").strip().upper())
            if mapped is None:
                continue
            root, c1_code = mapped
            px = _parse_cnbc_num(q.get("lastPrice"))
            if px is None:
                continue
            vol = max(0.0, _parse_cnbc_num(q.get("volume")) or 0.0)
            raw_ts = str(q.get("tradeTimestamp") or "").strip()
            dt_q, has_time = _parse_barchart_ts(raw_ts, now_utc)
            tick = self._ingest_quote(root, c1_code, px, vol, raw_ts, dt_q, has_time, now_utc)
            if tick is not None:
                out[root] = tick
        self.provider_health["barchart_quotes"] = f"ok ({len(quotes)} quotes)"
        return out

    def poll_live_ticks(self, now: datetime | None = None) -> dict[str, RawPriceTick]:
        """Fetch real-time quotes for all 8 front-month contracts in one batch HTTP request."""
        now_utc = now or datetime.now(UTC)
        today_et = now_utc.astimezone(ET).date()
        bc_ticks = self._poll_barchart_ticks(now_utc, today_et)
        if bc_ticks is not None:
            return bc_ticks
        sym_to_root: dict[str, tuple[str, str]] = {}
        for root in self.roots:
            spec = SPECS[root]
            c1 = cycle_contracts(spec, today_et, count=1, hol=self.hol)[0]
            psym = provider_contract_code(spec, *c1)
            sym_to_root[psym.upper()] = (root, contract_code(spec, *c1))

        syms_joined = "|".join(sym_to_root.keys())
        url = (
            "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
            f"?symbols={syms_joined}&requestMethod=itv&noform=1&partnerId=2&fund=1&exthrs=1&output=json&events=1"
        )
        try:
            raw = json.loads(http_get_bytes(url, timeout=min(HTTP_TIMEOUT_S, 4.0)).decode("utf-8", errors="replace"))
        except Exception as exc:
            self.provider_health["cnbc_quotes"] = f"degraded: {type(exc).__name__}"
            return {}

        quotes_raw = (raw.get("FormattedQuoteResult") or {}).get("FormattedQuote") or []
        if isinstance(quotes_raw, dict):
            quotes_raw = [quotes_raw]

        out: dict[str, RawPriceTick] = {}
        for q in quotes_raw:
            if not isinstance(q, dict):
                continue
            psym_q = str(q.get("symbol") or "").strip().upper()
            mapped = sym_to_root.get(psym_q)
            if mapped is None:
                continue
            root, c1_code = mapped
            px = _parse_cnbc_num(q.get("last"))
            if px is None:
                continue
            vol = max(0.0, _parse_cnbc_num(q.get("volume")) or 0.0)
            raw_lt = str(q.get("last_time") or "").strip()
            dt_q, has_time = _parse_cnbc_quote_ts(raw_lt, now_utc)
            tick = self._ingest_quote(root, c1_code, px, vol, raw_lt, dt_q, has_time, now_utc)
            if tick is not None:
                out[root] = tick

        self.provider_health["cnbc_quotes"] = f"ok ({len(quotes_raw)} quotes)"
        return out

    def poll_live_step(
        self, panama_prices: dict[str, float] | None = None
    ) -> tuple[dict[str, list[CommodityBar]], list[ScoredNewsItem], dict[str, float]]:
        """Poll newly completed 5m Globex bars across all 8 commodities + live sentiment wires."""
        now = datetime.now(UTC)
        today_et = now.astimezone(ET).date()
        start_recent = now - timedelta(hours=4)

        new_news: list[ScoredNewsItem] = []
        news_impulses: dict[str, float] = {}
        if self._last_news_poll is None or (now - self._last_news_poll) >= timedelta(seconds=60):
            new_news, news_impulses, wire_h = poll_live_commodity_wires(
                self.news_tracker, now, panama_prices=panama_prices
            )
            self.provider_health.update({f"wire_{k}": v for k, v in wire_h.items()})
            self._mark_news_ok(wire_h, now)
            self._last_news_poll = now

        if self._last_options_refresh is None or (now - self._last_options_refresh) >= timedelta(minutes=10):
            for idx_name, attr in (("OVX", "live_ovx"), ("GVZ", "live_gvz")):
                try:
                    val, q_ts = fetch_cboe_live_index_quote(idx_name, now_utc=now)
                    if val is not None:
                        setattr(self, attr, val)
                        self.live_idx_at[idx_name] = q_ts  # upstream quote time, so a stale weekend quote ages
                except Exception:
                    pass
            for etf in ("USO", "GLD", "SLV", "UNG"):
                with contextlib.suppress(Exception):
                    self.option_surfaces[etf] = fetch_cboe_option_surface(etf, now)
            self._refresh_barchart_surfaces(now)
            self._last_options_refresh = now

        # CFTC COT is weekly; re-pull every 6 h so a long-running engine sees new reports (PIT-gated by asof()).
        if self._last_cot_refresh is None or (now - self._last_cot_refresh) >= timedelta(hours=6):
            self._last_cot_refresh = now
            try:
                recs = fetch_cftc_cot_pit()
                if recs:
                    self.pit_records = recs
                    self.provider_health["cftc_cot"] = f"ok ({len(recs)} PIT rows)"
            except Exception as exc:  # keep the previous records; the sentiment gate flags them once stale
                self.provider_health["cftc_cot"] = f"degraded: {type(exc).__name__}"

        self._refresh_macro(now)

        new_bars: dict[str, list[CommodityBar]] = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs: dict[str, tuple[list[tuple[int, int]], object, object, object]] = {}
            for root in self.roots:
                spec = SPECS[root]
                c_list = cycle_contracts(spec, today_et, count=3, hol=self.hol)
                futs[root] = (
                    c_list,
                    pool.submit(
                        self._fetch_intraday_bars,
                        barchart_contract_code(spec, *c_list[0]),
                        provider_contract_code(spec, *c_list[0]),
                        5,
                        start_recent,
                        now,
                    ),
                    pool.submit(
                        self._fetch_intraday_bars,
                        barchart_contract_code(spec, *c_list[1]),
                        provider_contract_code(spec, *c_list[1]),
                        5,
                        start_recent,
                        now,
                    ),
                    pool.submit(
                        self._fetch_intraday_bars,
                        barchart_contract_code(spec, *c_list[2]),
                        provider_contract_code(spec, *c_list[2]),
                        5,
                        start_recent,
                        now,
                    ),
                )

            for root, (c_list, f1_fut, f2_fut, f3_fut) in futs.items():
                spec = SPECS[root]
                c1, c2, c3 = c_list
                c1_code = contract_code(spec, *c1)
                c2_code = contract_code(spec, *c2)
                c3_code = contract_code(spec, *c3)
                bar_src = "cnbc"
                try:
                    b1, bar_src = f1_fut.result()  # type: ignore[attr-defined]
                    b2 = dict((r[0], r[4]) for r in f2_fut.result()[0])  # type: ignore[attr-defined]
                    b3 = dict((r[0], r[4]) for r in f3_fut.result()[0])  # type: ignore[attr-defined]
                except Exception as exc:
                    self.provider_health[f"{bar_src}_{root}"] = f"degraded: {type(exc).__name__}"
                    continue

                last_seen = self._last_5m_ts.get(root)
                # Drop any still-forming current bar whose timestamp is < 10s ago
                completed = [
                    r for r in b1 if r[0] <= now - timedelta(seconds=5) and (last_seen is None or r[0] > last_seen)
                ]
                if not completed:
                    continue

                prev_f1, prev_f2, prev_f3 = self._last_curve_f.get(
                    root, (completed[0][4], completed[0][4], completed[0][4])
                )
                sp2 = prev_f2 - prev_f1
                sp3 = prev_f3 - prev_f1
                surf = self._surface_for_root(root)
                out_r: list[CommodityBar] = []

                for idx_r, (ts_5m, o, h, lo, c, vol) in enumerate(completed):
                    f2_px = b2.get(ts_5m, c + sp2)
                    f3_px = b3.get(ts_5m, c + sp3)
                    self._last_curve_f[root] = (c, f2_px, f3_px)
                    et_5m = ts_5m.astimezone(ET)
                    d_5m = et_5m.date()
                    rth = 9 * 60 + 30 <= (et_5m.hour * 60 + et_5m.minute) <= 16 * 60
                    iv_now = (
                        (self.live_ovx or (surf.iv30_pct if surf else None))
                        if root == "CL"
                        else (self.live_gvz or (surf.iv30_pct if surf else None))
                        if root == "GC"
                        else (surf.iv30_pct if surf else None)
                    )
                    cot_rec = asof(self.pit_records, f"cot_mm_net_{root}", ts_5m)
                    oi_rec = asof(self.pit_records, f"cot_oi_{root}", ts_5m)
                    bod = ((et_5m.hour * 60 + et_5m.minute - 18 * 60) % 1440) // 5
                    is_settle = self._settle_now(root, ts_5m)
                    imp = news_impulses.get(root, 0.0) if idx_r == len(completed) - 1 else 0.0

                    # Roll-safe Panama continuity: a changed held contract shifts the raw level by the splice gap.
                    ref_code, ref_close = self._last_bar_ref.get(root, (None, None))
                    rolled_now = ref_code is not None and ref_code != c1_code and ref_close is not None
                    if rolled_now and ref_close is not None:
                        self._panama_offset[root] = self._panama_offset.get(root, 0.0) - (o - ref_close)
                        self._rolled_dates[root] = d_5m
                    self._last_bar_ref[root] = (c1_code, c)
                    poff = self._panama_offset.get(root, 0.0)
                    held_ret: float | None = None
                    pnl_pts = 0.0
                    if is_settle:
                        prev_settle = self._last_settle_close.get(root)
                        if (
                            prev_settle is not None
                            and prev_settle[0] == c1_code
                            and prev_settle[1] > 0.0
                            and self._rolled_dates.get(root) != d_5m
                        ):
                            held_ret = c / prev_settle[1] - 1.0
                            pnl_pts = c - prev_settle[1]
                        self._last_settle_close[root] = (c1_code, c)

                    out_r.append(
                        CommodityBar(
                            ts=ts_5m,
                            root=root,
                            held_contract=c1_code,
                            second_contract=c2_code,
                            third_contract=c3_code,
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
                            f2=f2_px,
                            f3=f3_px,
                            tau1=time_to_expiry_years(spec, *c1, d_5m, self.hol),
                            tau2=time_to_expiry_years(spec, *c2, d_5m, self.hol),
                            tau3=time_to_expiry_years(spec, *c3, d_5m, self.hol),
                            front_month=c1[1],
                            held_ret_1d=held_ret,
                            pnl_pts_1d=pnl_pts,
                            rolled_today=self._rolled_dates.get(root) == d_5m,
                            iv30_pct=iv_now,
                            iv_term_ratio=surf.iv_term_ratio if surf else None,
                            rr25=surf.rr25 if surf else None,
                            iv_live=rth,
                            cot_mm_net_pct_oi=cot_rec.value if cot_rec else None,
                            open_interest=oi_rec.value if oi_rec else None,
                            etf_flow_20d=surf.opt_flow_imbalance if surf else None,
                            inventory_z=self.inventory_z.get(root),
                            rb_price=self.latest_rb if root == "CL" else None,
                            ho_price=self.latest_ho if root == "CL" else None,
                            r_usd=self.tbill_rate,
                            vix=self.latest_vix,
                            dxy_change_20d=self.latest_dxy_chg20,
                            news_impulse=imp,
                            iv_asof=self._iv_asof(root, surf),
                            options_asof=surf.as_of if surf is not None else None,
                            cot_asof=cot_rec.event_ts if cot_rec else None,
                            bar_of_day=bod,
                            session_close=is_settle,
                            active_session=globex_session_active(spec, ts_5m, self.hol),
                        )
                    )
                    self._last_5m_ts[root] = ts_5m

                if out_r:
                    new_bars[root] = out_r
                    self.provider_health[f"{bar_src}_{root}"] = f"ok (latest {out_r[-1].ts.isoformat()})"

        return new_bars, new_news, news_impulses


# ---- 2. Deterministic Synthetic Multi-Asset Generator (for fast offline tests & replay) ----

_BASE_PRICES: dict[str, float] = {
    # Core 8 commodities
    "CL": 78.0,
    "GC": 2850.0,
    "NG": 3.25,
    "SI": 33.5,
    "HG": 4.35,
    "ZC": 435.0,
    "ZS": 1020.0,
    "ZW": 565.0,
    # Expanded physical commodities (energy products, platinum, grain complex, livestock)
    "RB": 2.35,
    "HO": 2.55,
    "PL": 1010.0,
    "ZM": 315.0,
    "ZL": 44.0,
    "KE": 575.0,
    "LE": 192.0,
    "GF": 258.0,
    "HE": 84.0,
    # Tier-2 ICE Softs
    "SB": 21.5,
    "KC": 265.0,
    "CC": 7800.0,
    "CT": 72.0,
    # Financial futures (equities, G10 FX, US Treasuries)
    "ES": 5950.0,
    "NQ": 21200.0,
    "RTY": 2280.0,
    "YM": 43800.0,
    "6E": 1.085,
    "6J": 0.00665,
    "6B": 1.275,
    "6A": 0.665,
    "6C": 0.725,
    "6S": 1.135,
    "ZT": 103.25,
    "ZF": 107.50,
    "ZN": 110.50,
    "ZB": 118.25,
}

_BASE_CARRY: dict[str, float] = {
    "CL": 0.08,
    "GC": -0.035,
    "NG": -0.10,
    "SI": -0.03,
    "HG": 0.02,
    "ZC": -0.05,
    "ZS": 0.04,
    "ZW": -0.06,
    "RB": 0.05,
    "HO": 0.04,
    "PL": -0.025,
    "ZM": 0.03,
    "ZL": -0.02,
    "KE": -0.05,
    "LE": 0.03,
    "GF": 0.02,
    "HE": -0.04,
    "SB": 0.04,
    "KC": -0.03,
    "CC": 0.06,
    "CT": -0.02,
    "ES": -0.03,
    "NQ": -0.035,
    "RTY": -0.03,
    "YM": -0.03,
    "6E": 0.015,
    "6J": 0.04,
    "6B": 0.005,
    "6A": 0.005,
    "6C": 0.01,
    "6S": 0.03,
    "ZT": 0.0,
    "ZF": 0.0,
    "ZN": 0.0,
    "ZB": 0.0,
}

_BASE_IV: dict[str, float] = {
    "CL": 34.0,
    "GC": 18.5,
    "NG": 58.0,
    "SI": 29.0,
    "HG": 22.0,
    "ZC": 21.0,
    "ZS": 19.0,
    "ZW": 27.0,
    "RB": 33.0,
    "HO": 31.0,
    "PL": 24.0,
    "ZM": 24.0,
    "ZL": 26.0,
    "KE": 28.0,
    "LE": 16.0,
    "GF": 18.0,
    "HE": 29.0,
    "SB": 28.0,
    "KC": 34.0,
    "CC": 42.0,
    "CT": 25.0,
    "ES": 16.0,
    "NQ": 21.0,
    "RTY": 22.0,
    "YM": 15.0,
    "6E": 7.5,
    "6J": 10.5,
    "6B": 8.5,
    "6A": 10.0,
    "6C": 7.0,
    "6S": 8.0,
    "ZT": 3.5,
    "ZF": 5.5,
    "ZN": 7.5,
    "ZB": 12.0,
}


class SyntheticCommodityFeed:
    """Deterministic multi-asset curve, COT, skew, and news simulator for offline tests."""

    def __init__(
        self,
        seed: int = 42,
        tbill_rate: float = 0.0425,
        roots: tuple[str, ...] = UNIVERSE_ORDER,
    ) -> None:
        self.rng = random.Random(seed)
        # Separate RNG for intra-bar visual sub-ticks so ``self.rng`` stays 100% bit-identical in tests.
        self._tick_rng = random.Random(seed ^ 0x5A5A5A)
        self.tbill_rate = tbill_rate
        self.roots: tuple[str, ...] = tuple(dict.fromkeys(r for r in roots if r in SPECS)) or UNIVERSE_ORDER
        self.hol = holidays_for_range(2024, 2028)
        self.prices = {r: _BASE_PRICES.get(r, 100.0) for r in self.roots}
        self.panama_offsets = {r: 0.0 for r in self.roots}
        self.carry_state = {r: _BASE_CARRY.get(r, 0.0) for r in self.roots}
        self.iv_state = {r: _BASE_IV.get(r, 20.0) for r in self.roots}
        self.cot_state = {r: 0.12 for r in self.roots}
        self.ts = datetime(2026, 6, 1, 13, 30, tzinfo=UTC)
        self.bar_idx = 0
        self._prev_held: dict[str, str] = {}
        self.news_tracker = NarrativeClusterTracker()

    def _step_one_bar(
        self, session_close: bool = False, dt: timedelta = timedelta(minutes=5)
    ) -> dict[str, CommodityBar]:
        self.ts = self.ts + dt
        self.bar_idx += 1
        d = self.ts.date()
        out: dict[str, CommodityBar] = {}

        # Occasional synthetic commodity headline
        news_imp: dict[str, float] = {}
        if self.rng.random() < 0.04:
            sample_hl = self.rng.choice(
                [
                    ("OPEC+ signals deeper crude production cut into winter", "oilprice", False),
                    (
                        "EIA reports larger-than-expected US commercial crude storage draw",
                        "eia_press",
                        True,
                    ),
                    (
                        "Federal Reserve hints at dovish rate pivot as real yields ease",
                        "fed_press",
                        True,
                    ),
                    ("Midwest heatwave threatens corn and soybean crop progress", "cnbc_econ", False),
                ]
            )
            _, news_imp = self.news_tracker.ingest(
                headline=sample_hl[0],
                source=sample_hl[1],
                tier1=sample_hl[2],
                publish_ts=self.ts,
                available_ts=self.ts,
                panama_prices=dict(self.prices),
            )

        for root in self.roots:
            spec = SPECS[root]
            c1, c2, c3 = cycle_contracts(spec, d, count=3, hol=self.hol)
            c1_code = contract_code(spec, *c1)
            c2_code = contract_code(spec, *c2)
            c3_code = contract_code(spec, *c3)

            rolled = root in self._prev_held and self._prev_held[root] != c1_code
            if rolled:
                gap = self.prices[root] * (-0.008 if self.carry_state[root] > 0 else 0.008)
                self.prices[root] = max(spec.tick * 10, round_to_tick(self.prices[root] + gap, spec.tick))
                self.panama_offsets[root] -= gap
            self._prev_held[root] = c1_code

            # Mean-reverting symmetric carry + vol + drift-free price step (zero artificial upward bias)
            self.carry_state[root] += 0.02 * (0.0 - self.carry_state[root]) + self.rng.gauss(0.0, 0.008)
            iv_anchor = 25.0 if spec.asset_class == "commodity" else _BASE_IV.get(root, 12.0)
            iv_floor = 10.0 if spec.asset_class == "commodity" else 2.5
            self.iv_state[root] = max(
                iv_floor,
                min(
                    95.0,
                    self.iv_state[root] + 0.04 * (iv_anchor - self.iv_state[root]) + self.rng.gauss(0.0, 0.6),
                ),
            )
            if session_close and d.weekday() == 4:
                self.cot_state[root] = max(-0.45, min(0.55, self.cot_state[root] + self.rng.gauss(0.0, 0.04)))

            ann_vol = self.iv_state[root] / 100.0
            bar_sigma = ann_vol / math.sqrt(252.0 * (1.0 if session_close and dt >= timedelta(hours=12) else 78.0))
            ret = self.rng.gauss(0.0, bar_sigma)
            prev_px = self.prices[root]
            close_px = max(spec.tick * 20, round_to_tick(prev_px * (1.0 + ret), spec.tick))
            self.prices[root] = close_px

            spread = abs(close_px - prev_px) + max(spec.tick * 2, close_px * bar_sigma * 0.6)
            hi = round_to_tick(max(prev_px, close_px) + 0.5 * spread, spec.tick)
            lo = round_to_tick(max(spec.tick * 5, min(prev_px, close_px) - 0.5 * spread), spec.tick)
            op = round_to_tick(prev_px, spec.tick)
            poff = self.panama_offsets[root]

            tau1 = time_to_expiry_years(spec, *c1, d, self.hol)
            tau2 = time_to_expiry_years(spec, *c2, d, self.hol)
            tau3 = time_to_expiry_years(spec, *c3, d, self.hol)
            f2_px = round_to_tick(close_px * math.exp(-self.carry_state[root] * (tau2 - tau1)), spec.tick)
            f3_px = round_to_tick(close_px * math.exp(-self.carry_state[root] * (tau3 - tau1)), spec.tick)

            out[root] = CommodityBar(
                ts=self.ts,
                root=root,
                held_contract=c1_code,
                second_contract=c2_code,
                third_contract=c3_code,
                open=op,
                high=hi,
                low=lo,
                close=close_px,
                volume=float(self.rng.randint(800, 12_000)),
                panama_open=op + poff,
                panama_high=hi + poff,
                panama_low=lo + poff,
                panama_close=close_px + poff,
                f1=close_px,
                f2=f2_px,
                f3=f3_px,
                tau1=tau1,
                tau2=tau2,
                tau3=tau3,
                front_month=c1[1],
                held_ret_1d=ret if session_close else None,
                pnl_pts_1d=(close_px - prev_px) if session_close else None,
                iv30_pct=round(self.iv_state[root], 2),
                iv_term_ratio=round(0.96 + 0.004 * (self.iv_state[root] - 25.0), 3),
                rr25=round(self.rng.gauss(0.4 if spec.skew_sign > 0 else -0.8, 1.2), 2),
                iv_live=True,
                cot_mm_net_pct_oi=round(self.cot_state[root], 4),
                open_interest=320_000.0,
                etf_flow_20d=round(self.rng.gauss(0.01, 0.04), 4) if spec.etf_proxy else None,
                rb_price=round(close_px / 42.0 * 1.28, 4) if root == "CL" else None,
                ho_price=round(close_px / 42.0 * 1.32, 4) if root == "CL" else None,
                r_usd=self.tbill_rate,
                vix=round(
                    18.0 + 0.25 * (self.iv_state.get("CL", self.iv_state.get("ES", 30.0)) - 30.0), 2
                ),
                dxy_change_20d=0.008,
                news_impulse=news_imp.get(root, 0.0),
                bar_of_day=self.bar_idx % 78,
                session_close=session_close,
                active_session=True,
                rolled_today=rolled,
            )
        return out

    def warmup_universe(self, warmup_days: int = 90) -> UniverseWarmupBundle:
        bars_by_root: dict[str, list[CommodityBar]] = {r: [] for r in self.roots}
        # Daily settlement warm-up
        for _ in range(max(45, warmup_days)):
            nxt = add_bdays(self.ts.date(), 1, self.hol)
            dt = datetime(nxt.year, nxt.month, nxt.day, 19, 30, tzinfo=UTC) - self.ts
            step = self._step_one_bar(session_close=True, dt=dt)
            for r, b in step.items():
                bars_by_root[r].append(b)
        # Recent 60 x 5m bars so intraday charts & 1h aggregators are warm
        ticks_by_root: dict[str, list[RawPriceTick]] = {r: [] for r in self.roots}
        for i in range(60):
            step = self._step_one_bar(session_close=(i == 59), dt=timedelta(minutes=5))
            for r, b in step.items():
                bars_by_root[r].append(b)
                ticks_by_root[r].extend(self.subticks_for_bar(b, n_sub=5))
        return UniverseWarmupBundle(
            bars_by_root=bars_by_root,
            pit_records=[],
            news_items=list(self.news_tracker.items),
            provider_health={"synthetic_generator": f"ok (deterministic {len(self.roots)}-market curve)"},
            ticks_by_root=ticks_by_root,
        )

    def subticks_for_bar(self, bar: CommodityBar, n_sub: int = 5) -> list[RawPriceTick]:
        """Bridge ``open -> high/low -> close`` across ``n_sub`` intra-bar ticks without touching ``self.rng``."""
        count = max(2, n_sub)
        spec = SPECS[bar.root]
        mid_jitter = (self._tick_rng.random() - 0.5) * max(spec.tick, (bar.high - bar.low) * 0.25)
        mid_px = round_to_tick(
            max(bar.low, min(bar.high, 0.5 * (bar.open + bar.close) + mid_jitter)),
            spec.tick,
        )
        if bar.close >= bar.open:
            anchors = [bar.open, bar.low, mid_px, bar.high, bar.close]
        else:
            anchors = [bar.open, bar.high, mid_px, bar.low, bar.close]

        step_s = max(1, int(300 // count))
        vol_part = round(bar.volume / count, 2)
        out: list[RawPriceTick] = []
        for idx in range(count):
            frac = idx / (count - 1)
            pos = frac * (len(anchors) - 1)
            i0 = min(len(anchors) - 2, int(pos))
            w = pos - i0
            raw_px = anchors[i0] * (1.0 - w) + anchors[i0 + 1] * w
            px = bar.close if idx == count - 1 else round_to_tick(raw_px, spec.tick)
            px = max(bar.low, min(bar.high, px))
            ts_tick = bar.ts - timedelta(seconds=step_s * (count - 1 - idx))
            out.append(RawPriceTick(ts=ts_tick, root=bar.root, contract=bar.held_contract, price=px, volume=vol_part))
        return out

    def next_bars(self) -> tuple[dict[str, list[CommodityBar]], list[ScoredNewsItem], dict[str, float]]:
        before = len(self.news_tracker.items)
        is_close = (self.bar_idx + 1) % 78 == 0
        step = self._step_one_bar(session_close=is_close, dt=timedelta(minutes=5))
        new_items = self.news_tracker.items[before:]
        return {r: [b] for r, b in step.items()}, new_items, {}

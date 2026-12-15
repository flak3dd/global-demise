"""Barchart OnDemand API client (https://www.barchart.com/ondemand/api).

Opt-in primary market-data provider for the live feed: daily / intraday futures bars (``getHistory``), batch
quotes (``getQuote``) and CME-group futures-option surfaces (``getFuturesOptions``). Every failure raises
:class:`BarchartAPIError` so callers can fall back to the CNBC / Cboe stack.

Security: Barchart carries the API key in the URL query string. The key is registered with
``log_hygiene.install_token_redaction`` and every exception message is passed through ``redact`` so the key can
never reach logs, ``provider_health`` or the API.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from macrosentiment.core.commodity import (
    ET,
    MONTH_CODES,
    SPECS,
    UNIVERSE_ORDER,
    ContractSpec,
    contract_code,
    cycle_contracts,
    holidays_for_range,
)
from macrosentiment.data.sentiment_live import (
    HTTP_TIMEOUT_S,
    OptionSurfaceSnapshot,
    _median,
    http_get_bytes,
)
from macrosentiment.log_hygiene import install_token_redaction, redact

DEFAULT_BARCHART_BASE_URL = "https://ondemand.websol.barchart.com"

BARCHART_EXCHANGE: dict[str, str] = {r: sp.exchange for r, sp in SPECS.items()}

# CNBC-style macro key -> ordered Barchart symbol candidates (primary first, then fallbacks).
BARCHART_MACRO_SYMBOLS: dict[str, tuple[str, ...]] = {
    ".VIX": ("$VIX",),
    ".DXY": ("$DXY", "DX*1"),
    "RB": ("RB*1",),
    "HO": ("HO*1",),
}

DailyBar = tuple[float, float, float, float, float]
IntradayBar = tuple[datetime, float, float, float, float, float]


class BarchartAPIError(RuntimeError):
    """Any Barchart transport / status / payload failure. The message is always redacted."""

    def __init__(self, message: str, code: int | None = None, secrets: Sequence[str] = ()) -> None:
        super().__init__(redact(message, frozenset(s for s in secrets if s)))
        self.code = code


def barchart_continuous_symbol(root: str) -> str:
    """Front-month continuous symbol, e.g. ``CL*1``, ``ZC*1``, ``E6*1`` (for 6E), ``QR*1`` (for RTY)."""
    r_up = root.upper()
    sp = SPECS.get(r_up)
    prefix = (sp.barchart_root or sp.root) if sp is not None else r_up
    return f"{prefix}*1"


def barchart_contract_code(spec: ContractSpec, y: int, m: int) -> str:
    """Listed contract symbol. Keeps Z prefix on CBOT grains and maps FX/RTY aliases (e.g. ``E6H27``)."""
    if spec.barchart_root:
        return f"{spec.barchart_root}{MONTH_CODES[m - 1]}{y % 100:02d}"
    return contract_code(spec, y, m)


_GRAIN_FRACTION_RE = re.compile(r"^(\d+)['\-]([0-7])$")
_TREASURY_32ND_RE = re.compile(r"^(\d+)['\-](\d{2})(?:\.(\d+)|([0257])|(\+))?$")
_SUB32_MAP: dict[str, float] = {"0": 0.0, "2": 0.25, "5": 0.5, "7": 0.75}


def parse_cbot_32nd(raw: str) -> float | None:
    """Parse CBOT Treasury 32nds (``110-16``, ``110'165``, ``110-162``, ``110-167``, ``110-16.5``, ``110-16+``)."""
    m = _TREASURY_32ND_RE.match(raw.strip())
    if not m:
        return None
    whole = float(m.group(1))
    t32 = int(m.group(2))
    if not (0 <= t32 <= 31):
        return None
    sub = 0.0
    if m.group(3) is not None:
        sub = float(f"0.{m.group(3)}")
    elif m.group(4) is not None:
        sub = _SUB32_MAP[m.group(4)]
    elif m.group(5) is not None:
        sub = 0.5
    return whole + (t32 + sub) / 32.0


def resolve_barchart_api_key(explicit: str | None = None) -> str | None:
    """Resolve Barchart OnDemand API key from explicit arg, ``$BARCHART_API_KEY_FILE``, or env vars."""
    if explicit and explicit.strip():
        key = explicit.strip()
        install_token_redaction(key)
        return key
    key_file = os.environ.get("BARCHART_API_KEY_FILE")
    if key_file:
        try:
            lines = Path(key_file).expanduser().read_text(encoding="utf-8").strip().splitlines()
        except OSError as exc:
            raise BarchartAPIError(f"BARCHART_API_KEY_FILE is not readable ({type(exc).__name__})") from None
        if lines and lines[0].strip():
            key = lines[0].strip()
            install_token_redaction(key)
            return key
    for env_name in ("BARCHART_API_KEY", "MSA_BARCHART_API_KEY"):
        val = (os.environ.get(env_name) or "").strip()
        if val:
            install_token_redaction(val)
            return val
    return None


def validate_barchart_base_url(url: str) -> str:
    """Validate that ``base_url`` uses HTTPS to Barchart (or localhost/127.0.0.1 for local mock tests)."""
    cleaned = (url or DEFAULT_BARCHART_BASE_URL).strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    scheme = (parsed.scheme or "").lower()
    is_local = host in {"127.0.0.1", "localhost", "::1"}
    is_barchart = host == "barchart.com" or host.endswith(".barchart.com")
    if is_local and scheme in {"http", "https"}:
        return cleaned
    if scheme == "https" and is_barchart:
        return cleaned
    raise BarchartAPIError(
        f"Untrusted BARCHART_BASE_URL ({scheme}://{host or '?'}): must be https://*.barchart.com"
    )


def resolve_barchart_base_url(explicit: str | None = None) -> str:
    raw = (
        explicit
        or os.environ.get("BARCHART_BASE_URL")
        or os.environ.get("MSA_BARCHART_BASE_URL")
        or DEFAULT_BARCHART_BASE_URL
    ).strip()
    return validate_barchart_base_url(raw or DEFAULT_BARCHART_BASE_URL)


def parse_barchart_price(raw: object, *, quote_format: str = "decimal") -> float | None:
    """Parse decimal prices, negative WTI (``-37.63``), CBOT 1/8th fractions, and CBOT Treasury 32nds."""
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "").replace("%", "")
    if not s or s.upper() in {"UNCH", "N/A", "NA", "--", "NULL"}:
        return None
    if quote_format == "cbot_32nd":
        val32 = parse_cbot_32nd(s)
        if val32 is not None:
            return val32
    else:
        frac_m = _GRAIN_FRACTION_RE.match(s)
        if frac_m:
            return float(frac_m.group(1)) + float(frac_m.group(2)) / 8.0
        # Also detect explicit 2-digit 32nds quotes (e.g. "110'165" / "110-16") when quote_format wasn't supplied
        val32 = parse_cbot_32nd(s)
        if val32 is not None:
            return val32
    try:
        val = float(s)
    except ValueError:
        return None
    if not math.isfinite(val) or val <= -1000.0 or abs(val) >= 900_000.0:
        return None
    return val


def parse_barchart_volume(raw: object) -> float:
    """Parse non-negative futures volume without applying the price sanity cap (>=900k)."""
    if raw is None:
        return 0.0
    s = str(raw).strip().replace(",", "")
    if not s or s.upper() in {"UNCH", "N/A", "NA", "--", "NULL"}:
        return 0.0
    try:
        val = float(s)
    except ValueError:
        return 0.0
    if not math.isfinite(val) or val <= 0.0:
        return 0.0
    return val


_parse_num = parse_barchart_price


def _sanitize_ohlc(
    o: float | None, h: float | None, lo: float | None, c: float | None
) -> tuple[float, float, float, float] | None:
    """Close must be sane; broken open/high/low legs collapse onto the close. Legit negative WTI is preserved."""
    if c is None:
        return None
    max_dev = max(4.0 * abs(c), 100.0)

    def _leg(v: float | None) -> float:
        if v is None:
            return c
        if c > 0.0 and v <= 0.0:
            return c
        if abs(v - c) > max_dev:
            return c
        return v

    co, ch, clo = _leg(o), _leg(h), _leg(lo)
    return co, max(co, ch, clo, c), min(co, ch, clo, c), c


def _row_ohlc(r: dict[str, Any]) -> tuple[float, float, float, float] | None:
    return _sanitize_ohlc(
        _parse_num(r.get("open")), _parse_num(r.get("high")), _parse_num(r.get("low")), _parse_num(r.get("close"))
    )


def _parse_barchart_ts(raw: object, now_utc: datetime, clamp_future: bool = True) -> tuple[datetime, bool]:
    """Parse an ISO-8601 Barchart timestamp to UTC. Returns ``(ts, parsed)``.

    ``clamp_future`` (live quotes / option snapshots) rolls a stamp more than 2 minutes ahead of ``now_utc`` back by
    whole days; historical bars pass ``False`` and are taken as published."""
    s = str(raw or "").strip()
    if s:
        txt = s.replace("Z", "+00:00")
        if " " in txt and "T" not in txt:
            txt = txt.replace(" ", "T", 1)
        try:
            dt = datetime.fromisoformat(txt)
        except ValueError:
            dt = None
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ET)
            dt = dt.astimezone(UTC).replace(microsecond=0)
            while clamp_future and dt > now_utc + timedelta(minutes=2):
                dt -= timedelta(days=1)
            return dt, True
    return now_utc.replace(microsecond=0), False


def _opt_kind(row: dict[str, Any]) -> str | None:
    raw = str(row.get("type") or row.get("optionType") or row.get("putCall") or "").strip().upper()
    if raw.startswith("C"):
        return "C"
    if raw.startswith("P"):
        return "P"
    return None


class BarchartClient:
    def __init__(self, api_key: str, base_url: str = DEFAULT_BARCHART_BASE_URL, max_retries: int = 3) -> None:
        self.api_key = (api_key or "").strip()
        self.base_url = validate_barchart_base_url(base_url or DEFAULT_BARCHART_BASE_URL)
        self.max_retries = max(0, int(max_retries))
        install_token_redaction(self.api_key)

    # ---- transport ------------------------------------------------------------------------------
    def _get_json(self, endpoint: str, params: dict[str, Any], timeout: float = HTTP_TIMEOUT_S) -> dict[str, Any]:
        url = f"{self.base_url}/{endpoint}.json?" + urllib.parse.urlencode({**params, "apikey": self.api_key})
        payload: Any = None
        for attempt in range(self.max_retries + 1):
            try:
                payload = json.loads(http_get_bytes(url, timeout=timeout).decode("utf-8", errors="replace"))
                break
            except urllib.error.HTTPError as exc:
                if exc.code in {429, 500, 502, 503, 504} and attempt < self.max_retries:
                    time.sleep(0.5 * (2**attempt))
                    continue
                raise self._err(f"Barchart {endpoint} HTTP {exc.code}", exc.code) from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < self.max_retries:
                    time.sleep(0.5 * (2**attempt))
                    continue
                raise self._err(f"Barchart {endpoint} transport error: {type(exc).__name__}") from None
            except ValueError:
                raise self._err(f"Barchart {endpoint} returned invalid JSON") from None
        if not isinstance(payload, dict):
            raise self._err(f"Barchart {endpoint} returned unexpected payload")
        status = payload.get("status") or {}
        code = status.get("code") if isinstance(status, dict) else None
        if code is not None:
            try:
                code_i = int(code)
            except (TypeError, ValueError):
                code_i = -1
            if code_i == 204:
                return {"status": status, "results": []}
            if code_i != 200:
                msg = str(status.get("message") or "") if isinstance(status, dict) else ""
                raise self._err(f"Barchart {endpoint} status {code}: {msg}", code_i)
        return payload

    def _err(self, message: str, code: int | None = None) -> BarchartAPIError:
        return BarchartAPIError(message, code=code, secrets=(self.api_key,))

    @staticmethod
    def _results(payload: dict[str, Any]) -> list[dict[str, Any]]:
        res = payload.get("results") or []
        return [r for r in res if isinstance(r, dict)] if isinstance(res, list) else []

    # ---- history --------------------------------------------------------------------------------
    def fetch_daily_bars(
        self, symbol: str, start_dt: datetime, end_dt: datetime, timeout: float = HTTP_TIMEOUT_S
    ) -> dict[date, DailyBar]:
        cur_start = start_dt.astimezone(ET).date()
        end_d = end_dt.astimezone(ET).date()
        out: dict[date, DailyBar] = {}
        max_records = 10_000
        for _ in range(20):
            if cur_start > end_d:
                break
            payload = self._get_json(
                "getHistory",
                {
                    "symbol": symbol,
                    "type": "daily",
                    "startDate": cur_start.strftime("%Y%m%d"),
                    "endDate": end_d.strftime("%Y%m%d"),
                    "order": "asc",
                    "maxRecords": str(max_records),
                },
                timeout,
            )
            rows = self._results(payload)
            last_d: date | None = None
            for r in rows:
                ds = str(r.get("tradingDay") or r.get("timestamp") or "")[:10]
                try:
                    d = date.fromisoformat(ds)
                except ValueError:
                    continue
                last_d = d if last_d is None or d > last_d else last_d
                cleaned = _row_ohlc(r)
                if cleaned is None:
                    continue
                vol = parse_barchart_volume(r.get("volume"))
                out[d] = (*cleaned, vol)
            if len(rows) < max_records or last_d is None or last_d <= cur_start:
                break
            cur_start = last_d + timedelta(days=1)
        return out

    def fetch_intraday_bars(
        self, symbol: str, interval_min: int, start_dt: datetime, end_dt: datetime, timeout: float = HTTP_TIMEOUT_S
    ) -> list[IntradayBar]:
        payload = self._get_json(
            "getHistory",
            {
                "symbol": symbol,
                "type": "minutes",
                "interval": str(int(interval_min)),
                "startDate": start_dt.astimezone(ET).strftime("%Y%m%d%H%M%S"),
                "endDate": end_dt.astimezone(ET).strftime("%Y%m%d%H%M%S"),
                "order": "asc",
            },
            timeout,
        )
        now = datetime.now(UTC)
        out: list[IntradayBar] = []
        for r in self._results(payload):
            ts, ok = _parse_barchart_ts(r.get("timestamp"), now, clamp_future=False)
            if not ok:
                continue
            cleaned = _row_ohlc(r)
            if cleaned is None:
                continue
            vol = parse_barchart_volume(r.get("volume"))
            out.append((ts, *cleaned, vol))
        out.sort(key=lambda b: b[0])
        return out

    # ---- quotes ---------------------------------------------------------------------------------
    def fetch_quotes(self, symbols: Sequence[str], timeout: float = min(HTTP_TIMEOUT_S, 4.0)) -> list[dict[str, Any]]:
        payload = self._get_json("getQuote", {"symbols": ",".join(symbols)}, timeout)
        return self._results(payload)

    # ---- futures options ------------------------------------------------------------------------
    def fetch_futures_option_surface(
        self, root: str, now_utc: datetime | None = None, timeout: float = HTTP_TIMEOUT_S
    ) -> OptionSurfaceSnapshot:
        now = now_utc or datetime.now(UTC)
        today = now.astimezone(ET).date()
        payload = self._get_json(
            "getFuturesOptions",
            {
                "root": root,
                "exchange": BARCHART_EXCHANGE.get(root, ""),
                "fields": "impliedVolatility,delta,openInterest,volume",
            },
            timeout,
        )
        rows = self._results(payload)

        atm_1m: list[float] = []
        atm_3m: list[float] = []
        call_25d: list[float] = []
        put_25d: list[float] = []
        call_vol = put_vol = 0.0
        spot = 0.0
        latest_ts: datetime | None = None

        for r in rows:
            cp = _opt_kind(r)
            if cp is None:
                continue
            try:
                exp = date.fromisoformat(str(r.get("expirationDate") or "")[:10])
            except ValueError:
                continue
            iv_raw = r.get("impliedVolatility")
            raw_iv = _parse_num(iv_raw if iv_raw is not None else r.get("volatility"))
            delta = _parse_num(r.get("delta"))
            vol = max(0.0, _parse_num(r.get("volume")) or 0.0)
            oi = max(0.0, _parse_num(r.get("openInterest")) or 0.0)

            px = _parse_num(r.get("underlyingLastPrice"))
            if px is not None and px > 0.0:
                spot = px
            ts_raw = r.get("tradeTimestamp") or r.get("serverTimestamp")
            if ts_raw:
                ts, ok = _parse_barchart_ts(ts_raw, now)
                if ok and (latest_ts is None or ts > latest_ts):
                    latest_ts = ts

            if cp == "C":
                call_vol += vol
            else:
                put_vol += vol

            if raw_iv is None or delta is None:
                continue
            if abs(delta) > 1.5:
                delta = delta / 100.0
            if cp == "P" and delta > 0.0:
                delta = -delta
            iv = raw_iv * 100.0 if 0.0 < raw_iv <= 5.0 else raw_iv  # decimal -> vol points
            if iv <= 1.0 or iv >= 400.0 or (oi < 5.0 and vol < 1.0):
                continue
            dte = (exp - today).days
            if 14 <= dte <= 48:
                if 0.38 <= abs(delta) <= 0.62:
                    atm_1m.append(iv)
                if cp == "C" and 0.18 <= delta <= 0.32:
                    call_25d.append(iv)
                elif cp == "P" and -0.32 <= delta <= -0.18:
                    put_25d.append(iv)
            elif 55 <= dte <= 135 and 0.38 <= abs(delta) <= 0.62:
                atm_3m.append(iv)

        iv1m, iv3m = _median(atm_1m), _median(atm_3m)
        term_ratio = (iv1m / iv3m) if (iv1m and iv3m and iv3m > 0) else None
        c25, p25 = _median(call_25d), _median(put_25d)
        rr25 = (c25 - p25) if (c25 is not None and p25 is not None) else None
        tot_vol = call_vol + put_vol
        flow = ((call_vol - put_vol) / tot_vol) if tot_vol > 50.0 else None

        if iv1m is None and rr25 is None and term_ratio is None:
            raise BarchartAPIError("empty futures option surface")

        as_of = min(latest_ts, now) if latest_ts is not None else now
        return OptionSurfaceSnapshot(
            etf_symbol=f"{root}_FUTOPT",
            spot=spot,
            iv30_pct=round(iv1m, 3) if iv1m is not None else None,
            iv_term_ratio=round(term_ratio, 4) if term_ratio is not None else None,
            rr25=round(rr25, 3) if rr25 is not None else None,
            opt_flow_imbalance=round(flow, 4) if tot_vol > 0 and flow is not None else None,
            options_count=len(rows),
            as_of=as_of,
        )


# ---- Historical Multi-Contract F1/F2/F3 Enumeration & Downloader ------------------------------


def enumerate_historical_contracts(
    spec: ContractSpec,
    start_date: date,
    end_date: date,
    *,
    depth: int = 3,
    hol: set[date] | frozenset[date] | None = None,
) -> list[tuple[int, int, str]]:
    """Deterministically enumerate every ``(year, month, barchart_sym)`` active in ``F1..F{depth}``."""
    if end_date < start_date:
        return []
    holidays = hol if hol is not None else holidays_for_range(start_date.year - 1, end_date.year + 3)
    seen: set[tuple[int, int]] = set()
    cursor = start_date
    while cursor <= end_date:
        for ym in cycle_contracts(spec, cursor, count=depth, hol=holidays):
            seen.add(ym)
        cursor += timedelta(days=7)
    for ym in cycle_contracts(spec, end_date, count=depth, hol=holidays):
        seen.add(ym)
    return [(y, m, barchart_contract_code(spec, y, m)) for y, m in sorted(seen)]


def download_barchart_universe_csvs(
    *,
    api_key: str,
    start: str,
    end: str,
    output_dir: Path,
    roots: tuple[str, ...] = UNIVERSE_ORDER,
    depth: int = 3,
    base_url: str | None = None,
    max_workers: int = 6,
    client: BarchartClient | None = None,
) -> dict[str, Any]:
    """Download multi-year expired & active ``F1..F{depth}`` contracts via Barchart ``getHistory.json``."""
    start_d = date.fromisoformat(start[:10])
    end_d = date.fromisoformat(end[:10])
    start_dt = datetime(start_d.year, start_d.month, start_d.day, 0, 0, tzinfo=ET)
    end_dt = datetime(end_d.year, end_d.month, end_d.day, 23, 59, tzinfo=ET)
    hol = holidays_for_range(start_d.year - 1, end_d.year + 3)

    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = output_dir / "_raw_barchart"
    ckpt_dir = raw_dir / "contracts"
    ckpt_dir.mkdir(parents=True, exist_ok=True)

    bc = client or BarchartClient(api_key, base_url=resolve_barchart_base_url(base_url))
    bounded_workers = max(1, min(int(max_workers), 8))

    tasks: list[tuple[str, str, str]] = []
    for root in roots:
        spec = SPECS[root]
        for cy, cm, bsym in enumerate_historical_contracts(
            spec, start_d, end_d, depth=depth, hol=hol
        ):
            full_code = f"{spec.root}{MONTH_CODES[cm - 1]}{cy:04d}"
            tasks.append((root, full_code, bsym))

    by_root: dict[str, dict[tuple[str, str], DailyBar]] = {r: {} for r in roots}
    contracts_fetched = 0
    contracts_empty = 0
    contracts_resumed = 0
    errors: list[str] = []

    def _pull(item: tuple[str, str, str]) -> tuple[str, str, dict[date, DailyBar], bool]:
        r_code, full_c, b_sym = item
        ckpt_path = ckpt_dir / f"{b_sym}.csv"
        if ckpt_path.is_file() and ckpt_path.stat().st_size > 0:
            resumed_bars: dict[date, DailyBar] = {}
            with ckpt_path.open("r", encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    try:
                        d_b = date.fromisoformat(row["date"])
                        resumed_bars[d_b] = (
                            float(row["open"]),
                            float(row["high"]),
                            float(row["low"]),
                            float(row["close"]),
                            float(row["volume"]),
                        )
                    except (KeyError, ValueError):
                        continue
            if resumed_bars:
                return r_code, full_c, resumed_bars, True
        bars = bc.fetch_daily_bars(b_sym, start_dt, end_dt, timeout=20.0)
        if bars:
            with ckpt_path.open("w", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["date", "open", "high", "low", "close", "volume"])
                for d_bar, (o, h, lo, c, vol) in sorted(bars.items()):
                    w.writerow([d_bar.isoformat(), f"{o:.6f}", f"{h:.6f}", f"{lo:.6f}", f"{c:.6f}", f"{vol:.0f}"])
        return r_code, full_c, bars, False

    if bounded_workers <= 1:
        for t in tasks:
            try:
                r_code, full_c, bars, resumed = _pull(t)
                if bars:
                    contracts_fetched += 1
                    if resumed:
                        contracts_resumed += 1
                    for d_bar, ohlcv in bars.items():
                        by_root[r_code][(d_bar.isoformat(), full_c)] = ohlcv
                else:
                    contracts_empty += 1
            except BarchartAPIError as exc:
                errors.append(f"{t[2]}: {exc}")
    else:
        with ThreadPoolExecutor(max_workers=bounded_workers) as pool:
            futs = {pool.submit(_pull, t): t for t in tasks}
            for fut in as_completed(futs):
                _, _, b_sym = futs[fut]
                try:
                    r_code, full_c, bars, resumed = fut.result()
                    if bars:
                        contracts_fetched += 1
                        if resumed:
                            contracts_resumed += 1
                        for d_bar, ohlcv in bars.items():
                            by_root[r_code][(d_bar.isoformat(), full_c)] = ohlcv
                    else:
                        contracts_empty += 1
                except BarchartAPIError as exc:
                    errors.append(f"{b_sym}: {exc}")

    written_files: dict[str, str] = {}
    file_checksums: dict[str, str] = {}
    rows_written = 0
    for root in roots:
        entries = by_root.get(root) or {}
        if not entries:
            continue
        raw_path = raw_dir / f"{root}_barchart_1d.csv"
        norm_path = output_dir / f"{root}_contracts.csv"
        for dest in (raw_path, norm_path):
            with dest.open("w", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["date", "contract", "open", "high", "low", "close", "volume"])
                for (d_iso, code), (o, h, lo, c, vol) in sorted(entries.items()):
                    w.writerow([d_iso, code, f"{o:.6f}", f"{h:.6f}", f"{lo:.6f}", f"{c:.6f}", f"{vol:.0f}"])
        written_files[root] = str(norm_path)
        file_checksums[root] = hashlib.sha256(norm_path.read_bytes()).hexdigest()
        rows_written += len(entries)

    manifest = {
        "provider": "barchart_ondemand",
        "generated_at": datetime.now(UTC).isoformat(),
        "base_url": bc.base_url,
        "start": start_d.isoformat(),
        "end": end_d.isoformat(),
        "contracts_queried": len(tasks),
        "contracts_with_data": contracts_fetched,
        "contracts_resumed_from_checkpoint": contracts_resumed,
        "contracts_empty": contracts_empty,
        "rows_written": rows_written,
        "roots_written": sorted(written_files),
        "files": written_files,
        "sha256_by_root": file_checksums,
        "errors": errors[:25],
        "error_count": len(errors),
    }
    (output_dir / "_ingest_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest

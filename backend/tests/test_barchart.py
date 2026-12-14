"""Tests for Barchart OnDemand client, live feed fallback, and F1/F2/F3 curve ingestion."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from macrosentiment.core.commodity import SPECS, UNIVERSE_ORDER
from macrosentiment.data import barchart as barchart_mod
from macrosentiment.data.barchart import (
    BarchartAPIError,
    BarchartClient,
    barchart_continuous_symbol,
    barchart_contract_code,
    download_barchart_universe_csvs,
    enumerate_historical_contracts,
    parse_barchart_price,
    resolve_barchart_api_key,
)
from macrosentiment.data.commodities_feed import LiveCommodityFeed

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_ingest_script():
    path = _REPO_ROOT / "scripts" / "ingest_licensed_curve.py"
    spec = importlib.util.spec_from_file_location("ingest_licensed_curve", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_parse_barchart_price_decimals_negative_wti_and_cbot_fractions() -> None:
    assert parse_barchart_price("84.39") == pytest.approx(84.39)
    assert parse_barchart_price("-37.63") == pytest.approx(-37.63)
    assert parse_barchart_price("1,234.50") == pytest.approx(1234.50)
    # CBOT 1/8th bushel fractions (e.g. 446-6 = 446 + 6/8 = 446.75; 595'2 = 595.25)
    assert parse_barchart_price("446-6") == pytest.approx(446.75)
    assert parse_barchart_price("595'2") == pytest.approx(595.25)
    assert parse_barchart_price("UNCH") is None
    assert parse_barchart_price("-9999401") is None


def test_barchart_symbols_keep_cbot_z_prefix() -> None:
    assert barchart_contract_code(SPECS["ZC"], 2026, 3) == "ZCH26"
    assert barchart_contract_code(SPECS["CL"], 2026, 12) == "CLZ26"
    assert barchart_continuous_symbol("zc") == "ZC*1"


def test_barchart_client_redacts_api_key_and_handles_204(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "bc_super_secret_key_987654"
    calls: list[str] = []

    def fake_http_get(url: str, timeout: float = 6.0, headers: dict[str, str] | None = None) -> bytes:
        calls.append(url)
        if "symbol=EMPTY24" in url:
            return json.dumps({"status": {"code": 204, "message": "No content."}, "results": None}).encode()
        if "symbol=DENIED" in url:
            return json.dumps(
                {"status": {"code": 401, "message": f"Invalid key {secret} in ?apikey={secret}"}}
            ).encode()
        return json.dumps(
            {
                "status": {"code": 200, "message": "Success."},
                "results": [
                    {
                        "symbol": "ZCH26",
                        "tradingDay": "2026-02-10",
                        "open": "445-4",
                        "high": "448-0",
                        "low": "444-2",
                        "close": "446-6",
                        "volume": "125000",
                    }
                ],
            }
        ).encode()

    monkeypatch.setattr(barchart_mod, "http_get_bytes", fake_http_get)
    client = BarchartClient(secret)
    dt0 = datetime(2026, 2, 1, tzinfo=UTC)
    dt1 = datetime(2026, 2, 15, tzinfo=UTC)

    # 204 returns empty dict cleanly without raising
    assert client.fetch_daily_bars("EMPTY24", dt0, dt1) == {}

    # Valid CBOT grain bar parses 1/8th fractions
    bars = client.fetch_daily_bars("ZCH26", dt0, dt1)
    assert date(2026, 2, 10) in bars
    o, h, lo, c, vol = bars[date(2026, 2, 10)]
    assert (o, h, lo, c, vol) == pytest.approx((445.5, 448.0, 444.25, 446.75, 125000.0))

    # Auth error never leaks the secret key
    with pytest.raises(BarchartAPIError) as exc_info:
        client.fetch_daily_bars("DENIED", dt0, dt1)
    assert secret not in str(exc_info.value)


def test_barchart_futures_option_surface_computes_iv_term_and_rr25(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 6, 1, 15, 0, tzinfo=UTC)
    exp_1m = (now.date() + timedelta(days=28)).isoformat()
    exp_3m = (now.date() + timedelta(days=88)).isoformat()

    payload = {
        "status": {"code": 200, "message": "Success."},
        "results": [
            # 1m ATM Call & Put (decimal IV 0.24 -> 24.0%)
            {
                "type": "Call",
                "expirationDate": exp_1m,
                "impliedVolatility": 0.24,
                "delta": 0.50,
                "openInterest": 400,
                "volume": 120,
                "underlyingLastPrice": 450.0,
            },
            {
                "type": "Put",
                "expirationDate": exp_1m,
                "impliedVolatility": 0.24,
                "delta": -0.50,
                "openInterest": 350,
                "volume": 80,
                "underlyingLastPrice": 450.0,
            },
            # 1m 25-delta Call (27%) & Put (unsigned percentage delta 25.0 -> normalized to -0.25, IV 23%)
            {
                "type": "Call",
                "expirationDate": exp_1m,
                "impliedVolatility": 0.27,
                "delta": 0.25,
                "openInterest": 200,
                "volume": 60,
            },
            {
                "type": "Put",
                "expirationDate": exp_1m,
                "impliedVolatility": 0.23,
                "delta": 25.0,
                "openInterest": 180,
                "volume": 40,
            },
            # 3m ATM Call (decimal IV 0.20 -> 20.0%) => term_ratio = 24.0 / 20.0 = 1.20
            {
                "type": "Call",
                "expirationDate": exp_3m,
                "impliedVolatility": 0.20,
                "delta": 0.51,
                "openInterest": 220,
                "volume": 30,
            },
        ],
    }
    monkeypatch.setattr(
        barchart_mod, "http_get_bytes", lambda url, timeout=6.0, headers=None: json.dumps(payload).encode()
    )
    client = BarchartClient("test_bc_key_123456")
    surf = client.fetch_futures_option_surface("ZC", now_utc=now)
    assert surf.etf_symbol == "ZC_FUTOPT"
    assert surf.spot == pytest.approx(450.0)
    assert surf.iv30_pct == pytest.approx(24.0)
    assert surf.iv_term_ratio == pytest.approx(1.2)
    assert surf.rr25 == pytest.approx(4.0)  # 27.0 - 23.0
    assert surf.opt_flow_imbalance == pytest.approx((210.0 - 120.0) / 330.0, abs=1e-4)


def test_live_feed_falls_back_to_cnbc_when_barchart_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    from macrosentiment.data import commodities_feed as cf_mod

    feed = LiveCommodityFeed(barchart_api_key="bc_key_fallback_test")
    assert feed.barchart is not None

    def fail_bc(*_a: Any, **_kw: Any) -> Any:
        raise BarchartAPIError("simulated Barchart outage", code=503)

    monkeypatch.setattr(feed.barchart, "fetch_daily_bars", fail_bc)
    monkeypatch.setattr(
        cf_mod,
        "_fetch_cnbc_bars",
        lambda *_a, **_kw: [
            {"tradeTime": "20261210", "open": "70.0", "high": "71.0", "low": "69.5", "close": "70.5", "volume": "1000"}
        ],
    )
    dm, src = feed._fetch_daily_map(
        "CL*1", "@CL.1", datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 11, tzinfo=UTC)
    )
    assert src == "cnbc"
    assert dm[date(2026, 12, 10)][3] == pytest.approx(70.5)


def test_enumerate_and_ingest_barchart_universe_unlocks_full_carry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ingest_mod = _load_ingest_script()
    start_d = date(2025, 1, 2)
    end_d = date(2025, 4, 30)

    # Enumerate CL monthly contracts over 4 months with depth=3 -> at least 6 distinct contracts
    cl_contracts = enumerate_historical_contracts(SPECS["CL"], start_d, end_d, depth=3)
    assert len(cl_contracts) >= 6

    # Synthesize deterministic contango curve across all 8 roots so F2 != F1 and F3 != F1 on every bar
    trading_days = [
        start_d + timedelta(days=i)
        for i in range((end_d - start_d).days + 1)
        if (start_d + timedelta(days=i)).weekday() < 5
    ]

    def fake_fetch_daily(self: BarchartClient, symbol: str, _s: datetime, _e: datetime, timeout: float = 20.0):
        # Differentiate contract price by symbol hash / month code so F1, F2, F3 have realistic carry spread
        mcode = symbol[2]
        m_idx = "FGHJKMNQUVXZ".index(mcode) + 1
        yr = int(symbol[3:5])
        base = 75.0 + (yr - 25) * 3.0 + m_idx * 0.45
        return {
            d: (base + idx * 0.05, base + idx * 0.05 + 0.4, base + idx * 0.05 - 0.4, base + idx * 0.05 + 0.1, 5000.0)
            for idx, d in enumerate(trading_days)
        }

    monkeypatch.setattr(BarchartClient, "fetch_daily_bars", fake_fetch_daily)
    monkeypatch.setenv("BARCHART_API_KEY", "bc_test_ingest_key_12345")
    assert resolve_barchart_api_key() == "bc_test_ingest_key_12345"

    out_dir = tmp_path / "bc_curves"
    summary = download_barchart_universe_csvs(
        api_key="bc_test_ingest_key_12345",
        start=start_d.isoformat(),
        end=end_d.isoformat(),
        output_dir=out_dir,
        roots=UNIVERSE_ORDER,
        max_workers=2,
    )
    assert set(summary["roots_written"]) == set(UNIVERSE_ORDER)
    assert summary["error_count"] == 0

    audit = ingest_mod.audit_csv_dir(out_dir, min_carry_pct=80.0)
    assert audit["overall_carry_active_pct"] >= 99.0
    assert all(audit["roots"][r]["status"] == "PASS" for r in UNIVERSE_ORDER)

    # Also verify CLI `normalize` handles Barchart tradingDay + CBOT 1/8th fractions + >=900k volumes + manifest
    raw_in = tmp_path / "raw_vendor"
    raw_in.mkdir()
    (raw_in / "ZCH26.csv").write_text(
        "symbol,tradingDay,open,high,low,close,volume\nZCH26,2026-01-15,450-0,452-4,449-2,451-6,1250000\n",
        encoding="utf-8",
    )
    norm_out = tmp_path / "norm_out"
    norm_res = ingest_mod.normalize_csv_files([raw_in / "ZCH26.csv"], norm_out)
    assert norm_res["rows_kept"] == 1
    written_txt = (norm_out / "ZC_contracts.csv").read_text(encoding="utf-8")
    assert "451.750000" in written_txt
    assert "1250000" in written_txt
    assert (norm_out / "_ingest_manifest.json").is_file()
    assert (out_dir / "_ingest_manifest.json").is_file()

    # Untrusted plain-HTTP non-localhost base URL must be rejected
    with pytest.raises(BarchartAPIError, match="Untrusted BARCHART_BASE_URL"):
        BarchartClient("bc_test_key", base_url="http://evil.example.com")

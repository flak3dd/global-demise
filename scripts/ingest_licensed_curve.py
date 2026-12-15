#!/usr/bin/env python3
"""Licensed multi-contract CME futures (F1/F2/F3) ingestion, normalization & QA CLI.

Supports four workflows without requiring external paid-SDK wheels (uses ``httpx``):
1. ``fetch-barchart``: Downloads multi-year expired & active ``F1/F2/F3`` CME/NYMEX/COMEX/CBOT
   daily futures contracts across all 8 roots via Barchart OnDemand (``getHistory.json``) using
   ``BARCHART_API_KEY`` / ``MSA_BARCHART_API_KEY``.
2. ``fetch-databento``: Downloads 10+ years of individual-contract ``GLBX.MDP3`` ``ohlcv-1d``
   futures bars across all 8 CME roots via Databento's Historical HTTP API using ``DATABENTO_API_KEY``.
3. ``normalize``: Converts local Barchart / Databento / CSI Unfair Advantage / FirstRate CSV exports
   (including Barchart ``tradingDay`` + CBOT 1/8th grain fractions, 1-digit Databento year codes
   like ``CLK0`` -> ``CLK2020``, ``YYYYMMDD`` CSI dates, and filtering out calendar spread symbols)
   into clean per-root CSVs ready for ``python -m macrosentiment.backtest --csv-dir <out_dir>``.
4. ``audit``: Verifies an existing ``--csv-dir`` via ``load_contracts_from_csv_dir`` and reports
   per-root contract counts, roll counts, date spans, and exact ``F1/F2/F3`` active carry coverage
   (requiring >= 80% active carry to unlock ``H5`` carry validation).
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BACKEND_SRC = _REPO_ROOT / "backend" / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

from macrosentiment.backtest.stitched_data import load_contracts_from_csv_dir  # noqa: E402
from macrosentiment.core.commodity import (  # noqa: E402
    ALL_35_ROOTS,
    MONTH_CODES,
    SPECS,
    UNIVERSE_GROUPS,
    UNIVERSE_ORDER,
)
from macrosentiment.data.barchart import (  # noqa: E402
    DEFAULT_BARCHART_BASE_URL,
    download_barchart_universe_csvs,
    parse_barchart_price,
    parse_barchart_volume,
    resolve_barchart_api_key,
)

_DATABENTO_HIST_URL = "https://hist.databento.com/v0/timeseries.get_range"
_SYM_1_2_4_RE = re.compile(r"^([A-Z0-9]{1,4})([FGHJKMNQUVXZ])(\d{1,2}|\d{4})$")
_DATABENTO_PARENT_MAP: dict[str, str] = {r: f"{r}.FUT" for r in ALL_35_ROOTS}


def _parse_iso_date(raw: str) -> date | None:
    s = raw.strip()
    if not s:
        return None
    if len(s) == 8 and s.isdigit():
        try:
            return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
        except ValueError:
            return None
    if "/" in s:
        try:
            return datetime.strptime(s[:10], "%m/%d/%Y").date()
        except ValueError:
            pass
    if len(s) >= 10:
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            return None
    return None


def resolve_contract_symbol(symbol: str, bar_date: date) -> tuple[str, str] | None:
    """Normalize Databento/CSI symbols (including 1-digit years like ``CLK0``) -> ``(root, canonical_code)``.

    Skips calendar spreads (``CLZ4-CLF5``), options, and non-universe roots.
    """
    raw = symbol.strip().upper().lstrip("@")
    if not raw or "-" in raw or ":" in raw or " " in raw:
        return None
    head = raw.split(".")[0]
    m = _SYM_1_2_4_RE.match(head)
    if not m:
        return None
    prefix, mcode, yr_s = m.groups()
    if prefix in SPECS:
        root = prefix
    else:
        match_root = next(
            (
                r
                for r, sp in SPECS.items()
                if sp.micro == prefix or sp.cnbc_root == prefix or (sp.barchart_root and sp.barchart_root == prefix)
            ),
            None,
        )
        if match_root is None:
            return None
        root = match_root

    month = MONTH_CODES.index(mcode) + 1
    if len(yr_s) == 4:
        year = int(yr_s)
    elif len(yr_s) == 2:
        year = 2000 + int(yr_s)
    else:
        # 1-digit Databento futures year: resolve to nearest delivery year on/after bar_date's month
        d = int(yr_s)
        decade = (bar_date.year // 10) * 10
        cand = decade + d
        if (cand, month) < (bar_date.year, bar_date.month):
            cand += 10
        year = cand
    return root, f"{root}{mcode}{year}"


def normalize_csv_files(
    input_paths: list[Path],
    output_dir: Path,
    *,
    csi_grain_cents: bool = False,
) -> dict[str, Any]:
    """Normalize Databento/CSI/FirstRate CSVs into clean per-root ``<ROOT>_contracts.csv`` files."""
    output_dir.mkdir(parents=True, exist_ok=True)
    # root -> (date_iso, contract_code) -> (open, high, low, close, volume)
    dedup: dict[str, dict[tuple[str, str], tuple[float, float, float, float, float]]] = defaultdict(dict)
    rows_read = 0
    rows_kept = 0
    rows_skipped = 0

    for p in input_paths:
        opener = gzip.open if p.suffix == ".gz" else open
        with opener(p, "rt", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                rows_read += 1
                norm = {k.strip().lower(): (v.strip() if isinstance(v, str) else "") for k, v in row.items() if k}
                raw_dt = (
                    norm.get("date")
                    or norm.get("tradingday")
                    or norm.get("time")
                    or norm.get("ts_event")
                    or norm.get("timestamp")
                    or ""
                )
                d = _parse_iso_date(raw_dt)
                if d is None:
                    rows_skipped += 1
                    continue
                raw_sym = norm.get("contract") or norm.get("symbol") or p.stem.split("_")[0]
                resolved = resolve_contract_symbol(raw_sym, d)
                if resolved is None:
                    rows_skipped += 1
                    continue
                root, canonical_code = resolved
                qfmt = SPECS[root].quote_format
                o_p = parse_barchart_price(norm.get("open"), quote_format=qfmt)
                h_p = parse_barchart_price(norm.get("high"), quote_format=qfmt)
                lo_p = parse_barchart_price(norm.get("low"), quote_format=qfmt)
                c_p = parse_barchart_price(norm.get("close") or norm.get("latest") or norm.get("last"), quote_format=qfmt)
                if o_p is None or h_p is None or lo_p is None or c_p is None:
                    rows_skipped += 1
                    continue
                o, h, lo, c = o_p, h_p, lo_p, c_p
                vol = parse_barchart_volume(norm.get("volume"))
                if csi_grain_cents and root in ("ZC", "ZS", "ZW", "KE") and abs(c) < 50.0:
                    # Convert dollars/bushel -> cents/bushel to match SPECS[root] (CBOT quotes in cents)
                    o, h, lo, c = o * 100.0, h * 100.0, lo * 100.0, c * 100.0
                dedup[root][(d.isoformat(), canonical_code)] = (o, h, lo, c, vol)
                rows_kept += 1

    written_files: dict[str, str] = {}
    sha256_by_root: dict[str, str] = {}
    for root in ALL_35_ROOTS:
        entries = dedup.get(root)
        if not entries:
            continue
        out_path = output_dir / f"{root}_contracts.csv"
        prec = 8 if (SPECS[root].tick < 0.0001 or SPECS[root].quote_format == "cbot_32nd") else 6
        with out_path.open("w", encoding="utf-8", newline="") as out_fh:
            w = csv.writer(out_fh)
            w.writerow(["date", "contract", "open", "high", "low", "close", "volume"])
            for (d_iso, code), (o, h, lo, c, vol) in sorted(entries.items()):
                w.writerow([d_iso, code, f"{o:.{prec}f}", f"{h:.{prec}f}", f"{lo:.{prec}f}", f"{c:.{prec}f}", f"{vol:.0f}"])
        written_files[root] = str(out_path)
        sha256_by_root[root] = hashlib.sha256(out_path.read_bytes()).hexdigest()

    manifest = {
        "provider": "local_csv_normalize",
        "generated_at": datetime.now(UTC).isoformat(),
        "input_files": [str(p) for p in input_paths],
        "rows_read": rows_read,
        "rows_kept": rows_kept,
        "rows_skipped": rows_skipped,
        "roots_written": sorted(written_files),
        "files": written_files,
        "sha256_by_root": sha256_by_root,
    }
    (output_dir / "_ingest_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def fetch_databento_glbx(
    *,
    api_key: str,
    start: str,
    end: str,
    output_dir: Path,
    roots: tuple[str, ...] = UNIVERSE_ORDER,
) -> dict[str, Any]:
    """Download ``GLBX.MDP3`` ``ohlcv-1d`` individual futures contracts via Databento HTTP API."""
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = output_dir / "_raw_databento"
    raw_dir.mkdir(parents=True, exist_ok=True)
    downloaded: list[Path] = []
    with httpx.Client(timeout=180.0, auth=(api_key, "")) as client:
        for root in roots:
            parent_sym = _DATABENTO_PARENT_MAP[root]
            resp = client.post(
                _DATABENTO_HIST_URL,
                data={
                    "dataset": SPECS[root].databento_dataset,
                    "symbols": parent_sym,
                    "stype_in": "parent",
                    "schema": "ohlcv-1d",
                    "start": start,
                    "end": end,
                    "encoding": "csv",
                    "pretty_px": "true",
                    "pretty_ts": "true",
                    "map_symbols": "true",
                },
            )
            resp.raise_for_status()
            raw_path = raw_dir / f"{root}_glbx_ohlcv1d.csv"
            raw_path.write_text(resp.text, encoding="utf-8")
            downloaded.append(raw_path)
    return normalize_csv_files(downloaded, output_dir)


def audit_csv_dir(
    directory: Path,
    *,
    min_carry_pct: float = 80.0,
    roots: tuple[str, ...] = UNIVERSE_ORDER,
) -> dict[str, Any]:
    """Audit stitched F1/F2/F3 carry coverage, contract depth, and roll seams on ``directory``.

    Enforces ``>= min_carry_pct`` carry coverage on roots with ``signal_mode == 'carry_trend'``;
    ``trend_only`` financial roots require >= 1,000 bars and F1/F2 roll continuity without penalising flat carry.
    """
    bundle, meta = load_contracts_from_csv_dir(directory)
    root_reports: dict[str, Any] = {}
    total_bars = 0
    carry_req_bars = 0
    carry_active_bars = 0
    missing_roots: list[str] = []

    for root in roots:
        bars = bundle.bars_by_root.get(root, [])
        if not bars:
            missing_roots.append(root)
            root_reports[root] = {"status": "MISSING", "bars": 0, "carry_active_pct": 0.0}
            continue
        spec = SPECS[root]
        active_c = sum(
            1
            for b in bars
            if abs(b.f2 - b.f1) > 1e-6 and abs(b.f3 - b.f1) > 1e-6 and abs(b.f3 - b.f2) > 1e-6
        )
        pct = round(active_c / len(bars) * 100.0, 2)
        total_bars += len(bars)
        rmeta = meta.roots.get(root, {})
        rolls = int(rmeta.get("roll_events", 0) or 0)
        if spec.signal_mode == "carry_trend":
            carry_req_bars += len(bars)
            carry_active_bars += active_c
            status = "PASS" if pct >= min_carry_pct else "FAIL_LOW_CARRY"
        else:
            status = "PASS" if (len(bars) >= 1000 and rolls >= 8) else "FAIL_LOW_HISTORY"
        root_reports[root] = {
            "status": status,
            "signal_mode": spec.signal_mode,
            "bars": len(bars),
            "contracts": rmeta.get("contracts", 0),
            "roll_events": rolls,
            "start": rmeta.get("start"),
            "end": rmeta.get("end"),
            "carry_active_pct": pct,
        }

    overall_carry_pct = round(carry_active_bars / carry_req_bars * 100.0, 2) if carry_req_bars > 0 else 100.0
    all_roots_pass = (not missing_roots) and all(r.get("status") == "PASS" for r in root_reports.values())
    span_days = 0
    if meta.start_date and meta.end_date:
        try:
            span_days = (date.fromisoformat(meta.end_date) - date.fromisoformat(meta.start_date)).days
        except ValueError:
            span_days = 0
    licensed_ready = (
        all_roots_pass
        and overall_carry_pct >= min_carry_pct
        and span_days >= 3650
        and total_bars >= len(roots) * 1000
    )
    return {
        "directory": str(directory),
        "roots_expected": list(roots),
        "start_date": meta.start_date,
        "end_date": meta.end_date,
        "overall_carry_active_pct": overall_carry_pct,
        "min_carry_pct_required": min_carry_pct,
        "missing_roots": missing_roots,
        "licensed_f1_f2_f3_ready": licensed_ready,
        "roots": root_reports,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Licensed CME F1/F2/F3 futures curve ingestion & QA tool")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_bc = sub.add_parser(
        "fetch-barchart",
        help="Fetch F1/F2/F3 expired & active contracts via Barchart OnDemand (BARCHART_API_KEY)",
    )
    p_bc.add_argument("--start", default="2015-01-01", help="ISO start date (default: 2015-01-01)")
    p_bc.add_argument("--end", default=date.today().isoformat(), help="ISO end date (default: today)")
    p_bc.add_argument("--output-dir", type=Path, required=True, help="Output directory for normalized CSVs")
    p_bc.add_argument(
        "--base-url",
        default=None,
        help=f"Barchart OnDemand base URL (default: $MSA_BARCHART_BASE_URL or {DEFAULT_BARCHART_BASE_URL})",
    )
    p_bc.add_argument("--max-workers", type=int, default=6, help="Parallel HTTP workers, clamped 1..8 (default: 6)")
    p_bc.add_argument("--roots", default=None, help="Optional comma-separated roots subset (e.g. CL,GC,HG)")
    p_bc.add_argument("--universe", default="core8", choices=sorted(UNIVERSE_GROUPS), help="Pre-registered universe")

    p_fetch = sub.add_parser("fetch-databento", help="Fetch GLBX.MDP3 ohlcv-1d via DATABENTO_API_KEY")
    p_fetch.add_argument("--start", default="2014-01-01", help="ISO start date (default: 2014-01-01)")
    p_fetch.add_argument("--end", default=date.today().isoformat(), help="ISO end date (default: today)")
    p_fetch.add_argument("--output-dir", type=Path, required=True, help="Output directory for normalized CSVs")
    p_fetch.add_argument("--api-key", default=None, help="Databento API key (default: $DATABENTO_API_KEY)")
    p_fetch.add_argument("--roots", default=None, help="Optional comma-separated roots subset")
    p_fetch.add_argument("--universe", default="core8", choices=sorted(UNIVERSE_GROUPS), help="Pre-registered universe")

    p_norm = sub.add_parser("normalize", help="Normalize local Databento/CSI/FirstRate CSVs")
    p_norm.add_argument("--input-dir", type=Path, required=True, help="Directory of raw vendor CSV/CSV.GZ files")
    p_norm.add_argument("--output-dir", type=Path, required=True, help="Output directory for --csv-dir")
    p_norm.add_argument("--csi-grain-cents", action="store_true", help="Scale dollar grain quotes x100 to CBOT cents")
    p_norm.add_argument("--universe", default="core8", choices=sorted(UNIVERSE_GROUPS), help="Audit universe group")

    p_audit = sub.add_parser("audit", help="Audit F1/F2/F3 carry coverage & roll seams on a --csv-dir")
    p_audit.add_argument("--csv-dir", type=Path, required=True, help="Directory of normalized per-contract CSVs")
    p_audit.add_argument("--min-carry-pct", type=float, default=80.0)
    p_audit.add_argument("--universe", default="core8", choices=sorted(UNIVERSE_GROUPS), help="Pre-registered universe")
    p_audit.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "fetch-barchart":
        key = resolve_barchart_api_key()
        if not key:
            print(
                "BLOCKED: BARCHART_API_KEY_FILE or BARCHART_API_KEY (or MSA_BARCHART_API_KEY) is not set. "
                "Obtain an API key from https://www.barchart.com/ondemand/api and set BARCHART_API_KEY_FILE.",
                file=sys.stderr,
            )
            return 2
        default_roots = UNIVERSE_GROUPS[args.universe]
        roots = (
            tuple(r.strip().upper() for r in args.roots.split(",") if r.strip().upper() in SPECS)
            if args.roots
            else default_roots
        )
        summary = download_barchart_universe_csvs(
            api_key=key,
            start=args.start,
            end=args.end,
            output_dir=args.output_dir,
            roots=roots or default_roots,
            base_url=args.base_url,
            max_workers=max(1, min(int(args.max_workers), 8)),
        )
        audit = audit_csv_dir(args.output_dir, roots=roots or default_roots)
        print(json.dumps({"ingest": summary, "audit": audit}, indent=2))
        return 0 if audit["licensed_f1_f2_f3_ready"] else 1

    if args.cmd == "fetch-databento":
        key = (args.api_key or os.environ.get("DATABENTO_API_KEY") or "").strip()
        if not key:
            print(
                "BLOCKED: DATABENTO_API_KEY is not set. Commercial CME GLBX.MDP3 history requires a "
                "licensed Databento API key (or local CSI/FirstRate CSVs via `normalize`).",
                file=sys.stderr,
            )
            return 2
        default_roots = UNIVERSE_GROUPS[args.universe]
        roots = (
            tuple(r.strip().upper() for r in args.roots.split(",") if r.strip().upper() in SPECS)
            if args.roots
            else default_roots
        )
        summary = fetch_databento_glbx(
            api_key=key, start=args.start, end=args.end, output_dir=args.output_dir, roots=roots or default_roots
        )
        audit = audit_csv_dir(args.output_dir, roots=roots or default_roots)
        print(json.dumps({"ingest": summary, "audit": audit}, indent=2))
        return 0 if audit["licensed_f1_f2_f3_ready"] else 1

    if args.cmd == "normalize":
        files = sorted(list(args.input_dir.glob("*.csv")) + list(args.input_dir.glob("*.csv.gz")))
        if not files:
            print(f"No .csv or .csv.gz files found in {args.input_dir}", file=sys.stderr)
            return 2
        summary = normalize_csv_files(files, args.output_dir, csi_grain_cents=args.csi_grain_cents)
        audit = audit_csv_dir(args.output_dir, roots=UNIVERSE_GROUPS[args.universe])
        print(json.dumps({"normalize": summary, "audit": audit}, indent=2))
        return 0 if audit["licensed_f1_f2_f3_ready"] else 1

    if args.cmd == "audit":
        rep = audit_csv_dir(args.csv_dir, min_carry_pct=args.min_carry_pct, roots=UNIVERSE_GROUPS[args.universe])
        if args.json:
            print(json.dumps(rep, indent=2))
        else:
            print(
                f"Licensed F1/F2/F3 Audit ({rep['directory']}): "
                f"{rep['start_date']} -> {rep['end_date']} | CarryActive={rep['overall_carry_active_pct']:.1f}% "
                f"| READY={rep['licensed_f1_f2_f3_ready']}"
            )
            for r, info in rep["roots"].items():
                print(
                    f"  {r:2s} | {info['status']:14s} | bars={info['bars']:4d} "
                    f"| contracts={info.get('contracts', 0):3d} | rolls={info.get('roll_events', 0):3d} "
                    f"| carry_active={info['carry_active_pct']:5.1f}%"
                )
        return 0 if rep["licensed_f1_f2_f3_ready"] else 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

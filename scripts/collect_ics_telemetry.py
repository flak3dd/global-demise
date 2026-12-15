#!/usr/bin/env python3
"""Passive CME ICS / calendar-spread slippage telemetry collector (zero trading, zero trials).

Usage:
  uv run python ../scripts/collect_ics_telemetry.py --once
  uv run python ../scripts/collect_ics_telemetry.py --daemon --interval-s 300
  uv run python ../scripts/collect_ics_telemetry.py --summary
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "backend" / "src"))

from macrosentiment.config import Settings  # noqa: E402
from macrosentiment.data.barchart import BarchartClient  # noqa: E402
from macrosentiment.data.ics_telemetry import (  # noqa: E402
    DEFAULT_ICS_ROOTS,
    record_ics_samples,
    sample_barchart_l1,
    sample_cnbc_last_only,
    summarize_ics_telemetry,
)


def _collect_once(db_path: Path, roots: tuple[str, ...]) -> tuple[str, int]:
    key = Settings.from_env().barchart_api_key
    if key:
        try:
            client = BarchartClient(api_key=key)
            samples = sample_barchart_l1(client, roots)
            if samples:
                return "barchart_l1", record_ics_samples(db_path, samples)
        except Exception as exc:  # noqa: BLE001
            print(f"[ics_telemetry] barchart_l1 failed ({exc}); falling back to cnbc_last_only", file=sys.stderr)
    samples = sample_cnbc_last_only(roots)
    return "cnbc_last_only", record_ics_samples(db_path, samples)


def main() -> int:
    ap = argparse.ArgumentParser(description="Passive CME ICS spread slippage telemetry (0 trials)")
    ap.add_argument(
        "--db",
        type=Path,
        default=_REPO_ROOT / "data" / "ics_slippage_telemetry.sqlite3",
        help="SQLite path for passive spread samples",
    )
    ap.add_argument("--once", action="store_true", help="Collect one passive snapshot and exit")
    ap.add_argument("--daemon", action="store_true", help="Poll passively every --interval-s seconds")
    ap.add_argument("--interval-s", type=int, default=300, help="Polling interval in seconds (default 300)")
    ap.add_argument("--summary", action="store_true", help="Print empirical telemetry summary JSON")
    args = ap.parse_args()

    if args.summary:
        print(json.dumps(summarize_ics_telemetry(args.db), indent=2))
        return 0

    if args.daemon:
        print(f"[ics_telemetry] passive polling started -> {args.db} (every {args.interval_s}s; 0 orders, 0 trials)")
        while True:
            try:
                src, n = _collect_once(args.db, DEFAULT_ICS_ROOTS)
                print(f"[ics_telemetry] source={src} recorded={n}", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[ics_telemetry] poll error: {exc}", file=sys.stderr, flush=True)
            time.sleep(max(30, int(args.interval_s)))
    else:
        src, n = _collect_once(args.db, DEFAULT_ICS_ROOTS)
        print(json.dumps({"source": src, "recorded": n, "summary": summarize_ics_telemetry(args.db)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

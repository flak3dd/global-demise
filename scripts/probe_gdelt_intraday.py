"""Extract 15-minute pre-holdout GDELT shock onsets & probe intraday Globex returns (<= 2023-12-08)."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

from macrosentiment.backtest.gdelt_intraday_probe import (
    PRE_HOLDOUT_TS,
    IntradayBarCache,
    Shock15mOnset,
    barchart_symbol_for_contract,
    evaluate_intraday_event_window,
    extract_15m_preholdout_shocks,
    fetch_window_with_barchart,
    ingest_intraday_csv_dir,
    summarize_intraday_probe,
)
from macrosentiment.data.barchart import (
    BarchartAPIError,
    BarchartClient,
    barchart_continuous_symbol,
    resolve_barchart_api_key,
    resolve_barchart_base_url,
)


def main() -> int:
    ap = argparse.ArgumentParser(description="15m pre-holdout GDELT onset extractor & intraday Globex probe")
    root_dir = Path(__file__).resolve().parents[1]
    ap.add_argument(
        "--gdelt-db",
        type=Path,
        default=root_dir / "data" / "historical_cache" / "gdelt_events.sqlite3",
    )
    ap.add_argument("--licensed-dir", type=Path, default=root_dir / "data" / "licensed_curve")
    ap.add_argument(
        "--cache-db",
        type=Path,
        default=root_dir / "data" / "historical_cache" / "intraday_shock_bars.sqlite3",
    )
    ap.add_argument("--out", type=Path, default=root_dir / "docs" / "study" / "gdelt_15m_preholdout_shocks.json")
    ap.add_argument("--esc-threshold", type=float, default=3.0)
    ap.add_argument("--cooldown-days", type=int, default=5)
    ap.add_argument("--min-year", type=int, default=2015)
    ap.add_argument("--interval-min", type=int, default=15)
    ap.add_argument("--use-continuous", action="store_true")
    ap.add_argument("--fetch-barchart", action="store_true")
    ap.add_argument("--intraday-csv-dir", type=Path, default=None)
    ap.add_argument("--evaluate-cache", action="store_true")
    args = ap.parse_args()

    payload = extract_15m_preholdout_shocks(
        args.gdelt_db,
        args.licensed_dir,
        esc_threshold=args.esc_threshold,
        cooldown_days=args.cooldown_days,
        min_year=args.min_year,
    )
    events = [Shock15mOnset(**row) for row in payload["events"]]

    cache = IntradayBarCache(args.cache_db)
    try:
        if args.intraday_csv_dir is not None:
            imported = ingest_intraday_csv_dir(cache, args.intraday_csv_dir, interval_min=args.interval_min)
            payload["csv_bars_imported"] = imported

        if args.fetch_barchart:
            api_key = resolve_barchart_api_key()
            if not api_key:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
                print(
                    "BLOCKED: Barchart OnDemand fetch requested, but BARCHART_API_KEY / "
                    "MSA_BARCHART_API_KEY / BARCHART_API_KEY_FILE is not set. "
                    f"15m shock catalog saved to {args.out}.",
                    file=sys.stderr,
                )
                return 2
            client = BarchartClient(api_key, base_url=resolve_barchart_base_url())
            fetched_events = 0
            fetch_errors: list[str] = []
            for ev in events:
                sym = barchart_continuous_symbol(ev.root) if args.use_continuous else barchart_symbol_for_contract(ev.active_contract)
                start_dt = datetime.fromisoformat(ev.trigger_ts) - timedelta(hours=2)
                end_dt = min(PRE_HOLDOUT_TS, datetime.fromisoformat(ev.next_settle_ts) + timedelta(hours=36))
                try:
                    bars = fetch_window_with_barchart(client, cache, sym, args.interval_min, start_dt, end_dt)
                    if bars:
                        fetched_events += 1
                except BarchartAPIError as exc:
                    fetch_errors.append(f"{ev.root}:{sym}:{ev.trigger_ts[:10]}:{exc}")
            payload["barchart_fetch"] = {
                "interval_min": args.interval_min,
                "events_with_bars": fetched_events,
                "errors": fetch_errors[:25],
            }

        if args.fetch_barchart or args.intraday_csv_dir is not None or args.evaluate_cache:
            results_by_key = {}
            per_event_windows = []
            for ev in events:
                sym = barchart_continuous_symbol(ev.root) if args.use_continuous else barchart_symbol_for_contract(ev.active_contract)
                start_dt = datetime.fromisoformat(ev.trigger_ts) - timedelta(hours=2)
                end_dt = min(PRE_HOLDOUT_TS, datetime.fromisoformat(ev.next_settle_ts) + timedelta(hours=36))
                bars = cache.load_bars(sym, args.interval_min, start_dt, end_dt)
                if not bars:
                    continue
                res = evaluate_intraday_event_window(ev, bars)
                if res is not None:
                    results_by_key[(ev.root, ev.trigger_ts)] = res
                    per_event_windows.append({"theater": ev.theater, "root": ev.root, "trigger_ts": ev.trigger_ts, **res})
            payload["intraday_probe_summary"] = summarize_intraday_probe(events, results_by_key)
            payload["intraday_event_windows"] = per_event_windows
    finally:
        cache.close()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"summary_by_theater": payload["summary_by_theater"], "out": str(args.out)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Ingest / update the PIT GDELT v2 15-minute event archive via BigQuery (resumable 6-month chunks)."""

from __future__ import annotations

import argparse
import json
import os
from datetime import date
from pathlib import Path

from macrosentiment.data.gdelt_archive import (
    fetch_gdelt_bigquery_archive,
    resolve_bq_project,
    summarize_gdelt_archive,
)


def main() -> None:
    ap = argparse.ArgumentParser(description="Fetch PIT GDELT v2 15-min buckets into SQLite")
    ap.add_argument(
        "--db",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "data" / "historical_cache" / "gdelt_events.sqlite3",
    )
    ap.add_argument("--start", default="2015-02-18", help="Start date YYYY-MM-DD (inclusive)")
    ap.add_argument("--end", default="2026-12-15", help="End date YYYY-MM-DD (exclusive)")
    ap.add_argument(
        "--project",
        default=os.environ.get("MSA_BQ_PROJECT", ""),
        help="GCP BigQuery billing project (or set MSA_BQ_PROJECT)",
    )
    ap.add_argument("--workers", type=int, default=4, help="Parallel BigQuery chunk workers")
    ap.add_argument("--refresh", action="store_true", help="Re-fetch already completed windows")
    args = ap.parse_args()

    res = fetch_gdelt_bigquery_archive(
        args.db,
        start_date=date.fromisoformat(args.start),
        end_date=date.fromisoformat(args.end),
        project_id=resolve_bq_project(args.project),
        refresh=args.refresh,
        max_workers=args.workers,
    )
    print(json.dumps({"ingest": res, "summary": summarize_gdelt_archive(args.db)}, indent=2, default=str))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Background waiter for the A/B backtests: snapshots scripts/backtest_report.py output once each
engine has advanced >= N sim-DAYS past its warmup end. Conversion uses 86,400 sim-seconds per sim
day; the warmup-end baselines (first joint observation, 2026-12-10 wall) are hardcoded so restarts
stay aligned to the same sim clock. Writes data/backtest/AB_<days>d.txt per threshold.
Usage: python3 scripts/bt_wait.py 40 90"""
from __future__ import annotations

import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

PORTS = ("8001", "8002")
SIM_SEC_PER_DAY = 86400.0
BASE = {
    "8001": datetime(2026, 10, 19, 4, 53, tzinfo=timezone.utc),
    "8002": datetime(2026, 10, 19, 9, 12, tzinfo=timezone.utc),
}


def sim_time(port: str) -> datetime | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=4) as r:
            import json
            mt = json.load(r)["engine"].get("market_time")
        return datetime.strptime(mt, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) if mt else None
    except Exception:
        return None


def main(days_thresholds: list[int]) -> None:
    pending = sorted(set(days_thresholds))
    while pending:
        now_t = {p: sim_time(p) for p in PORTS}
        done_now = []
        for d in pending:
            need = d * SIM_SEC_PER_DAY
            if all(now_t[p] is not None and (now_t[p] - BASE[p]).total_seconds() >= need for p in PORTS):
                out = f"data/backtest/AB_{d}d.txt"
                with open(out, "w") as fh:
                    subprocess.run([sys.executable, "scripts/backtest_report.py", *PORTS], stdout=fh)
                print(f"snapshot -> {out}", flush=True)
                done_now.append(d)
        for d in done_now:
            pending.remove(d)
        time.sleep(15)
    print("all thresholds snapshotted", flush=True)


if __name__ == "__main__":
    main([int(a) for a in sys.argv[1:]] or [40, 90])
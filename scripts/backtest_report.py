#!/usr/bin/env python3
"""A/B progress report for the offline backtests (`make backtest` / `make backtest-baseline`).

Usage: python3 scripts/backtest_report.py [PORT ...]   (default: 8001 boosted, 8002 legacy baseline)
Prints status, bars, sim market time, equity/PnL, open positions and the newest fills per engine.
"""
from __future__ import annotations

import json
import sys
import urllib.request

TAGS = {
    "8001": "BOOSTED (3x/3x, sigma 0.90, active)",
    "8002": "LEGACY  (1x/1x, sigma 0.10, balanced)",
}


def get(port: str, path: str):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=4) as r:
            return json.load(r)
    except Exception:
        return None


def report(port: str) -> None:
    tag = TAGS.get(port, f"port {port}")
    st = get(port, "/api/state")
    if not st:
        print(f"[{tag}] :{port} -- down")
        return
    e, p = st["engine"], st["portfolio"]
    eq = float(p.get("equity") or 0.0)
    pnl = eq - float(p.get("starting_equity") or 10_000.0)
    # /api/fills caps limit at 2000 (le=2000 in app.py); larger values 422 and read as "0 fills".
    # 2000 covers the recent window; authoritative full-ledger counts live in the sqlite file.
    fills = get(port, "/api/fills?limit=2000") or []
    print(f"[{tag}] :{port} {e.get('status')} | bars={e.get('bars_processed')} | sim_t={e.get('market_time')}")
    print(f"    equity=${eq:,.2f} (PnL {pnl:+,.2f}) | open positions={len(p.get('positions') or [])} | fills={len(fills)}")
    held = []
    for r, c in sorted((st.get("commodities") or {}).items()):
        h = c.get("held_contracts") or 0
        if h:
            held.append(f"{r} {h:+g}")
    if held:
        print("    held:", ", ".join(held))
    for f in list(reversed(fills))[:5]:
        print(f"    fill {str(f.get('ts'))[:19]} {f.get('root')} qty={f.get('qty')} @ {f.get('price')} ({f.get('reason')})")


if __name__ == "__main__":
    for port in sys.argv[1:] or ("8001", "8002"):
        report(port)
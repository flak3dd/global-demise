#!/usr/bin/env python3
"""One-off bridge for the first restart onto the state-persistence code.

The engine that was running *before* ``engine_state`` existed never wrote its durable state, so a restart would
rebuild breaker/hypotheses/paper book from a warm-up replay. This script builds the ``engine_state`` row from a
``GET /api/state`` capture taken from that old engine, so the new engine restores exactly what was live.

Run ONLY while the engine is stopped (it writes the ``state`` table). Paper research tooling; read-only on the API
capture; never touches fills/trades/equity.

    python scripts/seed_state_from_api.py capture.json --db data/macrosentiment_v32.sqlite3 --engine-stopped [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend" / "src"))

from macrosentiment import engine_state  # noqa: E402
from macrosentiment.core.risk import BreakerState, CircuitBreaker  # noqa: E402
from macrosentiment.store import Store  # noqa: E402


def build_state(api: dict) -> dict:
    eng, br, pf = api["engine"], api["breaker"], api["portfolio"]
    cb = CircuitBreaker()
    cb.state = BreakerState(br["state"])
    cb.hwm = float(br["hwm"])
    cb.session_start_equity = float(pf["equity"]) * (1.0 - float(br.get("dd_daily", 0.0)))
    cb.daily_stopped = bool(br["daily_stopped"])
    cb.probation_trades = int(br.get("probation_trades", 0))
    cb.opportunities_total = int(br.get("opportunities_total", 0))
    cb.opportunities_starved = int(br.get("opportunities_starved", 0))
    cb.anchor_peak = cb.hwm
    cb.probation_start_equity = float(pf["equity"])
    positions: dict[str, dict] = {}
    for p in pf["positions"]:
        root = p["root"]
        atr = float(api["commodities"][root]["atr_1d"])
        qty = float(p["qty"])
        k_stop = abs(float(p["stop_price"]) - float(p["mark_price"])) / atr if atr else 0.0
        trimmed = float(p.get("trimmed_qty", 0.0))
        key = f"{p['sleeve']}:{root}"
        positions[key] = {
            "id": p["id"],
            "root": root,
            "exec_symbol": p["exec_symbol"],
            "contract": p["contract"],
            "sleeve": p["sleeve"],
            "hypothesis": p["hypothesis"],
            "lock_key": f"{root}:direction" if p["sleeve"] == "direction" else f"{root}:{p['hypothesis']}",
            "qty": qty,
            "point_value": float(p["point_value"]),
            "entry_price": float(p["entry_price"]),
            "mark_price": float(p["mark_price"]),
            "entry_ts": p["opened_at"].replace("Z", "+00:00"),
            "stop_price": float(p["stop_price"]),
            "stop_atr": atr,
            "k_stop": k_stop,
            "target_price": p.get("target_price"),
            "trail_atr": None,
            "trail_active": False,
            "horizon_ts": p.get("horizon_ts"),
            "cluster_id": None,
            "limit_locked": bool(p.get("limit_locked", False)),
            "pre_trim_qty": qty - trimmed,
            "trimmed_qty": trimmed,
        }
    slots = {}
    for root, c in api.get("commodities", {}).items():
        rg = c.get("regime") or {}
        if rg.get("state") and eng.get("market_time"):
            slots[root] = {
                "regime": {
                    "state": rg["state"],
                    "active_in_state_min": float(rg.get("active_in_state_min", 0.0)),
                    "last_ts": eng["market_time"].replace("Z", "+00:00"),
                }
            }
    seq = max((int(p["id"].rsplit("-", 1)[1]) for p in pf["positions"]), default=0)
    return {
        "version": engine_state.STATE_VERSION,
        "saved_wall_ts": datetime.now(UTC).isoformat(),
        "feed": eng["feed"],
        "market_time": eng["market_time"],
        "status": "running" if eng["status"] == "running" else eng["status"],
        "config_hash": None,
        "source": "seed_state_from_api (old engine without persistence)",
        "breaker": cb.snapshot(),
        "eq_20d": [],
        "locks": {},
        "hypotheses": {h["id"]: bool(h["enabled"]) for h in api["hypotheses"]},
        "active_roots": list(eng["active_roots"]),
        "broker": {
            "starting_equity": float(pf["starting_equity"]),
            "cash": float(pf["cash"]),
            "prefer_micro": bool(eng["prefer_micro"]),
            "lot_step": None,
            "min_trade_notional": 0.0,
            "min_commission": 0.0,
            "seq": seq,
            "cumulative_fees": float(pf["cumulative_fees"]),
            "cumulative_roll_costs": float(pf["cumulative_roll_costs"]),
            "cumulative_tbill_interest": float(pf["cumulative_tbill_interest"]),
            "positions": positions,
        },
        "slots": slots,  # regimes only: the API does not expose episode/panic-kind tracker internals
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("capture", type=Path)
    ap.add_argument("--db", type=Path, required=True)
    ap.add_argument("--engine-stopped", action="store_true", help="confirm no engine has the DB open")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="overwrite an existing engine_state row")
    a = ap.parse_args()
    state = build_state(json.loads(a.capture.read_text()))
    if a.dry_run:
        print(json.dumps(state, indent=1)[:4000])
        return 0
    if not a.engine_stopped:
        print("refusing: pass --engine-stopped once the engine is down", file=sys.stderr)
        return 2
    store = Store(a.db)
    try:
        if store.get_state(engine_state.STATE_KEY) and not a.force:
            print("engine_state already present; not overwriting (use --force)", file=sys.stderr)
            return 3
        store.put_state(engine_state.STATE_KEY, state)
        store.commit()
    finally:
        store.close()
    print(f"seeded {engine_state.STATE_KEY}: breaker={state['breaker']['state']} "
          f"positions={len(state['broker']['positions'])} hypotheses={state['hypotheses']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

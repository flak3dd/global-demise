#!/usr/bin/env python3
"""Live IBKR Paper order-path smoke test (run once IBKR Client Portal Gateway is authenticated).

Safety invariants:
- Refuses any live account ID (must start with ``DU`` or ``DF``).
- Read-only by default (tests auth, ``marketDataType == 1`` / ``6509='R'``, futures ``conid``
  resolution for ``MCL`` & ``MGC``, account summary, positions, open orders, and fills).
- Only submits a 1-lot paper bracket order + standalone reduce-only exit + kill-switch drill
  when ``--submit-test-order`` is explicitly passed on the command line.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BACKEND_SRC = _REPO_ROOT / "backend" / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

from macrosentiment.broker.execution_adapter import IBKRAdapter, IBKRClientPortalTransport  # noqa: E402
from macrosentiment.broker.order_router import OrderRouter, make_client_order_id  # noqa: E402
from macrosentiment.core.commodity import (  # noqa: E402
    SPECS,
    cycle_contracts,
    exec_contract_code,
    holidays_for_range,
)
from macrosentiment.store import Store  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Live IBKR Paper Client Portal order-path smoke test")
    ap.add_argument("--account", default=os.environ.get("MSA_BROKER_ACCOUNT_ID", ""), help="IBKR Paper account (DU*)")
    ap.add_argument("--base-url", default=os.environ.get("MSA_IBKR_BASE_URL", "https://127.0.0.1:5000/v1/api"))
    ap.add_argument("--verify-ssl", action="store_true", help="Verify Gateway TLS certificate (default: off)")
    ap.add_argument("--root", default="CL", choices=("CL", "GC"), help="Stage 1 root to test (default: CL -> MCL)")
    ap.add_argument(
        "--submit-test-order",
        action="store_true",
        help="Actually place a 1-lot IBKR Paper bracket order, reconcile, and flatten cleanly",
    )
    args = ap.parse_args(argv)

    acct = args.account.strip().upper()
    if not acct or not acct.startswith(("DU", "DF")):
        print(
            f"REFUSED: --account / MSA_BROKER_ACCOUNT_ID must be an IBKR Paper account starting with DU or DF "
            f"(got {acct!r}). Live accounts (U*) are strictly blocked.",
            file=sys.stderr,
        )
        return 2

    adapter = IBKRAdapter(
        account_id=acct,
        mode="client_portal",
        base_url=args.base_url,
        verify_ssl=args.verify_ssl,
    )
    out: dict[str, object] = {"account": acct, "base_url": args.base_url, "ts": datetime.now(UTC).isoformat()}
    try:
        adapter.connect()
        out["connected"] = True
        rt_ok, rt_reason = adapter.check_realtime_data()
        out["realtime_data"] = {"ok": rt_ok, "reason": rt_reason}

        spec = SPECS[args.root]
        exec_sym = spec.exec_symbol(True)
        today = datetime.now(UTC).date()
        front = cycle_contracts(spec, today, count=1, hol=holidays_for_range(today.year - 1, today.year + 2))[0]
        from macrosentiment.core.commodity import contract_code

        raw_con = contract_code(spec.root, front[0], front[1])
        exec_con = exec_contract_code(spec, raw_con, True)
        assert isinstance(adapter._transport, IBKRClientPortalTransport)
        conid = adapter._transport.resolve_conid(exec_sym, exec_con)
        out["contract"] = {"root": args.root, "exec_symbol": exec_sym, "contract": exec_con, "conid": conid}

        acct_state = adapter.get_account_state()
        positions = adapter.get_positions()
        open_orders = adapter.get_open_orders()
        fills = adapter.get_recent_fills()
        out["account_state"] = {
            "equity": acct_state.equity,
            "cash": acct_state.cash,
            "initial_margin": acct_state.initial_margin,
            "margin_available": acct_state.margin_available,
        }
        out["positions_count"] = len(positions)
        out["open_orders_count"] = len(open_orders)
        out["recent_fills_count"] = len(fills)

        if args.submit_test_order:
            if not rt_ok:
                print(f"BLOCKED: refusing to submit paper test order without real-time CME data ({rt_reason}).", file=sys.stderr)
                print(json.dumps(out, indent=2))
                return 1
            with tempfile.TemporaryDirectory() as tmp:
                store = Store(Path(tmp) / "smoke.sqlite3")
                router = OrderRouter(adapter, store)
                cid = make_client_order_id(
                    ts=datetime.now(UTC),
                    root=args.root,
                    contract=exec_con,
                    sleeve="direction",
                    hypothesis="IBKR_PAPER_SMOKE",
                    side="BUY",
                    qty=1,
                    tag="smoke",
                )
                stop_px = round(max(spec.tick, 1.0), 4)
                rec, _, ack_ms = router.submit_bracket(
                    client_order_id=cid,
                    root=args.root,
                    exec_symbol=exec_sym,
                    contract=exec_con,
                    sleeve="direction",
                    hypothesis="IBKR_PAPER_SMOKE",
                    side="BUY",
                    qty=1,
                    stop_price=stop_px,
                    ref_price=0.0,
                )
                time.sleep(1.0)
                kill_rep = router.emergency_cancel_and_flatten(local_positions={})
                out["order_smoke"] = {
                    "client_order_id": cid,
                    "status": rec.status,
                    "broker_order_id": rec.broker_order_id,
                    "stop_order_id": rec.stop_order_id,
                    "ack_latency_ms": round(ack_ms, 2),
                    "kill_switch": kill_rep.as_dict(),
                }
                store.close()
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps(out, indent=2))
        return 1
    finally:
        adapter.disconnect()

    print(json.dumps(out, indent=2))
    return 0 if out.get("realtime_data", {}).get("ok") else 1  # type: ignore[union-attr]


if __name__ == "__main__":
    raise SystemExit(main())

"""End-to-end OMS Order Router, Reconciler, Duplicate Prevention & Emergency Kill-Switch Latency Tracker.

Bridges ``Engine`` decisions to ``ExecutionAdapter`` (IBKR / Tradovate / Rithmic / Paper) with:
* Full durable order state machine persisted in SQLite ``oms_orders`` across restarts:
  ``NEW -> SUBMITTING -> WORKING -> PARTIAL -> FILLED | CANCELLED | REJECTED | UNKNOWN``.
* Deterministic idempotent ``client_order_id`` deduplication (survives retries & restarts).
* Runaway-order rate-limit guard (global and per-root orders per minute).
* Disconnect / reconnect recovery: freezes new submissions whenever any order is in an
  uncertain (``SUBMITTING`` / ``UNKNOWN``) state until broker open orders & fills reconcile.
* Worst-case detection-to-cancel/flatten latency telemetry under normal and impaired connectivity.
* Independent position, cash, open-order, fee, margin, stop, and drop-copy reconciliation with
  configurable tolerances and automatic halt on unresolved mismatches.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from macrosentiment.broker.execution_adapter import (
    BracketOrderRequest,
    BracketOrderResult,
    BrokerFill,
    CalendarSpreadRollRequest,
    CalendarSpreadRollResult,
    ExecutionAdapter,
    OrderSide,
    OrderStatus,
    ReconciliationReport,
    ReconciliationTolerances,
)
from macrosentiment.core.ops_resilience import SlidingWindowRateLimiter
from macrosentiment.store import Store

ACTIVE_ORDER_STATUSES: frozenset[str] = frozenset({"NEW", "SUBMITTING", "PENDING", "WORKING", "PARTIAL", "UNKNOWN"})
UNCERTAIN_ORDER_STATUSES: frozenset[str] = frozenset({"SUBMITTING", "UNKNOWN"})


@dataclass
class OrderRecord:
    client_order_id: str
    root: str
    exec_symbol: str
    contract: str
    sleeve: str
    hypothesis: str
    side: OrderSide
    qty: int
    stop_price: float
    created_ts: str
    updated_ts: str
    status: OrderStatus = "NEW"
    broker_order_id: str = ""
    stop_order_id: str = ""
    target_order_id: str = ""
    filled_qty: int = 0
    avg_fill_price: float = 0.0
    target_price: float | None = None
    reject_reason: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def remaining_qty(self) -> int:
        return max(0, int(self.qty) - int(self.filled_qty))

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["remaining_qty"] = self.remaining_qty
        return d

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> OrderRecord:
        return cls(
            client_order_id=str(row["client_order_id"]),
            broker_order_id=str(row.get("broker_order_id", "")),
            stop_order_id=str(row.get("stop_order_id", "")),
            target_order_id=str(row.get("target_order_id", "")),
            root=str(row["root"]),
            exec_symbol=str(row["exec_symbol"]),
            contract=str(row["contract"]),
            sleeve=str(row["sleeve"]),
            hypothesis=str(row["hypothesis"]),
            side="BUY" if str(row["side"]).upper() == "BUY" else "SELL",
            qty=int(row["qty"]),
            filled_qty=int(row.get("filled_qty", 0)),
            avg_fill_price=float(row.get("avg_fill_price", 0.0)),
            stop_price=float(row.get("stop_price", 0.0)),
            target_price=float(row["target_price"]) if row.get("target_price") is not None else None,
            status=row["status"],
            reject_reason=str(row.get("reject_reason", "")),
            created_ts=str(row["created_ts"]),
            updated_ts=str(row["updated_ts"]),
            data=dict(row.get("data") or {}),
        )


@dataclass(frozen=True)
class KillSwitchLatencyReport:
    detected_ts: str
    cancel_latency_ms: float
    flatten_latency_ms: float
    total_latency_ms: float
    orders_cancelled: int
    positions_flattened: int
    broker_errors: list[str]
    impaired_connectivity: bool
    failed_symbols: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def make_client_order_id(
    *,
    ts: datetime,
    root: str,
    contract: str,
    sleeve: str,
    hypothesis: str,
    side: str,
    qty: int | float,
    tag: str = "",
) -> str:
    """Deterministic idempotent client order ID preventing duplicate submissions on retry/restart."""
    raw = f"{ts.isoformat()}|{root}|{contract}|{sleeve}|{hypothesis}|{side.upper()}|{qty:g}|{tag}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"MSA-{root}-{digest}"


class OrderRouter:
    """Durable OMS routing engine orders through ``ExecutionAdapter`` with duplicate/runaway/reconnect guards."""

    def __init__(
        self,
        adapter: ExecutionAdapter,
        store: Store,
        *,
        max_orders_per_min: int = 20,
        max_orders_per_root_per_min: int = 5,
        reconcile_tolerances: ReconciliationTolerances | None = None,
    ) -> None:
        self.adapter = adapter
        self.store = store
        self.tolerances = reconcile_tolerances or ReconciliationTolerances()
        self.orders: dict[str, OrderRecord] = {}
        self.known_fill_ids: set[str] = set()
        self.last_reconciliation: ReconciliationReport | None = None
        self.last_reconcile_mono: float = 0.0
        self.consecutive_reconcile_failures: int = 0
        self.last_kill_report: KillSwitchLatencyReport | None = None
        self._global_limiter = SlidingWindowRateLimiter(max_orders_per_min, 60.0)
        self._root_limiter = SlidingWindowRateLimiter(max_orders_per_root_per_min, 60.0)
        self.duplicate_blocks: int = 0
        self.runaway_blocks: int = 0
        self.reconnect_count: int = 0
        self._load_durable_orders()

    def _load_durable_orders(self) -> None:
        """Reload durable OMS orders from SQLite on process boot; mark any in-flight SUBMITTING as UNKNOWN."""
        for row in self.store.load_oms_orders():
            rec = OrderRecord.from_row(row)
            if rec.status == "SUBMITTING":
                rec.status = "UNKNOWN"
                rec.updated_ts = datetime.now(UTC).isoformat()
                self.store.upsert_oms_order(rec.as_dict())
            self.orders[rec.client_order_id] = rec
        for dc in self.store.list_drop_copy_fills(limit=2000):
            self.known_fill_ids.add(dc["fill_id"])

    @property
    def has_uncertain_orders(self) -> bool:
        return any(o.status in UNCERTAIN_ORDER_STATUSES for o in self.orders.values())

    def active_broker_order_ids(self) -> set[str]:
        out: set[str] = set()
        for o in self.orders.values():
            if o.status in ("NEW", "SUBMITTING", "PENDING", "WORKING", "PARTIAL") and o.broker_order_id:
                out.add(o.broker_order_id)
        return out

    def active_protective_order_ids(self, local_positions: dict[str, Any] | None = None) -> set[str]:
        """Return working child stop/target order IDs tied to currently open local positions.

        Prevents reconciliation from misclassifying valid broker-resident disaster stops as
        ``orphan_broker_orders``, while still flagging any dangling stop left on a flat symbol.
        """
        open_syms: set[str] = set()
        if local_positions:
            for pos in local_positions.values():
                qty = float(getattr(pos, "qty", 0.0) if hasattr(pos, "qty") else pos.get("qty", 0.0))
                if abs(qty) > 1e-9:
                    sym = getattr(pos, "exec_symbol", None) or str(pos.get("exec_symbol", ""))
                    if sym:
                        open_syms.add(sym)
        out: set[str] = set()
        for o in self.orders.values():
            if o.status in ("WORKING", "PARTIAL", "FILLED") and (not local_positions or o.exec_symbol in open_syms):
                if o.stop_order_id:
                    out.add(o.stop_order_id)
                if o.target_order_id:
                    out.add(o.target_order_id)
        return out

    def cancel_protective_stops_for_symbol(self, exec_symbol: str, sleeve: str | None = None) -> int:
        """Cancel any tracked child stop/target orders when a symbol (optionally one sleeve) is flattened to 0."""
        cancelled = 0
        for o in self.orders.values():
            if o.exec_symbol != exec_symbol or o.status not in ("WORKING", "PARTIAL", "FILLED"):
                continue
            if sleeve is not None and o.sleeve != sleeve:
                continue
            for child_id, attr in ((o.stop_order_id, "stop_order_id"), (o.target_order_id, "target_order_id")):
                if child_id:
                    try:
                        if self.adapter.cancel_order(child_id):
                            setattr(o, attr, "")
                            self._persist(o, audit_kind="stop_cancel")
                            cancelled += 1
                    except Exception:  # noqa: BLE001
                        pass
        return cancelled

    def _persist(self, rec: OrderRecord, audit_kind: str | None = None) -> None:
        rec.updated_ts = datetime.now(UTC).isoformat()
        self.store.upsert_oms_order(rec.as_dict())
        if audit_kind:
            self.store.append_audit(ts=rec.updated_ts, kind=audit_kind, payload=rec.as_dict())
        self.store.commit()

    def submit_bracket(
        self,
        *,
        client_order_id: str,
        root: str,
        exec_symbol: str,
        contract: str,
        sleeve: str,
        hypothesis: str,
        side: OrderSide,
        qty: int,
        stop_price: float,
        target_price: float | None = None,
        ref_price: float = 0.0,
        now_mono: float | None = None,
    ) -> tuple[OrderRecord, BracketOrderResult | None, float]:
        """Submit an idempotent bracket/entry order through ``self.adapter``; returns ``(rec, result, latency_ms)``."""
        now_iso = datetime.now(UTC).isoformat()
        # 1. Duplicate client_order_id guard (idempotent across retries & process restarts)
        existing = self.orders.get(client_order_id)
        if existing is not None:
            self.duplicate_blocks += 1
            self.store.append_audit(
                ts=now_iso,
                kind="order_duplicate_blocked",
                payload={"client_order_id": client_order_id, "existing_status": existing.status},
            )
            self.store.commit()
            return existing, None, 0.0

        # 2. Freeze new submissions if uncertain orders exist from prior disconnect/crash
        if self.has_uncertain_orders:
            rec = OrderRecord(
                client_order_id=client_order_id,
                root=root,
                exec_symbol=exec_symbol,
                contract=contract,
                sleeve=sleeve,
                hypothesis=hypothesis,
                side=side,
                qty=qty,
                stop_price=stop_price,
                target_price=target_price,
                created_ts=now_iso,
                updated_ts=now_iso,
                status="REJECTED",
                reject_reason="uncertain_orders_pending_reconciliation",
            )
            self.orders[client_order_id] = rec
            self._persist(rec, audit_kind="order_reject")
            return rec, None, 0.0

        # 3. Runaway order rate-limit guard (global & per-root)
        if not self._global_limiter.allow("global", now_mono=now_mono) or not self._root_limiter.allow(
            root, now_mono=now_mono
        ):
            self.runaway_blocks += 1
            rec = OrderRecord(
                client_order_id=client_order_id,
                root=root,
                exec_symbol=exec_symbol,
                contract=contract,
                sleeve=sleeve,
                hypothesis=hypothesis,
                side=side,
                qty=qty,
                stop_price=stop_price,
                target_price=target_price,
                created_ts=now_iso,
                updated_ts=now_iso,
                status="REJECTED",
                reject_reason="runaway_order_rate_limit",
            )
            self.orders[client_order_id] = rec
            self._persist(rec, audit_kind="order_reject")
            return rec, None, 0.0

        # 4. Persist SUBMITTING *before* external broker network call (crash-safe write-ahead log)
        rec = OrderRecord(
            client_order_id=client_order_id,
            root=root,
            exec_symbol=exec_symbol,
            contract=contract,
            sleeve=sleeve,
            hypothesis=hypothesis,
            side=side,
            qty=qty,
            stop_price=stop_price,
            target_price=target_price,
            created_ts=now_iso,
            updated_ts=now_iso,
            status="SUBMITTING",
            data={"ref_price": ref_price},
        )
        self.orders[client_order_id] = rec
        self._persist(rec, audit_kind="order_decision")

        req = BracketOrderRequest(
            root=root,
            exec_symbol=exec_symbol,
            contract=contract,
            side=side,
            qty=qty,
            stop_price=max(0.01, stop_price),
            target_price=target_price,
            client_order_id=client_order_id,
        )
        t0 = time.monotonic()
        try:
            if self.adapter.is_live and not self.adapter.is_connected:
                self.adapter.connect()
            res = self.adapter.place_bracket_order(req)
        except Exception as exc:
            lat_ms = (time.monotonic() - t0) * 1000.0
            # Network/timeout ambiguity => mark UNKNOWN (never auto-retry blindly; requires reconciliation!)
            rec.status = "UNKNOWN"
            rec.reject_reason = f"transport_error:{type(exc).__name__}:{exc}"
            self._persist(rec, audit_kind="order_unknown")
            return rec, None, lat_ms

        lat_ms = (time.monotonic() - t0) * 1000.0
        rec.broker_order_id = res.parent_order_id
        rec.stop_order_id = res.stop_order_id
        rec.target_order_id = res.target_order_id or ""
        rec.filled_qty = max(0, min(qty, int(res.filled_qty)))
        rec.avg_fill_price = float(res.avg_fill_price) if res.avg_fill_price > 0 else ref_price
        if res.status == "REJECTED":
            rec.status = "REJECTED"
            rec.reject_reason = str(res.raw.get("reason", "broker_rejected"))
            self._persist(rec, audit_kind="order_reject")
        elif res.status == "CANCELLED":
            rec.status = "CANCELLED"
            self._persist(rec, audit_kind="order_cancel")
        elif rec.filled_qty >= qty:
            rec.status = "FILLED"
            self._persist(rec, audit_kind="order_fill")
        elif rec.filled_qty > 0:
            rec.status = "PARTIAL"
            self._persist(rec, audit_kind="order_partial")
        else:
            rec.status = res.status if res.status in ACTIVE_ORDER_STATUSES else "WORKING"
            self._persist(rec, audit_kind="order_ack")
        return rec, res, lat_ms

    def submit_market(
        self,
        *,
        client_order_id: str,
        root: str,
        exec_symbol: str,
        contract: str,
        sleeve: str,
        hypothesis: str,
        side: OrderSide,
        qty: int,
        ref_price: float = 0.0,
        reduce_only: bool = True,
        now_mono: float | None = None,
    ) -> tuple[OrderRecord, BracketOrderResult | None, float]:
        """Submit a standalone idempotent market order (for trims/exits — never attaches a child stop)."""
        now_iso = datetime.now(UTC).isoformat()
        existing = self.orders.get(client_order_id)
        if existing is not None:
            self.duplicate_blocks += 1
            self.store.append_audit(
                ts=now_iso,
                kind="order_duplicate_blocked",
                payload={"client_order_id": client_order_id, "existing_status": existing.status},
            )
            self.store.commit()
            return existing, None, 0.0

        if self.has_uncertain_orders:
            rec = OrderRecord(
                client_order_id=client_order_id,
                root=root,
                exec_symbol=exec_symbol,
                contract=contract,
                sleeve=sleeve,
                hypothesis=hypothesis,
                side=side,
                qty=qty,
                stop_price=0.0,
                created_ts=now_iso,
                updated_ts=now_iso,
                status="REJECTED",
                reject_reason="uncertain_orders_pending_reconciliation",
                data={"reduce_only": reduce_only},
            )
            self.orders[client_order_id] = rec
            self._persist(rec, audit_kind="order_reject")
            return rec, None, 0.0

        if not self._global_limiter.allow("global", now_mono=now_mono) or not self._root_limiter.allow(
            root, now_mono=now_mono
        ):
            if not reduce_only:
                self.runaway_blocks += 1
                rec = OrderRecord(
                    client_order_id=client_order_id,
                    root=root,
                    exec_symbol=exec_symbol,
                    contract=contract,
                    sleeve=sleeve,
                    hypothesis=hypothesis,
                    side=side,
                    qty=qty,
                    stop_price=0.0,
                    created_ts=now_iso,
                    updated_ts=now_iso,
                    status="REJECTED",
                    reject_reason="runaway_order_rate_limit",
                    data={"reduce_only": reduce_only},
                )
                self.orders[client_order_id] = rec
                self._persist(rec, audit_kind="order_reject")
                return rec, None, 0.0
            # Risk-reducing exits (stops, flattens, margin calls, trims) are never blocked by the runaway guard.
            self.store.append_audit(
                ts=now_iso,
                kind="reduce_only_rate_limit_override",
                payload={"client_order_id": client_order_id, "root": root, "qty": qty},
            )

        rec = OrderRecord(
            client_order_id=client_order_id,
            root=root,
            exec_symbol=exec_symbol,
            contract=contract,
            sleeve=sleeve,
            hypothesis=hypothesis,
            side=side,
            qty=qty,
            stop_price=0.0,
            created_ts=now_iso,
            updated_ts=now_iso,
            status="SUBMITTING",
            data={"ref_price": ref_price, "reduce_only": reduce_only, "order_kind": "standalone_market"},
        )
        self.orders[client_order_id] = rec
        self._persist(rec, audit_kind="order_decision")

        t0 = time.monotonic()
        try:
            if self.adapter.is_live and not self.adapter.is_connected:
                self.adapter.connect()
            res = self.adapter.place_market_order(
                root=root,
                exec_symbol=exec_symbol,
                contract=contract,
                side=side,
                qty=qty,
                client_order_id=client_order_id,
                reduce_only=reduce_only,
            )
        except Exception as exc:
            lat_ms = (time.monotonic() - t0) * 1000.0
            rec.status = "UNKNOWN"
            rec.reject_reason = f"transport_error:{type(exc).__name__}:{exc}"
            self._persist(rec, audit_kind="order_unknown")
            return rec, None, lat_ms

        lat_ms = (time.monotonic() - t0) * 1000.0
        rec.broker_order_id = res.parent_order_id
        rec.stop_order_id = ""
        rec.target_order_id = ""
        rec.filled_qty = max(0, min(qty, int(res.filled_qty)))
        rec.avg_fill_price = float(res.avg_fill_price) if res.avg_fill_price > 0 else ref_price
        if res.status == "REJECTED":
            rec.status = "REJECTED"
            rec.reject_reason = str(res.raw.get("reason", "broker_rejected"))
            self._persist(rec, audit_kind="order_reject")
        elif res.status == "CANCELLED":
            rec.status = "CANCELLED"
            self._persist(rec, audit_kind="order_cancel")
        elif rec.filled_qty >= qty:
            rec.status = "FILLED"
            self._persist(rec, audit_kind="order_fill")
        elif rec.filled_qty > 0:
            rec.status = "PARTIAL"
            self._persist(rec, audit_kind="order_partial")
        else:
            rec.status = res.status if res.status in ACTIVE_ORDER_STATUSES else "WORKING"
            self._persist(rec, audit_kind="order_ack")
        return rec, res, lat_ms

    def register_protective_stop(
        self,
        *,
        client_order_id: str,
        root: str,
        exec_symbol: str,
        contract: str,
        sleeve: str,
        side: OrderSide,
        qty: int,
        stop_price: float,
        stop_order_id: str,
        broker_order_id: str = "",
    ) -> OrderRecord:
        """Track a broker-resident stop created outside ``submit_bracket`` (e.g. attached during a contract roll)."""
        now_iso = datetime.now(UTC).isoformat()
        rec = OrderRecord(
            client_order_id=client_order_id,
            root=root,
            exec_symbol=exec_symbol,
            contract=contract,
            sleeve=sleeve,
            hypothesis="ROLL_STOP",
            side=side,
            qty=qty,
            stop_price=stop_price,
            created_ts=now_iso,
            updated_ts=now_iso,
            status="FILLED",
            broker_order_id=broker_order_id,
            stop_order_id=stop_order_id,
            filled_qty=qty,
        )
        self.orders[client_order_id] = rec
        self._persist(rec, audit_kind="stop_registered")
        return rec

    def _tracked_stop_orders(self, exec_symbol: str, sleeve: str | None = None) -> list[OrderRecord]:
        return [
            o
            for o in self.orders.values()
            if o.exec_symbol == exec_symbol
            and o.stop_order_id
            and o.status in ("WORKING", "PARTIAL", "FILLED")
            and (sleeve is None or o.sleeve == sleeve)
        ]

    def resize_protective_stop(
        self, exec_symbol: str, new_qty: int, new_stop_price: float, sleeve: str | None = None
    ) -> bool:
        """Resize and/or re-peg the broker-resident stop for ``exec_symbol``; transport errors are audit-logged."""
        ok_any = False
        for o in self._tracked_stop_orders(exec_symbol, sleeve):
            if abs(o.stop_price - float(new_stop_price)) <= 1e-9 and int(o.data.get("stop_qty", o.qty)) == int(new_qty):
                ok_any = True  # already working at the requested size and price
                continue
            try:
                ok = bool(self.adapter.modify_stop(o.stop_order_id, float(new_stop_price), qty=int(new_qty)))
            except Exception as exc:  # noqa: BLE001 - never let a stop-modify fault break the exit path
                self.store.append_audit(
                    ts=datetime.now(UTC).isoformat(),
                    kind="stop_modify_error",
                    payload={
                        "exec_symbol": exec_symbol,
                        "stop_order_id": o.stop_order_id,
                        "error": f"{type(exc).__name__}:{exc}",
                    },
                )
                self.store.commit()
                continue
            if ok:
                o.stop_price = float(new_stop_price)
                o.data["stop_qty"] = int(new_qty)
                self._persist(o, audit_kind="stop_modify")
                ok_any = True
        return ok_any

    def repeg_protective_stop(self, exec_symbol: str, new_stop_price: float, sleeve: str | None = None) -> bool:
        """Move the working stop to ``new_stop_price`` when it differs from the tracked one (no resize)."""
        ok_any = False
        for o in self._tracked_stop_orders(exec_symbol, sleeve):
            if abs(o.stop_price - float(new_stop_price)) <= 1e-9:
                continue
            try:
                ok = bool(self.adapter.modify_stop(o.stop_order_id, float(new_stop_price)))
            except Exception as exc:  # noqa: BLE001
                self.store.append_audit(
                    ts=datetime.now(UTC).isoformat(),
                    kind="stop_modify_error",
                    payload={
                        "exec_symbol": exec_symbol,
                        "stop_order_id": o.stop_order_id,
                        "error": f"{type(exc).__name__}:{exc}",
                    },
                )
                self.store.commit()
                continue
            if ok:
                o.stop_price = float(new_stop_price)
                self._persist(o, audit_kind="stop_repeg")
                ok_any = True
        return ok_any

    def sync_working_orders(self) -> list[OrderRecord]:
        """Advance WORKING / PARTIAL parent orders using the broker's open-order and fill feeds."""
        updated: list[OrderRecord] = []
        working = [o for o in self.orders.values() if o.status in ("WORKING", "PARTIAL") and o.broker_order_id]
        if not working:
            return updated
        open_by_oid = {o.order_id: o for o in self.adapter.get_open_orders()}
        fills_by_oid: dict[str, list[BrokerFill]] = {}
        for fl in self.adapter.get_recent_fills():
            fills_by_oid.setdefault(fl.order_id, []).append(fl)
        for rec in working:
            fl_list = fills_by_oid.get(rec.broker_order_id, [])
            tot = sum(f.qty for f in fl_list)
            if tot > 0:
                rec.filled_qty = min(rec.qty, max(rec.filled_qty, tot))
                rec.avg_fill_price = sum(f.qty * f.price for f in fl_list) / max(1, tot)
            bo = open_by_oid.get(rec.broker_order_id)
            if rec.filled_qty >= rec.qty:
                new_status: OrderStatus = "FILLED"
            elif bo is None:
                new_status = "CANCELLED"  # gone from the broker book without a full fill: remainder is dead
            else:
                new_status = "PARTIAL" if rec.filled_qty > 0 else bo.status
            if new_status != rec.status or tot > 0:
                rec.status = new_status
                self._persist(rec, audit_kind="order_sync")
                updated.append(rec)
        return updated

    def cancel_order(self, client_order_id: str) -> bool:
        rec = self.orders.get(client_order_id)
        if rec is None or not rec.broker_order_id:
            return False
        ok = self.adapter.cancel_order(rec.broker_order_id)
        if ok:
            rec.status = "CANCELLED"
            self._persist(rec, audit_kind="order_cancel")
        return ok

    def submit_roll(self, req: CalendarSpreadRollRequest) -> CalendarSpreadRollResult:
        now_iso = datetime.now(UTC).isoformat()
        self.store.append_audit(
            ts=now_iso,
            kind="order_decision",
            payload={
                "kind": "calendar_roll",
                "root": req.root,
                "exec_symbol": req.exec_symbol,
                "from_contract": req.from_contract,
                "to_contract": req.to_contract,
                "qty": req.qty,
            },
        )
        res = self.adapter.execute_calendar_spread_roll(req)
        self.store.append_audit(
            ts=datetime.now(UTC).isoformat(),
            kind="order_fill" if res.status == "FILLED" else "order_ack",
            payload={
                "kind": "calendar_roll",
                "roll_order_id": res.roll_order_id,
                "status": res.status,
                "spread_fill_price": res.spread_fill_price,
            },
        )
        self.store.commit()
        return res

    def reconnect_and_recover(
        self,
        *,
        local_positions: dict[str, Any],
        local_equity: float,
        local_margin_used: float,
        local_cash: float,
        local_fees: float,
        since: datetime | None = None,
    ) -> ReconciliationReport:
        """Reconnect broker session, resolve any UNKNOWN/WORKING/PARTIAL orders, and run reconciliation."""
        self.adapter.connect()
        self.reconnect_count += 1
        open_orders = self.adapter.get_open_orders()
        fills = self.adapter.get_recent_fills()
        open_by_cid = {o.client_order_id: o for o in open_orders if o.client_order_id}
        open_by_oid = {o.order_id: o for o in open_orders}
        fills_by_oid: dict[str, list[BrokerFill]] = {}
        for fl in fills:
            fills_by_oid.setdefault(fl.order_id, []).append(fl)

        claimed_fill_ids: set[str] = set()
        for rec in self.orders.values():
            if rec.status not in ACTIVE_ORDER_STATUSES:
                continue
            bo = open_by_cid.get(rec.client_order_id) or open_by_oid.get(rec.broker_order_id)
            if bo is not None:
                rec.broker_order_id = bo.order_id
                rec.filled_qty = max(rec.filled_qty, bo.filled_qty)
                rec.status = "PARTIAL" if 0 < rec.filled_qty < rec.qty else bo.status
                self._persist(rec, audit_kind="order_recovered")
            else:
                matched_fills = fills_by_oid.get(rec.broker_order_id, []) if rec.broker_order_id else []
                if not matched_fills and not rec.broker_order_id:
                    # Stranded SUBMITTING/UNKNOWN order (ack never arrived): match unbooked fills by symbol/side/qty
                    # at/after the order's creation time, claiming each fill at most once.
                    for fl in fills:
                        if fl.fill_id in self.known_fill_ids or fl.fill_id in claimed_fill_ids:
                            continue
                        if fl.exec_symbol != rec.exec_symbol or fl.side != rec.side:
                            continue
                        if fl.timestamp.isoformat() < rec.created_ts:
                            continue
                        if sum(f.qty for f in matched_fills) + fl.qty > rec.qty:
                            continue
                        matched_fills.append(fl)
                        claimed_fill_ids.add(fl.fill_id)
                if matched_fills:
                    tot_q = sum(f.qty for f in matched_fills)
                    vwap = sum(f.qty * f.price for f in matched_fills) / max(1, tot_q)
                    rec.filled_qty = min(rec.qty, tot_q)
                    rec.avg_fill_price = vwap
                    rec.status = "FILLED" if rec.filled_qty >= rec.qty else "CANCELLED"
                    self._persist(rec, audit_kind="order_recovered")
                elif rec.status in UNCERTAIN_ORDER_STATUSES:
                    # Neither working at broker nor filled => safely terminated (never silently resubmitted)
                    rec.status = "CANCELLED"
                    rec.reject_reason = rec.reject_reason or "absent_at_broker_after_reconnect"
                    self._persist(rec, audit_kind="order_recovered")

        return self.reconcile_now(
            local_positions=local_positions,
            local_equity=local_equity,
            local_margin_used=local_margin_used,
            local_cash=local_cash,
            local_fees=local_fees,
            since=since,
        )

    def reconcile_now(
        self,
        *,
        local_positions: dict[str, Any],
        local_equity: float,
        local_margin_used: float,
        local_cash: float,
        local_fees: float,
        since: datetime | None = None,
    ) -> ReconciliationReport:
        """Run independent position, open-order, fill, cash, margin, fee & drop-copy reconciliation."""
        dc_rows = self.store.list_drop_copy_fills(limit=2000)
        dc_fills = [
            BrokerFill(
                fill_id=r["fill_id"],
                order_id=r["order_id"],
                exec_symbol=r["exec_symbol"],
                contract=r["contract"],
                side="BUY" if r["side"] == "BUY" else "SELL",
                qty=int(r["qty"]),
                price=float(r["price"]),
                commission=float(r["commission"]),
                timestamp=datetime.fromisoformat(r["ts"]),
            )
            for r in dc_rows
        ]
        report = self.adapter.reconcile(
            local_positions=local_positions,
            local_equity=local_equity,
            local_margin_used=local_margin_used,
            known_fill_ids=set(self.known_fill_ids),
            local_cash=local_cash,
            local_fees=local_fees,
            local_open_order_ids=self.active_broker_order_ids(),
            known_protective_order_ids=self.active_protective_order_ids(local_positions),
            drop_copy_fills=dc_fills if dc_fills else None,
            tolerances=self.tolerances,
            since=since,
        )
        self.last_reconciliation = report
        self.last_reconcile_mono = time.monotonic()
        if report.is_clean:
            self.consecutive_reconcile_failures = 0
        else:
            self.consecutive_reconcile_failures += 1
        self.store.append_audit(ts=report.timestamp.isoformat(), kind="reconciliation", payload=report.as_dict())
        self.store.commit()
        return report

    def emergency_cancel_and_flatten(
        self,
        *,
        local_positions: dict[str, Any],
        max_retries: int = 2,
    ) -> KillSwitchLatencyReport:
        """Cancel all broker orders & flatten every open position; measures exact worst-case latency."""
        t_detect = time.monotonic()
        detected_iso = datetime.now(UTC).isoformat()
        errors: list[str] = []
        cancelled = 0
        flattened = 0
        failed_symbols: list[str] = []

        # Phase 1: Cancel all working orders (bounded retries under impaired connectivity)
        for attempt in range(max_retries + 1):
            try:
                cancelled = self.adapter.cancel_all_orders()
                for rec in self.orders.values():
                    if rec.status in ACTIVE_ORDER_STATUSES:
                        rec.status = "CANCELLED"
                        self.store.upsert_oms_order(rec.as_dict())
                break
            except Exception as exc:
                errors.append(f"cancel_attempt_{attempt + 1}:{type(exc).__name__}:{exc}")
                if attempt < max_retries:
                    time.sleep(0.01 * (2**attempt))
        t_cancel = time.monotonic()

        # Phase 2: Flatten broker positions if live adapter
        if self.adapter.is_live:
            positions_to_close: list[tuple[str, str, str, int]] = []
            try:
                for bp in self.adapter.get_positions():
                    if bp.qty != 0:
                        positions_to_close.append((bp.exec_symbol, bp.exec_symbol, bp.contract, bp.qty))
            except Exception as exc:
                errors.append(f"fetch_positions:{type(exc).__name__}:{exc}")
                # Fallback to local positions if broker query failed during impaired connectivity
                for p in local_positions.values():
                    q_int = int(round(getattr(p, "qty", 0)))
                    if q_int != 0:
                        positions_to_close.append((p.root, p.exec_symbol, p.contract, q_int))

            for root_or_sym, exec_sym, contract, qty in positions_to_close:
                close_side: OrderSide = "SELL" if qty > 0 else "BUY"
                sym_done = False
                for attempt in range(max_retries + 1):
                    try:
                        self.adapter.place_market_order(
                            root=root_or_sym,
                            exec_symbol=exec_sym,
                            contract=contract,
                            side=close_side,
                            qty=abs(qty),
                            client_order_id=f"KILL-{exec_sym}-{int(t_detect * 1000)}",
                            reduce_only=True,
                        )
                        flattened += 1
                        sym_done = True
                        break
                    except Exception as exc:
                        errors.append(f"flatten_{exec_sym}_attempt_{attempt + 1}:{type(exc).__name__}:{exc}")
                        if attempt < max_retries:
                            time.sleep(0.01 * (2**attempt))
                if not sym_done and exec_sym not in failed_symbols:
                    failed_symbols.append(exec_sym)

        t_done = time.monotonic()
        rep = KillSwitchLatencyReport(
            detected_ts=detected_iso,
            cancel_latency_ms=round((t_cancel - t_detect) * 1000.0, 2),
            flatten_latency_ms=round((t_done - t_cancel) * 1000.0, 2),
            total_latency_ms=round((t_done - t_detect) * 1000.0, 2),
            orders_cancelled=cancelled,
            positions_flattened=flattened,
            broker_errors=errors,
            impaired_connectivity=bool(errors),
            failed_symbols=failed_symbols,
        )
        self.last_kill_report = rep
        self.store.append_audit(ts=detected_iso, kind="kill_switch", payload=rep.as_dict())
        self.store.commit()
        return rep

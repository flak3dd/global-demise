"""Pluggable live & paper execution adapters (IBKR, Tradovate, Rithmic, Paper).

Provides:
- Unified ``ExecutionAdapter`` interface for order routing, native OCO/bracket stops,
  real-time margin & fill reconciliation, and automated calendar-spread roll execution.
- Concrete adapters for Interactive Brokers (TWS / Client Portal), Tradovate, Rithmic,
  and a ``PaperExecutionAdapter`` wrapping ``FuturesPaperBroker``.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import httpx

from macrosentiment.core.commodity import SPECS

OrderSide = Literal["BUY", "SELL"]
OrderType = Literal["MARKET", "LIMIT", "STOP", "STOP_LIMIT"]
OrderStatus = Literal[
    "NEW", "SUBMITTING", "PENDING", "WORKING", "PARTIAL", "FILLED", "CANCELLED", "REJECTED", "UNKNOWN"
]
_VALID_ORDER_STATUSES: frozenset[str] = frozenset(
    {"NEW", "SUBMITTING", "PENDING", "WORKING", "PARTIAL", "FILLED", "CANCELLED", "REJECTED", "UNKNOWN"}
)


@dataclass(frozen=True)
class BrokerOpenOrder:
    order_id: str
    exec_symbol: str
    contract: str
    side: OrderSide
    qty: int
    filled_qty: int = 0
    status: OrderStatus = "WORKING"
    order_type: OrderType = "MARKET"
    price: float | None = None
    stop_price: float | None = None
    client_order_id: str | None = None


@dataclass(frozen=True)
class ReconciliationTolerances:
    qty_tol: float = 1e-4
    cash_tol_usd: float = 25.0
    cash_tol_frac: float = 0.0005  # 5 bps of equity
    equity_tol_usd: float = 50.0
    equity_tol_frac: float = 0.001  # 10 bps of equity
    margin_tol_usd: float = 100.0
    margin_tol_frac: float = 0.01  # 1% of initial margin
    fee_tol_usd: float = 5.0
    fee_tol_frac: float = 0.01  # 1% of cumulative fees


@dataclass(frozen=True)
class BracketOrderRequest:
    """Native OCO/bracket order: entry + attached stop-loss + optional take-profit."""

    root: str
    exec_symbol: str
    contract: str
    side: OrderSide
    qty: int
    stop_price: float
    target_price: float | None = None
    entry_type: OrderType = "MARKET"
    limit_price: float | None = None
    oca_group: str | None = None
    client_order_id: str | None = None

    def __post_init__(self) -> None:
        if self.qty <= 0:
            raise ValueError(f"BracketOrderRequest.qty must be positive integer, got {self.qty}")
        if self.stop_price <= 0:
            raise ValueError(f"BracketOrderRequest.stop_price must be positive, got {self.stop_price}")


@dataclass(frozen=True)
class BracketOrderResult:
    parent_order_id: str
    stop_order_id: str
    target_order_id: str | None
    oca_group: str
    status: OrderStatus
    filled_qty: int = 0
    avg_fill_price: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CalendarSpreadRollRequest:
    """Automated calendar-spread roll from front-month to next-month contract."""

    root: str
    exec_symbol: str
    from_contract: str
    to_contract: str
    qty: int  # signed: >0 means rolling a LONG position, <0 means rolling a SHORT position
    max_slippage_ticks: float = 2.0
    limit_spread_price: float | None = None
    stop_price: float | None = None  # protective stop to attach to the rolled-to contract (leg 2 becomes a bracket)

    def __post_init__(self) -> None:
        if self.qty == 0:
            raise ValueError("CalendarSpreadRollRequest.qty cannot be 0")
        if self.from_contract == self.to_contract:
            raise ValueError("from_contract and to_contract must differ")


@dataclass(frozen=True)
class CalendarSpreadRollResult:
    roll_order_id: str
    from_contract: str
    to_contract: str
    qty: int
    spread_fill_price: float
    status: OrderStatus
    raw: dict[str, Any] = field(default_factory=dict)
    stop_order_id: str = ""  # broker id of the protective stop attached to the new contract (if any)
    back_order_id: str = ""


@dataclass(frozen=True)
class BrokerAccountState:
    equity: float
    initial_margin: float
    maintenance_margin: float
    margin_available: float
    cash: float
    unrealized_pnl: float = 0.0
    realized_pnl: float = 0.0
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class BrokerPosition:
    exec_symbol: str
    contract: str
    qty: int
    avg_entry_price: float
    mark_price: float
    unrealized_pnl: float = 0.0
    stop_order_id: str | None = None
    stop_price: float | None = None


@dataclass(frozen=True)
class BrokerFill:
    fill_id: str
    order_id: str
    exec_symbol: str
    contract: str
    side: OrderSide
    qty: int
    price: float
    commission: float
    timestamp: datetime


@dataclass(frozen=True)
class PositionMismatch:
    exec_symbol: str
    local_qty: float
    broker_qty: int
    reason: str


@dataclass(frozen=True)
class ReconciliationReport:
    timestamp: datetime
    equity_diff: float
    margin_diff: float
    position_mismatches: list[PositionMismatch]
    untracked_fills: list[BrokerFill]
    missing_stops: list[str]
    cash_diff: float = 0.0
    fee_diff: float = 0.0
    orphan_broker_orders: list[str] = field(default_factory=list)
    missing_broker_orders: list[str] = field(default_factory=list)
    drop_copy_mismatches: list[str] = field(default_factory=list)
    breaches: list[str] = field(default_factory=list)

    @property
    def is_clean(self) -> bool:
        return (
            not self.position_mismatches
            and not self.untracked_fills
            and not self.missing_stops
            and not self.orphan_broker_orders
            and not self.missing_broker_orders
            and not self.drop_copy_mismatches
            and not self.breaches
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp.isoformat(),
            "is_clean": self.is_clean,
            "equity_diff": self.equity_diff,
            "cash_diff": self.cash_diff,
            "margin_diff": self.margin_diff,
            "fee_diff": self.fee_diff,
            "position_mismatches": [
                {
                    "exec_symbol": m.exec_symbol,
                    "local_qty": m.local_qty,
                    "broker_qty": m.broker_qty,
                    "reason": m.reason,
                }
                for m in self.position_mismatches
            ],
            "untracked_fills": [f.fill_id for f in self.untracked_fills],
            "missing_stops": list(self.missing_stops),
            "orphan_broker_orders": list(self.orphan_broker_orders),
            "missing_broker_orders": list(self.missing_broker_orders),
            "drop_copy_mismatches": list(self.drop_copy_mismatches),
            "breaches": list(self.breaches),
        }


class ExecutionAdapter(ABC):
    """Abstract base class for pluggable futures execution adapters."""

    name: str = "base"
    is_live: bool = False

    def check_realtime_data(self) -> tuple[bool, str]:
        """Verify whether the broker session provides live real-time (not 15-min delayed) exchange data."""
        return False, "realtime_data_unverified"

    @abstractmethod
    def connect(self) -> None:
        """Establish session / authenticate with the broker."""

    @abstractmethod
    def disconnect(self) -> None:
        """Close broker session cleanly."""

    @abstractmethod
    def get_account_state(self) -> BrokerAccountState:
        """Fetch real-time equity, initial/maintenance margin, and excess liquidity."""

    @abstractmethod
    def get_positions(self) -> list[BrokerPosition]:
        """Fetch open positions and their attached broker-resident stop orders."""

    @abstractmethod
    def get_recent_fills(self, since: datetime | None = None) -> list[BrokerFill]:
        """Fetch recent executions for fill reconciliation."""

    @abstractmethod
    def place_bracket_order(self, req: BracketOrderRequest) -> BracketOrderResult:
        """Submit an entry order with native OCO/bracket stop-loss (and optional target)."""

    @abstractmethod
    def modify_stop(self, order_id: str, new_stop_price: float, qty: int | None = None) -> bool:
        """Modify an existing broker-resident stop order price (and, when ``qty`` is given, its size)."""

    @abstractmethod
    def cancel_order(self, order_id: str) -> bool:
        """Cancel a working order (or OCO group)."""

    @abstractmethod
    def execute_calendar_spread_roll(self, req: CalendarSpreadRollRequest) -> CalendarSpreadRollResult:
        """Execute an automated calendar-spread roll (front -> next contract)."""

    @property
    def is_connected(self) -> bool:
        return bool(getattr(self, "_connected", False))

    def get_open_orders(self) -> list[BrokerOpenOrder]:
        """Fetch currently working/partial broker orders (default empty for adapters without open-order feed)."""
        return []

    def cancel_all_orders(self) -> int:
        """Cancel every working broker order; returns count of orders cancelled."""
        cancelled = 0
        for order in self.get_open_orders():
            if self.cancel_order(order.order_id):
                cancelled += 1
        return cancelled

    def place_market_order(
        self,
        *,
        root: str,
        exec_symbol: str,
        contract: str,
        side: OrderSide,
        qty: int,
        client_order_id: str | None = None,
        reduce_only: bool = False,
    ) -> BracketOrderResult:
        """Submit a standalone market order (e.g., trim, reduction, or emergency flatten)."""
        req = BracketOrderRequest(
            root=root,
            exec_symbol=exec_symbol,
            contract=contract,
            side=side,
            qty=qty,
            stop_price=0.01,
            client_order_id=client_order_id,
        )
        return self.place_bracket_order(req)

    def reconcile(
        self,
        local_positions: dict[str, Any],
        local_equity: float,
        local_margin_used: float,
        known_fill_ids: set[str] | None = None,
        since: datetime | None = None,
        *,
        local_cash: float | None = None,
        local_fees: float | None = None,
        local_open_order_ids: set[str] | None = None,
        known_protective_order_ids: set[str] | None = None,
        drop_copy_fills: list[BrokerFill] | None = None,
        tolerances: ReconciliationTolerances | None = None,
    ) -> ReconciliationReport:
        """Compare local ledger state against broker account, positions, open orders, fills, cash, fees & drop-copy."""
        tol = tolerances or ReconciliationTolerances()
        acct = self.get_account_state()
        broker_pos_list = self.get_positions()
        fills = self.get_recent_fills(since=since)

        open_orders_cache: list[BrokerOpenOrder] | None = None

        def _broker_open_orders() -> list[BrokerOpenOrder]:
            nonlocal open_orders_cache
            if open_orders_cache is None:
                try:
                    open_orders_cache = list(self.get_open_orders())
                except Exception:  # noqa: BLE001 - an unreadable order feed must not mask a missing stop
                    open_orders_cache = []
            return open_orders_cache

        local_rows: list[tuple[str, str, float]] = []
        for pos in local_positions.values():
            sym = getattr(pos, "exec_symbol", None) or str(pos.get("exec_symbol", ""))
            qty = float(getattr(pos, "qty", None) if hasattr(pos, "qty") else pos.get("qty", 0.0))
            con = getattr(pos, "contract", None) if hasattr(pos, "contract") else pos.get("contract", "")
            local_rows.append((sym, _pos_month(con), qty))
        broker_rows = [(p.exec_symbol, _pos_month(p.contract), float(p.qty)) for p in broker_pos_list]

        mismatches: list[PositionMismatch] = []
        missing_stops: list[str] = []
        for sym in sorted({r[0] for r in local_rows} | {r[0] for r in broker_rows}):
            l_rows = [r for r in local_rows if r[0] == sym]
            b_rows = [r for r in broker_rows if r[0] == sym]
            live_rows = [r for r in l_rows + b_rows if abs(r[2]) > tol.qty_tol]
            month_aware = bool(live_rows) and all(r[1] for r in live_rows)
            if month_aware:
                months = sorted({r[1] for r in l_rows + b_rows if r[1]})
                for mon in months:
                    lq = sum(r[2] for r in l_rows if r[1] == mon)
                    bq = sum(r[2] for r in b_rows if r[1] == mon)
                    if abs(lq - bq) > tol.qty_tol:
                        mismatches.append(
                            PositionMismatch(
                                exec_symbol=sym,
                                local_qty=lq,
                                broker_qty=int(round(bq)),
                                reason=f"qty_drift[{mon}]",
                            )
                        )
            else:
                lq = sum(r[2] for r in l_rows)
                bq = sum(r[2] for r in b_rows)
                if abs(lq - bq) > tol.qty_tol:
                    mismatches.append(
                        PositionMismatch(exec_symbol=sym, local_qty=lq, broker_qty=int(round(bq)), reason="qty_drift")
                    )

        working = ("NEW", "SUBMITTING", "PENDING", "WORKING", "PARTIAL")
        for b_pos in broker_pos_list:
            if b_pos.qty == 0 or b_pos.stop_price is not None:
                continue
            exit_side = "SELL" if b_pos.qty > 0 else "BUY"
            p_month = _pos_month(b_pos.contract)
            covered = False
            for o in _broker_open_orders():
                if o.status not in working or o.exec_symbol != b_pos.exec_symbol or o.side != exit_side:
                    continue
                if o.order_type not in ("STOP", "STOP_LIMIT") and o.stop_price is None:
                    continue
                o_month = _pos_month(o.contract)
                if p_month and o_month and p_month != o_month:
                    continue
                covered = True
                break
            if not covered:
                missing_stops.append(b_pos.exec_symbol)

        known = known_fill_ids or set()
        untracked = [f for f in fills if f.fill_id not in known]

        orphan_orders: list[str] = []
        missing_orders: list[str] = []
        if local_open_order_ids is not None:
            broker_open = {o.order_id for o in _broker_open_orders() if o.status in working}
            protective = known_protective_order_ids or set()
            orphan_orders = sorted(broker_open - local_open_order_ids - protective)
            missing_orders = sorted(local_open_order_ids - broker_open)

        eq_diff = round(acct.equity - local_equity, 2)
        margin_diff = round(acct.initial_margin - local_margin_used, 2)
        cash_diff = round(acct.cash - local_cash, 2) if local_cash is not None else 0.0
        broker_fees = sum(f.commission for f in fills)
        fee_diff = round(broker_fees - local_fees, 2) if local_fees is not None else 0.0

        drop_copy_issues: list[str] = []
        if drop_copy_fills is not None:
            broker_fill_map = {f.fill_id: f for f in fills}
            dc_map = {f.fill_id: f for f in drop_copy_fills}
            for fid in sorted(set(dc_map) - set(broker_fill_map)):
                drop_copy_issues.append(f"drop_copy_only:{fid}")
            for fid in sorted(set(dc_map) - known):
                if fid in broker_fill_map:
                    drop_copy_issues.append(f"drop_copy_unbooked_locally:{fid}")
            for fid in sorted(set(dc_map) & set(broker_fill_map)):
                df, bf = dc_map[fid], broker_fill_map[fid]
                if df.qty != bf.qty or abs(df.price - bf.price) > 1e-6 or df.side != bf.side:
                    drop_copy_issues.append(f"drop_copy_field_drift:{fid}")

        breaches: list[str] = []
        eq_limit = max(tol.equity_tol_usd, abs(local_equity) * tol.equity_tol_frac)
        if abs(eq_diff) > eq_limit:
            breaches.append(f"equity_diff={eq_diff:+.2f} exceeds tol {eq_limit:.2f}")
        if local_cash is not None:
            cash_limit = max(tol.cash_tol_usd, abs(local_equity) * tol.cash_tol_frac)
            if abs(cash_diff) > cash_limit:
                breaches.append(f"cash_diff={cash_diff:+.2f} exceeds tol {cash_limit:.2f}")
        m_limit = max(tol.margin_tol_usd, max(abs(local_margin_used), abs(acct.initial_margin)) * tol.margin_tol_frac)
        if abs(margin_diff) > m_limit:
            breaches.append(f"margin_diff={margin_diff:+.2f} exceeds tol {m_limit:.2f}")
        if local_fees is not None:
            f_limit = max(tol.fee_tol_usd, max(abs(local_fees), abs(broker_fees)) * tol.fee_tol_frac)
            if abs(fee_diff) > f_limit:
                breaches.append(f"fee_diff={fee_diff:+.2f} exceeds tol {f_limit:.2f}")
        if mismatches:
            breaches.append(f"position_mismatches={len(mismatches)}")
        if missing_stops:
            breaches.append(f"missing_stops={','.join(missing_stops)}")
        if orphan_orders:
            breaches.append(f"orphan_broker_orders={','.join(orphan_orders)}")
        if missing_orders:
            breaches.append(f"missing_broker_orders={','.join(missing_orders)}")
        if drop_copy_issues:
            breaches.append(f"drop_copy_mismatches={len(drop_copy_issues)}")

        return ReconciliationReport(
            timestamp=datetime.now(UTC),
            equity_diff=eq_diff,
            margin_diff=margin_diff,
            position_mismatches=mismatches,
            untracked_fills=untracked,
            missing_stops=missing_stops,
            cash_diff=cash_diff,
            fee_diff=fee_diff,
            orphan_broker_orders=orphan_orders,
            missing_broker_orders=missing_orders,
            drop_copy_mismatches=drop_copy_issues,
            breaches=breaches,
        )


TransportFn = Callable[[str, str, dict[str, Any]], dict[str, Any]]

_CME_MONTH_TO_NUM: dict[str, str] = {
    "F": "01", "G": "02", "H": "03", "J": "04", "K": "05", "M": "06",
    "N": "07", "Q": "08", "U": "09", "V": "10", "X": "11", "Z": "12",
}
_CONTRACT_CODE_RE = re.compile(r"^([A-Z0-9]{1,4})([FGHJKMNQUVXZ])(\d{2}|\d{4})$")
_IBKR_EXCHANGE_ALIASES: dict[str, frozenset[str]] = {
    "NYMEX": frozenset({"NYMEX", "GLOBEX", "QBALGO"}),
    "COMEX": frozenset({"COMEX", "GLOBEX"}),
    "CBOT": frozenset({"CBOT", "ECBOT", "GLOBEX"}),
    "CME": frozenset({"CME", "GLOBEX"}),
    "NYBOT": frozenset({"NYBOT", "ICEUS", "ICEEUSOFT"}),
}


def _expected_ibkr_exchanges(symbol: str) -> frozenset[str]:
    """Return valid IBKR exchange names for a canonical root or micro symbol (empty if unknown)."""
    sym = symbol.strip().upper()
    for root, spec in SPECS.items():
        if sym == root or (spec.micro is not None and sym == spec.micro.upper()):
            return _IBKR_EXCHANGE_ALIASES.get(spec.exchange.upper(), frozenset({spec.exchange.upper()}))
    return frozenset()
_IBKR_STATUS_MAP: dict[str, OrderStatus] = {
    "PRESUBMITTED": "WORKING",
    "SUBMITTED": "WORKING",
    "PENDINGSUBMIT": "PENDING",
    "PENDINGCANCEL": "WORKING",
    "PARTIALLYFILLED": "PARTIAL",
    "PARTIAL": "PARTIAL",
    "FILLED": "FILLED",
    "CANCELLED": "CANCELLED",
    "CANCELED": "CANCELLED",
    "INACTIVE": "REJECTED",
    "REJECTED": "REJECTED",
    "WORKING": "WORKING",
    "PENDING": "PENDING",
}


def _ibkr_num(val: Any, default: float = 0.0) -> float:
    """Extract float from either a flat number or IBKR Client Portal ``{"amount": x}`` object."""
    if isinstance(val, dict):
        val = val.get("amount", val.get("value", default))
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _ibkr_status(raw: Any, default: OrderStatus = "WORKING") -> OrderStatus:
    key = re.sub(r"[^A-Z]", "", str(raw or "").upper())
    return _IBKR_STATUS_MAP.get(key, default)


def _ibkr_parse_ts(raw: Any) -> datetime:
    s = str(raw or "").strip()
    if not s:
        return datetime.now(UTC)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        pass
    for fmt in ("%Y%m%d-%H:%M:%S", "%Y%m%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return datetime.now(UTC)


def _contract_yyyymm(contract: str) -> str | None:
    """Parse ``MCLZ26`` / ``CLF2027`` -> ``202612`` / ``202701`` for IBKR futures conid matching."""
    m = _CONTRACT_CODE_RE.match(contract.strip().upper())
    if not m:
        return None
    _, mcode, yr_s = m.groups()
    yr = yr_s if len(yr_s) == 4 else f"20{yr_s}"
    return f"{yr}{_CME_MONTH_TO_NUM[mcode]}"


def _pos_month(contract: Any) -> str:
    """``YYYYMM`` delivery month of a futures contract code, or ``""`` when it cannot be parsed."""
    return _contract_yyyymm(str(contract or "")) or ""


def _order_type_from_raw(raw: Any) -> OrderType:
    key = re.sub(r"[^A-Z]", "", str(raw or "").upper())
    if key in ("STP", "STOP"):
        return "STOP"
    if key in ("STPLMT", "STOPLIMIT", "STPLIMIT"):
        return "STOP_LIMIT"
    if key in ("LMT", "LIMIT"):
        return "LIMIT"
    return "MARKET"


def _default_transport(adapter_name: str) -> TransportFn:
    def _unconfigured(method: str, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError(
            f"{adapter_name} transport is not configured; provide a transport callable or live credentials "
            f"(attempted {method} {endpoint})."
        )

    return _unconfigured


class IBKRClientPortalTransport:
    """Real HTTP transport for the Interactive Brokers Client Portal Web API (``/v1/api``).

    Handles:
    * HTTPS/HTTP requests via ``httpx.Client`` (self-signed localhost TLS supported via ``verify_ssl=False``).
    * Futures ``conid`` resolution & caching via ``GET /trsrv/futures?symbols=...``.
    * Interactive Brokers order-confirmation prompt loops (``POST /iserver/reply/{id}``).
    * Payload normalization across live Client Portal list/dict responses while keeping ``IBKRAdapter`` clean.
    """

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 5000,
        base_url: str | None = None,
        verify_ssl: bool = False,
        timeout_s: float = 10.0,
        client: httpx.Client | None = None,
    ) -> None:
        raw_base = (base_url or f"https://{host}:{port}/v1/api").rstrip("/")
        if not raw_base.endswith("/v1/api"):
            raw_base = f"{raw_base}/v1/api"
        self.base_url = raw_base
        self.verify_ssl = verify_ssl
        self.timeout_s = timeout_s
        self._owns_client = client is None
        self._client = client or httpx.Client(base_url=self.base_url, verify=verify_ssl, timeout=timeout_s)
        self._conid_cache: dict[tuple[str, str], int] = {}

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _request_json(self, method: str, endpoint: str, payload: dict[str, Any] | None = None) -> Any:
        ep = endpoint if endpoint.startswith("/") else f"/{endpoint}"
        m = method.upper()
        if m in ("GET", "DELETE"):
            resp = self._client.request(m, ep, params=payload or None)
        else:
            resp = self._client.request(m, ep, json=payload or {})
        resp.raise_for_status()
        if not resp.content:
            return {}
        return resp.json()

    def resolve_conid(self, symbol: str, contract: str = "", exchange: str | None = None) -> int | None:
        sym = symbol.strip().upper()
        ex_override = exchange.strip().upper() if exchange else ""
        key = (sym, f"{contract.strip().upper()}@{ex_override}" if ex_override else contract.strip().upper())
        if key in self._conid_cache:
            return self._conid_cache[key]
        data = self._request_json("GET", "/trsrv/futures", {"symbols": sym})
        rows = data.get(sym, []) if isinstance(data, dict) else []
        if not isinstance(rows, list) or not rows:
            return None
        # Filter by expected exchange when exchange metadata is present to prevent cross-venue symbol collisions
        # (e.g. SI on COMEX vs foreign exchanges, PL/HE/ZC/ES disambiguation).
        want_ex = (
            _IBKR_EXCHANGE_ALIASES.get(ex_override, frozenset({ex_override}))
            if ex_override
            else _expected_ibkr_exchanges(sym)
        )
        candidates = rows
        if want_ex:
            rows_with_ex = [
                r
                for r in rows
                if isinstance(r, dict)
                and str(r.get("exchange") or r.get("listingExchange") or r.get("primaryExchange") or "").strip()
            ]
            if rows_with_ex:
                matched_ex = [
                    r
                    for r in rows_with_ex
                    if str(r.get("exchange") or r.get("listingExchange") or r.get("primaryExchange") or "")
                    .strip()
                    .upper()
                    in want_ex
                ]
                if not matched_ex:
                    return None
                candidates = matched_ex
        want_ym = _contract_yyyymm(contract) if contract else None
        chosen = None
        if want_ym:
            for row in candidates:
                exp = str(row.get("expirationDate", ""))
                if exp.startswith(want_ym):
                    chosen = row
                    break
        if chosen is None:
            chosen = sorted(candidates, key=lambda r: str(r.get("expirationDate", "99999999")))[0]
        conid = chosen.get("conid")
        if conid is None:
            return None
        cid_int = int(conid)
        self._conid_cache[key] = cid_int
        return cid_int

    def _confirm_order_replies(self, raw: Any) -> Any:
        cur = raw
        for _ in range(4):
            if isinstance(cur, list) and cur and isinstance(cur[0], dict) and "id" in cur[0] and "message" in cur[0]:
                reply_id = str(cur[0]["id"])
                cur = self._request_json("POST", f"/iserver/reply/{reply_id}", {"confirmed": True})
            else:
                break
        return cur

    def _normalize_order_response(self, raw: Any, *, is_bracket: bool) -> dict[str, Any]:
        if isinstance(raw, dict) and "parent_order_id" in raw:
            return raw
        items = raw if isinstance(raw, list) else ([raw] if isinstance(raw, dict) else [])
        parent = items[0] if len(items) >= 1 and isinstance(items[0], dict) else {}
        stop = items[1] if (is_bracket and len(items) >= 2 and isinstance(items[1], dict)) else {}
        target = items[2] if (is_bracket and len(items) >= 3 and isinstance(items[2], dict)) else {}
        parent_id = str(parent.get("order_id", parent.get("orderId", parent.get("parent_order_id", ""))))
        stop_id = str(stop.get("order_id", stop.get("orderId", stop.get("stop_order_id", ""))))
        target_id = str(target.get("order_id", target.get("orderId", target.get("target_order_id", "")))) or None
        status = _ibkr_status(parent.get("order_status", parent.get("status", "WORKING")))
        filled_qty = int(_ibkr_num(parent.get("filled_qty", parent.get("filledQuantity", 0))))
        avg_px = _ibkr_num(parent.get("avg_fill_price", parent.get("avgPrice", 0.0)))
        out: dict[str, Any] = {
            "parent_order_id": parent_id,
            "stop_order_id": stop_id,
            "target_order_id": target_id,
            "status": status,
            "filled_qty": filled_qty,
            "avg_fill_price": avg_px,
            "raw_items": items,
        }
        if parent.get("fill_id"):
            out["fill_id"] = str(parent["fill_id"])
        if parent.get("commission") is not None:
            out["commission"] = _ibkr_num(parent["commission"])
        if parent.get("reason") or parent.get("error"):
            out["reason"] = str(parent.get("reason") or parent.get("error"))
        return out

    def __call__(self, method: str, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        m = method.upper()
        ep = endpoint if endpoint.startswith("/") else f"/{endpoint}"
        body = dict(payload or {})

        # Attach conids on Client Portal order submissions when not already present.
        if m == "POST" and ep.endswith("/orders") and isinstance(body.get("orders"), list):
            enriched_orders: list[dict[str, Any]] = []
            for leg in body["orders"]:
                leg_d = dict(leg)
                if "conid" not in leg_d and leg_d.get("symbol"):
                    cid = self.resolve_conid(str(leg_d["symbol"]), str(leg_d.get("contract", "")))
                    if cid is not None:
                        leg_d["conid"] = cid
                enriched_orders.append(leg_d)
            body["orders"] = enriched_orders
            raw = self._confirm_order_replies(self._request_json(m, ep, body))
            return self._normalize_order_response(raw, is_bracket=len(enriched_orders) > 1)

        if m == "GET" and ep == "/iserver/marketdata/snapshot":
            if "conids" not in body:
                probe_cid = self.resolve_conid("MCL") or self.resolve_conid("MGC")
                if probe_cid is not None:
                    body = {"conids": str(probe_cid), "fields": "31,84,86,6509"}
                    # IBKR Client Portal requires an initial snapshot call to prime the stream.
                    self._request_json(m, ep, body)
            raw = self._request_json(m, ep, body)
            if isinstance(raw, list):
                return raw[0] if raw and isinstance(raw[0], dict) else {}
            return raw if isinstance(raw, dict) else {}

        raw = self._request_json(m, ep, body)
        if isinstance(raw, list):
            if ep.endswith("/positions/0"):
                return {"positions": raw}
            if ep == "/iserver/account/trades":
                return {"trades": raw}
            if ep == "/iserver/account/orders":
                return {"orders": raw}
            return {"items": raw}
        return raw if isinstance(raw, dict) else {}


class IBKRAdapter(ExecutionAdapter):
    """Interactive Brokers TWS / Client Portal execution adapter."""

    name = "ibkr"
    is_live = True

    def __init__(
        self,
        *,
        account_id: str,
        mode: Literal["tws", "client_portal"] = "client_portal",
        host: str = "127.0.0.1",
        port: int = 5000,
        base_url: str | None = None,
        verify_ssl: bool = False,
        timeout_s: float = 10.0,
        transport: TransportFn | None = None,
    ) -> None:
        self.account_id = account_id
        self.mode = mode
        self.host = host
        self.port = port
        self.base_url = base_url
        self.verify_ssl = verify_ssl
        self.timeout_s = timeout_s
        if transport is not None:
            self._transport = transport
        elif mode == "client_portal":
            self._transport = IBKRClientPortalTransport(
                host=host,
                port=port,
                base_url=base_url,
                verify_ssl=verify_ssl,
                timeout_s=timeout_s,
            )
        else:
            self._transport = _default_transport("IBKRAdapter(tws)")
        self._connected = False

    def check_realtime_data(self) -> tuple[bool, str]:
        """Verify IBKR session delivers live real-time CME data (marketDataType == 1 / field 6509='R')."""
        if not self._connected:
            return False, "ibkr_not_connected"
        try:
            res = self._transport(
                "GET",
                "/iserver/marketdata/snapshot",
                {"account_id": self.account_id, "fields": "marketDataType,realtime,delayed,6509"},
            )
        except Exception as exc:  # noqa: BLE001
            return False, f"ibkr_marketdata_check_failed({exc.__class__.__name__})"
        if isinstance(res, list):
            res = res[0] if res and isinstance(res[0], dict) else {}
        if not isinstance(res, dict):
            return False, "ibkr_marketdata_invalid_response"
        if res.get("delayed") is True:
            return False, "ibkr_delayed_15m_data_subscription_missing"
        # Real IBKR Client Portal field 6509 (Market Data Availability): 'R'/'RL' live, 'D'/'Z'/'P' delayed/frozen
        avail_code = res.get("6509")
        if isinstance(avail_code, str) and avail_code.strip():
            code_u = avail_code.strip().upper()
            if code_u.startswith("R"):
                return True, f"ibkr_realtime_live_6509_{code_u}"
            return False, f"ibkr_non_realtime_6509({code_u})"
        mdt = res.get("marketDataType", res.get("market_data_type"))
        if mdt is not None:
            try:
                code = int(mdt)
            except (TypeError, ValueError):
                return False, f"ibkr_unknown_market_data_type({mdt!r})"
            if code == 1:
                return True, "ibkr_realtime_live_type_1"
            return False, f"ibkr_non_realtime_market_data_type({code})"
        if res.get("realtime") is True:
            return True, "ibkr_realtime_live"
        return False, "ibkr_realtime_unconfirmed"

    def connect(self) -> None:
        res = self._transport("POST", "/iserver/auth/status", {"account_id": self.account_id, "mode": self.mode})
        if isinstance(res, dict) and res.get("authenticated") is False:
            self._connected = False
            raise RuntimeError("IBKR Client Portal Gateway is reachable but not authenticated")
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False
        if isinstance(self._transport, IBKRClientPortalTransport):
            self._transport.close()

    def get_account_state(self) -> BrokerAccountState:
        res = self._transport("GET", f"/portfolio/{self.account_id}/summary", {})
        eq = _ibkr_num(res.get("netliquidation"))
        im = _ibkr_num(res.get("initmarginreq"))
        mm = _ibkr_num(res.get("maintmarginreq"))
        ex = _ibkr_num(res.get("excessliquidity"))
        cash = _ibkr_num(res.get("totalcashvalue"), default=ex)
        return BrokerAccountState(
            equity=eq,
            initial_margin=im,
            maintenance_margin=mm,
            margin_available=ex,
            cash=cash,
            unrealized_pnl=_ibkr_num(res.get("unrealizedpnl"), 0.0),
            realized_pnl=_ibkr_num(res.get("realizedpnl"), 0.0),
        )

    def get_positions(self) -> list[BrokerPosition]:
        res = self._transport("GET", f"/portfolio/{self.account_id}/positions/0", {})
        rows = res if isinstance(res, list) else res.get("positions", [])
        out: list[BrokerPosition] = []
        for row in rows:
            sym = str(row.get("exec_symbol") or row.get("ticker") or row.get("contractDesc") or "")
            contract = str(row.get("contract") or row.get("contractDesc") or sym)
            out.append(
                BrokerPosition(
                    exec_symbol=sym,
                    contract=contract,
                    qty=int(round(_ibkr_num(row.get("position"), 0.0))),
                    avg_entry_price=_ibkr_num(row.get("avgCost", row.get("avgPrice")), 0.0),
                    mark_price=_ibkr_num(row.get("mktPrice"), 0.0),
                    unrealized_pnl=_ibkr_num(row.get("unrealizedPnl"), 0.0),
                    stop_order_id=row.get("stop_order_id"),
                    stop_price=_ibkr_num(row["stop_price"]) if row.get("stop_price") is not None else None,
                )
            )
        return out

    def get_open_orders(self) -> list[BrokerOpenOrder]:
        res = self._transport("GET", "/iserver/account/orders", {"account_id": self.account_id})
        rows = res if isinstance(res, list) else res.get("orders", [])
        out: list[BrokerOpenOrder] = []
        for row in rows:
            side_raw = str(row.get("side", "BUY")).upper()
            side: OrderSide = "BUY" if side_raw in ("B", "BUY") else "SELL"
            status = _ibkr_status(row.get("status", "WORKING"))
            out.append(
                BrokerOpenOrder(
                    order_id=str(row.get("orderId", row.get("order_id", ""))),
                    exec_symbol=str(row.get("exec_symbol", row.get("ticker", ""))),
                    contract=str(row.get("contract", row.get("symbol", row.get("contractDesc", "")))),
                    side=side,
                    qty=int(round(_ibkr_num(row.get("qty", row.get("totalSize", 0))))),
                    filled_qty=int(round(_ibkr_num(row.get("filled_qty", row.get("filledQuantity", 0))))),
                    status=status,
                    order_type=_order_type_from_raw(row.get("orderType", row.get("order_type"))),
                    price=_ibkr_num(row["price"]) if row.get("price") is not None else None,
                    stop_price=_ibkr_num(row["auxPrice"]) if row.get("auxPrice") is not None else None,
                    client_order_id=(
                        str(row.get("cOID") or row.get("order_ref"))
                        if (row.get("cOID") or row.get("order_ref"))
                        else None
                    ),
                )
            )
        return out

    def get_recent_fills(self, since: datetime | None = None) -> list[BrokerFill]:
        params = {"since": since.isoformat()} if since else {}
        res = self._transport("GET", "/iserver/account/trades", params)
        rows = res if isinstance(res, list) else res.get("trades", [])
        out: list[BrokerFill] = []
        for row in rows:
            ts = _ibkr_parse_ts(row.get("trade_time"))
            if since is not None and ts < since:
                continue
            out.append(
                BrokerFill(
                    fill_id=str(row["execution_id"]),
                    order_id=str(row.get("order_id", row.get("orderId", ""))),
                    exec_symbol=str(row.get("exec_symbol", row.get("symbol", ""))),
                    contract=str(row.get("contract", row.get("contract_description_1", row.get("symbol", "")))),
                    side="BUY" if str(row.get("side", "B")).upper() in ("B", "BUY") else "SELL",
                    qty=int(round(_ibkr_num(row.get("size", 0)))),
                    price=_ibkr_num(row.get("price", 0.0)),
                    commission=_ibkr_num(row.get("commission", 0.0)),
                    timestamp=ts,
                )
            )
        return out

    def place_market_order(
        self,
        *,
        root: str,
        exec_symbol: str,
        contract: str,
        side: OrderSide,
        qty: int,
        client_order_id: str | None = None,
        reduce_only: bool = False,
    ) -> BracketOrderResult:
        """Submit a standalone single-leg IBKR market order (no child protective stop attached)."""
        order: dict[str, Any] = {
            "acctId": self.account_id,
            "symbol": exec_symbol,
            "contract": contract,
            "orderType": "MKT",
            "side": side,
            "quantity": qty,
            "tif": "DAY",
            "cOID": client_order_id,
        }
        if reduce_only:
            order["reduceOnly"] = True
        res = self._transport("POST", f"/iserver/account/{self.account_id}/orders", {"orders": [order]})
        return BracketOrderResult(
            parent_order_id=str(res.get("parent_order_id", res.get("order_id", ""))),
            stop_order_id="",
            target_order_id=None,
            oca_group="",
            status=_ibkr_status(res.get("status", "WORKING")),
            filled_qty=int(_ibkr_num(res.get("filled_qty", 0))),
            avg_fill_price=_ibkr_num(res.get("avg_fill_price", 0.0)),
            raw=res,
        )

    def place_bracket_order(self, req: BracketOrderRequest) -> BracketOrderResult:
        oca = req.oca_group or f"OCA-{req.exec_symbol}-{req.contract}"
        exit_side: OrderSide = "SELL" if req.side == "BUY" else "BUY"
        orders: list[dict[str, Any]] = [
            {
                "acctId": self.account_id,
                "symbol": req.exec_symbol,
                "contract": req.contract,
                "orderType": "MKT" if req.entry_type == "MARKET" else "LMT",
                "side": req.side,
                "quantity": req.qty,
                "tif": "DAY",
                "cOID": req.client_order_id,
            },
            {
                "acctId": self.account_id,
                "symbol": req.exec_symbol,
                "contract": req.contract,
                "orderType": "STP",
                "side": exit_side,
                "quantity": req.qty,
                "auxPrice": req.stop_price,
                "tif": "GTC",
                "ocaGroup": oca,
                "parentId": req.client_order_id,
            },
        ]
        if req.target_price is not None:
            orders.append(
                {
                    "acctId": self.account_id,
                    "symbol": req.exec_symbol,
                    "contract": req.contract,
                    "orderType": "LMT",
                    "side": exit_side,
                    "quantity": req.qty,
                    "price": req.target_price,
                    "tif": "GTC",
                    "ocaGroup": oca,
                    "parentId": req.client_order_id,
                }
            )
        res = self._transport("POST", f"/iserver/account/{self.account_id}/orders", {"orders": orders})
        return BracketOrderResult(
            parent_order_id=str(res["parent_order_id"]),
            stop_order_id=str(res.get("stop_order_id", "")),
            target_order_id=str(res["target_order_id"]) if res.get("target_order_id") else None,
            oca_group=oca,
            status=_ibkr_status(res.get("status", "WORKING")),
            filled_qty=int(_ibkr_num(res.get("filled_qty", 0))),
            avg_fill_price=_ibkr_num(res.get("avg_fill_price", 0.0)),
            raw=res,
        )

    def modify_stop(self, order_id: str, new_stop_price: float, qty: int | None = None) -> bool:
        payload: dict[str, Any] = {"auxPrice": new_stop_price, "orderType": "STP"}
        if qty is not None:
            payload["quantity"] = int(qty)
        res = self._transport("POST", f"/iserver/account/{self.account_id}/order/{order_id}", payload)
        return bool(res.get("ok", True))

    def cancel_order(self, order_id: str) -> bool:
        res = self._transport("DELETE", f"/iserver/account/{self.account_id}/order/{order_id}", {})
        return bool(res.get("ok", True))

    def execute_calendar_spread_roll(self, req: CalendarSpreadRollRequest) -> CalendarSpreadRollResult:
        """Roll via two standard single-leg orders (Client Portal has no ``/orders/spread`` endpoint).

        Leg 1 closes the front contract (reduce-only); leg 2 is only sent once leg 1 is not rejected/cancelled.
        """
        n = abs(int(req.qty))
        close_side: OrderSide = "SELL" if req.qty > 0 else "BUY"
        open_side: OrderSide = "BUY" if req.qty > 0 else "SELL"
        leg1 = self.place_market_order(
            root=req.root,
            exec_symbol=req.exec_symbol,
            contract=req.from_contract,
            side=close_side,
            qty=n,
            client_order_id=f"ROLL-F-{req.exec_symbol}-{req.from_contract}",
            reduce_only=True,
        )
        if leg1.status in ("REJECTED", "CANCELLED"):
            return CalendarSpreadRollResult(
                roll_order_id=str(leg1.parent_order_id),
                from_contract=req.from_contract,
                to_contract=req.to_contract,
                qty=req.qty,
                spread_fill_price=0.0,
                status=leg1.status,
                raw={"front": leg1.raw},
            )
        back_cid = f"ROLL-B-{req.exec_symbol}-{req.to_contract}"
        if req.stop_price is not None and req.stop_price > 0:
            leg2 = self.place_bracket_order(
                BracketOrderRequest(
                    root=req.root,
                    exec_symbol=req.exec_symbol,
                    contract=req.to_contract,
                    side=open_side,
                    qty=n,
                    stop_price=float(req.stop_price),
                    client_order_id=back_cid,
                )
            )
        else:
            leg2 = self.place_market_order(
                root=req.root,
                exec_symbol=req.exec_symbol,
                contract=req.to_contract,
                side=open_side,
                qty=n,
                client_order_id=back_cid,
                reduce_only=False,
            )
        spread_px = (
            leg2.avg_fill_price - leg1.avg_fill_price if leg1.avg_fill_price > 0 and leg2.avg_fill_price > 0 else 0.0
        )
        both_filled = leg1.filled_qty >= n and leg2.filled_qty >= n
        status: OrderStatus = leg2.status if leg2.status != "WORKING" else ("FILLED" if both_filled else "WORKING")
        if leg2.status == "FILLED" and not both_filled:
            status = "PARTIAL"
        return CalendarSpreadRollResult(
            roll_order_id=f"{leg1.parent_order_id}->{leg2.parent_order_id}",
            from_contract=req.from_contract,
            to_contract=req.to_contract,
            qty=req.qty,
            spread_fill_price=spread_px,
            status=status,
            raw={"front": leg1.raw, "back": leg2.raw},
            stop_order_id=str(leg2.stop_order_id or ""),
            back_order_id=str(leg2.parent_order_id or ""),
        )


class TradovateAdapter(ExecutionAdapter):
    """Tradovate REST/WebSocket execution adapter."""

    name = "tradovate"
    is_live = True

    def __init__(
        self,
        *,
        account_id: str,
        env: Literal["demo", "live"] = "demo",
        transport: TransportFn | None = None,
    ) -> None:
        self.account_id = account_id
        self.env = env
        self._transport = transport or _default_transport("TradovateAdapter")
        self._connected = False

    def connect(self) -> None:
        self._transport("POST", "/auth/accesstokenrequest", {"account_id": self.account_id, "env": self.env})
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def get_account_state(self) -> BrokerAccountState:
        res = self._transport("POST", "/cashBalance/getcashbalancesnapshot", {"accountId": self.account_id})
        return BrokerAccountState(
            equity=float(res["netLiq"]),
            initial_margin=float(res["initialMargin"]),
            maintenance_margin=float(res["maintenanceMargin"]),
            margin_available=float(res["availableMargin"]),
            cash=float(res["cashBalance"]),
            unrealized_pnl=float(res.get("openPnL", 0.0)),
            realized_pnl=float(res.get("realizedPnL", 0.0)),
        )

    def get_positions(self) -> list[BrokerPosition]:
        res = self._transport("GET", "/position/list", {"accountId": self.account_id})
        return [
            BrokerPosition(
                exec_symbol=str(r["exec_symbol"]),
                contract=str(r["contract"]),
                qty=int(r["netPos"]),
                avg_entry_price=float(r["netPrice"]),
                mark_price=float(r["markPrice"]),
                unrealized_pnl=float(r.get("openPnL", 0.0)),
                stop_order_id=r.get("stop_order_id"),
                stop_price=float(r["stop_price"]) if r.get("stop_price") is not None else None,
            )
            for r in res.get("positions", [])
        ]

    def get_open_orders(self) -> list[BrokerOpenOrder]:
        res = self._transport("GET", "/order/list", {"accountId": self.account_id})
        out: list[BrokerOpenOrder] = []
        for r in res.get("orders", []):
            side: OrderSide = "BUY" if str(r.get("action", "Buy")).upper() == "BUY" else "SELL"
            status_raw = str(r.get("ordStatus", r.get("status", "WORKING"))).upper()
            status: OrderStatus = (
                status_raw if status_raw in _VALID_ORDER_STATUSES else "WORKING"
            )  # type: ignore[assignment]
            out.append(
                BrokerOpenOrder(
                    order_id=str(r.get("id", r.get("orderId", ""))),
                    exec_symbol=str(r.get("exec_symbol", r.get("symbol", ""))),
                    contract=str(r.get("contract", r.get("symbol", ""))),
                    side=side,
                    qty=int(r.get("orderQty", r.get("qty", 0))),
                    filled_qty=int(r.get("filledQty", r.get("filled_qty", 0))),
                    status=status,
                    order_type=_order_type_from_raw(r.get("ordType", r.get("orderType"))),
                    price=float(r["price"]) if r.get("price") is not None else None,
                    stop_price=float(r["stopPrice"]) if r.get("stopPrice") is not None else None,
                    client_order_id=str(r["clOrdId"]) if r.get("clOrdId") else None,
                )
            )
        return out

    def get_recent_fills(self, since: datetime | None = None) -> list[BrokerFill]:
        params = {"accountId": self.account_id}
        if since:
            params["since"] = since.isoformat()
        res = self._transport("GET", "/fill/list", params)
        return [
            BrokerFill(
                fill_id=str(r["id"]),
                order_id=str(r["orderId"]),
                exec_symbol=str(r["exec_symbol"]),
                contract=str(r["contract"]),
                side="BUY" if str(r["action"]).upper() == "BUY" else "SELL",
                qty=int(r["qty"]),
                price=float(r["price"]),
                commission=float(r.get("commission", 0.0)),
                timestamp=datetime.fromisoformat(str(r["timestamp"])),
            )
            for r in res.get("fills", [])
        ]

    def place_market_order(
        self,
        *,
        root: str,
        exec_symbol: str,
        contract: str,
        side: OrderSide,
        qty: int,
        client_order_id: str | None = None,
        reduce_only: bool = False,
    ) -> BracketOrderResult:
        """Submit a standalone Tradovate market order (no child stop attached)."""
        payload = {
            "accountId": self.account_id,
            "symbol": contract,
            "action": "Buy" if side == "BUY" else "Sell",
            "orderQty": qty,
            "orderType": "Market",
            "clOrdId": client_order_id,
            "reduceOnly": reduce_only,
        }
        res = self._transport("POST", "/order/placeorder", payload)
        return BracketOrderResult(
            parent_order_id=str(res.get("orderId", res.get("parent_order_id", ""))),
            stop_order_id="",
            target_order_id=None,
            oca_group="",
            status=_ibkr_status(res.get("status", "WORKING")),
            filled_qty=int(_ibkr_num(res.get("filled_qty", 0))),
            avg_fill_price=_ibkr_num(res.get("avg_fill_price", 0.0)),
            raw=res,
        )

    def place_bracket_order(self, req: BracketOrderRequest) -> BracketOrderResult:
        oca = req.oca_group or f"TV-OCO-{req.exec_symbol}-{req.contract}"
        payload = {
            "accountId": self.account_id,
            "symbol": req.contract,
            "action": "Buy" if req.side == "BUY" else "Sell",
            "orderQty": req.qty,
            "orderType": "Market" if req.entry_type == "MARKET" else "Limit",
            "stopLoss": req.stop_price,
            "takeProfit": req.target_price,
            "ocaGroup": oca,
        }
        res = self._transport("POST", "/orderStrategy/startorderstrategy", payload)
        return BracketOrderResult(
            parent_order_id=str(res["parent_order_id"]),
            stop_order_id=str(res["stop_order_id"]),
            target_order_id=str(res["target_order_id"]) if res.get("target_order_id") else None,
            oca_group=oca,
            status=res.get("status", "WORKING"),
            filled_qty=int(res.get("filled_qty", 0)),
            avg_fill_price=float(res.get("avg_fill_price", 0.0)),
            raw=res,
        )

    def modify_stop(self, order_id: str, new_stop_price: float, qty: int | None = None) -> bool:
        payload: dict[str, Any] = {"orderId": order_id, "stopPrice": new_stop_price}
        if qty is not None:
            payload["orderQty"] = int(qty)
        res = self._transport("POST", "/order/modifyorder", payload)
        return bool(res.get("ok", True))

    def cancel_order(self, order_id: str) -> bool:
        res = self._transport("POST", "/order/cancelorder", {"orderId": order_id})
        return bool(res.get("ok", True))

    def execute_calendar_spread_roll(self, req: CalendarSpreadRollRequest) -> CalendarSpreadRollResult:
        payload = {
            "accountId": self.account_id,
            "fromContract": req.from_contract,
            "toContract": req.to_contract,
            "qty": req.qty,
            "limitSpreadPrice": req.limit_spread_price,
        }
        res = self._transport("POST", "/order/placespread", payload)
        return CalendarSpreadRollResult(
            roll_order_id=str(res["order_id"]),
            from_contract=req.from_contract,
            to_contract=req.to_contract,
            qty=req.qty,
            spread_fill_price=float(res.get("spread_fill_price", 0.0)),
            status=res.get("status", "FILLED"),
            raw=res,
        )


class RithmicAdapter(ExecutionAdapter):
    """Rithmic R|Protocol execution adapter."""

    name = "rithmic"
    is_live = True

    def __init__(
        self,
        *,
        account_id: str,
        system_name: str = "Rithmic Paper Trading",
        transport: TransportFn | None = None,
    ) -> None:
        self.account_id = account_id
        self.system_name = system_name
        self._transport = transport or _default_transport("RithmicAdapter")
        self._connected = False

    def connect(self) -> None:
        self._transport("POST", "/rprotocol/login", {"account_id": self.account_id, "system": self.system_name})
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def get_account_state(self) -> BrokerAccountState:
        res = self._transport("GET", "/rprotocol/account_rms", {"account_id": self.account_id})
        return BrokerAccountState(
            equity=float(res["account_balance"]),
            initial_margin=float(res["margin_used"]),
            maintenance_margin=float(res["maintenance_margin"]),
            margin_available=float(res["excess_margin"]),
            cash=float(res.get("cash_on_hand", res["account_balance"])),
            unrealized_pnl=float(res.get("open_position_pnl", 0.0)),
            realized_pnl=float(res.get("closed_position_pnl", 0.0)),
        )

    def get_positions(self) -> list[BrokerPosition]:
        res = self._transport("GET", "/rprotocol/positions", {"account_id": self.account_id})
        return [
            BrokerPosition(
                exec_symbol=str(r["exec_symbol"]),
                contract=str(r["contract"]),
                qty=int(r["net_qty"]),
                avg_entry_price=float(r["avg_fill_price"]),
                mark_price=float(r["mark_price"]),
                unrealized_pnl=float(r.get("open_pnl", 0.0)),
                stop_order_id=r.get("stop_order_id"),
                stop_price=float(r["stop_price"]) if r.get("stop_price") is not None else None,
            )
            for r in res.get("positions", [])
        ]

    def get_open_orders(self) -> list[BrokerOpenOrder]:
        res = self._transport("GET", "/rprotocol/open_orders", {"account_id": self.account_id})
        out: list[BrokerOpenOrder] = []
        for r in res.get("orders", []):
            side: OrderSide = "BUY" if str(r.get("side", "BUY")).upper() == "BUY" else "SELL"
            status_raw = str(r.get("status", "WORKING")).upper()
            status: OrderStatus = (
                status_raw if status_raw in _VALID_ORDER_STATUSES else "WORKING"
            )  # type: ignore[assignment]
            out.append(
                BrokerOpenOrder(
                    order_id=str(r.get("order_id", "")),
                    exec_symbol=str(r.get("exec_symbol", r.get("symbol", ""))),
                    contract=str(r.get("contract", r.get("symbol", ""))),
                    side=side,
                    qty=int(r.get("qty", 0)),
                    filled_qty=int(r.get("filled_qty", 0)),
                    status=status,
                    order_type=_order_type_from_raw(r.get("order_type")),
                    price=float(r["price"]) if r.get("price") is not None else None,
                    stop_price=float(r["stop_price"]) if r.get("stop_price") is not None else None,
                    client_order_id=str(r["client_order_id"]) if r.get("client_order_id") else None,
                )
            )
        return out

    def get_recent_fills(self, since: datetime | None = None) -> list[BrokerFill]:
        params = {"account_id": self.account_id}
        if since:
            params["since"] = since.isoformat()
        res = self._transport("GET", "/rprotocol/fills", params)
        return [
            BrokerFill(
                fill_id=str(r["fill_id"]),
                order_id=str(r["order_id"]),
                exec_symbol=str(r["exec_symbol"]),
                contract=str(r["contract"]),
                side="BUY" if str(r["side"]).upper() == "BUY" else "SELL",
                qty=int(r["qty"]),
                price=float(r["price"]),
                commission=float(r.get("commission", 0.0)),
                timestamp=datetime.fromisoformat(str(r["timestamp"])),
            )
            for r in res.get("fills", [])
        ]

    def place_market_order(
        self,
        *,
        root: str,
        exec_symbol: str,
        contract: str,
        side: OrderSide,
        qty: int,
        client_order_id: str | None = None,
        reduce_only: bool = False,
    ) -> BracketOrderResult:
        """Submit a standalone Rithmic market order (no child stop attached)."""
        payload = {
            "account_id": self.account_id,
            "symbol": contract,
            "side": side,
            "qty": qty,
            "order_type": "MARKET",
            "client_order_id": client_order_id,
            "reduce_only": reduce_only,
        }
        res = self._transport("POST", "/rprotocol/market_order", payload)
        return BracketOrderResult(
            parent_order_id=str(res.get("order_id", res.get("parent_order_id", ""))),
            stop_order_id="",
            target_order_id=None,
            oca_group="",
            status=_ibkr_status(res.get("status", "WORKING")),
            filled_qty=int(_ibkr_num(res.get("filled_qty", 0))),
            avg_fill_price=_ibkr_num(res.get("avg_fill_price", 0.0)),
            raw=res,
        )

    def place_bracket_order(self, req: BracketOrderRequest) -> BracketOrderResult:
        oca = req.oca_group or f"RITH-OCO-{req.exec_symbol}-{req.contract}"
        payload = {
            "account_id": self.account_id,
            "symbol": req.contract,
            "side": req.side,
            "qty": req.qty,
            "stop_price": req.stop_price,
            "target_price": req.target_price,
            "oca_group": oca,
        }
        res = self._transport("POST", "/rprotocol/bracket_order", payload)
        return BracketOrderResult(
            parent_order_id=str(res["parent_order_id"]),
            stop_order_id=str(res["stop_order_id"]),
            target_order_id=str(res["target_order_id"]) if res.get("target_order_id") else None,
            oca_group=oca,
            status=res.get("status", "WORKING"),
            filled_qty=int(res.get("filled_qty", 0)),
            avg_fill_price=float(res.get("avg_fill_price", 0.0)),
            raw=res,
        )

    def modify_stop(self, order_id: str, new_stop_price: float, qty: int | None = None) -> bool:
        payload: dict[str, Any] = {"order_id": order_id, "stop_price": new_stop_price}
        if qty is not None:
            payload["qty"] = int(qty)
        res = self._transport("POST", "/rprotocol/modify_order", payload)
        return bool(res.get("ok", True))

    def cancel_order(self, order_id: str) -> bool:
        res = self._transport("POST", "/rprotocol/cancel_order", {"order_id": order_id})
        return bool(res.get("ok", True))

    def execute_calendar_spread_roll(self, req: CalendarSpreadRollRequest) -> CalendarSpreadRollResult:
        payload = {
            "account_id": self.account_id,
            "from_contract": req.from_contract,
            "to_contract": req.to_contract,
            "qty": req.qty,
            "limit_spread_price": req.limit_spread_price,
        }
        res = self._transport("POST", "/rprotocol/spread_order", payload)
        return CalendarSpreadRollResult(
            roll_order_id=str(res["order_id"]),
            from_contract=req.from_contract,
            to_contract=req.to_contract,
            qty=req.qty,
            spread_fill_price=float(res.get("spread_fill_price", 0.0)),
            status=res.get("status", "FILLED"),
            raw=res,
        )


class PaperExecutionAdapter(ExecutionAdapter):
    """Adapter wrapping ``FuturesPaperBroker`` so paper mode shares the same interface."""

    name = "paper"
    is_live = False

    def __init__(self, broker: Any) -> None:
        self.broker = broker
        self._connected = True

    def check_realtime_data(self) -> tuple[bool, str]:
        return bool(self._connected), "internal_paper_broker"

    def connect(self) -> None:
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def get_account_state(self) -> BrokerAccountState:
        def _val(attr: str, default: float = 0.0) -> float:
            v = getattr(self.broker, attr, default)
            return float(v() if callable(v) else v)

        eq = _val("equity")
        m_used = float(self.broker.initial_margin_used({})) if hasattr(self.broker, "initial_margin_used") else 0.0
        m_avail = _val("margin_available", eq - m_used)
        upnl = _val("unrealized_pnl")
        return BrokerAccountState(
            equity=eq,
            initial_margin=m_used,
            maintenance_margin=m_used * 0.85,
            margin_available=m_avail,
            cash=float(self.broker.cash),
            unrealized_pnl=upnl,
            realized_pnl=_val("realized_pnl"),
        )

    def get_positions(self) -> list[BrokerPosition]:
        return [
            BrokerPosition(
                exec_symbol=p.exec_symbol,
                contract=p.contract,
                qty=int(round(p.qty)),
                avg_entry_price=float(p.entry_price),
                mark_price=float(p.mark_price),
                unrealized_pnl=float(p.unrealized_pnl),
                stop_order_id=f"PAPER-STP-{p.id}",
                stop_price=float(p.stop_price),
            )
            for p in self.broker.positions.values()
        ]

    def get_recent_fills(self, since: datetime | None = None) -> list[BrokerFill]:
        out: list[BrokerFill] = []
        for idx, f in enumerate(self.broker.fills):
            if since is not None and f.ts < since:
                continue
            qty_val = float(getattr(f, "qty", getattr(f, "qty_delta", 0.0)))
            comm_val = float(getattr(f, "commission", getattr(f, "fee", 0.0)))
            out.append(
                BrokerFill(
                    fill_id=f"PAPER-{idx}",
                    order_id=f"PAPER-ORD-{idx}",
                    exec_symbol=f.exec_symbol,
                    contract=f.contract,
                    side="BUY" if qty_val > 0 else "SELL",
                    qty=int(round(abs(qty_val))),
                    price=float(f.price),
                    commission=comm_val,
                    timestamp=f.ts,
                )
            )
        return out

    def place_bracket_order(self, req: BracketOrderRequest) -> BracketOrderResult:
        oca = req.oca_group or f"PAPER-OCO-{req.exec_symbol}-{req.contract}"
        return BracketOrderResult(
            parent_order_id=f"PAPER-ENT-{req.exec_symbol}",
            stop_order_id=f"PAPER-STP-{req.exec_symbol}",
            target_order_id=f"PAPER-TGT-{req.exec_symbol}" if req.target_price is not None else None,
            oca_group=oca,
            status="WORKING",
            filled_qty=req.qty,
            avg_fill_price=req.limit_price or 0.0,
        )

    def modify_stop(self, order_id: str, new_stop_price: float, qty: int | None = None) -> bool:
        return True

    def cancel_order(self, order_id: str) -> bool:
        return True

    def execute_calendar_spread_roll(self, req: CalendarSpreadRollRequest) -> CalendarSpreadRollResult:
        return CalendarSpreadRollResult(
            roll_order_id=f"PAPER-ROLL-{req.exec_symbol}-{req.from_contract}->{req.to_contract}",
            from_contract=req.from_contract,
            to_contract=req.to_contract,
            qty=req.qty,
            spread_fill_price=req.limit_spread_price or 0.0,
            status="FILLED",
        )


def create_execution_adapter(
    adapter_name: str,
    *,
    broker: Any | None = None,
    account_id: str = "DEMO",
    transport: TransportFn | None = None,
    **kwargs: Any,
) -> ExecutionAdapter:
    """Factory for pluggable execution adapters."""
    key = adapter_name.strip().lower()
    if key == "paper":
        if broker is None:
            raise ValueError("PaperExecutionAdapter requires a FuturesPaperBroker instance")
        return PaperExecutionAdapter(broker)
    if key == "ibkr":
        return IBKRAdapter(account_id=account_id, transport=transport, **kwargs)
    if key == "tradovate":
        return TradovateAdapter(account_id=account_id, transport=transport, **kwargs)
    if key == "rithmic":
        return RithmicAdapter(account_id=account_id, transport=transport, **kwargs)
    raise ValueError(f"Unknown execution adapter {adapter_name!r}; expected one of paper, ibkr, tradovate, rithmic")

"""Shadow-to-live execution parity tracker and divergence attribution.

Compares every intended strategy order against simulated paper execution and broker-observed /
drop-copy fills, surfacing exact quantity drift, price slippage delta, fee delta, latency, and
structured root-cause explanations via ``GET /api/parity``.
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class ParityRecord:
    client_order_id: str
    ts: str
    root: str
    exec_symbol: str
    contract: str
    sleeve: str
    hypothesis: str
    side: str
    intended_qty: float
    intended_price: float
    intended_cost_usd: float
    simulated_qty: float = 0.0
    simulated_price: float = 0.0
    simulated_cost_usd: float = 0.0
    broker_qty: float = 0.0
    broker_price: float = 0.0
    broker_cost_usd: float = 0.0
    broker_status: str = "SIMULATED_ONLY"
    ack_latency_ms: float | None = None
    divergence_tags: list[str] = field(default_factory=list)
    explanation: str = ""

    @property
    def qty_drift_vs_intended(self) -> float:
        return round(self.broker_qty - self.intended_qty, 6)

    @property
    def qty_drift_vs_simulated(self) -> float:
        return round(self.broker_qty - self.simulated_qty, 6)

    @property
    def slippage_delta_bps(self) -> float:
        if self.intended_price <= 0.0 or self.broker_price <= 0.0:
            return 0.0
        sgn = 1.0 if self.side == "BUY" else -1.0
        return round(sgn * (self.broker_price - self.intended_price) / self.intended_price * 10_000.0, 2)

    @property
    def cost_delta_usd(self) -> float:
        return round(self.broker_cost_usd - self.simulated_cost_usd, 4)

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["qty_drift_vs_intended"] = self.qty_drift_vs_intended
        d["qty_drift_vs_simulated"] = self.qty_drift_vs_simulated
        d["slippage_delta_bps"] = self.slippage_delta_bps
        d["cost_delta_usd"] = self.cost_delta_usd
        return d


class ParityTracker:
    """Tracks shadow/paper vs. live broker execution parity and classifies every divergence."""

    def __init__(self, maxlen: int = 1000) -> None:
        self._records: deque[ParityRecord] = deque(maxlen=maxlen)
        self._by_cid: dict[str, ParityRecord] = {}

    def record_intended(
        self,
        *,
        client_order_id: str,
        ts: datetime,
        root: str,
        exec_symbol: str,
        contract: str,
        sleeve: str,
        hypothesis: str,
        side: str,
        intended_qty: float,
        intended_price: float,
        intended_cost_usd: float,
        divergence_tags: list[str] | None = None,
        explanation: str = "",
    ) -> ParityRecord:
        rec = ParityRecord(
            client_order_id=client_order_id,
            ts=ts.isoformat(),
            root=root,
            exec_symbol=exec_symbol,
            contract=contract,
            sleeve=sleeve,
            hypothesis=hypothesis,
            side=side.upper(),
            intended_qty=abs(float(intended_qty)),
            intended_price=float(intended_price),
            intended_cost_usd=float(intended_cost_usd),
            divergence_tags=list(divergence_tags or []),
            explanation=explanation,
        )
        self._records.append(rec)
        self._by_cid[client_order_id] = rec
        return rec

    def record_simulated(
        self,
        client_order_id: str,
        *,
        qty: float,
        price: float,
        cost_usd: float,
    ) -> ParityRecord | None:
        rec = self._by_cid.get(client_order_id)
        if rec is None:
            return None
        rec.simulated_qty = abs(float(qty))
        rec.simulated_price = float(price)
        rec.simulated_cost_usd = float(cost_usd)
        return rec

    def record_broker(
        self,
        client_order_id: str,
        *,
        qty: float,
        price: float,
        cost_usd: float,
        status: str,
        ack_latency_ms: float | None = None,
        extra_tags: list[str] | None = None,
    ) -> ParityRecord | None:
        rec = self._by_cid.get(client_order_id)
        if rec is None:
            return None
        rec.broker_qty = abs(float(qty))
        rec.broker_price = float(price)
        rec.broker_cost_usd = float(cost_usd)
        rec.broker_status = status
        rec.ack_latency_ms = round(ack_latency_ms, 2) if ack_latency_ms is not None else None
        tags = list(rec.divergence_tags)
        for t in extra_tags or []:
            if t not in tags:
                tags.append(t)
        if status == "REJECTED" and "broker_rejected" not in tags:
            tags.append("broker_rejected")
        elif status == "CANCELLED" and "broker_cancelled" not in tags:
            tags.append("broker_cancelled")
        elif status == "PARTIAL" and "partial_fill" not in tags:
            tags.append("partial_fill")
        elif status == "UNKNOWN" and "connectivity_uncertain" not in tags:
            tags.append("connectivity_uncertain")
        if abs(rec.broker_qty - rec.intended_qty) > 1e-6 and "qty_divergence" not in tags:
            tags.append("qty_divergence")
        if abs(rec.slippage_delta_bps) > 5.0 and "slippage_divergence" not in tags:
            tags.append("slippage_divergence")
        if abs(rec.cost_delta_usd) > 0.50 and "fee_divergence" not in tags:
            tags.append("fee_divergence")
        rec.divergence_tags = tags
        if not rec.explanation:
            rec.explanation = ", ".join(tags) if tags else "matched"
        return rec

    def summary(self, limit: int = 50) -> dict[str, Any]:
        rows = list(self._records)
        n = len(rows)
        broker_rows = [r for r in rows if r.broker_status != "SIMULATED_ONLY"]
        divergent = [r for r in broker_rows if r.divergence_tags]
        tag_counts: dict[str, int] = {}
        for r in rows:
            for t in r.divergence_tags:
                tag_counts[t] = tag_counts.get(t, 0) + 1
        avg_slip = (
            round(sum(r.slippage_delta_bps for r in broker_rows) / len(broker_rows), 2) if broker_rows else 0.0
        )
        total_cost_delta = round(sum(r.cost_delta_usd for r in broker_rows), 2)
        total_qty_drift = round(sum(abs(r.qty_drift_vs_intended) for r in broker_rows), 4)
        latencies = [r.ack_latency_ms for r in broker_rows if r.ack_latency_ms is not None]
        p95_lat = round(sorted(latencies)[int(0.95 * (len(latencies) - 1))], 2) if latencies else None
        return {
            "total_orders": n,
            "broker_observed_orders": len(broker_rows),
            "divergent_orders": len(divergent),
            "parity_match_rate": round(1.0 - len(divergent) / len(broker_rows), 4) if broker_rows else 1.0,
            "avg_slippage_delta_bps": avg_slip,
            "total_cost_delta_usd": total_cost_delta,
            "total_abs_qty_drift": total_qty_drift,
            "p95_ack_latency_ms": p95_lat,
            "divergence_causes": tag_counts,
            "recent": [r.as_dict() for r in rows[-limit:]],
        }

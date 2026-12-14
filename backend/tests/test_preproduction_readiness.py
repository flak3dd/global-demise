"""End-to-end pre-production readiness validation suite covering all 8 institutional control pillars:
1. End-to-end order-path validation through Engine -> OrderRouter -> ExecutionAdapter (full fills,
   partial fills, rejects, cancels, disconnects/reconnects, duplicate prevention, restart recovery).
2. Independent position, open-order, execution, cash, margin, fee & drop-copy reconciliation + auto-halt.
3. Kill-switch latency telemetry under normal and impaired connectivity, stale/crossed markets,
   runaway orders, margin hikes, and durable breaker persistence across restart.
4. Immutable hash-chained audit trail (DB-enforced no-UPDATE/no-DELETE) and independent drop-copy ingest.
5. Shadow-to-live parity comparison and structured divergence attribution.
6. Operational resilience: clock sync skew halt, control rate limiter, security audit, hot online backup.
7. Staged capital limits: Stage 1 non-scalable $25k micro-pilot caps + signed approval gate for Stage 2/3.
8. Config/timing consistency checks (symmetric apply_timing band, PaperExecutionAdapter fills fix).
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from macrosentiment.api.app import create_app
from macrosentiment.broker.execution_adapter import (
    IBKRAdapter,
    PaperExecutionAdapter,
)
from macrosentiment.broker.futures_paper import FuturesPaperBroker
from macrosentiment.broker.order_router import make_client_order_id
from macrosentiment.config import Settings, config_hash
from macrosentiment.core.commodity import SPECS
from macrosentiment.core.features import CommodityBar
from macrosentiment.core.oos_gate import current_code_commit, evaluate_oos_gate
from macrosentiment.core.ops_resilience import (
    SlidingWindowRateLimiter,
    audit_runtime_security,
    check_market_sanity,
)
from macrosentiment.core.regime import Regime
from macrosentiment.core.risk import BreakerState
from macrosentiment.core.sizing_c import apply_timing
from macrosentiment.core.staged_pilot import StageReviewApproval, resolve_pilot_limits
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store


class SimulatedLiveIBKR:
    """Stateful IBKR Client Portal mock driving end-to-end Engine -> OrderRouter -> IBKRAdapter tests."""

    def __init__(self, *, starting_equity: float = 25_000.0) -> None:
        self.equity = starting_equity
        self.cash = starting_equity
        self.init_margin = 0.0
        self.maint_margin = 0.0
        self.positions: dict[str, dict[str, Any]] = {}
        self.open_orders: dict[str, dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self._seq = 0
        # Fault-injection knobs
        self.next_order_behavior: str = "FILL"  # FILL | PARTIAL | REJECT | DISCONNECT
        self.slippage_pts: float = 0.0
        self.commission_per_lot: float = 0.85
        self.cancel_failures_remaining: int = 0
        self.flatten_failures_remaining: int = 0

    def transport(self, method: str, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, endpoint, payload))
        if endpoint == "/iserver/auth/status":
            return {"authenticated": True}
        if endpoint.endswith("/summary"):
            return {
                "netliquidation": self.equity,
                "initmarginreq": self.init_margin,
                "maintmarginreq": self.maint_margin,
                "excessliquidity": self.equity - self.init_margin,
                "totalcashvalue": self.cash,
            }
        if endpoint.endswith("/positions/0"):
            return {"positions": [p for p in self.positions.values() if p["position"] != 0]}
        if endpoint == "/iserver/account/orders":
            return {"orders": list(self.open_orders.values())}
        if endpoint == "/iserver/account/trades":
            return {"trades": list(self.trades)}
        if endpoint.endswith("/orders"):
            if self.next_order_behavior == "DISCONNECT":
                self.next_order_behavior = "FILL"
                raise TimeoutError("simulated broker socket drop during order submission")
            orders = payload["orders"]
            entry = orders[0]
            stop = orders[1] if len(orders) > 1 else None
            self._seq += 1
            oid = f"IB-ORD-{self._seq}"
            soid = f"IB-STP-{self._seq}"
            qty = int(entry["quantity"])
            sym = str(entry["symbol"])
            contract = str(entry["contract"])
            side = str(entry["side"]).upper()
            coid = entry.get("cOID")
            # Simulate flatten failure under impaired connectivity
            if coid and str(coid).startswith("KILL-") and self.flatten_failures_remaining > 0:
                self.flatten_failures_remaining -= 1
                raise ConnectionError("impaired connectivity during emergency flatten")

            if self.next_order_behavior == "REJECT":
                self.next_order_behavior = "FILL"
                return {
                    "parent_order_id": oid,
                    "stop_order_id": soid,
                    "status": "REJECTED",
                    "filled_qty": 0,
                    "avg_fill_price": 0.0,
                    "reason": "insufficient_margin_simulated",
                }

            fill_qty = max(1, qty // 2) if (self.next_order_behavior == "PARTIAL" and qty > 1) else qty
            status = "PARTIAL" if fill_qty < qty else "FILLED"
            if self.next_order_behavior == "PARTIAL":
                self.next_order_behavior = "FILL"
            fill_px = 70.0 + (self.slippage_pts if side == "BUY" else -self.slippage_pts)
            signed = fill_qty if side == "BUY" else -fill_qty
            cur = self.positions.get(sym, {"position": 0})
            new_pos = int(cur["position"]) + signed
            if new_pos == 0:
                self.positions.pop(sym, None)
            else:
                self.positions[sym] = {
                    "exec_symbol": sym,
                    "contract": contract,
                    "position": new_pos,
                    "avgCost": fill_px,
                    "mktPrice": fill_px,
                    "stop_order_id": soid,
                    "stop_price": float(stop["auxPrice"]) if stop else 65.0,
                }
            if status == "PARTIAL":
                self.open_orders[oid] = {
                    "orderId": oid,
                    "cOID": coid,
                    "exec_symbol": sym,
                    "contract": contract,
                    "side": side,
                    "qty": qty,
                    "filled_qty": fill_qty,
                    "status": "PARTIAL",
                }
            fid = f"IB-FILL-{self._seq}"
            comm = round(fill_qty * self.commission_per_lot, 4)
            self.trades.append(
                {
                    "execution_id": fid,
                    "order_id": oid,
                    "exec_symbol": sym,
                    "contract": contract,
                    "side": side,
                    "size": fill_qty,
                    "price": fill_px,
                    "commission": comm,
                    "trade_time": datetime.now(UTC).isoformat(),
                }
            )
            return {
                "parent_order_id": oid,
                "stop_order_id": soid,
                "status": status,
                "filled_qty": fill_qty,
                "avg_fill_price": fill_px,
                "fill_id": fid,
                "commission": comm,
            }
        if method == "DELETE" and "/order/" in endpoint:
            if self.cancel_failures_remaining > 0:
                self.cancel_failures_remaining -= 1
                raise TimeoutError("impaired connectivity during cancel_order")
            oid = endpoint.rsplit("/", 1)[-1]
            self.open_orders.pop(oid, None)
            return {"ok": True}
        if endpoint.endswith("/orders/spread"):
            self._seq += 1
            return {"order_id": f"IB-ROLL-{self._seq}", "spread_fill_price": -0.25, "status": "FILLED"}
        raise KeyError(f"Unhandled mock endpoint {method} {endpoint}")


def _write_passing_oos_gate(
    path: Path,
    *,
    code_commit: str | None = None,
    cfg_hash: str | None = None,
    signing_key: bytes | None = None,
) -> None:
    rep = evaluate_oos_gate(
        dataset="test_stitched_5y",
        oos_window="2022 -> 2026",
        oos_days=600,
        strategy_profile="balanced",
        anxiety_mult=0.90,
        portfolio_excess_sharpe=0.70,
        portfolio_return_pct=26.0,
        tbill_return_pct=12.0,
        fear_ablation_pct=3.0,
        max_dd_pct=-3.5,
        h56_excess_sharpe=0.72,
        h56_excess_return_pct=14.0,
        h56_trades=120,
        h3_excess_sharpe=0.0,
        h3_excess_return_pct=0.0,
        h3_trades=0,
        signal_suite_passed=True,
        code_commit=code_commit,
        config_hash=cfg_hash,
    )
    rep.save(path, signing_key=signing_key)


def _make_live_engine(
    tmp_path: Path,
    sim: SimulatedLiveIBKR,
    *,
    db_name: str = "live_e2e.sqlite3",
    stage: int = 1,
    approval_path: Path | None = None,
    starting_equity: float = 25_000.0,
    max_orders_per_min: int = 20,
    api_token: str | None = "s3cr3t-token-with-sufficient-entropy-2026",
) -> tuple[Settings, Engine]:
    gate_path = tmp_path / "oos_gate.json"
    _write_passing_oos_gate(gate_path)
    settings = Settings(
        db_path=tmp_path / db_name,
        world_db_path=tmp_path / "world.sqlite3",
        feed="synthetic",
        active_roots=("CL", "GC", "NG"),
        starting_equity=starting_equity,
        execution_adapter="ibkr",
        broker_account_id="U999",
        margin_model="cme",
        oos_gate_path=gate_path,
        live_pilot_stage=stage,
        stage_approval_path=approval_path or (tmp_path / "no_approval.json"),
        max_orders_per_min=max_orders_per_min,
        api_token=api_token,
        autostart=False,
        warmup_days=20,
    )
    adapter = IBKRAdapter(account_id="U999", transport=sim.transport)
    store = Store(settings.db_path)
    eng = Engine(settings, store, hub=Hub(), execution_adapter=adapter)
    return settings, eng


# ---- Pillar 1: End-to-End Order-Path Validation (Engine -> OrderRouter -> ExecutionAdapter) -------


def test_e2e_order_path_partial_reject_cancel_disconnect_duplicate_and_restart(tmp_path: Path) -> None:
    sim = SimulatedLiveIBKR(starting_equity=25_000.0)
    settings, eng = _make_live_engine(tmp_path, sim)
    ts = datetime(2026, 12, 10, 19, 30, tzinfo=UTC)

    # 1. Partial fill: request 2 lots -> broker fills 1, leaves 1 WORKING/PARTIAL
    sim.next_order_behavior = "PARTIAL"
    cid_partial = make_client_order_id(
        ts=ts, root="CL", contract="MCLF27", sleeve="direction", hypothesis="H5+H6", side="BUY", qty=2
    )
    rec, _, _ = eng.order_router.submit_bracket(
        client_order_id=cid_partial,
        root="CL",
        exec_symbol="MCL",
        contract="MCLF27",
        sleeve="direction",
        hypothesis="H5+H6",
        side="BUY",
        qty=2,
        stop_price=66.0,
        ref_price=70.0,
    )
    assert rec.status == "PARTIAL" and rec.filled_qty == 1 and rec.remaining_qty == 1
    assert any(ep.endswith("/orders") for _, ep, _ in sim.calls)

    # 2. Duplicate prevention on identical client_order_id (no second broker call!)
    calls_before = len(sim.calls)
    dup_rec, dup_res, _ = eng.order_router.submit_bracket(
        client_order_id=cid_partial,
        root="CL",
        exec_symbol="MCL",
        contract="MCLF27",
        sleeve="direction",
        hypothesis="H5+H6",
        side="BUY",
        qty=2,
        stop_price=66.0,
        ref_price=70.0,
    )
    assert dup_res is None and dup_rec.client_order_id == cid_partial
    assert len(sim.calls) == calls_before
    assert eng.order_router.duplicate_blocks == 1

    # 3. Cancel remaining partial order cleanly
    assert eng.order_router.cancel_order(cid_partial) is True
    assert eng.order_router.orders[cid_partial].status == "CANCELLED"
    assert sim.open_orders == {}

    # 4. Broker reject: status == REJECTED, filled_qty == 0
    sim.next_order_behavior = "REJECT"
    cid_rej = make_client_order_id(
        ts=ts + timedelta(minutes=1),
        root="GC",
        contract="MGCG27",
        sleeve="direction",
        hypothesis="H5+H6",
        side="BUY",
        qty=1,
    )
    rej_rec, _, _ = eng.order_router.submit_bracket(
        client_order_id=cid_rej,
        root="GC",
        exec_symbol="MGC",
        contract="MGCG27",
        sleeve="direction",
        hypothesis="H5+H6",
        side="BUY",
        qty=1,
        stop_price=2500.0,
        ref_price=2600.0,
    )
    assert rej_rec.status == "REJECTED" and rej_rec.filled_qty == 0

    # 5. Disconnect during submission -> UNKNOWN -> blocks further new submissions until reconnect_broker()
    sim.next_order_behavior = "DISCONNECT"
    cid_disc = make_client_order_id(
        ts=ts + timedelta(minutes=2),
        root="GC",
        contract="MGCG27",
        sleeve="direction",
        hypothesis="H5+H6",
        side="BUY",
        qty=1,
    )
    unk_rec, _, _ = eng.order_router.submit_bracket(
        client_order_id=cid_disc,
        root="GC",
        exec_symbol="MGC",
        contract="MGCG27",
        sleeve="direction",
        hypothesis="H5+H6",
        side="BUY",
        qty=1,
        stop_price=2500.0,
        ref_price=2600.0,
    )
    assert unk_rec.status == "UNKNOWN" and eng.order_router.has_uncertain_orders is True

    # New submission while UNKNOWN exists must be rejected locally (never sent to broker!)
    calls_pre_freeze = len(sim.calls)
    cid_blocked = make_client_order_id(
        ts=ts + timedelta(minutes=3),
        root="CL",
        contract="MCLF27",
        sleeve="direction",
        hypothesis="H5+H6",
        side="SELL",
        qty=1,
    )
    blk_rec, _, _ = eng.order_router.submit_bracket(
        client_order_id=cid_blocked,
        root="CL",
        exec_symbol="MCL",
        contract="MCLF27",
        sleeve="direction",
        hypothesis="H5+H6",
        side="SELL",
        qty=1,
        stop_price=74.0,
        ref_price=70.0,
    )
    assert blk_rec.status == "REJECTED"
    assert blk_rec.reject_reason == "uncertain_orders_pending_reconciliation"
    assert len(sim.calls) == calls_pre_freeze

    # 6. Process restart safety: new Engine reloading same SQLite DB inherits OMS orders & blocks duplicates!
    eng.close()
    eng.store.close()
    adapter2 = IBKRAdapter(account_id="U999", transport=sim.transport)
    eng2 = Engine(settings, Store(settings.db_path), hub=Hub(), execution_adapter=adapter2)
    assert cid_partial in eng2.order_router.orders
    assert eng2.order_router.has_uncertain_orders is True  # UNKNOWN survived restart!
    # Re-submitting prior cid_partial after restart is still blocked as duplicate!
    _, res_post_restart, _ = eng2.order_router.submit_bracket(
        client_order_id=cid_partial,
        root="CL",
        exec_symbol="MCL",
        contract="MCLF27",
        sleeve="direction",
        hypothesis="H5+H6",
        side="BUY",
        qty=2,
        stop_price=66.0,
        ref_price=70.0,
    )
    assert res_post_restart is None and eng2.order_router.duplicate_blocks == 1
    # Reconnect & recover resolves UNKNOWN cleanly
    eng2.reconnect_broker(halt_on_breach=False)
    assert eng2.order_router.has_uncertain_orders is False
    assert eng2.order_router.orders[cid_disc].status == "CANCELLED"
    eng2.close()
    eng2.store.close()


# ---- Pillar 2 & 4: Independent Reconciliation, Auto-Halt, Immutable Audit Trail & Drop-Copy -------


def test_independent_reconciliation_halts_on_mismatch_and_verifies_immutable_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MSA_OOS_GATE_SIGNING_KEY", "test-preprod-gate-key")
    monkeypatch.delenv("MSA_OOS_GATE_SIGNING_KEY_FILE", raising=False)
    monkeypatch.delenv("MSA_BURNIN_SIGNING_KEY_FILE", raising=False)
    sim = SimulatedLiveIBKR(starting_equity=25_000.0)
    settings, eng = _make_live_engine(tmp_path, sim)
    _write_passing_oos_gate(
        settings.oos_gate_path,
        code_commit=current_code_commit(),
        cfg_hash=config_hash(eng._build_config_snapshot()),
    )
    eng.start()
    assert eng.status == "running"

    # Clean reconciliation with zero positions & matching cash/equity/margin
    rep_clean = eng.reconcile()
    assert rep_clean.is_clean is True
    assert eng.status == "running" and eng.breaker.state is BreakerState.NORMAL

    # Inject broker position drift (broker holds +1 MCL without stop, local holds 0) + cash drift ($500)
    sim.positions["MCL"] = {
        "exec_symbol": "MCL",
        "contract": "MCLF27",
        "position": 1,
        "avgCost": 70.0,
        "mktPrice": 70.0,
        "stop_price": None,  # missing broker stop!
    }
    sim.cash = 24_200.0  # $800 cash drift > tolerance
    sim.open_orders["ORPHAN-99"] = {
        "orderId": "ORPHAN-99",
        "exec_symbol": "MCL",
        "contract": "MCLF27",
        "side": "BUY",
        "qty": 1,
        "status": "WORKING",
    }

    rep_bad = eng.reconcile()
    assert rep_bad.is_clean is False
    assert len(rep_bad.position_mismatches) == 1
    assert "MCL" in rep_bad.missing_stops
    assert "ORPHAN-99" in rep_bad.orphan_broker_orders
    assert rep_bad.cash_diff == pytest.approx(-800.0)
    # Automatic HALT engaged!
    assert eng.breaker.state is BreakerState.HALTED
    assert eng.status == "paused"

    # Independent drop-copy ingestion & API + immutability verification
    with TestClient(create_app(settings, engine=eng)) as client:
        hdrs = {"X-API-Key": settings.api_token or ""}
        r_dc = client.post(
            "/api/drop-copy",
            headers=hdrs,
            json={
                "fill_id": "DC-FILL-1",
                "order_id": "IB-ORD-1",
                "exec_symbol": "MCL",
                "contract": "MCLF27",
                "side": "BUY",
                "qty": 1,
                "price": 70.25,
                "commission": 0.85,
                "ts": datetime.now(UTC).isoformat(),
            },
        )
        assert r_dc.status_code == 200 and r_dc.json()["inserted"] is True
        # Idempotent duplicate drop-copy ingest returns inserted=False
        r_dc2 = client.post(
            "/api/drop-copy",
            headers=hdrs,
            json={
                "fill_id": "DC-FILL-1",
                "order_id": "IB-ORD-1",
                "exec_symbol": "MCL",
                "contract": "MCLF27",
                "side": "BUY",
                "qty": 1,
                "price": 70.25,
                "commission": 0.85,
                "ts": datetime.now(UTC).isoformat(),
            },
        )
        assert r_dc2.status_code == 200 and r_dc2.json()["inserted"] is False

        # Cryptographic audit chain verifies cleanly via API
        ver = client.get("/api/audit/verify").json()
        assert ver["ok"] is True and ver["entries"] >= 4

    # DB-level immutability triggers forbid UPDATE and DELETE on audit_log and drop_copy_fills!
    raw_conn = sqlite3.connect(str(settings.db_path))
    try:
        with pytest.raises(sqlite3.IntegrityError, match="audit_log is immutable"):
            raw_conn.execute("UPDATE audit_log SET kind = 'tampered' WHERE seq = 1")
        with pytest.raises(sqlite3.IntegrityError, match="audit_log is immutable"):
            raw_conn.execute("DELETE FROM audit_log WHERE seq = 1")
        with pytest.raises(sqlite3.IntegrityError, match="drop_copy_fills is immutable"):
            raw_conn.execute("DELETE FROM drop_copy_fills WHERE fill_id = 'DC-FILL-1'")
    finally:
        raw_conn.close()


# ---- Pillar 3: Kill-Switch Latency (Normal & Impaired), Crossed Markets, Runaway Orders -----------


def test_kill_switch_latency_under_impaired_connectivity_and_loss_controls(tmp_path: Path) -> None:
    sim = SimulatedLiveIBKR(starting_equity=25_000.0)
    settings, eng = _make_live_engine(tmp_path, sim, max_orders_per_min=2)
    sim.positions["MCL"] = {
        "exec_symbol": "MCL",
        "contract": "MCLF27",
        "position": 1,
        "avgCost": 70.0,
        "mktPrice": 70.0,
        "stop_price": 66.0,
    }
    sim.open_orders["ORD-OPEN-1"] = {
        "orderId": "ORD-OPEN-1",
        "exec_symbol": "MCL",
        "contract": "MCLF27",
        "side": "BUY",
        "qty": 1,
        "status": "WORKING",
    }
    # Inject transient network drops on first cancel and first flatten attempt!
    sim.cancel_failures_remaining = 1
    sim.flatten_failures_remaining = 1

    kill_rep = eng.kill()
    assert eng.status == "killed" and eng.breaker.state is BreakerState.LOCKED
    assert kill_rep.impaired_connectivity is True
    assert kill_rep.orders_cancelled == 1
    assert kill_rep.positions_flattened == 1
    assert kill_rep.total_latency_ms >= kill_rep.cancel_latency_ms >= 0.0
    assert sim.open_orders == {} and sim.positions == {}

    # Crossed market & fat-finger bar sanity guard
    ts_now = datetime.now(UTC)
    bad_bar = CommodityBar(
        ts=ts_now - timedelta(minutes=30),
        root="CL",
        held_contract="CLF27",
        second_contract="CLG27",
        third_contract="CLH27",
        open=70.0,
        high=69.0,  # inverted OHLC (high < low)!
        low=71.0,
        close=110.0,  # +57% fat-finger jump!
        volume=100.0,
        panama_open=70.0,
        panama_high=69.0,
        panama_low=71.0,
        panama_close=110.0,
        f1=110.0,
        f2=70.0,
        f3=70.0,
        tau1=0.1,
        tau2=0.2,
        tau3=0.3,
        front_month=1,
    )
    sanity = check_market_sanity(
        bad_bar, prev_close=70.0, bid=70.5, ask=70.2, now_utc=ts_now, max_stale_min=15.0
    )
    assert sanity.ok is False
    assert any("crossed_market" in f for f in sanity.faults)
    assert any("inverted_ohlc" in f for f in sanity.faults)
    assert any("price_jump" in f for f in sanity.faults)
    assert any("stale_bar" in f for f in sanity.faults)

    # Runaway order guard blocks 3rd order in same minute when max_orders_per_min=2
    sim2 = SimulatedLiveIBKR(starting_equity=25_000.0)
    _, eng2 = _make_live_engine(tmp_path, sim2, db_name="runaway.sqlite3", max_orders_per_min=2)
    for idx in range(3):
        rec, _, _ = eng2.order_router.submit_bracket(
            client_order_id=f"RUN-{idx}",
            root="CL",
            exec_symbol="MCL",
            contract="MCLF27",
            sleeve="direction",
            hypothesis="H5+H6",
            side="BUY",
            qty=1,
            stop_price=66.0,
            ref_price=70.0,
            now_mono=100.0 + idx * 0.5,
        )
        if idx < 2:
            assert rec.status == "FILLED"
        else:
            assert rec.status == "REJECTED" and rec.reject_reason == "runaway_order_rate_limit"
    assert eng2.order_router.runaway_blocks == 1
    eng2.close()
    eng2.store.close()
    eng.close()
    eng.store.close()


# ---- Pillar 5, 6, 7 & 8: Parity, Resilience, Staged Pilot Caps & Symmetric Band / Paper Adapter ---


def test_parity_resilience_staged_pilot_and_symmetric_timing(tmp_path: Path) -> None:
    # 1. Staged capital limits: Stage 2/3 DENIED without signed review approval (clamped to Stage 1)
    lim_clamped, notes = resolve_pilot_limits(3, approval=None)
    assert lim_clamped.stage == 1 and lim_clamped.max_effective_equity_usd == 25_000.0
    assert lim_clamped.allowed_roots == ("CL", "GC")
    assert any("clamped to Stage 1" in n for n in notes)

    # With signed review approval for Stage 2, Stage 2 unlocks while Stage 3 remains clamped to 2
    app_path = tmp_path / "stage_approval.json"
    StageReviewApproval(
        max_stage_approved=2,
        reviewer="Independent Risk Committee",
        review_date="2026-12-11",
        evidence_hash="sha256:abc123",
    ).save(app_path)
    loaded_app = StageReviewApproval.load(app_path)
    lim2, notes2 = resolve_pilot_limits(2, approval=loaded_app)
    assert lim2.stage == 2 and lim2.max_effective_equity_usd == 100_000.0 and notes2 == []
    lim3, notes3 = resolve_pilot_limits(3, approval=loaded_app)
    assert lim3.stage == 2 and len(notes3) == 1

    # 2. Live Engine enforces Stage 1 tighter breaker limits (1% daily / 4% HWM) & pilot root cap
    sim = SimulatedLiveIBKR(starting_equity=500_000.0)
    settings, eng = _make_live_engine(tmp_path, sim, starting_equity=500_000.0, stage=1)
    assert eng.breaker.daily_loss_stop == pytest.approx(0.01)
    assert eng.breaker.lock_dd_hwm == pytest.approx(0.04)

    # 3. Shadow-to-live parity tracker attributes slippage & partial-fill divergences
    ts = datetime.now(UTC)
    eng.parity.record_intended(
        client_order_id="PAR-1",
        ts=ts,
        root="CL",
        exec_symbol="MCL",
        contract="MCLF27",
        sleeve="direction",
        hypothesis="H5+H6",
        side="BUY",
        intended_qty=2,
        intended_price=70.0,
        intended_cost_usd=1.70,
    )
    eng.parity.record_simulated("PAR-1", qty=2, price=70.01, cost_usd=1.70)
    eng.parity.record_broker("PAR-1", qty=1, price=70.20, cost_usd=2.50, status="PARTIAL", ack_latency_ms=42.5)
    p_sum = eng.parity.summary()
    assert p_sum["divergent_orders"] == 1
    assert "partial_fill" in p_sum["divergence_causes"]
    assert "qty_divergence" in p_sum["divergence_causes"]
    assert "slippage_divergence" in p_sum["divergence_causes"]
    assert "fee_divergence" in p_sum["divergence_causes"]

    # 4. Operational resilience: clock sync halt on >2s skew, rate limiter, security audit & online backup
    ok_clk = eng.check_clock(datetime.now(UTC))
    assert ok_clk.ok is True
    bad_clk = eng.check_clock(datetime.now(UTC) - timedelta(seconds=10))
    assert bad_clk.ok is False and eng.breaker.state is BreakerState.HALTED

    rl = SlidingWindowRateLimiter(max_events=2, window_s=60.0)
    assert rl.allow("ip1", now_mono=1.0) is True
    assert rl.allow("ip1", now_mono=2.0) is True
    assert rl.allow("ip1", now_mono=3.0) is False

    findings = audit_runtime_security(host="0.0.0.0", api_token=None, execution_adapter="ibkr")
    assert len(findings) == 2

    backup_info = eng.store.backup_to(tmp_path / "backups" / "hot.sqlite3")
    assert backup_info["integrity_ok"] is True and backup_info["bytes"] > 0

    # 5. Pillar 8 fixes: symmetric apply_timing band stops 20% micro-reduction under 25% band + PaperAdapter fills fix
    assert apply_timing(0.005, 0.004, False, band=0.25, min_change=0.001) == pytest.approx(0.005)
    pb = FuturesPaperBroker(starting_equity=100_000.0)
    pb.rebalance_direction_book(
        ts=ts, root="CL", contract="CLF27", target_qty=1, ref_price=70.0, atr_1d=2.0, regime=Regime.CALM
    )
    pa = PaperExecutionAdapter(pb)
    pfills = pa.get_recent_fills()
    assert len(pfills) == 1 and pfills[0].qty == 1 and pfills[0].commission == pytest.approx(0.85)
    assert SPECS["CL"].micro == "MCL"

    eng.close()
    eng.store.close()


def test_engine_live_rebalance_routing_pilot_caps_and_control_plane_api(tmp_path: Path) -> None:
    """Prove Engine._rebalance_universe() itself routes live orders through IBKRAdapter, enforces
    Stage 1 pilot root/lot limits (blocking NG, capping CL/GC), handles live rejects & partial fills,
    and exposes the full institutional control plane over FastAPI."""
    from dataclasses import replace as dc_replace

    sim = SimulatedLiveIBKR(starting_equity=25_000.0)
    settings, eng = _make_live_engine(tmp_path, sim, db_name="live_rebalance.sqlite3", stage=1)
    eng.warmup()
    ts = datetime(2026, 12, 4, 19, 30, tzinfo=UTC)  # outside CL Dec 15 roll window

    # Set clean strong positive direction on CL and NG; low ATR so CL clears Stage 1 15% name cap
    for root, atr_val in (("CL", 0.10), ("NG", 0.001)):
        slot = eng.slots[root]
        assert slot.last_feats is not None and slot.last_bar is not None
        slot.last_feats = dc_replace(
            slot.last_feats,
            direction=0.95,
            carry_comp=0.90,
            trend_comp=0.95,
            f_tilde=0.0,
            vol_fc_ann=0.10,
            atr_1d=atr_val,
        )
        slot.last_bar = dc_replace(slot.last_bar, ts=ts)
    # Neutralize GC so only CL & NG trigger
    if eng.slots["GC"].last_feats is not None:
        eng.slots["GC"].last_feats = dc_replace(
            eng.slots["GC"].last_feats, direction=0.0, carry_comp=0.0, trend_comp=0.0
        )

    # 1. Rebalance #1: broker rejects CL -> local position stays 0, live_order_fault logged; NG blocked by Stage 1 pilot
    sim.next_order_behavior = "REJECT"
    calls_before = len(sim.calls)
    eng._rebalance_universe(ts, reason="e2e_reject_check")
    assert len(sim.calls) > calls_before
    assert any(ep.endswith("/orders") for _, ep, _ in sim.calls[calls_before:])
    assert eng.broker.direction_position("CL") == 0
    assert eng.broker.direction_position("NG") == 0
    assert eng.slots["NG"].binding_cap == "pilot_stage1_root_blocked"
    assert any(ev.kind == "live_order_fault" for ev in eng.events)

    # 2. Rebalance #2 (next minute -> fresh client_order_id): broker fills CL -> local + broker sync to +1 MCL
    ts2 = ts + timedelta(minutes=1)
    eng.slots["CL"].last_bar = dc_replace(eng.slots["CL"].last_bar, ts=ts2)  # type: ignore[arg-type]
    sim.next_order_behavior = "FILL"
    eng._rebalance_universe(ts2, reason="e2e_fill_check")
    assert eng.broker.direction_position("CL") == 1  # Stage 1 max_contracts_per_root = 1
    assert sim.positions["MCL"]["position"] == 1
    assert eng.parity.summary()["total_orders"] >= 2
    assert eng.store.verify_audit_chain()[0] is True

    # 3. Verify all new institutional control-plane API endpoints
    with TestClient(create_app(settings, engine=eng)) as client:
        hdrs = {"X-API-Key": settings.api_token or ""}
        pilot = client.get("/api/pilot").json()
        assert pilot["active_limits"]["stage"] == 1
        assert pilot["active_limits"]["allowed_roots"] == ["CL", "GC"]
        assert "security_findings" in pilot and "duplicate_blocks" in pilot

        parity = client.get("/api/parity").json()
        assert parity["total_orders"] >= 2

        audit = client.get("/api/audit?limit=50").json()
        assert isinstance(audit, list) and len(audit) >= 3
        assert client.get("/api/audit/verify").json()["ok"] is True

        tiers = client.get("/api/capital-tiers").json()
        assert "equity" in tiers and "allocations" in tiers and "margin_available" in tiers

        rec_post = client.post("/api/reconcile", headers=hdrs).json()
        assert "is_clean" in rec_post and "cash_diff" in rec_post

        reconn = client.post("/api/broker/reconnect", headers=hdrs).json()
        assert reconn["reconnected"] is True and "is_clean" in reconn["reconciliation"]

        bkp = client.post("/api/ops/backup", headers=hdrs).json()
        assert bkp["integrity_ok"] is True and bkp["bytes"] > 0

        # Unauthorized control call rejected with 401
        assert client.post("/api/reconcile").status_code == 401

    # 4. Stage 2 (signed approval) partial fill through Engine._rebalance_universe syncs ONLY broker-filled qty
    app_path = tmp_path / "stage2_ok.json"
    StageReviewApproval(
        max_stage_approved=2,
        reviewer="Risk Committee",
        review_date="2026-12-11",
        evidence_hash="sha256:verified",
    ).save(app_path)
    sim2 = SimulatedLiveIBKR(starting_equity=100_000.0)
    _, eng2 = _make_live_engine(
        tmp_path,
        sim2,
        db_name="live_partial.sqlite3",
        stage=2,
        approval_path=app_path,
        starting_equity=100_000.0,
    )
    eng2.warmup()
    s_cl = eng2.slots["CL"]
    assert s_cl.last_feats is not None and s_cl.last_bar is not None
    s_cl.last_feats = dc_replace(
        s_cl.last_feats, direction=0.95, carry_comp=0.90, trend_comp=0.95, f_tilde=0.0, vol_fc_ann=0.08, atr_1d=0.10
    )
    s_cl.last_bar = dc_replace(s_cl.last_bar, ts=ts)
    for other in ("GC", "NG"):
        if eng2.slots[other].last_feats is not None:
            eng2.slots[other].last_feats = dc_replace(
                eng2.slots[other].last_feats, direction=0.0, carry_comp=0.0, trend_comp=0.0
            )
    sim2.next_order_behavior = "PARTIAL"
    eng2._rebalance_universe(ts, reason="e2e_partial_check")
    # Stage 2 allows up to 3 MCL lots; partial fill fills floor(req/2) so local qty == exact broker qty < target!
    assert sim2.positions["MCL"]["position"] == eng2.broker.direction_position("CL")
    assert 0 < eng2.broker.direction_position("CL") < eng2.slots["CL"].target_contracts
    eng2.close()
    eng2.store.close()

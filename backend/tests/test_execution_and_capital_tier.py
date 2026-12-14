"""Tests for pluggable execution adapters and the live-mode capital-tier optimizer."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from macrosentiment.broker.execution_adapter import (
    BracketOrderRequest,
    CalendarSpreadRollRequest,
    IBKRAdapter,
    PaperExecutionAdapter,
    create_execution_adapter,
)
from macrosentiment.broker.futures_paper import FuturesPaperBroker
from macrosentiment.config import Settings
from macrosentiment.core.capital_tier import (
    RootCandidate,
    exact_min_equity_for_one_lot,
    optimize_capital_tiers,
)
from macrosentiment.engine import Engine
from macrosentiment.store import Store


def _mock_transport(responses: dict[tuple[str, str], dict]):
    calls: list[tuple[str, str, dict]] = []

    def _fn(method: str, endpoint: str, payload: dict) -> dict:
        calls.append((method, endpoint, payload))
        return responses[(method, endpoint)]

    return _fn, calls


@pytest.mark.parametrize("adapter_name", ["ibkr", "tradovate", "rithmic"])
def test_live_adapters_bracket_roll_and_reconcile(adapter_name: str) -> None:
    now = datetime.now(UTC).isoformat()
    if adapter_name == "ibkr":
        responses = {
            ("POST", "/iserver/auth/status"): {"authenticated": True},
            ("POST", "/iserver/account/U123/orders"): {
                "parent_order_id": "P1",
                "stop_order_id": "S1",
                "target_order_id": "T1",
                "status": "WORKING",
                "filled_qty": 1,
                "avg_fill_price": 70.5,
            },
            ("POST", "/iserver/account/U123/order/S1"): {"ok": True},
            ("GET", "/portfolio/U123/summary"): {
                "netliquidation": 50000.0,
                "initmarginreq": 2500.0,
                "maintmarginreq": 2000.0,
                "excessliquidity": 47500.0,
                "totalcashvalue": 47500.0,
            },
            ("GET", "/portfolio/U123/positions/0"): {
                "positions": [
                    {
                        "exec_symbol": "MCL",
                        "contract": "MCLZ26",
                        "position": 1,
                        "avgCost": 70.5,
                        "mktPrice": 71.0,
                        "stop_order_id": "S1",
                        "stop_price": 68.0,
                    }
                ]
            },
            ("GET", "/iserver/account/trades"): {
                "trades": [
                    {
                        "execution_id": "F1",
                        "order_id": "P1",
                        "exec_symbol": "MCL",
                        "contract": "MCLZ26",
                        "side": "BUY",
                        "size": 1,
                        "price": 70.5,
                        "commission": 0.85,
                        "trade_time": now,
                    }
                ]
            },
        }
    elif adapter_name == "tradovate":
        responses = {
            ("POST", "/auth/accesstokenrequest"): {"accessToken": "tok"},
            ("POST", "/orderStrategy/startorderstrategy"): {
                "parent_order_id": "P1",
                "stop_order_id": "S1",
                "target_order_id": "T1",
                "status": "WORKING",
                "filled_qty": 1,
                "avg_fill_price": 70.5,
            },
            ("POST", "/order/modifyorder"): {"ok": True},
            ("POST", "/order/placespread"): {
                "order_id": "R1",
                "spread_fill_price": -0.35,
                "status": "FILLED",
            },
            ("POST", "/cashBalance/getcashbalancesnapshot"): {
                "netLiq": 50000.0,
                "initialMargin": 2500.0,
                "maintenanceMargin": 2000.0,
                "availableMargin": 47500.0,
                "cashBalance": 47500.0,
            },
            ("GET", "/position/list"): {
                "positions": [
                    {
                        "exec_symbol": "MCL",
                        "contract": "MCLZ26",
                        "netPos": 1,
                        "netPrice": 70.5,
                        "markPrice": 71.0,
                        "stop_order_id": "S1",
                        "stop_price": 68.0,
                    }
                ]
            },
            ("GET", "/fill/list"): {
                "fills": [
                    {
                        "id": "F1",
                        "orderId": "P1",
                        "exec_symbol": "MCL",
                        "contract": "MCLZ26",
                        "action": "Buy",
                        "qty": 1,
                        "price": 70.5,
                        "commission": 0.85,
                        "timestamp": now,
                    }
                ]
            },
        }
    else:
        responses = {
            ("POST", "/rprotocol/login"): {"ok": True},
            ("POST", "/rprotocol/bracket_order"): {
                "parent_order_id": "P1",
                "stop_order_id": "S1",
                "target_order_id": "T1",
                "status": "WORKING",
                "filled_qty": 1,
                "avg_fill_price": 70.5,
            },
            ("POST", "/rprotocol/modify_order"): {"ok": True},
            ("POST", "/rprotocol/spread_order"): {
                "order_id": "R1",
                "spread_fill_price": -0.35,
                "status": "FILLED",
            },
            ("GET", "/rprotocol/account_rms"): {
                "account_balance": 50000.0,
                "margin_used": 2500.0,
                "maintenance_margin": 2000.0,
                "excess_margin": 47500.0,
            },
            ("GET", "/rprotocol/positions"): {
                "positions": [
                    {
                        "exec_symbol": "MCL",
                        "contract": "MCLZ26",
                        "net_qty": 1,
                        "avg_fill_price": 70.5,
                        "mark_price": 71.0,
                        "stop_order_id": "S1",
                        "stop_price": 68.0,
                    }
                ]
            },
            ("GET", "/rprotocol/fills"): {
                "fills": [
                    {
                        "fill_id": "F1",
                        "order_id": "P1",
                        "exec_symbol": "MCL",
                        "contract": "MCLZ26",
                        "side": "BUY",
                        "qty": 1,
                        "price": 70.5,
                        "commission": 0.85,
                        "timestamp": now,
                    }
                ]
            },
        }

    transport, calls = _mock_transport(responses)
    adapter = create_execution_adapter(adapter_name, account_id="U123", transport=transport)
    adapter.connect()

    bracket = adapter.place_bracket_order(
        BracketOrderRequest(
            root="CL",
            exec_symbol="MCL",
            contract="MCLZ26",
            side="BUY",
            qty=1,
            stop_price=68.0,
            target_price=75.0,
        )
    )
    assert bracket.parent_order_id == "P1"
    assert bracket.stop_order_id == "S1"
    assert adapter.modify_stop("S1", 69.0) is True

    roll = adapter.execute_calendar_spread_roll(
        CalendarSpreadRollRequest(
            root="CL",
            exec_symbol="MCL",
            from_contract="MCLZ26",
            to_contract="MCLF27",
            qty=1,
        )
    )
    if adapter_name == "ibkr":
        # Client Portal has no /orders/spread endpoint: the roll is two standard single-leg /orders calls.
        assert roll.roll_order_id == "P1->P1"
        order_posts = [c for c in calls if c[1] == "/iserver/account/U123/orders"]
        assert all(not c[1].endswith("/orders/spread") for c in calls)
        assert len(order_posts) >= 3  # bracket + front close + back open
        assert order_posts[-2][2]["orders"][0].get("reduceOnly") is True
        assert order_posts[-2][2]["orders"][0]["contract"] == "MCLZ26"
        assert order_posts[-1][2]["orders"][0]["contract"] == "MCLF27"
    else:
        assert roll.roll_order_id == "R1"
    assert roll.status == "FILLED"

    report = adapter.reconcile(
        local_positions={"p1": {"exec_symbol": "MCL", "qty": 1}},
        local_equity=50000.0,
        local_margin_used=2500.0,
        known_fill_ids={"F1"},
    )
    assert report.is_clean is True
    assert report.equity_diff == 0.0
    assert report.margin_diff == 0.0
    assert len(calls) >= 6


def test_paper_execution_adapter_and_live_disables_fractional(tmp_path) -> None:
    broker = FuturesPaperBroker(starting_equity=25_000.0)
    paper = PaperExecutionAdapter(broker)
    assert paper.is_live is False
    acct = paper.get_account_state()
    assert acct.equity == 25_000.0

    # In live mode, fractional sizing MUST be disabled (lot_step = None)
    live_settings = Settings(
        db_path=tmp_path / "test.sqlite3",
        world_db_path=tmp_path / "world.sqlite3",
        execution_adapter="ibkr",
        broker_account_id="U123",
        fractional=True,
        lot_step=0.001,
    )
    engine = Engine(live_settings, store=Store(tmp_path / "test.sqlite3"))
    try:
        assert engine.execution_adapter.is_live is True
        assert isinstance(engine.execution_adapter, IBKRAdapter)
        assert engine.lot_step is None
    finally:
        engine.close()
        engine.store.close()


def test_capital_tier_optimizer_unlocks_and_conviction_priority() -> None:
    # Small micro-like root unlocks at $25k; larger root requires > $50k
    ng = RootCandidate(
        root="NG",
        exec_symbol="MNG",
        direction=0.80,
        conviction=0.80,
        price=3.0,
        point_value=1000.0,
        sigma_target_ann=0.12,
        sigma_fc_ann=0.40,
        n_eff=2.0,
        stop_atr=0.15,
        k_stop=2.0,
        daily_atr=0.15,
        risk_frac=0.015,
        margin_per_contract=1200.0,
    )
    gc = RootCandidate(
        root="GC",
        exec_symbol="MGC",
        direction=0.95,
        conviction=0.95,
        price=2600.0,
        point_value=10.0,
        sigma_target_ann=0.12,
        sigma_fc_ann=0.18,
        n_eff=2.0,
        stop_atr=30.0,
        k_stop=2.0,
        daily_atr=30.0,
        risk_frac=0.015,
        margin_per_contract=1500.0,
    )
    zw = RootCandidate(
        root="ZW",
        exec_symbol="ZW",
        direction=0.60,
        conviction=0.60,
        price=600.0,
        point_value=50.0,
        sigma_target_ann=0.12,
        sigma_fc_ann=0.25,
        n_eff=2.0,
        stop_atr=15.0,
        k_stop=2.0,
        daily_atr=15.0,
        risk_frac=0.015,
        margin_per_contract=2200.0,
    )

    min_ng = exact_min_equity_for_one_lot(ng)
    min_gc = exact_min_equity_for_one_lot(gc)
    min_zw = exact_min_equity_for_one_lot(zw)
    assert min_ng is not None and min_ng <= 25_000.0
    assert min_gc is not None and min_gc <= 100_000.0
    assert min_zw is not None and min_zw > 50_000.0

    # Tight margin ($2,800) only allows 1-2 contracts total; highest conviction (GC=0.95, NG=0.80) must win
    plan = optimize_capital_tiers(
        equity=100_000.0,
        margin_available=2_800.0,
        candidates=[zw, ng, gc],
    )
    assert plan.allocations["GC"] >= 1
    assert plan.allocations["NG"] >= 1
    assert plan.allocations["ZW"] == 0
    assert "NG" in plan.tier_unlocks[25_000]

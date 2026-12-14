"""FastAPI application for MacroSentiment Alpha v3.2 Commodities Edition."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.websockets import WebSocketDisconnect

from macrosentiment import __version__
from macrosentiment.api.schemas import (
    ActionResult,
    AlertDeviceRequest,
    AlertTestRequest,
    BarPoint,
    BreakerResetRequest,
    BurnInCloseSessionRequest,
    BurnInPreMarketRequest,
    BurnInReportRequest,
    BurnInResolveHaltRequest,
    BurnInStartRequest,
    CanaryApplyRequest,
    CanaryPromoteRequest,
    CanaryRollbackRequest,
    CommodityToggleRequest,
    ConflictsResponse,
    ConflictView,
    EquityHistory,
    EventView,
    FillView,
    HypothesisToggle,
    NewsItemView,
    OutlookView,
    ProfilePresetRequest,
    ProfileUpdateRequest,
    ProfileWeightsRequest,
    SelectCommodityRequest,
    SleeveRetireRequest,
    SpeedRequest,
    StateSnapshot,
    StrategyBacktestRequest,
    StrategyShadowRequest,
    StrategyValidateRequest,
    TickPoint,
    TradeView,
)
from macrosentiment.config import Settings
from macrosentiment.core.ops_resilience import SlidingWindowRateLimiter
from macrosentiment.core.strategy_spec import (
    StrategyManifest,
    StrategySpecError,
    compile_strategy,
    discover_manifests,
    load_manifest_text,
    strategy_schema_bundle,
)
from macrosentiment.engine import Engine, EngineError, Hub
from macrosentiment.store import Store


class DropCopyFillRequest(BaseModel):
    fill_id: str
    order_id: str
    exec_symbol: str
    contract: str
    side: str
    qty: int
    price: float
    commission: float = 0.0
    ts: str
    source: str = "broker_drop_copy"
    raw: dict[str, Any] = {}


def create_app(settings: Settings | None = None, engine: Engine | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        store = engine.store if engine else Store(settings.db_path)
        eng = engine or Engine(settings, store, hub=Hub())
        app.state.engine = eng
        task = asyncio.create_task(eng.run(), name="engine")
        try:
            yield
        finally:
            eng.stop()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await eng.wait_idle()
            eng.close()
            store.close()

    app = FastAPI(
        title="MacroSentiment Alpha — Commodities Edition",
        version=__version__,
        description="Multi-commodity futures paper-trading & research framework (spec v3.2). Not financial advice.",
        lifespan=lifespan,
    )

    def get_engine(request: Request) -> Engine:
        return request.app.state.engine

    control_limiter = SlidingWindowRateLimiter(max_events=120, window_s=60.0)
    backtest_limiter = SlidingWindowRateLimiter(max_events=10, window_s=60.0)
    _bt_cache: dict[str, Any] = {}

    def require_token(x_api_key: str | None = Header(default=None)) -> None:
        if settings.api_token is None:
            return
        if x_api_key is None or not secrets.compare_digest(x_api_key, settings.api_token):
            raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key")

    def enforce_rate_limit(request: Request) -> None:
        client_key = request.client.host if request.client else "local"
        if not control_limiter.allow(client_key):
            raise HTTPException(status_code=429, detail="Operator control rate limit exceeded")

    @app.exception_handler(EngineError)
    async def _engine_error(_: Request, exc: EngineError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    # ---- Read Endpoints -------------------------------------------------------------------
    @app.get("/health")
    @app.get("/api/health")
    def health(eng: Engine = Depends(get_engine)) -> dict[str, object]:
        return {
            "ok": True,
            "version": __version__,
            "spec": "3.2",
            "status": eng.status,
            "mode": "live" if eng.settings.execution_adapter != "paper" else "paper",
            "feed": eng.settings.feed,
            "active_roots": sorted(eng.active_roots),
        }

    @app.get("/api/state", response_model=StateSnapshot)
    def state(eng: Engine = Depends(get_engine)) -> StateSnapshot:
        return eng.snapshot()

    @app.get("/api/history", response_model=list[BarPoint])
    def history(
        root: str | None = Query(default=None),
        limit: int = Query(default=600, ge=1, le=5000),
        eng: Engine = Depends(get_engine),
    ) -> list[BarPoint]:
        return eng.history_for(root=root, limit=limit)

    @app.get("/api/ticks", response_model=list[TickPoint])
    def ticks(
        root: str | None = Query(default=None),
        limit: int = Query(default=1200, ge=1, le=5000),
        eng: Engine = Depends(get_engine),
    ) -> list[TickPoint]:
        return eng.ticks_for(root=root, limit=limit)

    @app.get("/api/fills", response_model=list[FillView])
    def fills(
        root: str | None = Query(default=None),
        limit: int = Query(default=300, ge=1, le=2000),
        eng: Engine = Depends(get_engine),
    ) -> list[FillView]:
        return eng.fills_for(root=root, limit=limit)

    @app.get("/api/equity", response_model=EquityHistory)
    def equity(
        max_points: int = Query(default=2000, ge=50, le=20000),
        eng: Engine = Depends(get_engine),
    ) -> EquityHistory:
        return eng.equity_history(max_points=max_points)

    @app.get("/api/events", response_model=list[EventView])
    def events(limit: int = Query(default=200, ge=1, le=500), eng: Engine = Depends(get_engine)) -> list[EventView]:
        return list(eng.events)[-limit:]

    @app.get("/api/trades", response_model=list[TradeView])
    def trades(limit: int = Query(default=200, ge=1, le=500), eng: Engine = Depends(get_engine)) -> list[TradeView]:
        return list(eng.trades)[-limit:]

    @app.get("/api/news", response_model=list[NewsItemView])
    def news(limit: int = Query(default=40, ge=1, le=200), eng: Engine = Depends(get_engine)) -> list[NewsItemView]:
        return eng.snapshot().news[:limit]

    # ---- Operator Control Endpoints -------------------------------------------------------
    # ---- GROK World: conflicts, live wire headlines, conflict-channel state, outlook ----
    @app.get("/api/conflicts", response_model=ConflictsResponse)
    def conflicts(eng: Engine = Depends(get_engine)) -> ConflictsResponse:
        return eng.conflicts()

    @app.get("/api/conflicts/{slug}", response_model=ConflictView)
    def conflict(slug: str, eng: Engine = Depends(get_engine)) -> ConflictView:
        res = eng.conflicts(slug=slug)
        if not res.conflicts:
            raise HTTPException(status_code=404, detail=f"Unknown conflict {slug}")
        return res.conflicts[0]

    @app.get("/api/outlook/{root}", response_model=OutlookView)
    def outlook(root: str, eng: Engine = Depends(get_engine)) -> OutlookView:
        view = eng.world.outlook_view(root.upper())
        if view is None:
            raise HTTPException(status_code=404, detail=f"No outlook for {root} yet")
        return view

    @app.get("/api/oos-gate")
    def oos_gate(eng: Engine = Depends(get_engine)) -> dict[str, object]:
        return eng.oos_gate_status()

    @app.get("/api/pilot")
    def pilot_info(eng: Engine = Depends(get_engine)) -> dict[str, object]:
        return eng.pilot_status()

    @app.get("/api/burnin")
    def burnin_info(eng: Engine = Depends(get_engine)) -> dict[str, object]:
        return eng.burnin_status()

    @app.get("/api/reconcile")
    def get_reconciliation(eng: Engine = Depends(get_engine)) -> dict[str, object]:
        rep = eng.order_router.last_reconciliation
        return {
            "has_report": rep is not None,
            "consecutive_failures": eng.order_router.consecutive_reconcile_failures,
            "report": rep.as_dict() if rep is not None else None,
        }

    @app.get("/api/parity")
    def get_parity(
        limit: int = Query(default=50, ge=1, le=500),
        eng: Engine = Depends(get_engine),
    ) -> dict[str, object]:
        return eng.parity.summary(limit=limit)

    @app.get("/api/audit")
    def get_audit(
        limit: int = Query(default=100, ge=1, le=1000),
        kind: str | None = Query(default=None),
        eng: Engine = Depends(get_engine),
    ) -> list[dict[str, object]]:
        return eng.store.recent_audit(limit=limit, kind=kind)

    @app.get("/api/audit/verify")
    def verify_audit(eng: Engine = Depends(get_engine)) -> dict[str, object]:
        ok, count, detail = eng.store.verify_audit_chain()
        return {"ok": ok, "entries": count, "detail": detail}

    @app.get("/api/drop-copy")
    def get_drop_copy(
        limit: int = Query(default=200, ge=1, le=1000),
        eng: Engine = Depends(get_engine),
    ) -> list[dict[str, object]]:
        return eng.store.list_drop_copy_fills(limit=limit)

    @app.get("/api/capital-tiers")
    def get_capital_tiers(eng: Engine = Depends(get_engine)) -> dict[str, object]:
        from dataclasses import asdict as _asdict

        return _asdict(eng.capital_tier_plan())

    @app.get("/api/sentinel")
    def sentinel_info() -> dict[str, object]:
        from macrosentiment.sentinel.__main__ import status as sentinel_status
        from macrosentiment.sentinel.config import SentinelSettings

        return sentinel_status(SentinelSettings.from_env())

    @app.get("/api/alerts/status")
    def alerts_status(eng: Engine = Depends(get_engine)) -> dict[str, object]:
        return eng.alerts.status()

    @app.get("/api/alerts/history")
    def alerts_history(
        limit: int = Query(default=50, ge=1, le=200),
        eng: Engine = Depends(get_engine),
    ) -> list[dict[str, object]]:
        return eng.alerts.history(limit=limit)

    guarded = [Depends(require_token), Depends(enforce_rate_limit)]

    def _confine_data_path(raw: str, eng: Engine) -> Path:
        """Resolve an operator-supplied output path and refuse anything outside the engine data directory."""
        base_dir = Path(eng.settings.db_path).resolve().parent
        cand = Path(raw)
        resolved = (cand if cand.is_absolute() else base_dir / cand).resolve()
        if not resolved.is_relative_to(base_dir):
            raise HTTPException(status_code=400, detail="Output path must reside within the engine data directory")
        return resolved

    @app.post("/api/burnin/start", dependencies=guarded)
    def burnin_start(req: BurnInStartRequest, eng: Engine = Depends(get_engine)) -> dict[str, object]:
        from macrosentiment.core.burnin import BurnInThresholds

        th = BurnInThresholds(
            target_sessions=req.target_sessions,
            min_passed_sessions=req.min_passed_sessions,
            max_excused_sessions=req.max_excused_sessions,
            max_halts=req.max_halts,
            slippage_tolerance_mult=req.slippage_tolerance_mult,
            kill_switch_max_ms=req.kill_switch_max_ms,
            kill_drill_every_n_sessions=req.kill_drill_every_n_sessions,
            ack_latency_p95_max_ms=req.ack_latency_p95_max_ms,
            require_realtime_data=req.require_realtime_data,
            sandbox=req.sandbox,
        )
        try:
            return {"ok": True, **eng.burnin_start(operator=req.operator, thresholds=th)}
        except EngineError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    @app.post("/api/burnin/premarket", dependencies=guarded)
    def burnin_premarket(req: BurnInPreMarketRequest, eng: Engine = Depends(get_engine)) -> dict[str, object]:
        try:
            return eng.burnin_premarket(
                session_date=req.session_date,
                broker_connected=req.broker_connected,
                data_realtime=req.data_realtime,
                feed_age_min=req.feed_age_min,
                clock_skew_ms=req.clock_skew_ms,
            )
        except EngineError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    @app.post("/api/burnin/close-session", dependencies=guarded)
    def burnin_close_session(req: BurnInCloseSessionRequest, eng: Engine = Depends(get_engine)) -> dict[str, object]:
        try:
            return eng.burnin_close_session(
                session_date=req.session_date,
                since_iso=req.since_iso,
                kill_drill_latency_ms=req.kill_drill_latency_ms,
                kill_drill_flat_verified=req.kill_drill_flat_verified,
                excused_reason=req.excused_reason,
                reconciliation_runs=req.reconciliation_runs,
                reconciliation_hard_breaches=req.reconciliation_hard_breaches,
                restart_order_state_losses=req.restart_order_state_losses,
            )
        except EngineError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    @app.post("/api/burnin/resolve-halt", dependencies=guarded)
    def burnin_resolve_halt(req: BurnInResolveHaltRequest, eng: Engine = Depends(get_engine)) -> dict[str, object]:
        try:
            return {"ok": True, **eng.burnin_resolve_halt(root_cause=req.root_cause, fixed_by=req.fixed_by)}
        except EngineError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    @app.post("/api/burnin/report", dependencies=guarded)
    def burnin_report(req: BurnInReportRequest, eng: Engine = Depends(get_engine)) -> dict[str, object]:
        import os

        key_raw = os.environ.get("MSA_BURNIN_SIGNING_KEY")
        key = key_raw.encode("utf-8") if key_raw else None
        out_p = _confine_data_path(req.out_path, eng) if req.out_path else None
        try:
            return eng.burnin_final_report(signer=req.signer, signing_key=key, out_path=out_p)
        except EngineError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    @app.post("/api/reconcile", dependencies=guarded)
    def run_reconciliation(eng: Engine = Depends(get_engine)) -> dict[str, object]:
        rep = eng.reconcile()
        return rep.as_dict()

    @app.post("/api/broker/reconnect", dependencies=guarded)
    def reconnect_broker(eng: Engine = Depends(get_engine)) -> dict[str, object]:
        rep = eng.reconnect_broker()
        return {"reconnected": True, "reconciliation": rep.as_dict()}

    @app.post("/api/drop-copy", dependencies=guarded)
    def ingest_drop_copy(req: DropCopyFillRequest, eng: Engine = Depends(get_engine)) -> dict[str, object]:
        inserted = eng.store.ingest_drop_copy_fill(
            fill_id=req.fill_id,
            order_id=req.order_id,
            exec_symbol=req.exec_symbol,
            contract=req.contract,
            side=req.side,
            qty=req.qty,
            price=req.price,
            commission=req.commission,
            ts=req.ts,
            source=req.source,
            raw=req.raw,
        )
        return {"ok": True, "inserted": inserted, "fill_id": req.fill_id}

    @app.post("/api/ops/backup", dependencies=guarded)
    def backup_store(
        dest: str | None = Query(default=None),
        eng: Engine = Depends(get_engine),
    ) -> dict[str, object]:
        target = _confine_data_path(dest, eng) if dest else Path(eng.settings.db_path).with_suffix(".backup.sqlite3")
        return eng.store.backup_to(target)

    @app.post("/api/alerts/devices", dependencies=guarded)
    def register_alert_device(req: AlertDeviceRequest, eng: Engine = Depends(get_engine)) -> dict[str, object]:
        try:
            dev = eng.alerts.register_device(
                req.device_token,
                bundle_id=req.bundle_id,
                sandbox=req.sandbox,
                device_name=req.device_name,
                enabled_kinds=req.enabled_kinds,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return {"ok": True, "device": dev, "registered_devices": eng.alerts.device_count()}

    @app.delete("/api/alerts/devices/{device_token}", dependencies=guarded)
    def unregister_alert_device(device_token: str, eng: Engine = Depends(get_engine)) -> dict[str, object]:
        removed = eng.alerts.unregister_device(device_token)
        return {"ok": True, "removed": removed, "registered_devices": eng.alerts.device_count()}

    @app.post("/api/alerts/test", dependencies=guarded)
    def test_alerts(req: AlertTestRequest | None = None, eng: Engine = Depends(get_engine)) -> dict[str, object]:
        msg = req.message if req is not None else "End-to-end alert channel test from MacroSentiment α."
        return eng.alerts.send_test(message=msg)

    @app.post("/api/engine/start", response_model=ActionResult, dependencies=guarded)
    def start(eng: Engine = Depends(get_engine)) -> ActionResult:
        eng.start()
        return ActionResult(message="running")

    @app.post("/api/engine/pause", response_model=ActionResult, dependencies=guarded)
    def pause(eng: Engine = Depends(get_engine)) -> ActionResult:
        eng.pause()
        return ActionResult(message="paused")

    @app.post("/api/engine/speed", response_model=ActionResult, dependencies=guarded)
    def speed(req: SpeedRequest, eng: Engine = Depends(get_engine)) -> ActionResult:
        eng.set_speed(req.bar_interval_s)
        return ActionResult(message=f"{req.bar_interval_s:g}s per bar")

    @app.post("/api/engine/flatten", response_model=ActionResult, dependencies=guarded)
    def flatten(eng: Engine = Depends(get_engine)) -> ActionResult:
        n = eng.flatten()
        return ActionResult(message=f"flattened {n} position(s)")

    @app.post("/api/engine/kill", response_model=ActionResult, dependencies=guarded)
    def kill(eng: Engine = Depends(get_engine)) -> ActionResult:
        eng.kill()
        return ActionResult(message="kill switch engaged")

    @app.post("/api/breaker/reset", response_model=ActionResult, dependencies=guarded)
    def reset_breaker(req: BreakerResetRequest, eng: Engine = Depends(get_engine)) -> ActionResult:
        eng.reset_breaker(note=req.note, reviewer=req.reviewer)
        return ActionResult(message="breaker reset to probation")

    @app.post("/api/hypotheses/{hid}", response_model=ActionResult, dependencies=guarded)
    def toggle_hypothesis(hid: str, req: HypothesisToggle, eng: Engine = Depends(get_engine)) -> ActionResult:
        try:
            eng.set_hypothesis(hid, req.enabled)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown hypothesis {hid}") from None
        if eng.live_config_locked:
            sid = eng._last_routed_sleeve_id
            return ActionResult(
                message=f"live run locked: routed {hid} toggle into isolated shadow sleeve {sid}",
                routed_to_shadow=True,
                sleeve_id=sid,
                live_locked=True,
            )
        return ActionResult(message=f"{hid} {'enabled' if req.enabled else 'disabled'}")

    @app.post("/api/commodities/select", response_model=ActionResult, dependencies=guarded)
    def select_commodity(req: SelectCommodityRequest, eng: Engine = Depends(get_engine)) -> ActionResult:
        try:
            eng.select_commodity(req.root)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown commodity {req.root}") from None
        return ActionResult(message=f"selected {req.root.upper()}")

    @app.post("/api/commodities/{root}", response_model=ActionResult, dependencies=guarded)
    def toggle_commodity(root: str, req: CommodityToggleRequest, eng: Engine = Depends(get_engine)) -> ActionResult:
        try:
            eng.set_commodity_active(root, req.active)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown commodity {root}") from None
        return ActionResult(message=f"{root.upper()} {'active' if req.active else 'watch-only'}")

    # ---- Strategy-profile sliders ----------------------------------------------------------
    @app.post("/api/profile", response_model=ActionResult, dependencies=guarded)
    def update_profile(req: ProfileUpdateRequest, eng: Engine = Depends(get_engine)) -> ActionResult:
        updates = req.model_dump(exclude_unset=True)
        eng.update_profile(updates)
        parts = ", ".join(f"{k}={'off' if v is None else format(v, 'g')}" for k, v in updates.items())
        if eng.live_config_locked:
            sid = eng._last_routed_sleeve_id
            return ActionResult(
                message=f"live run locked: routed profile edit ({parts}) to isolated shadow sleeve {sid}",
                routed_to_shadow=True,
                sleeve_id=sid,
                live_locked=True,
            )
        return ActionResult(message=f"{eng.profile.name} profile adjusted: {parts}")

    @app.post("/api/profile/reset", response_model=ActionResult, dependencies=guarded)
    def reset_profile(eng: Engine = Depends(get_engine)) -> ActionResult:
        name = eng.reset_profile().name
        if eng.live_config_locked:
            sid = eng._last_routed_sleeve_id
            return ActionResult(
                message=f"live run locked: routed profile reset to isolated shadow sleeve {sid}",
                routed_to_shadow=True,
                sleeve_id=sid,
                live_locked=True,
            )
        return ActionResult(message=f"{name} profile reset to preset values")

    @app.post("/api/profile/preset", response_model=ActionResult, dependencies=guarded)
    def set_profile_preset(req: ProfilePresetRequest, eng: Engine = Depends(get_engine)) -> ActionResult:
        prof = eng.set_profile_preset(req.profile)
        if eng.live_config_locked:
            sid = eng._last_routed_sleeve_id
            return ActionResult(
                message=f"live run locked: routed preset switch ({req.profile}) to isolated shadow sleeve {sid}",
                routed_to_shadow=True,
                sleeve_id=sid,
                live_locked=True,
            )
        return ActionResult(message=f"switched strategy profile to {prof.name}")

    @app.post("/api/profile/weights", response_model=ActionResult, dependencies=guarded)
    def set_profile_weights(req: ProfileWeightsRequest, eng: Engine = Depends(get_engine)) -> ActionResult:
        weights = eng.set_profile_weights(req.weights, rebalance=req.rebalance, locked=req.locked)
        if eng.live_config_locked:
            sid = eng._last_routed_sleeve_id
            return ActionResult(
                message=f"live run locked: routed weight adjustment to isolated shadow sleeve {sid}",
                routed_to_shadow=True,
                sleeve_id=sid,
                live_locked=True,
            )
        total = sum(weights.values())
        summary = ", ".join(f"{k}={weights[k]:.1f}" for k in ("margin", "risk", "tempo") if k in weights)
        return ActionResult(message=f"influence weights set: {total:.1f}/100 pts ({summary})")

    @app.post("/api/profile/weights/reset", response_model=ActionResult, dependencies=guarded)
    def reset_profile_weights(eng: Engine = Depends(get_engine)) -> ActionResult:
        eng.reset_profile_weights()
        if eng.live_config_locked:
            sid = eng._last_routed_sleeve_id
            return ActionResult(
                message=f"live run locked: routed weight reset to isolated shadow sleeve {sid}",
                routed_to_shadow=True,
                sleeve_id=sid,
                live_locked=True,
            )
        return ActionResult(message="influence weights reset to the uniform split")

    # ---- Isolated shadow sleeves & Sentinel gated canary lifecycle -------------------------
    @app.get("/api/sleeves")
    def get_sleeves(eng: Engine = Depends(get_engine)) -> dict[str, object]:
        return eng.sleeves_state()

    @app.post("/api/sleeves/{sleeve_id}/retire", dependencies=guarded)
    def retire_sleeve(
        sleeve_id: str,
        req: SleeveRetireRequest | None = None,
        eng: Engine = Depends(get_engine),
    ) -> dict[str, object]:
        try:
            snap = eng.retire_shadow_sleeve(sleeve_id, reason=req.reason if req else "operator_retire")
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown shadow sleeve {sleeve_id}") from None
        return {"ok": True, "sleeve": snap}

    @app.get("/api/canary")
    def get_canary(eng: Engine = Depends(get_engine)) -> dict[str, object]:
        return eng.canary_state()

    @app.post("/api/canary/apply", dependencies=guarded)
    def apply_canary(req: CanaryApplyRequest, eng: Engine = Depends(get_engine)) -> dict[str, object]:
        res = eng.apply_canary(
            canary_id=req.canary_id,
            proposal_id=req.proposal_id,
            decision_id=req.decision_id,
            hyp_id=req.hyp_id,
            spec_hash=req.spec_hash,
            mutation=req.mutation,
            risk_budget=req.risk_budget,
            rollback_triggers=req.rollback_triggers,
        )
        return {"ok": True, **res}

    @app.post("/api/canary/rollback", dependencies=guarded)
    def rollback_canary(req: CanaryRollbackRequest, eng: Engine = Depends(get_engine)) -> dict[str, object]:
        res = eng.rollback_canary(
            canary_id=req.canary_id,
            reason=req.reason,
            trigger=req.trigger,
            details=req.details,
        )
        return {"ok": True, **res}

    @app.post("/api/canary/promote", dependencies=guarded)
    def promote_canary(req: CanaryPromoteRequest, eng: Engine = Depends(get_engine)) -> dict[str, object]:
        res = eng.promote_canary(
            canary_id=req.canary_id,
            decision_id=req.decision_id,
            rationale=req.rationale,
            apply_to_live=req.apply_to_live,
        )
        return {"ok": True, **res}

    # ---- Declarative Strategy Manifests (public authoring boundary; zero engine-code access) ----
    def _parse_and_compile_manifest(payload: str | dict[str, Any], fmt: str) -> Any:
        try:
            if isinstance(payload, str):
                manifest = load_manifest_text(payload, fmt=fmt)  # type: ignore[arg-type]
            else:
                manifest = StrategyManifest.model_validate(payload)
            return compile_strategy(manifest)
        except (StrategySpecError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    @app.get("/api/strategies/schema")
    def get_strategy_schema() -> dict[str, Any]:
        """Self-describing JSON Schema, read-only Feature Dictionary, hard bounds, and immutable guards."""
        return strategy_schema_bundle()

    @app.get("/api/strategies")
    def list_strategies(eng: Engine = Depends(get_engine)) -> dict[str, Any]:
        """List validated declarative strategy manifests discovered on disk."""
        items = []
        for path, compiled in discover_manifests(eng.settings.strategies_dir):
            m = compiled.manifest
            items.append(
                {
                    "id": m.id,
                    "name": m.name,
                    "version": m.version,
                    "author": m.author,
                    "description": m.description,
                    "strategy_hash": compiled.strategy_hash,
                    "universe": list(m.universe),
                    "world_risk_mode": m.world_risk.mode,
                    "n_tactical_rules": len(compiled.tactical_rules),
                    "file": path.name,
                }
            )
        return {"strategies_dir": str(eng.settings.strategies_dir), "count": len(items), "strategies": items}

    @app.get("/api/strategies/{strategy_id}")
    def get_strategy_detail(strategy_id: str, eng: Engine = Depends(get_engine)) -> dict[str, Any]:
        """Return the raw YAML manifest and compiled metadata for a discovered strategy on disk."""
        for path, compiled in discover_manifests(eng.settings.strategies_dir):
            m = compiled.manifest
            if m.id == strategy_id:
                return {
                    "id": m.id,
                    "name": m.name,
                    "version": m.version,
                    "author": m.author,
                    "description": m.description,
                    "strategy_hash": compiled.strategy_hash,
                    "file": path.name,
                    "manifest_yaml": path.read_text(encoding="utf-8"),
                    "manifest": m.canonical_dict(),
                    "compiled_profile": compiled.to_strategy_profile().as_dict(),
                    "hypotheses": compiled.to_hypotheses_map(),
                    "tactical_rules": [
                        {"id": r.spec.id, "action": r.spec.action, "node_count": r.predicate.node_count}
                        for r in compiled.tactical_rules
                    ],
                }
        raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found")

    @app.post("/api/strategies/validate", dependencies=[Depends(enforce_rate_limit)])
    def validate_strategy(req: StrategyValidateRequest) -> dict[str, Any]:
        """Dry-run schema, hard-bounds, and AST-sandbox validation without touching engine state."""
        compiled = _parse_and_compile_manifest(req.manifest, req.format)
        return {
            "ok": True,
            "strategy_id": compiled.manifest.id,
            "strategy_hash": compiled.strategy_hash,
            "manifest": compiled.manifest.canonical_dict(),
            "compiled_profile": compiled.to_strategy_profile().as_dict(),
            "hypotheses": compiled.to_hypotheses_map(),
            "tactical_rules": [
                {"id": r.spec.id, "action": r.spec.action, "node_count": r.predicate.node_count}
                for r in compiled.tactical_rules
            ],
        }

    @app.post("/api/strategies/shadow", dependencies=guarded)
    def deploy_strategy_shadow(req: StrategyShadowRequest, eng: Engine = Depends(get_engine)) -> dict[str, Any]:
        """Compile and mount a declarative manifest into an isolated paper shadow sleeve (live untouched)."""
        compiled = _parse_and_compile_manifest(req.manifest, req.format)
        res = eng.deploy_strategy_shadow(compiled, risk_scale=req.risk_scale)
        return {"ok": True, **res}

    @app.post("/api/strategies/backtest", dependencies=guarded)
    async def backtest_strategy(
        req: StrategyBacktestRequest,
        request: Request,
        eng: Engine = Depends(get_engine),
    ) -> dict[str, Any]:
        """Run an isolated causal 5-year stitched backtest (or purged Walk-Forward) for a declarative manifest."""
        client_key = request.client.host if request.client else "local"
        if not backtest_limiter.allow(client_key):
            raise HTTPException(status_code=429, detail="Strategy backtest rate limit exceeded (max 10/min)")
        compiled = _parse_and_compile_manifest(req.manifest, req.format)
        cache_dir = Path(eng.settings.db_path).parent / "historical_cache"

        def _run() -> dict[str, Any]:
            from macrosentiment.backtest.runner import (
                load_cached_backtest_bundle,
                run_manifest_backtest,
                run_manifest_walk_forward,
            )

            ckey = str(cache_dir.resolve())
            if ckey not in _bt_cache:
                _bt_cache[ckey] = load_cached_backtest_bundle(cache_dir)
            bundle, ds_label = _bt_cache[ckey]
            res = run_manifest_backtest(
                bundle,
                compiled,
                starting_equity=req.starting_equity,
                fractional=req.fractional,
                margin_model=req.margin_model,
                dataset_label=ds_label,
            )
            wf = (
                run_manifest_walk_forward(
                    bundle,
                    compiled,
                    n_folds=req.n_folds,
                    starting_equity=req.starting_equity,
                    fractional=req.fractional,
                    margin_model=req.margin_model,
                    dataset_label=ds_label,
                )
                if req.walk_forward
                else None
            )
            return {
                "ok": True,
                "strategy_id": compiled.manifest.id,
                "strategy_hash": compiled.strategy_hash,
                "result": res.as_dict(),
                "walk_forward": wf.as_dict() if wf is not None else None,
            }

        try:
            return await asyncio.to_thread(_run)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None

    # ---- Streaming WebSocket --------------------------------------------------------------
    @app.websocket("/ws")
    async def ws(websocket: WebSocket, token: str | None = Query(default=None)) -> None:
        if settings.api_token is not None and (token is None or not secrets.compare_digest(token, settings.api_token)):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        eng: Engine = websocket.app.state.engine
        queue = eng.hub.subscribe()
        try:
            await websocket.send_text('{"type":"hello","state":' + eng.snapshot().model_dump_json() + "}")
            while True:
                await websocket.send_text(await queue.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            eng.hub.unsubscribe(queue)

    # ---- Static Frontend Hosting ----------------------------------------------------------
    if settings.frontend_dist.is_dir():
        app.mount("/", StaticFiles(directory=settings.frontend_dist, html=True), name="ui")
    else:

        @app.get("/")
        def root_info() -> dict[str, str]:
            return {
                "message": "Frontend not built. Run `npm run build` in frontend/ "
                "or use the Vite dev server (`npm run dev`).",
                "docs": "/docs",
            }

    return app

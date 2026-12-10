"""FastAPI application for MacroSentiment Alpha v3.2 Commodities Edition."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.websockets import WebSocketDisconnect

from macrosentiment import __version__
from macrosentiment.api.schemas import (
    ActionResult,
    BarPoint,
    BreakerResetRequest,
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
    SpeedRequest,
    StateSnapshot,
    TickPoint,
    TradeView,
)
from macrosentiment.config import Settings
from macrosentiment.engine import Engine, EngineError, Hub
from macrosentiment.store import Store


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

    def require_token(x_api_key: str | None = Header(default=None)) -> None:
        if settings.api_token is None:
            return
        if x_api_key is None or not secrets.compare_digest(x_api_key, settings.api_token):
            raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key")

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
            "mode": "paper",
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

    @app.get("/api/sentinel")
    def sentinel_info() -> dict[str, object]:
        from macrosentiment.sentinel.__main__ import status as sentinel_status
        from macrosentiment.sentinel.config import SentinelSettings

        return sentinel_status(SentinelSettings.from_env())

    guarded = [Depends(require_token)]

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
        return ActionResult(message=f"{eng.profile.name} profile adjusted: {parts}")

    @app.post("/api/profile/reset", response_model=ActionResult, dependencies=guarded)
    def reset_profile(eng: Engine = Depends(get_engine)) -> ActionResult:
        name = eng.reset_profile().name
        return ActionResult(message=f"{name} profile reset to preset values")

    @app.post("/api/profile/preset", response_model=ActionResult, dependencies=guarded)
    def set_profile_preset(req: ProfilePresetRequest, eng: Engine = Depends(get_engine)) -> ActionResult:
        prof = eng.set_profile_preset(req.profile)
        return ActionResult(message=f"switched strategy profile to {prof.name}")

    @app.post("/api/profile/weights", response_model=ActionResult, dependencies=guarded)
    def set_profile_weights(req: ProfileWeightsRequest, eng: Engine = Depends(get_engine)) -> ActionResult:
        weights = eng.set_profile_weights(req.weights, rebalance=req.rebalance, locked=req.locked)
        total = sum(weights.values())
        summary = ", ".join(f"{k}={weights[k]:.1f}" for k in ("margin", "risk", "tempo") if k in weights)
        return ActionResult(message=f"influence weights set: {total:.1f}/100 pts ({summary})")

    @app.post("/api/profile/weights/reset", response_model=ActionResult, dependencies=guarded)
    def reset_profile_weights(eng: Engine = Depends(get_engine)) -> ActionResult:
        eng.reset_profile_weights()
        return ActionResult(message="influence weights reset to the uniform split")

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

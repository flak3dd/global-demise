"""Decoupled Public Strategy Arm FastAPI service (Plane 1 — zero broker keys, zero live OMS).

Exposes ONLY ``/public/*`` routes:
  - Read-only schema/feature dictionary, strategy catalog, revision history, and sanitized leaderboard.
  - Per-tenant API-key authenticated authoring CRUD with ownership enforcement & quotas.
  - Sandboxed causal 5-year / Walk-Forward backtest jobs against read-only historical cache.
  - Optional narrow bridge to push validated manifests into $0-capital isolated shadow sleeves.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from macrosentiment import __version__
from macrosentiment.core.ops_resilience import SlidingWindowRateLimiter
from macrosentiment.core.strategy_spec import (
    STRATEGY_SCHEMA_VERSION,
    CompiledStrategy,
    StrategyManifest,
    StrategySpecError,
    compile_strategy,
    load_manifest_text,
    strategy_schema_bundle,
)
from macrosentiment.public_arm.auth import (
    Principal,
    assert_owner_or_admin,
    require_admin,
    require_author,
    resolve_principal,
)
from macrosentiment.public_arm.bridge import UpstreamBridgeError, UpstreamEngineBridge
from macrosentiment.public_arm.store import PublicArmStore, sanitize_backtest_payload

_REPO_ROOT = Path(__file__).resolve().parents[4]

BACKTEST_TIERS: dict[str, dict[str, Any]] = {
    "10k_cfd": {"starting_equity": 10_000.0, "margin_model": "cfd", "fractional": True},
    "10k_cme": {"starting_equity": 10_000.0, "margin_model": "cme", "fractional": True},
    "250k_cme_whole": {"starting_equity": 250_000.0, "margin_model": "cme", "fractional": False},
}


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class PublicArmConfig:
    db_path: Path = _REPO_ROOT / "data" / "public_strategy_arm.sqlite3"
    strategies_dir: Path = _REPO_ROOT / "strategies"
    historical_cache_dir: Path = _REPO_ROOT / "data" / "historical_cache"
    admin_token: str | None = None
    allow_self_registration: bool = True
    max_strategies_per_author: int = 25
    upstream_engine_url: str | None = None
    upstream_engine_token: str | None = None
    cors_origins: tuple[str, ...] = ("*",)

    @classmethod
    def from_env(cls) -> PublicArmConfig:
        raw_cors = os.environ.get("MSA_PUBLIC_CORS_ORIGINS", "*")
        origins = tuple(s.strip() for s in raw_cors.split(",") if s.strip()) or ("*",)
        return cls(
            db_path=Path(
                os.environ.get("MSA_PUBLIC_DB_PATH", str(_REPO_ROOT / "data" / "public_strategy_arm.sqlite3"))
            ),
            strategies_dir=Path(os.environ.get("MSA_STRATEGIES_DIR", str(_REPO_ROOT / "strategies"))),
            historical_cache_dir=Path(
                os.environ.get("MSA_PUBLIC_CACHE_DIR", str(_REPO_ROOT / "data" / "historical_cache"))
            ),
            admin_token=os.environ.get("MSA_PUBLIC_ADMIN_TOKEN") or None,
            allow_self_registration=_env_bool("MSA_PUBLIC_ALLOW_SELF_REGISTRATION", True),
            max_strategies_per_author=max(1, int(os.environ.get("MSA_PUBLIC_MAX_STRATEGIES", "25"))),
            upstream_engine_url=os.environ.get("MSA_PRIVATE_ENGINE_URL") or None,
            upstream_engine_token=os.environ.get("MSA_PRIVATE_ENGINE_TOKEN") or None,
            cors_origins=origins,
        )


# ---- Request Schemas (strict extra="forbid") ----------------------------------------------
class RegisterAuthorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    handle: str = Field(min_length=2, max_length=32)
    display_name: str = Field(default="", max_length=80)
    role: Literal["author", "admin"] = "author"


class PublicValidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manifest: str | dict[str, Any]
    format: Literal["yaml", "json", "auto"] = "auto"


class StrategyPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manifest: str | dict[str, Any]
    format: Literal["yaml", "json", "auto"] = "auto"
    visibility: Literal["public", "unlisted"] = "public"
    change_note: str = Field(default="", max_length=240)


class StrategyFlagRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["active", "flagged", "archived"]


class PublicBacktestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tier: Literal["10k_cfd", "10k_cme", "250k_cme_whole"] = "10k_cfd"
    walk_forward: bool = False
    n_folds: int = Field(default=5, ge=2, le=8)
    sync: bool = False


class PublicShadowPushRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    risk_scale: float = Field(default=1.0, ge=0.05, le=1.0)


BacktestRunnerFn = Callable[[CompiledStrategy, str, bool, int], tuple[dict[str, Any], dict[str, Any] | None]]


def _parse_and_compile(payload: str | dict[str, Any], fmt: str) -> tuple[CompiledStrategy, str]:
    try:
        if isinstance(payload, str):
            manifest = load_manifest_text(payload, fmt=fmt)  # type: ignore[arg-type]
            raw_yaml = payload
        else:
            manifest = StrategyManifest.model_validate(payload)
            raw_yaml = yaml.safe_dump(manifest.canonical_dict(), sort_keys=False)
        compiled = compile_strategy(manifest)
        return compiled, raw_yaml
    except (StrategySpecError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


def create_public_arm_app(
    config: PublicArmConfig | None = None,
    *,
    bridge: UpstreamEngineBridge | None = None,
    backtest_runner: BacktestRunnerFn | None = None,
) -> FastAPI:
    """Create the standalone, air-gapped Public Strategy Arm FastAPI service."""
    cfg = config or PublicArmConfig.from_env()
    upstream = bridge or UpstreamEngineBridge(cfg.upstream_engine_url, cfg.upstream_engine_token)
    bt_cache: dict[str, Any] = {}
    bg_tasks: set[asyncio.Task[Any]] = set()

    validate_limiter = SlidingWindowRateLimiter(max_events=60, window_s=60.0)
    write_limiter = SlidingWindowRateLimiter(max_events=30, window_s=60.0)
    backtest_limiter = SlidingWindowRateLimiter(max_events=6, window_s=60.0)
    register_limiter = SlidingWindowRateLimiter(max_events=10, window_s=60.0)

    def _default_backtest_runner(
        compiled: CompiledStrategy,
        tier: str,
        walk_forward: bool,
        n_folds: int,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        from macrosentiment.backtest.runner import (
            load_cached_backtest_bundle,
            run_manifest_backtest,
            run_manifest_walk_forward,
        )

        spec = BACKTEST_TIERS[tier]
        ckey = str(cfg.historical_cache_dir.resolve())
        if ckey not in bt_cache:
            bt_cache[ckey] = load_cached_backtest_bundle(cfg.historical_cache_dir)
        bundle, ds_label = bt_cache[ckey]
        res = run_manifest_backtest(
            bundle,
            compiled,
            starting_equity=spec["starting_equity"],
            fractional=spec["fractional"],
            margin_model=spec["margin_model"],
            dataset_label=ds_label,
        )
        wf = (
            run_manifest_walk_forward(
                bundle,
                compiled,
                n_folds=n_folds,
                starting_equity=spec["starting_equity"],
                fractional=spec["fractional"],
                margin_model=spec["margin_model"],
                dataset_label=ds_label,
            )
            if walk_forward
            else None
        )
        return res.as_dict(), (wf.as_dict() if wf is not None else None)

    runner_fn = backtest_runner or _default_backtest_runner

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        store = PublicArmStore(cfg.db_path)
        store.seed_from_directory(cfg.strategies_dir)
        app.state.store = store
        app.state.bridge = upstream
        app.state.config = cfg
        try:
            yield
        finally:
            for task in list(bg_tasks):
                task.cancel()
            for task in list(bg_tasks):
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            store.close()

    app = FastAPI(
        title="MacroSentiment Alpha — Public Strategy Arm",
        version=__version__,
        description=(
            "Air-gapped public authoring, AST validation, causal 5y backtesting, and sanitized "
            "shadow leaderboard. Holds zero broker credentials and exposes zero live execution routes."
        ),
        lifespan=lifespan,
    )

    if cfg.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cfg.cors_origins),
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "X-API-Key", "Content-Type"],
        )

    def get_store(request: Request) -> PublicArmStore:
        return request.app.state.store

    def get_principal(
        request: Request,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> Principal:
        return resolve_principal(
            request.app.state.store,
            authorization=authorization,
            x_api_key=x_api_key,
            admin_token=cfg.admin_token,
        )

    def _client_key(request: Request, principal: Principal) -> str:
        if principal.is_authenticated:
            return f"author:{principal.author_id}"
        return f"ip:{request.client.host if request.client else 'local'}"

    async def _execute_backtest_job(
        store: PublicArmStore,
        job_id: str,
        compiled: CompiledStrategy,
        tier: str,
        walk_forward: bool,
        n_folds: int,
    ) -> None:
        store.mark_job_running(job_id)
        try:
            raw_res, raw_wf = await asyncio.to_thread(runner_fn, compiled, tier, walk_forward, n_folds)
            sanitized = sanitize_backtest_payload(raw_res, raw_wf)
            store.mark_job_completed(job_id, sanitized)
        except Exception as exc:
            store.mark_job_failed(job_id, str(exc))

    # ---- Public Health & Schema -----------------------------------------------------------
    @app.get("/public/health")
    def public_health(store: PublicArmStore = Depends(get_store)) -> dict[str, Any]:
        return {
            "ok": True,
            "service": "public_strategy_arm",
            "version": __version__,
            "schema_version": STRATEGY_SCHEMA_VERSION,
            "airgapped_from_live_broker": True,
            "upstream_shadow_bridge": upstream.enabled,
            "self_registration": cfg.allow_self_registration,
            "counts": store.counts(),
        }

    @app.get("/public/schema")
    def public_schema() -> dict[str, Any]:
        """Self-describing JSON Schema, 46-field Feature Dictionary, hard bounds, and immutable guards."""
        return strategy_schema_bundle()

    @app.post("/public/validate")
    def public_validate(
        req: PublicValidateRequest,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> dict[str, Any]:
        if not validate_limiter.allow(_client_key(request, principal)):
            raise HTTPException(status_code=429, detail="Validation rate limit exceeded")
        compiled, _ = _parse_and_compile(req.manifest, req.format)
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

    # ---- Authors & API Key Registration ---------------------------------------------------
    @app.post("/public/authors/register", status_code=201)
    def register_author(
        req: RegisterAuthorRequest,
        request: Request,
        store: PublicArmStore = Depends(get_store),
        principal: Principal = Depends(get_principal),
    ) -> dict[str, Any]:
        if not register_limiter.allow(_client_key(request, principal)):
            raise HTTPException(status_code=429, detail="Registration rate limit exceeded")
        if req.role == "admin" or not cfg.allow_self_registration:
            require_admin(principal)
        try:
            author, api_key = store.create_author(req.handle, req.display_name, role=req.role)
        except ValueError as exc:
            raise HTTPException(status_code=409 if "already registered" in str(exc) else 422, detail=str(exc)) from None
        return {
            "ok": True,
            "author": author,
            "api_key": api_key,
            "notice": "Store this API key safely; it is shown only once.",
        }

    @app.get("/public/authors/me")
    def author_me(
        store: PublicArmStore = Depends(get_store),
        principal: Principal = Depends(get_principal),
    ) -> dict[str, Any]:
        require_author(principal)
        return {
            "author_id": principal.author_id,
            "handle": principal.handle,
            "display_name": principal.display_name,
            "role": principal.role,
            "active_strategies": store.count_author_strategies(principal.author_id),
            "max_strategies": cfg.max_strategies_per_author,
        }

    # ---- Multi-Tenant Strategy Registry CRUD ----------------------------------------------
    @app.get("/public/strategies")
    def list_public_strategies(
        store: PublicArmStore = Depends(get_store),
        principal: Principal = Depends(get_principal),
        include_archived: bool = Query(default=False),
    ) -> dict[str, Any]:
        items = store.list_strategies(
            viewer_author_id=principal.author_id if principal.is_authenticated else None,
            is_admin=principal.is_admin,
            include_archived=include_archived and principal.is_admin,
        )
        return {"count": len(items), "strategies": items}

    @app.get("/public/strategies/{strategy_id}")
    def get_public_strategy(
        strategy_id: str,
        store: PublicArmStore = Depends(get_store),
        principal: Principal = Depends(get_principal),
    ) -> dict[str, Any]:
        rec = store.get_strategy(strategy_id, include_body=True)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found")
        if rec["status"] != "active" and not principal.is_admin and rec["owner_id"] != principal.author_id:
            raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found")
        if rec["visibility"] != "public" and not principal.is_admin and rec["owner_id"] != principal.author_id:
            raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found")
        latest_jobs = store.latest_completed_jobs_by_strategy()
        return {
            **rec,
            "latest_backtest": latest_jobs.get(strategy_id),
        }

    @app.get("/public/strategies/{strategy_id}/revisions")
    def get_strategy_revisions(
        strategy_id: str,
        store: PublicArmStore = Depends(get_store),
        principal: Principal = Depends(get_principal),
    ) -> dict[str, Any]:
        rec = store.get_strategy(strategy_id, include_body=False)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found")
        if rec["visibility"] != "public" and not principal.is_admin and rec["owner_id"] != principal.author_id:
            raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found")
        revs = store.list_revisions(strategy_id)
        return {"strategy_id": strategy_id, "count": len(revs), "revisions": revs}

    @app.post("/public/strategies", status_code=201)
    def publish_strategy(
        req: StrategyPublishRequest,
        request: Request,
        store: PublicArmStore = Depends(get_store),
        principal: Principal = Depends(get_principal),
    ) -> dict[str, Any]:
        require_author(principal)
        if not write_limiter.allow(_client_key(request, principal)):
            raise HTTPException(status_code=429, detail="Strategy write rate limit exceeded")
        if not principal.is_admin:
            cur_count = store.count_author_strategies(principal.author_id)
            if cur_count >= cfg.max_strategies_per_author:
                raise HTTPException(
                    status_code=429,
                    detail=f"Author strategy quota exceeded ({cfg.max_strategies_per_author} active strategies)",
                )
        compiled, raw_yaml = _parse_and_compile(req.manifest, req.format)
        try:
            rec = store.create_strategy(
                owner_id=principal.author_id,
                compiled=compiled,
                manifest_yaml=raw_yaml,
                visibility=req.visibility,
                change_note=req.change_note or "Initial publication",
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"ok": True, "strategy": rec}

    @app.put("/public/strategies/{strategy_id}")
    def update_public_strategy(
        strategy_id: str,
        req: StrategyPublishRequest,
        request: Request,
        store: PublicArmStore = Depends(get_store),
        principal: Principal = Depends(get_principal),
    ) -> dict[str, Any]:
        existing = store.get_strategy(strategy_id, include_body=False)
        if existing is None:
            raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found")
        assert_owner_or_admin(principal, existing["owner_id"])
        if not write_limiter.allow(_client_key(request, principal)):
            raise HTTPException(status_code=429, detail="Strategy write rate limit exceeded")
        compiled, raw_yaml = _parse_and_compile(req.manifest, req.format)
        try:
            rec = store.update_strategy(
                strategy_id,
                actor_id=principal.author_id,
                compiled=compiled,
                manifest_yaml=raw_yaml,
                visibility=req.visibility,
                change_note=req.change_note,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return {"ok": True, "strategy": rec}

    @app.delete("/public/strategies/{strategy_id}")
    def archive_public_strategy(
        strategy_id: str,
        store: PublicArmStore = Depends(get_store),
        principal: Principal = Depends(get_principal),
    ) -> dict[str, Any]:
        existing = store.get_strategy(strategy_id, include_body=False)
        if existing is None:
            raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found")
        assert_owner_or_admin(principal, existing["owner_id"])
        rec = store.set_strategy_status(strategy_id, "archived")
        return {"ok": True, "strategy_id": strategy_id, "status": rec["status"]}

    @app.post("/public/strategies/{strategy_id}/flag")
    def flag_public_strategy(
        strategy_id: str,
        req: StrategyFlagRequest,
        store: PublicArmStore = Depends(get_store),
        principal: Principal = Depends(get_principal),
    ) -> dict[str, Any]:
        require_admin(principal)
        try:
            rec = store.set_strategy_status(strategy_id, req.status)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found") from None
        return {"ok": True, "strategy_id": strategy_id, "status": rec["status"]}

    # ---- Async Causal Backtest Jobs (Read-Only Historical Cache) --------------------------
    @app.post("/public/strategies/{strategy_id}/backtest")
    async def submit_public_backtest(
        strategy_id: str,
        req: PublicBacktestRequest,
        request: Request,
        store: PublicArmStore = Depends(get_store),
        principal: Principal = Depends(get_principal),
    ) -> JSONResponse:
        require_author(principal)
        if not backtest_limiter.allow(_client_key(request, principal)):
            raise HTTPException(status_code=429, detail="Backtest quota exceeded (max 6/min per author)")
        rec = store.get_strategy(strategy_id, include_body=True)
        if rec is None or rec["status"] != "active":
            raise HTTPException(status_code=404, detail=f"Active strategy '{strategy_id}' not found")
        if rec["visibility"] != "public" and not principal.is_admin and rec["owner_id"] != principal.author_id:
            raise HTTPException(status_code=404, detail=f"Active strategy '{strategy_id}' not found")

        compiled, _ = _parse_and_compile(rec["manifest_yaml"], "yaml")
        tier_spec = BACKTEST_TIERS[req.tier]
        job = store.create_backtest_job(
            strategy_id=strategy_id,
            revision_num=rec["latest_revision"],
            strategy_hash=compiled.strategy_hash,
            requested_by=principal.author_id,
            tier=req.tier,
            margin_model=tier_spec["margin_model"],
            fractional=tier_spec["fractional"],
            walk_forward=req.walk_forward,
            n_folds=req.n_folds,
        )
        if req.sync:
            await _execute_backtest_job(store, job["job_id"], compiled, req.tier, req.walk_forward, req.n_folds)
            done = store.get_backtest_job(job["job_id"])
            return JSONResponse(status_code=200, content={"ok": True, "job": done})

        task = asyncio.create_task(
            _execute_backtest_job(store, job["job_id"], compiled, req.tier, req.walk_forward, req.n_folds),
            name=f"public-bt-{job['job_id']}",
        )
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)
        return JSONResponse(status_code=202, content={"ok": True, "job": job})

    @app.get("/public/jobs/{job_id}")
    def get_public_job(
        job_id: str,
        store: PublicArmStore = Depends(get_store),
    ) -> dict[str, Any]:
        job = store.get_backtest_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
        return {"ok": True, "job": job}

    # ---- Narrow Upstream Shadow Deployment ($0 live capital) ------------------------------
    @app.post("/public/strategies/{strategy_id}/shadow")
    async def deploy_public_shadow(
        strategy_id: str,
        req: PublicShadowPushRequest,
        store: PublicArmStore = Depends(get_store),
        principal: Principal = Depends(get_principal),
    ) -> dict[str, Any]:
        rec = store.get_strategy(strategy_id, include_body=True)
        if rec is None or rec["status"] != "active":
            raise HTTPException(status_code=404, detail=f"Active strategy '{strategy_id}' not found")
        assert_owner_or_admin(principal, rec["owner_id"])
        if not upstream.enabled:
            raise HTTPException(
                status_code=503,
                detail="Upstream shadow bridge is disabled on this Public Arm instance",
            )
        # Re-validate manifest before crossing plane boundary
        _parse_and_compile(rec["manifest_yaml"], "yaml")
        try:
            receipt = await asyncio.to_thread(upstream.deploy_shadow, rec["manifest_yaml"], risk_scale=req.risk_scale)
        except UpstreamBridgeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from None
        if receipt.get("sleeve_id"):
            store.set_shadow_sleeve_id(strategy_id, receipt["sleeve_id"])
        return {"ok": True, **receipt}

    # ---- Sanitized Public Leaderboard (ZERO USD equity / account / broker leakage) --------
    @app.get("/public/leaderboard")
    async def public_leaderboard(store: PublicArmStore = Depends(get_store)) -> dict[str, Any]:
        strategies = store.list_strategies(viewer_author_id=None, is_admin=False, include_archived=False)
        latest_jobs = store.latest_completed_jobs_by_strategy()

        shadow_by_strategy: dict[str, dict[str, Any]] = {}
        shadow_by_sleeve: dict[str, dict[str, Any]] = {}
        bridge_status = "disabled"
        if upstream.enabled:
            try:
                live_shadows = await asyncio.to_thread(upstream.fetch_sanitized_shadow_sleeves)
                bridge_status = "connected"
                for s in live_shadows:
                    if s.get("sleeve_id"):
                        shadow_by_sleeve[s["sleeve_id"]] = s
                    if s.get("strategy_id"):
                        shadow_by_strategy[s["strategy_id"]] = s
            except UpstreamBridgeError:
                bridge_status = "degraded"

        entries: list[dict[str, Any]] = []
        for strat in strategies:
            sid = strat["strategy_id"]
            job = latest_jobs.get(sid)
            bt = job["result"] if job and isinstance(job.get("result"), dict) else None
            shadow = (
                shadow_by_sleeve.get(strat["shadow_sleeve_id"])
                if strat.get("shadow_sleeve_id")
                else None
            ) or shadow_by_strategy.get(sid)
            entries.append(
                {
                    "strategy_id": sid,
                    "name": strat["name"],
                    "version": strat["version"],
                    "author_handle": strat["owner_handle"],
                    "world_risk_mode": strat["world_risk_mode"],
                    "n_tactical_rules": strat["n_tactical_rules"],
                    "universe_size": len(strat["universe"]),
                    "strategy_hash": strat["strategy_hash"],
                    "latest_revision": strat["latest_revision"],
                    "backtest": {
                        "tier": job["tier"],
                        "sharpe": bt.get("sharpe"),
                        "cagr_pct": bt.get("cagr_pct"),
                        "total_return_pct": bt.get("total_return_pct"),
                        "max_dd_pct": bt.get("max_dd_pct"),
                        "trades": bt.get("trades"),
                        "win_rate": bt.get("win_rate"),
                        "oos_passed": (
                            bt["walk_forward"].get("oos_passed")
                            if isinstance(bt.get("walk_forward"), dict)
                            else None
                        ),
                        "finished_ts": job["finished_ts"],
                    }
                    if job and bt
                    else None,
                    "shadow_live": shadow,
                }
            )

        def _sort_key(e: dict[str, Any]) -> tuple[int, float, float]:
            bt = e.get("backtest")
            sh = e.get("shadow_live")
            has_metrics = 1 if (bt or sh) else 0
            sharpe = float(bt["sharpe"]) if bt and isinstance(bt.get("sharpe"), (int, float)) else -999.0
            ret = float(sh["return_pct"]) if sh and isinstance(sh.get("return_pct"), (int, float)) else -999.0
            return (has_metrics, sharpe, ret)

        entries.sort(key=_sort_key, reverse=True)
        return {
            "ok": True,
            "sanitized": True,
            "bridge_status": bridge_status,
            "count": len(entries),
            "entries": entries,
        }

    return app

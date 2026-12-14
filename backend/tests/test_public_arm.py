"""Security, RBAC, sanitization, and integration tests for the decoupled Public Strategy Arm."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from macrosentiment.api.app import create_app
from macrosentiment.config import Settings
from macrosentiment.public_arm import (
    PublicArmConfig,
    UpstreamEngineBridge,
    create_public_arm_app,
    sanitize_backtest_payload,
    sanitize_sleeve_telemetry,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
STRATEGIES_DIR = REPO_ROOT / "strategies"

FORBIDDEN_PUBLIC_KEYS = {
    "equity",
    "starting_equity",
    "final_equity",
    "total_pnl",
    "total_fees",
    "cash",
    "positions",
    "tactical_realized_pnl",
    "tactical_unrealized_pnl",
    "broker",
    "account_id",
    "api_token",
}


def _collect_keys(obj: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(str(k))
            keys.update(_collect_keys(v))
    elif isinstance(obj, list):
        for item in obj:
            keys.update(_collect_keys(item))
    return keys


def _sample_yaml(strategy_id: str, version: str = "1.0.0", author: str = "alice") -> str:
    return f"""
schema_version: msa.strategy.v1
id: {strategy_id}
name: Strategy {strategy_id}
version: "{version}"
author: {author}
description: Test manifest for {strategy_id}
universe: [CL, NG, GC, SI]
direction_model:
  carry_weight: 0.45
  trend_weight: 0.55
world_risk:
  mode: velocity_surprise
  conflict_weight: 0.15
  adverse_cut_mult: 0.50
tactical_rules:
  - id: H3_CUSTOM
    when: "cluster.present and cluster.tier1 and cluster.urgency >= 0.80 and (direction * cluster.side) < -0.05"
    action: FOLLOW_CLUSTER_SIDE
    risk_frac: 0.0025
"""


def _mock_backtest_runner(
    compiled: Any, tier: str, walk_forward: bool, n_folds: int
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    raw_res = {
        "dataset": "stitched_5y_mock",
        "margin_model": "cfd" if tier == "10k_cfd" else "cme",
        "fractional": tier != "250k_cme_whole",
        "starting_equity": 250_000.0,
        "final_equity": 324_500.0,
        "total_pnl": 74_500.0,
        "total_fees": 1_820.0,
        "n_days": 1260,
        "total_return_pct": 29.8,
        "cagr_pct": 5.36,
        "sharpe": 1.48,
        "sortino": 2.15,
        "calmar": 0.92,
        "max_dd_pct": -5.82,
        "ann_vol_pct": 6.9,
        "trades": 118,
        "win_rate": 0.568,
        "profit_factor": 1.62,
        "hypotheses": {
            "H5_H6": {"trades": 92, "win_rate": 0.554, "avg_r": 0.42, "total_pnl": 58_000.0},
            "RULE:H3_CUSTOM": {"trades": 26, "win_rate": 0.615, "avg_r": 0.71, "total_pnl": 16_500.0},
        },
    }
    raw_wf = (
        {
            "n_folds": n_folds,
            "median_test_sharpe": 1.19,
            "min_test_sharpe": 0.61,
            "mean_test_return_pct": 6.4,
            "starting_equity": 250_000.0,
            "oos_gate": {"passed": True, "reasons": []},
            "folds": [
                {
                    "fold": i + 1,
                    "test_return_pct": 5.0 + i,
                    "test_sharpe": 1.0 + i * 0.1,
                    "test_max_dd_pct": -3.1,
                    "test_trades": 20,
                    "final_equity": 265_000.0,
                }
                for i in range(n_folds)
            ],
        }
        if walk_forward
        else None
    )
    return raw_res, raw_wf


def test_airgap_private_routes_not_exposed_and_canonical_seeding(tmp_path: Path) -> None:
    cfg = PublicArmConfig(
        db_path=tmp_path / "public_arm.sqlite3",
        strategies_dir=STRATEGIES_DIR,
        admin_token="adm_secret_1234567890",
    )
    app = create_public_arm_app(cfg, backtest_runner=_mock_backtest_runner)
    with TestClient(app) as client:
        health = client.get("/public/health")
        assert health.status_code == 200
        h = health.json()
        assert h["ok"] is True
        assert h["airgapped_from_live_broker"] is True
        assert h["upstream_shadow_bridge"] is False
        assert h["counts"]["active_strategies"] >= 3

        # Schema endpoint works anonymously and exposes guards + 46-field feature dictionary
        schema = client.get("/public/schema")
        assert schema.status_code == 200
        s = schema.json()
        assert s["schema_version"] == "msa.strategy.v1"
        assert "f_tilde" in s["feature_dictionary"]
        assert len(s["immutable_engine_guards"]) >= 5

        # Canonical strategies seeded from strategies/*.yaml
        listing = client.get("/public/strategies").json()
        ids = {item["strategy_id"] for item in listing["strategies"]}
        assert {"balanced_v32", "patient_v32", "world_risk_v2_catalyst"}.issubset(ids)

        detail = client.get("/public/strategies/world_risk_v2_catalyst")
        assert detail.status_code == 200
        assert "schema_version: msa.strategy.v1" in detail.json()["manifest_yaml"]

        # Private live execution & broker endpoints MUST NOT EXIST on the Public Arm
        for private_path in (
            "/api/state",
            "/api/engine/start",
            "/api/engine/kill",
            "/api/breaker/reset",
            "/api/canary",
            "/api/oms/orders",
            "/api/fills",
            "/api/profile",
            "/api/sleeves",
        ):
            r_get = client.get(private_path)
            r_post = client.post(private_path, json={})
            assert r_get.status_code == 404, f"{private_path} GET unexpectedly exposed"
            assert r_post.status_code == 404, f"{private_path} POST unexpectedly exposed"


def test_rbac_multi_tenant_ownership_revisions_and_quotas(tmp_path: Path) -> None:
    cfg = PublicArmConfig(
        db_path=tmp_path / "public_arm.sqlite3",
        strategies_dir=STRATEGIES_DIR,
        admin_token="admin_master_token_9999",
        allow_self_registration=True,
        max_strategies_per_author=2,
    )
    app = create_public_arm_app(cfg, backtest_runner=_mock_backtest_runner)
    with TestClient(app) as client:
        # Unauthenticated write blocked
        r_anon = client.post("/public/strategies", json={"manifest": _sample_yaml("anon_try")})
        assert r_anon.status_code == 401

        # Invalid API key never downgrades to viewer
        r_bad = client.get("/public/strategies", headers={"Authorization": "Bearer msa_pub_invalid_token_xxxx"})
        assert r_bad.status_code == 401

        # Author cannot self-register as admin
        r_escalate = client.post(
            "/public/authors/register",
            json={"handle": "mallory", "display_name": "Mallory", "role": "admin"},
        )
        assert r_escalate.status_code == 403

        # Register two authors: alice & bob
        alice_reg = client.post("/public/authors/register", json={"handle": "alice", "display_name": "Alice Quant"})
        assert alice_reg.status_code == 201
        alice_key = alice_reg.json()["api_key"]
        assert alice_key.startswith("msa_pub_")

        bob_reg = client.post("/public/authors/register", json={"handle": "bob", "display_name": "Bob Macro"})
        assert bob_reg.status_code == 201
        bob_key = bob_reg.json()["api_key"]

        alice_hdr = {"Authorization": f"Bearer {alice_key}"}
        bob_hdr = {"X-API-Key": bob_key}
        admin_hdr = {"Authorization": "Bearer admin_master_token_9999"}

        # Duplicate handle rejected
        dup = client.post("/public/authors/register", json={"handle": "alice"})
        assert dup.status_code == 409

        # Alice publishes one public and one unlisted strategy (reaches quota of 2)
        p1 = client.post(
            "/public/strategies",
            headers=alice_hdr,
            json={"manifest": _sample_yaml("alice_alpha", "1.0.0"), "visibility": "public", "change_note": "v1"},
        )
        assert p1.status_code == 201
        hash_v1 = p1.json()["strategy"]["strategy_hash"]

        p2 = client.post(
            "/public/strategies",
            headers=alice_hdr,
            json={"manifest": _sample_yaml("alice_secret", "1.0.0"), "visibility": "unlisted"},
        )
        assert p2.status_code == 201

        # Quota enforced on 3rd active strategy
        p3 = client.post(
            "/public/strategies",
            headers=alice_hdr,
            json={"manifest": _sample_yaml("alice_third", "1.0.0")},
        )
        assert p3.status_code == 429

        # Unlisted isolation: Alice & Admin see alice_secret; Bob & Anonymous do NOT
        assert client.get("/public/strategies/alice_secret", headers=alice_hdr).status_code == 200
        assert client.get("/public/strategies/alice_secret", headers=admin_hdr).status_code == 200
        assert client.get("/public/strategies/alice_secret", headers=bob_hdr).status_code == 404
        assert client.get("/public/strategies/alice_secret").status_code == 404

        bob_list = client.get("/public/strategies", headers=bob_hdr).json()["strategies"]
        bob_list_ids = {s["strategy_id"] for s in bob_list}
        assert "alice_alpha" in bob_list_ids
        assert "alice_secret" not in bob_list_ids

        # Cross-tenant modification / deletion blocked (403)
        assert (
            client.put(
                "/public/strategies/alice_alpha",
                headers=bob_hdr,
                json={"manifest": _sample_yaml("alice_alpha", "1.0.1", "bob")},
            ).status_code
            == 403
        )
        assert client.delete("/public/strategies/alice_alpha", headers=bob_hdr).status_code == 403
        assert client.post("/public/strategies/alice_alpha/shadow", headers=bob_hdr, json={}).status_code == 403

        # Owner updates strategy -> immutable revision log increments 1 -> 2
        upd = client.put(
            "/public/strategies/alice_alpha",
            headers=alice_hdr,
            json={"manifest": _sample_yaml("alice_alpha", "1.1.0"), "change_note": "Tightened urgency"},
        )
        assert upd.status_code == 200
        assert upd.json()["strategy"]["latest_revision"] == 2
        assert upd.json()["strategy"]["strategy_hash"] != hash_v1

        revs = client.get("/public/strategies/alice_alpha/revisions").json()
        assert revs["count"] == 2
        assert [r["revision_num"] for r in revs["revisions"]] == [2, 1]
        assert revs["revisions"][0]["change_note"] == "Tightened urgency"

        # Admin moderation flag works; non-admin cannot flag
        assert (
            client.post("/public/strategies/alice_alpha/flag", headers=bob_hdr, json={"status": "flagged"}).status_code
            == 403
        )
        r_flag_admin = client.post(
            "/public/strategies/alice_alpha/flag", headers=admin_hdr, json={"status": "flagged"}
        )
        assert r_flag_admin.status_code == 200
        assert client.get("/public/strategies/alice_alpha").status_code == 404
        assert (
            client.post("/public/strategies/alice_alpha/flag", headers=admin_hdr, json={"status": "active"}).status_code
            == 200
        )

        # Author deletes (archives) own strategy, freeing quota
        assert client.delete("/public/strategies/alice_secret", headers=alice_hdr).status_code == 200
        me = client.get("/public/authors/me", headers=alice_hdr).json()
        assert me["active_strategies"] == 1
        assert me["max_strategies"] == 2


def test_registration_gated_when_self_registration_disabled(tmp_path: Path) -> None:
    cfg = PublicArmConfig(
        db_path=tmp_path / "gated.sqlite3",
        strategies_dir=STRATEGIES_DIR,
        admin_token="adm_gate_token",
        allow_self_registration=False,
    )
    app = create_public_arm_app(cfg, backtest_runner=_mock_backtest_runner)
    with TestClient(app) as client:
        assert client.post("/public/authors/register", json={"handle": "outsider"}).status_code == 403
        ok = client.post(
            "/public/authors/register",
            headers={"Authorization": "Bearer adm_gate_token"},
            json={"handle": "invited_quant", "display_name": "Invited Quant"},
        )
        assert ok.status_code == 201


def test_ast_sandbox_and_hard_bounds_rejected_on_public_arm(tmp_path: Path) -> None:
    cfg = PublicArmConfig(db_path=tmp_path / "sandbox.sqlite3", strategies_dir=STRATEGIES_DIR)
    app = create_public_arm_app(cfg, backtest_runner=_mock_backtest_runner)
    with TestClient(app) as client:
        # AST code-execution attempt rejected
        evil_yaml = """
schema_version: msa.strategy.v1
id: evil_strat
name: Evil
tactical_rules:
  - id: PWN
    when: "__import__('os').system('echo pwned')"
    action: LONG
"""
        r1 = client.post("/public/validate", json={"manifest": evil_yaml})
        assert r1.status_code == 422

        # Hard-bound violation (max_margin_frac > 0.70) rejected
        overlevered_yaml = """
schema_version: msa.strategy.v1
id: over_margin
name: Over Margin
risk_envelope:
  max_margin_frac: 0.99
"""
        r2 = client.post("/public/validate", json={"manifest": overlevered_yaml})
        assert r2.status_code == 422

        # Valid manifest compiles cleanly
        r3 = client.post("/public/validate", json={"manifest": _sample_yaml("clean_strat")})
        assert r3.status_code == 200
        assert r3.json()["ok"] is True
        assert r3.json()["tactical_rules"][0]["id"] == "H3_CUSTOM"


def test_backtest_jobs_upstream_shadow_bridge_and_strict_sanitization(tmp_path: Path) -> None:
    upstream_calls: list[tuple[str, str, str | None]] = []

    def _mock_upstream(request: httpx.Request) -> httpx.Response:
        upstream_calls.append((request.method, request.url.path, request.headers.get("x-api-key")))
        if request.method == "POST" and request.url.path == "/api/strategies/shadow":
            body = json.loads(request.content.decode("utf-8"))
            assert body["format"] == "yaml"
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "sleeve_id": "shadow_strat_alice_alpha_1",
                    "strategy_id": "alice_alpha",
                    "strategy_hash": "abc12345def67890",
                    "live_untouched": True,
                    "sleeve": {
                        "sleeve_id": "shadow_strat_alice_alpha_1",
                        "label": "Strategy alice_alpha",
                        "status": "active",
                        "created_ts": "2026-12-12T00:00:00Z",
                        "starting_equity": 250_000.0,
                        "equity": 256_250.0,
                        "return_pct": 2.5,
                        "max_dd_pct": -0.8,
                        "trades": 7,
                        "positions": {"CL": 2.0, "GC": -1.0},
                        "account_id": "DU999999",
                        "broker": "ibkr_private",
                        "metadata": {
                            "source": "strategy_manifest",
                            "strategy_id": "alice_alpha",
                            "strategy_version": "1.0.0",
                            "strategy_author": "alice",
                            "strategy_hash": "abc12345def67890",
                        },
                        "strategy_runtime": {
                            "strategy_id": "alice_alpha",
                            "world_risk_mode": "velocity_surprise",
                            "tactical_trades": 2,
                            "tactical_realized_pnl": 1_250.0,
                            "tactical_unrealized_pnl": 410.0,
                            "open_tactical": [{"root": "CL", "rule_id": "H3_CUSTOM"}],
                            "tactical_rules": ["H3_CUSTOM"],
                        },
                    },
                },
            )
        if request.method == "GET" and request.url.path == "/api/sleeves":
            return httpx.Response(
                200,
                json={
                    "live_config_locked": True,
                    "active_count": 2,
                    "sleeves": [
                        # Non-manifest private manual sleeve -> must be excluded from public leaderboard
                        {
                            "sleeve_id": "manual_private_1",
                            "label": "Operator Manual Edit",
                            "status": "active",
                            "starting_equity": 250_000.0,
                            "equity": 260_000.0,
                            "return_pct": 4.0,
                            "max_dd_pct": -0.5,
                            "trades": 3,
                            "metadata": {"source": "manual_profile"},
                        },
                        # Manifest shadow sleeve -> included, strictly sanitized
                        {
                            "sleeve_id": "shadow_strat_alice_alpha_1",
                            "label": "Strategy alice_alpha",
                            "status": "active",
                            "created_ts": "2026-12-12T00:00:00Z",
                            "starting_equity": 250_000.0,
                            "equity": 256_250.0,
                            "return_pct": 2.5,
                            "max_dd_pct": -0.8,
                            "trades": 7,
                            "positions": {"CL": 2.0, "GC": -1.0},
                            "account_id": "DU999999",
                            "broker": "ibkr_private",
                            "metadata": {
                                "source": "strategy_manifest",
                                "strategy_id": "alice_alpha",
                                "strategy_version": "1.0.0",
                                "strategy_author": "alice",
                                "strategy_hash": "abc12345def67890",
                            },
                            "strategy_runtime": {
                                "strategy_id": "alice_alpha",
                                "world_risk_mode": "velocity_surprise",
                                "tactical_trades": 2,
                                "tactical_realized_pnl": 1_250.0,
                                "tactical_unrealized_pnl": 410.0,
                                "open_tactical": [{"root": "CL", "rule_id": "H3_CUSTOM"}],
                                "tactical_rules": ["H3_CUSTOM"],
                            },
                        },
                    ],
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    bridge = UpstreamEngineBridge(
        base_url="http://private-engine.internal",
        api_token="priv_engine_secret",
        transport=httpx.MockTransport(_mock_upstream),
    )
    cfg = PublicArmConfig(db_path=tmp_path / "bridge.sqlite3", strategies_dir=STRATEGIES_DIR)
    app = create_public_arm_app(cfg, bridge=bridge, backtest_runner=_mock_backtest_runner)

    with TestClient(app) as client:
        reg = client.post("/public/authors/register", json={"handle": "alice"}).json()
        hdr = {"Authorization": f"Bearer {reg['api_key']}"}
        r_pub = client.post("/public/strategies", headers=hdr, json={"manifest": _sample_yaml("alice_alpha")})
        assert r_pub.status_code == 201

        # 1. Sync backtest with walk-forward
        bt_sync = client.post(
            "/public/strategies/alice_alpha/backtest",
            headers=hdr,
            json={"tier": "10k_cfd", "walk_forward": True, "n_folds": 3, "sync": True},
        )
        assert bt_sync.status_code == 200
        job_sync = bt_sync.json()["job"]
        assert job_sync["status"] == "completed"
        assert job_sync["result"]["sharpe"] == pytest.approx(1.48)
        assert job_sync["result"]["walk_forward"]["oos_passed"] is True
        assert _collect_keys(job_sync).isdisjoint(FORBIDDEN_PUBLIC_KEYS)

        # 2. Async backtest returns 202 and completes in background
        bt_async = client.post(
            "/public/strategies/alice_alpha/backtest",
            headers=hdr,
            json={"tier": "250k_cme_whole", "walk_forward": False, "sync": False},
        )
        assert bt_async.status_code == 202
        job_id = bt_async.json()["job"]["job_id"]
        final_job = None
        for _ in range(30):
            polled = client.get(f"/public/jobs/{job_id}").json()["job"]
            if polled["status"] in ("completed", "failed"):
                final_job = polled
                break
            time.sleep(0.02)
        assert final_job is not None and final_job["status"] == "completed"
        assert _collect_keys(final_job).isdisjoint(FORBIDDEN_PUBLIC_KEYS)

        # 3. Push to isolated shadow sleeve via narrow bridge
        sh = client.post("/public/strategies/alice_alpha/shadow", headers=hdr, json={"risk_scale": 0.5})
        assert sh.status_code == 200
        sh_data = sh.json()
        assert sh_data["sleeve_id"] == "shadow_strat_alice_alpha_1"
        assert sh_data["capital_at_risk_usd"] == 0.0
        assert sh_data["live_untouched"] is True
        assert _collect_keys(sh_data).isdisjoint(FORBIDDEN_PUBLIC_KEYS)

        # 4. Sanitized public leaderboard combines backtest + live shadow with ZERO USD leakage
        lb_resp = client.get("/public/leaderboard")
        assert lb_resp.status_code == 200
        lb = lb_resp.json()
        assert lb["sanitized"] is True
        assert lb["bridge_status"] == "connected"
        assert _collect_keys(lb).isdisjoint(FORBIDDEN_PUBLIC_KEYS)

        alice_entry = next(e for e in lb["entries"] if e["strategy_id"] == "alice_alpha")
        assert alice_entry["backtest"]["sharpe"] == pytest.approx(1.48)
        assert alice_entry["shadow_live"]["sleeve_id"] == "shadow_strat_alice_alpha_1"
        assert alice_entry["shadow_live"]["return_pct"] == pytest.approx(2.5)
        assert alice_entry["shadow_live"]["open_positions_count"] == 2
        assert alice_entry["shadow_live"]["open_tactical_count"] == 1
        assert alice_entry["shadow_live"]["capital_at_risk_usd"] == 0.0

        # Confirm ONLY allowlisted upstream endpoints were ever contacted, with private key
        assert all(path in ("/api/strategies/shadow", "/api/sleeves") for _, path, _ in upstream_calls)
        assert all(tok == "priv_engine_secret" for _, _, tok in upstream_calls)


def test_sanitizer_helpers_strip_private_fields() -> None:
    bt = sanitize_backtest_payload(
        {"starting_equity": 100_000, "final_equity": 120_000, "total_pnl": 20_000, "sharpe": 1.2},
        {"starting_equity": 100_000, "oos_gate": {"passed": True}, "folds": [{"fold": 1, "final_equity": 105_000}]},
    )
    assert _collect_keys(bt).isdisjoint(FORBIDDEN_PUBLIC_KEYS)

    sl = sanitize_sleeve_telemetry(
        {
            "sleeve_id": "s1",
            "starting_equity": 250_000,
            "equity": 255_000,
            "return_pct": 2.0,
            "positions": {"CL": 3},
            "broker": "ibkr",
            "account_id": "U12345",
            "strategy_runtime": {"tactical_realized_pnl": 900.0, "tactical_unrealized_pnl": -100.0},
        }
    )
    assert _collect_keys(sl).isdisjoint(FORBIDDEN_PUBLIC_KEYS)
    assert sl["open_positions_count"] == 1
    assert sl["capital_at_risk_usd"] == 0.0


def test_console_api_strategy_detail_endpoint(tmp_path: Path) -> None:
    settings = Settings(
        db_path=tmp_path / "console.sqlite3",
        strategies_dir=STRATEGIES_DIR,
        feed="synthetic",
        bar_interval_s=3600.0,
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        r = client.get("/api/strategies/world_risk_v2_catalyst")
        assert r.status_code == 200
        body = r.json()
        assert body["id"] == "world_risk_v2_catalyst"
        assert "H3_GEO_OPPOSED" in body["manifest_yaml"]
        assert len(body["tactical_rules"]) == 1

        r_miss = client.get("/api/strategies/does_not_exist")
        assert r_miss.status_code == 404

"""Decoupled Public Strategy Arm — zero-broker-key authoring, validation, backtesting & shadow leaderboard.

Strict Two-Plane boundary:
  - Plane 1 (this package): multi-tenant SQLite registry, RBAC API-key auth, declarative manifest
    validation & AST compilation, causal read-only 5y backtest jobs, and sanitized leaderboard.
    Holds ZERO broker keys, ZERO live account state, and exposes ZERO live OMS/engine endpoints.
  - Plane 2 (private live engine): optional UpstreamEngineBridge that only pushes validated
    manifests to ``POST /api/strategies/shadow`` ($0 live capital) and projects strictly sanitized
    percentage/trade metrics from ``GET /api/sleeves``.
"""

from macrosentiment.public_arm.app import PublicArmConfig, create_public_arm_app
from macrosentiment.public_arm.auth import ANONYMOUS_VIEWER, Principal
from macrosentiment.public_arm.bridge import UpstreamEngineBridge, sanitize_sleeve_telemetry
from macrosentiment.public_arm.store import PublicArmStore, sanitize_backtest_payload

__all__ = [
    "ANONYMOUS_VIEWER",
    "Principal",
    "PublicArmConfig",
    "PublicArmStore",
    "UpstreamEngineBridge",
    "create_public_arm_app",
    "sanitize_backtest_payload",
    "sanitize_sleeve_telemetry",
]

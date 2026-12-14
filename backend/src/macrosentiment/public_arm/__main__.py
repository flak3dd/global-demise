"""CLI entrypoint for the standalone Public Strategy Arm service.

Run with:
    python -m macrosentiment.public_arm

Environment variables:
    MSA_PUBLIC_HOST                    Bind address (default 127.0.0.1)
    MSA_PUBLIC_PORT                    Port (default 8010)
    MSA_PUBLIC_DB_PATH                 Isolated SQLite DB (default data/public_strategy_arm.sqlite3)
    MSA_STRATEGIES_DIR                 Seed YAML strategies directory (default strategies/)
    MSA_PUBLIC_CACHE_DIR               Read-only historical cache directory (default data/historical_cache)
    MSA_PUBLIC_ADMIN_TOKEN             Optional bootstrap admin bearer/API key
    MSA_PUBLIC_ALLOW_SELF_REGISTRATION Allow anonymous author registration (default 1)
    MSA_PRIVATE_ENGINE_URL             Optional upstream private engine URL for $0-capital shadow push
    MSA_PRIVATE_ENGINE_TOKEN           Optional upstream private engine X-API-Key
"""

from __future__ import annotations

import os

import uvicorn

from macrosentiment.public_arm.app import PublicArmConfig, create_public_arm_app


def main() -> None:
    host = os.environ.get("MSA_PUBLIC_HOST", "127.0.0.1")
    port = int(os.environ.get("MSA_PUBLIC_PORT", "8010"))
    cfg = PublicArmConfig.from_env()
    app = create_public_arm_app(cfg)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()

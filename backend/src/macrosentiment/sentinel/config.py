"""Sentinel settings (env ``SENTINEL_*``). Engine paths are read-only inputs; only ``db_path`` is written."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _b(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class SentinelSettings:
    # Engine (read-only)
    engine_url: str = "http://127.0.0.1:8000"
    engine_db: Path = field(default_factory=lambda: _REPO_ROOT / "data" / "macrosentiment_v32.sqlite3")
    world_db: Path = field(default_factory=lambda: _REPO_ROOT / "data" / "world_intel.sqlite3")
    # Sentinel's own store / process
    db_path: Path = field(default_factory=lambda: _REPO_ROOT / "data" / "sentinel.sqlite3")
    pid_path: Path = field(default_factory=lambda: _REPO_ROOT / "data" / "sentinel.pid")
    # Cadences (seconds) — design §5
    observe_s: float = 300.0
    reference_s: float = 900.0
    analyse_s: float = 3600.0
    lab_s: float = 86_400.0
    # Timeouts / backoff (every call bounded)
    http_timeout_s: float = 10.0
    db_busy_ms: int = 5000
    max_backoff_s: float = 1800.0
    # Laboratory (design §3.6/§3.7)
    max_experiments: int = 4
    history_limit: int = 5000
    online_refs: bool = True
    stale_bars_alert: int = 2

    @classmethod
    def from_env(cls) -> SentinelSettings:
        d = cls()
        return cls(
            engine_url=os.environ.get("SENTINEL_ENGINE_URL", d.engine_url).rstrip("/"),
            engine_db=Path(os.environ.get("SENTINEL_ENGINE_DB", d.engine_db)),
            world_db=Path(os.environ.get("SENTINEL_WORLD_DB", d.world_db)),
            db_path=Path(os.environ.get("SENTINEL_DB", d.db_path)),
            pid_path=Path(os.environ.get("SENTINEL_PID", d.pid_path)),
            observe_s=_f("SENTINEL_OBSERVE_S", d.observe_s),
            reference_s=_f("SENTINEL_REFERENCE_S", d.reference_s),
            analyse_s=_f("SENTINEL_ANALYSE_S", d.analyse_s),
            lab_s=_f("SENTINEL_LAB_S", d.lab_s),
            http_timeout_s=_f("SENTINEL_HTTP_TIMEOUT_S", d.http_timeout_s),
            # hard cap: the design default (4) is also the ceiling
            max_experiments=max(1, min(4, int(_f("SENTINEL_MAX_EXPERIMENTS", d.max_experiments)))),
            online_refs=_b("SENTINEL_ONLINE_REFS", d.online_refs),
        )

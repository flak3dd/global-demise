"""Sentinel settings (env ``SENTINEL_*``).

Read-only stages (Observer, Referencer, Lenses) only ever GET from the engine and open engine DBs
``mode=ro``. Only the narrow :mod:`macrosentiment.sentinel.applier` gate may POST to ``/api/canary/*``
when ``canary_enabled`` is True.
"""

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


def _read_sentinel_token() -> str | None:
    """Read API key for gated ``/api/canary/*`` calls (file preferred over raw env var)."""
    for env_file in ("SENTINEL_API_TOKEN_FILE", "MSA_API_TOKEN_FILE"):
        p = os.environ.get(env_file)
        if p:
            try:
                lines = Path(p).expanduser().read_text(encoding="utf-8").strip().splitlines()
                if lines and lines[0].strip():
                    return lines[0].strip()
            except OSError:
                continue
    return os.environ.get("SENTINEL_API_TOKEN") or os.environ.get("MSA_API_TOKEN") or None


@dataclass(frozen=True)
class SentinelSettings:
    # Engine (read-only for Observer/Lenses; narrow /api/canary/* for Applier)
    engine_url: str = "http://127.0.0.1:8000"
    engine_db: Path = field(default_factory=lambda: _REPO_ROOT / "data" / "macrosentiment_v32.sqlite3")
    world_db: Path = field(default_factory=lambda: _REPO_ROOT / "data" / "world_intel.sqlite3")
    api_token: str | None = None
    # Sentinel's own store / process
    db_path: Path = field(default_factory=lambda: _REPO_ROOT / "data" / "sentinel.sqlite3")
    pid_path: Path = field(default_factory=lambda: _REPO_ROOT / "data" / "sentinel.pid")
    # Cadences (seconds) — design §5
    observe_s: float = 300.0
    reference_s: float = 900.0
    analyse_s: float = 3600.0
    lab_s: float = 86_400.0
    canary_s: float = 300.0
    # Timeouts / backoff (every call bounded)
    http_timeout_s: float = 10.0
    db_busy_ms: int = 5000
    max_backoff_s: float = 1800.0
    # Laboratory (design §3.6/§3.7)
    max_experiments: int = 4
    history_limit: int = 5000
    online_refs: bool = True
    stale_bars_alert: int = 2
    min_days_replay: int = 60
    min_decisions_replay: int = 200
    # Closed-loop canary pipeline (design §3.8 / P3)
    canary_enabled: bool = True
    veto_window_s: float = 86_400.0  # 24h human veto window; set 0 for immediate autonomous canary
    max_promotions_per_month: int = 2
    cooldown_days: float = 7.0
    canary_risk_scale_cap: float = 0.50  # hard ceiling on canary sleeve risk scale
    canary_min_obs: int = 20  # minimum aligned canary marks before promotion evaluation
    canary_promote_psr: float = 0.80  # minimum live canary paired PSR to clear canary window
    auto_promote_live: bool = False  # if True, promotes cleared canary onto live config; else keeps isolated

    @classmethod
    def from_env(cls) -> SentinelSettings:
        d = cls()
        return cls(
            engine_url=os.environ.get("SENTINEL_ENGINE_URL", d.engine_url).rstrip("/"),
            engine_db=Path(os.environ.get("SENTINEL_ENGINE_DB", d.engine_db)),
            world_db=Path(os.environ.get("SENTINEL_WORLD_DB", d.world_db)),
            api_token=_read_sentinel_token(),
            db_path=Path(os.environ.get("SENTINEL_DB", d.db_path)),
            pid_path=Path(os.environ.get("SENTINEL_PID", d.pid_path)),
            observe_s=_f("SENTINEL_OBSERVE_S", d.observe_s),
            reference_s=_f("SENTINEL_REFERENCE_S", d.reference_s),
            analyse_s=_f("SENTINEL_ANALYSE_S", d.analyse_s),
            lab_s=_f("SENTINEL_LAB_S", d.lab_s),
            canary_s=_f("SENTINEL_CANARY_S", d.canary_s),
            http_timeout_s=_f("SENTINEL_HTTP_TIMEOUT_S", d.http_timeout_s),
            # hard cap: the design default (4) is also the ceiling
            max_experiments=max(1, min(4, int(_f("SENTINEL_MAX_EXPERIMENTS", d.max_experiments)))),
            online_refs=_b("SENTINEL_ONLINE_REFS", d.online_refs),
            min_days_replay=max(4, int(_f("SENTINEL_MIN_DAYS_REPLAY", d.min_days_replay))),
            min_decisions_replay=max(10, int(_f("SENTINEL_MIN_DECISIONS_REPLAY", d.min_decisions_replay))),
            canary_enabled=_b("SENTINEL_CANARY_ENABLED", d.canary_enabled),
            veto_window_s=max(0.0, _f("SENTINEL_VETO_WINDOW_S", d.veto_window_s)),
            max_promotions_per_month=max(
                1, min(4, int(_f("SENTINEL_MAX_PROMOTIONS_PER_MONTH", d.max_promotions_per_month)))
            ),
            cooldown_days=max(0.0, _f("SENTINEL_COOLDOWN_DAYS", d.cooldown_days)),
            canary_risk_scale_cap=max(0.05, min(0.50, _f("SENTINEL_CANARY_RISK_SCALE_CAP", d.canary_risk_scale_cap))),
            canary_min_obs=max(5, int(_f("SENTINEL_CANARY_MIN_OBS", d.canary_min_obs))),
            canary_promote_psr=max(0.50, min(0.99, _f("SENTINEL_CANARY_PROMOTE_PSR", d.canary_promote_psr))),
            auto_promote_live=_b("SENTINEL_AUTO_PROMOTE_LIVE", d.auto_promote_live),
        )

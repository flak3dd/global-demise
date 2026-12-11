"""① Observer (P0) — polls the engine's GET endpoints and read-only DB every 5 minutes.

Records a sanitized numeric/categorical projection of /api/state and /api/trades (``telemetry``),
per-provider and per-root feed health (``feed_health``), breaker marks, ledger equity marks (from
the API and from the engine's ``equity`` table, de-duplicated) and market bars from /api/history.
Interrupts (design §5): breaker LOCKED, stale feed > 2 bars (while the session is open), engine down.
Liveness watchdog (hardening #6): bars_processed / market_time must progress while any session is open.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from macrosentiment.alerts import AlertDispatcher

from .archivist import Archivist, canon, content_hash, iso, utcnow
from .config import SentinelSettings
from .quarantine import SchemaViolation, num, project, provider_status, token
from .readonly import EngineClient, EngineUnavailable, ro_query

log = logging.getLogger("sentinel.observer")

LEDGER_IDS = (
    "full_v32",
    "no_fear_twin",
    "no_trim_twin",
    "passive_roll",
    "tbill_cash",
    "fractional_shadow",
    "profile_active",
    "profile_patient",
    "cfd_realistic",
    "whole_contract_realistic",
)

COMMODITY_SCHEMA = {
    "close": "num?",
    "panama_close": "num?",
    "direction": "num?",
    "f_tilde": "num?",
    "g_tilde": "num?",
    "f_vel": "num?",
    "iv30_pct": "num?",
    "vol_fc_ann": "num?",
    "atr_1d": "num?",
    "conflict_df": "num?",
    "m_fear": "num?",
    "m_regime": "num?",
    "fractional_target": "num?",
    "target_contracts": "num?",
    "held_contracts": "num?",
    "roll_yield_sa": "num?",
    "stale": "flag",
    "session_open": "flag",
    "active_trading": "flag",
    "structural_stress": "flag",
    "held_contract": "tok",
    "exec_symbol": "tok",
    "binding_cap": "tok",
}
BREAKER_SCHEMA = {
    "state": "tok",
    "risk_scale": "num?",
    "hwm": "num?",
    "dd_20d": "num?",
    "dd_hwm": "num?",
    "dd_daily": "num?",
    "daily_stopped": "flag",
}
PORTFOLIO_SCHEMA = {
    "equity": "num?",
    "cash": "num?",
    "starting_equity": "num?",
    "realized_pnl": "num?",
    "unrealized_pnl": "num?",
    "gross_notional": "num?",
    "initial_margin_used": "num?",
    "excess_margin": "num?",
    "cumulative_fees": "num?",
    "cumulative_tbill_interest": "num?",
}
LEDGER_SCHEMA = {"id": "tok", "equity": "num?", "return_pct": "num?", "max_dd_pct": "num?", "trades": "num?"}
TRADE_SCHEMA = {
    "id": "tok",
    "root": "tok",
    "exec_symbol": "tok",
    "contract": "tok",
    "sleeve": "tok",
    "hypothesis": "tok",
    "side": "tok",
    "qty": "num?",
    "entry_price": "num?",
    "exit_price": "num?",
    "gross_pnl": "num?",
    "fees": "num?",
    "net_pnl": "num?",
    "exit_reason": "tok",
}
EVENT_SCHEMA = {"id": "num?", "kind": "tok", "level": "tok"}
BAR_SCHEMA = {
    "root": "tok",
    "contract": "tok",
    "close": "num",
    "panama_close": "num?",
    "f_tilde": "num?",
    "g_tilde": "num?",
    "f_vel": "num?",
    "direction": "num?",
    "iv30_pct": "num?",
    "regime": "tok",
    "structural_stress": "flag",
}


def _ts(v: Any) -> str | None:
    try:
        return iso(v) if isinstance(v, str) and v else None
    except ValueError:
        return None


def project_state(state: dict[str, Any]) -> dict[str, Any]:
    """Fixed-schema projection of /api/state. News, clusters, labels and messages never pass."""
    eng = state.get("engine") or {}
    out: dict[str, Any] = {
        "engine": {
            "status": _safe_tok(eng.get("status")),
            "feed": _safe_tok(eng.get("feed")),
            "bars_processed": _safe_num(eng.get("bars_processed")),
            "market_time": _ts(eng.get("market_time")),
            "data_fault": int(bool(eng.get("data_fault"))),
            "trials_count": _safe_num(eng.get("trials_count")),
            "config_hash": _safe_tok(eng.get("config_hash") or None),
            "strategy_profile": _safe_tok(eng.get("strategy_profile") or None),
            "prefer_micro": int(bool(eng.get("prefer_micro"))),
            "active_roots": [r for r in (eng.get("active_roots") or []) if _safe_tok(r)],
            "provider_status": {
                k: provider_status(v) for k, v in (eng.get("provider_health") or {}).items() if _safe_tok(k)
            },
        },
        "breaker": project(state.get("breaker") or {}, BREAKER_SCHEMA, strict=False),
        "portfolio": project(state.get("portfolio") or {}, PORTFOLIO_SCHEMA, strict=False),
        "ledgers": [
            project(lg, LEDGER_SCHEMA, strict=False) for lg in (state.get("portfolio") or {}).get("ledgers", [])
        ],
        "commodities": {},
        "world_channel": {},
    }
    for root, c in (state.get("commodities") or {}).items():
        if not _safe_tok(root):
            continue
        rec = project(c, COMMODITY_SCHEMA, strict=False)
        rec["regime"] = _safe_tok((c.get("regime") or {}).get("state"))
        out["commodities"][root] = rec
    ch = ((state.get("world") or {}).get("channel")) or {}
    out["world_channel"] = {
        "enabled": int(bool(ch.get("enabled"))),
        "weight": _safe_num(ch.get("weight")),
        "cap": _safe_num(ch.get("cap")),
        "roots": {
            r: project(v, {"pressure": "num?", "worsening": "num?", "delta_f": "num?", "capped": "flag"}, strict=False)
            for r, v in (ch.get("roots") or {}).items()
            if _safe_tok(r) and isinstance(v, dict)
        },
    }
    return out


def _safe_tok(v: Any) -> str | None:
    try:
        return token(v)
    except SchemaViolation:
        return None


def _safe_num(v: Any) -> float | None:
    try:
        return num(v, allow_none=True)
    except SchemaViolation:
        return None


def project_trades(trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for t in trades or []:
        rec = project(t, TRADE_SCHEMA, strict=False)
        rec["entry_ts"], rec["exit_ts"] = _ts(t.get("entry_ts")), _ts(t.get("exit_ts"))
        out.append(rec)
    return out


def project_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Event ``message`` (prose) and ``data`` payloads are dropped; only id/kind/level/ts survive."""
    out = []
    for e in events or []:
        rec = project(e, EVENT_SCHEMA, strict=False)
        rec["ts"] = _ts(e.get("ts"))
        out.append(rec)
    return out


@dataclass
class ObserveResult:
    ok: bool
    engine_up: bool
    telemetry_id: int | None = None
    interrupts: list[str] = field(default_factory=list)
    bars_added: int = 0
    marks_added: int = 0
    error: str | None = None


class Observer:
    def __init__(
        self,
        settings: SentinelSettings,
        archivist: Archivist,
        client: EngineClient | None = None,
        alerts: AlertDispatcher | None = None,
    ) -> None:
        self.s = settings
        self.arch = archivist
        self.client = client or EngineClient(settings.engine_url, settings.http_timeout_s)
        self.alerts = alerts
        self._last_progress: tuple[float | None, str | None] | None = None
        self._stale_passes = 0
        self._last_full: dict[str, datetime] = {}
        self._last_ok = True
        # last seen (run_id, config_hash, strategy_profile, breaker_state); seeded from the archive so a Sentinel
        # restart does not forget what the engine looked like before it went away
        self._prev: dict[str, Any] | None = None

    # ---- change alerts (read-only: observe + record, never act) -------------------------
    def _load_prev(self) -> dict[str, Any]:
        rows = self.arch.query(
            "SELECT engine_run_id, breaker_state, state_json FROM telemetry WHERE engine_up=1 ORDER BY id DESC LIMIT 1"
        )
        if not rows:
            return {}
        try:
            eng = json.loads(rows[0][2] or "{}").get("engine") or {}
        except ValueError:
            eng = {}
        return {
            "run_id": rows[0][0],
            "breaker": rows[0][1],
            "config_hash": eng.get("config_hash"),
            "profile": eng.get("strategy_profile"),
        }

    def _alert(self, res: ObserveResult, kind: str, severity: str, source: str, now: datetime) -> None:
        res.interrupts.append(kind)
        self.arch.append("interrupts", {"kind": kind, "severity": severity, "source": source[:80]}, event_ts=now)
        if self.alerts is not None and kind in ("breaker_transition", "stale_feed", "engine_down"):
            sev = "critical" if severity == "high" else ("warn" if severity == "medium" else "info")
            self.alerts.dispatch(
                kind=kind,
                severity=sev,
                title=f"Sentinel · {kind.replace('_', ' ').upper()}",
                message=f"Observed {kind}: {source}",
                dedup_key=f"sentinel:{kind}:{source}",
                data={"kind": kind, "source": source, "ts": iso(now)},
            )

    def _record_changes(
        self, proj: dict[str, Any], run_id: int | None, now: datetime, res: ObserveResult, prev: dict[str, Any]
    ) -> None:
        eng, b = proj["engine"], proj["breaker"]
        cur = {
            "run_id": run_id,
            "breaker": b.get("state"),
            "config_hash": eng.get("config_hash"),
            "profile": eng.get("strategy_profile"),
        }
        if prev:
            if prev.get("run_id") is not None and run_id is not None and run_id != prev["run_id"]:
                self._alert(res, "engine_restart", "high", f"run {prev['run_id']}->{run_id}", now)
            if cur["config_hash"] and prev.get("config_hash") and cur["config_hash"] != prev["config_hash"]:
                self._alert(res, "config_changed", "high", f"{prev['config_hash']}->{cur['config_hash']}", now)
            if cur["profile"] and prev.get("profile") and cur["profile"] != prev["profile"]:
                self._alert(res, "profile_changed", "medium", f"{prev['profile']}->{cur['profile']}", now)
            if cur["breaker"] and prev.get("breaker") and cur["breaker"] != prev["breaker"]:
                sev = "high" if cur["breaker"] in ("halted", "locked") else "medium"
                self._alert(res, "breaker_transition", sev, f"{prev['breaker']}->{cur['breaker']}", now)
        # keep the last known non-null value so a field that is briefly absent cannot mask a later change
        self._prev = {k: (v if v is not None else prev.get(k)) for k, v in cur.items()}

    # ---- engine DB (read-only) ---------------------------------------------------------
    def engine_run_id(self) -> int | None:
        try:
            rows = ro_query(self.s.engine_db, "SELECT MAX(id) FROM runs", busy_ms=self.s.db_busy_ms)
            return int(rows[0][0]) if rows and rows[0][0] is not None else None
        except Exception as exc:  # noqa: BLE001 - must never propagate
            log.warning("engine db unreadable: %s", type(exc).__name__)
            return None

    def db_equity_marks(self, run_id: int | None) -> list[dict[str, Any]]:
        if run_id is None:
            return []
        try:
            rows = ro_query(
                self.s.engine_db,
                "SELECT ts, equity, ledgers FROM equity WHERE run_id=? ORDER BY ts",
                (run_id,),
                busy_ms=self.s.db_busy_ms,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("engine equity unreadable: %s", type(exc).__name__)
            return []
        marks: list[dict[str, Any]] = []
        for ts, eq, ledgers in rows:
            t = _ts(ts)
            if t is None:
                continue
            try:
                lg = json.loads(ledgers or "{}")
            except ValueError:
                lg = {}
            v = _safe_num(eq)
            if v is not None:
                marks.append(
                    {
                        "event_ts": t,
                        "publish_ts": t,
                        "source": "engine_db",
                        "run_id": run_id,
                        "book": "live",
                        "equity": v,
                    }
                )
            for book, val in lg.items() if isinstance(lg, dict) else []:
                v = _safe_num(val)
                if v is not None and _safe_tok(book):
                    marks.append(
                        {
                            "event_ts": t,
                            "publish_ts": t,
                            "source": "engine_db",
                            "run_id": run_id,
                            "book": book,
                            "equity": v,
                        }
                    )
        return marks

    # ---- one pass -----------------------------------------------------------------------
    def observe(self) -> ObserveResult:
        now = utcnow()
        run_id = self.engine_run_id()
        try:
            state = self.client.state()
            trades = self.client.trades(500)
            events = self.client.events(200)
        except EngineUnavailable as exc:
            return self._engine_down(run_id, str(exc), now)
        if self._prev is None:
            self._prev = self._load_prev()
        prev = dict(self._prev)
        proj = project_state(state)
        ptr = project_trades(trades if isinstance(trades, list) else [])
        pev = project_events(events if isinstance(events, list) else [])
        eng = proj["engine"]
        mt = eng["market_time"]
        body = {"state": proj, "trades": ptr, "events": pev}
        tel_id = self.arch.append(
            "telemetry",
            {
                "event_ts": mt or iso(now),
                "publish_ts": iso(now),
                "engine_run_id": run_id,
                "feed_mode": eng["feed"],
                "breaker_state": proj["breaker"].get("state"),
                "engine_up": 1,
                "bars_processed": eng["bars_processed"],
                "market_time": mt,
                "state_json": canon(proj),
                "trades_json": canon(ptr),
                "ledgers_json": canon(proj["ledgers"]),
                "events_json": canon(pev),
                "content_hash": content_hash(body),
            },
        )
        res = ObserveResult(ok=True, engine_up=True, telemetry_id=tel_id)
        self._record_health(proj, now, res)
        self._record_breaker(proj, now, res)
        self._record_changes(proj, run_id, now, res, prev)
        res.marks_added = self._record_marks(proj, run_id, now)
        return res

    def _engine_down(self, run_id: int | None, err: str, now: datetime) -> ObserveResult:
        log.warning("engine unavailable: %s", err)
        self._last_ok = False
        empty = {"engine_up": 0}
        self.arch.append(
            "telemetry",
            {
                "engine_run_id": run_id,
                "feed_mode": None,
                "breaker_state": None,
                "engine_up": 0,
                "bars_processed": None,
                "market_time": None,
                "state_json": canon(empty),
                "trades_json": "[]",
                "ledgers_json": "[]",
                "events_json": "[]",
                "content_hash": content_hash(empty),
            },
            event_ts=now,
        )
        self.arch.append("feed_health", {"source": "engine_api", "kind": "engine", "status": "down"}, event_ts=now)
        self.arch.append(
            "interrupts", {"kind": "engine_down", "severity": "high", "source": "engine_api"}, event_ts=now
        )
        if self.alerts is not None:
            self.alerts.dispatch(
                kind="engine_down",
                severity="critical",
                title="Sentinel · ENGINE DOWN",
                message=f"Engine API unreachable: {err}",
                dedup_key="sentinel:engine_down",
                data={"error": err, "ts": iso(now)},
            )
        # cold-wake reconciliation still works off the read-only ledger
        marks = self.db_equity_marks(run_id)
        added = len([i for i in self.arch.append_many("equity_marks", marks, or_ignore=True) if i]) if marks else 0
        return ObserveResult(ok=False, engine_up=False, interrupts=["engine_down"], marks_added=added, error=err)

    def _record_health(self, proj: dict[str, Any], now: datetime, res: ObserveResult) -> None:
        eng = proj["engine"]
        rows: list[dict[str, Any]] = [
            {"source": name, "kind": "provider", "status": st} for name, st in eng["provider_status"].items()
        ]
        mt = eng["market_time"]
        any_open = False
        for root, c in proj["commodities"].items():
            open_ = bool(c.get("session_open"))
            any_open = any_open or open_
            stale_min = (now - datetime.fromisoformat(mt)).total_seconds() / 60.0 if mt else None
            status = "stale" if c.get("stale") else ("ok" if open_ else "closed")
            rows.append({"source": f"bars_{root}", "kind": "root_bar", "status": status, "staleness_min": stale_min})
        # liveness watchdog: monotonic bar progression while any session is open
        prog = (eng["bars_processed"], mt)
        if any_open and self._last_progress is not None and prog == self._last_progress:
            self._stale_passes += 1
        else:
            self._stale_passes = 0
        self._last_progress = prog
        stalled = self._stale_passes * self.s.observe_s / 60.0 > self.s.stale_bars_alert  # >2 one-minute bars
        rows.append(
            {
                "source": "engine_liveness",
                "kind": "engine",
                "status": "stale" if stalled else ("ok" if any_open else "closed"),
                "value": float(self._stale_passes),
            }
        )
        if eng.get("data_fault"):
            rows.append({"source": "engine_data_fault", "kind": "engine", "status": "error"})
        self.arch.append_many("feed_health", rows, event_ts=mt or now, publish_ts=now)
        if stalled:
            res.interrupts.append("stale_feed")
            self.arch.append(
                "interrupts",
                {"kind": "stale_feed", "severity": "high", "value": float(self._stale_passes)},
                event_ts=now,
            )
            if self.alerts is not None:
                self.alerts.dispatch(
                    kind="stale_feed",
                    severity="critical",
                    title="Sentinel · STALE FEED DETECTED",
                    message=(
                        f"Engine bar progress stalled for {self._stale_passes} consecutive passes "
                        f"while market sessions are open."
                    ),
                    dedup_key="sentinel:stale_feed",
                    data={"stale_passes": self._stale_passes, "market_time": mt},
                )

    def _record_breaker(self, proj: dict[str, Any], now: datetime, res: ObserveResult) -> None:
        b = proj["breaker"]
        if not b.get("state"):
            return
        self.arch.append(
            "breaker_marks",
            {
                "state": b["state"],
                "risk_scale": b.get("risk_scale"),
                "dd_20d": b.get("dd_20d"),
                "dd_hwm": b.get("dd_hwm"),
                "daily_stopped": b.get("daily_stopped"),
            },
            event_ts=proj["engine"]["market_time"] or now,
            publish_ts=now,
        )
        if b["state"] == "locked":
            res.interrupts.append("breaker_locked")
            self.arch.append("interrupts", {"kind": "breaker_locked", "severity": "high"}, event_ts=now)
            if self.alerts is not None:
                self.alerts.dispatch(
                    kind="breaker_transition",
                    severity="critical",
                    title="Sentinel · CIRCUIT BREAKER LOCKED",
                    message=(
                        f"Portfolio breaker is LOCKED (20d DD {b.get('dd_20d')}, HWM DD {b.get('dd_hwm')})."
                    ),
                    dedup_key="sentinel:breaker_locked",
                    data=dict(b),
                )

    def _record_marks(self, proj: dict[str, Any], run_id: int | None, now: datetime) -> int:
        mt = proj["engine"]["market_time"] or iso(now)
        marks = [
            {
                "event_ts": mt,
                "publish_ts": iso(now),
                "source": "api",
                "run_id": run_id,
                "book": lg["id"],
                "equity": lg["equity"],
            }
            for lg in proj["ledgers"]
            if lg.get("id") and lg.get("equity") is not None
        ]
        if proj["portfolio"].get("equity") is not None:
            marks.append(
                {
                    "event_ts": mt,
                    "publish_ts": iso(now),
                    "source": "api",
                    "run_id": run_id,
                    "book": "live",
                    "equity": proj["portfolio"]["equity"],
                }
            )
        marks += self.db_equity_marks(run_id)  # cold-wake reconciliation: backfill from the ledger
        ids = self.arch.append_many("equity_marks", marks, or_ignore=True)
        return len([i for i in ids if i])

    # ---- bars ---------------------------------------------------------------------------
    def archive_bars(self, roots: list[str]) -> int:
        added = 0
        now = utcnow()
        gap, ok = not self._last_ok, True  # after an outage, re-backfill everything once
        for root in roots:
            # light polling: full 5000-bar backfill at start-up and every 6 h, else the last 300 bars
            last_full = self._last_full.get(root)
            full = last_full is None or (now - last_full).total_seconds() > 6 * 3600 or gap
            limit = self.s.history_limit if full else 300
            try:
                bars = self.client.history(root, limit)
            except EngineUnavailable as exc:
                log.warning("history %s unavailable: %s", root, exc)
                ok = False
                continue
            if full:
                self._last_full[root] = now
            rows = []
            for b in bars if isinstance(bars, list) else []:
                t = _ts(b.get("ts"))
                rec = project(b, BAR_SCHEMA, strict=False)
                if t is None or rec.get("close") is None or rec.get("root") != root:
                    continue
                rec["event_ts"], rec["publish_ts"] = t, iso(now)
                rows.append(rec)
            ids = self.arch.append_many("market_bars", rows, or_ignore=True)
            added += len([i for i in ids if i])
        self._last_ok = ok
        return added
